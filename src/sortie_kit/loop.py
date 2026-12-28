"""Core build -> executable-review -> bounded-repair loop with strict deadlines and report finalization."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
import secrets
import sys
import time
from typing import Any, Callable, TextIO

from . import agents, compat_phase, loop_git, mask, protected_paths, repair_auth, report as report_mod, restore_guard, review, review_phase, seat_env, usage
from .loop_git import GitOps, RealGitOps
from .models import REPORT_SCHEMA, Admission, LocalAdmission, Refused, RunConfig, format_duration, validate_test_cmd
from .runner import Runner, SubprocessRunner

MIN_PHASE_BUDGET_SECONDS = 5.0
CLEANUP_RESERVE_SECONDS = 2.0
SUPPLIED_COMMIT_NOTE = "first commit was supplied (--review-existing); who built it is unknown to sortie-kit"

render_report_md = report_mod.render_report_md
_emit = review_phase._emit
_reviewer_report_dict = review_phase.reviewer_report_dict
_readable_builder_tail = loop_git.readable_builder_tail
_builder_stop_reason = loop_git.builder_stop_reason
_require_repo_root = loop_git.require_repo_root


def run_loop(
    config: RunConfig,
    *,
    runner: Runner | None = None,
    git_ops: GitOps | None = None,
    admission: Admission | None = None,
    clock: Callable[[], float] = time.monotonic,
    utc_now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    nonce_fn: Callable[[], str] = lambda: secrets.token_hex(8),
    progress: TextIO | None = sys.stderr,
    preloaded_scope_error: tuple[str, str] | None = None,
    compat_runner: Any = None,
    preloaded_compat_preflight: Any = None,
) -> dict[str, Any]:
    """Execute one bounded build -> review -> repair run and always finalize report.json + report.md."""
    run_exec = runner or SubprocessRunner()
    git = git_ops or RealGitOps()
    admit = admission or LocalAdmission()
    validate_test_cmd(config.test_cmd)
    pass_env = seat_env.validate_pass_env(config.pass_env)
    seat_env.validate_seat_env(config.builder)
    seat_env.validate_seat_env(config.reviewer)
    seat_env.validate_pass_env_against_seats(pass_env, (config.builder, config.reviewer))
    if pass_env != config.pass_env:
        config = replace(config, pass_env=pass_env)

    repo = config.repo.resolve()
    direction_path = config.direction_path.resolve()
    if not repo.is_dir():
        raise Refused(f"repository directory does not exist: {repo}")
    if not direction_path.is_file():
        raise Refused(f"direction file does not exist: {direction_path}")
    direction_bytes = direction_path.read_bytes()
    direction_text = direction_bytes.decode("utf-8")
    if not direction_text.strip():
        raise Refused(f"direction file is empty: {direction_path}")

    t_start = clock()
    pf_elapsed = max(0.0, float(preloaded_compat_preflight.elapsed_seconds)) if preloaded_compat_preflight is not None else 0.0
    run_deadline = t_start + float(config.duration_seconds) - pf_elapsed

    def _preflight_rem() -> float:
        rem = run_deadline - clock()
        if rem <= 0:
            raise Refused("total budget exhausted during preflight")
        return rem

    supplied_mode = config.review_existing_base is not None
    forbidden_roots = _require_repo_root(git, repo, timeout=min(10.0, _preflight_rem()))
    candidate_head = git.head(repo, timeout=min(30.0, _preflight_rem()))
    base_head = git.resolve_commit(repo, config.review_existing_base or "", timeout=min(30.0, _preflight_rem())) if supplied_mode else candidate_head
    initial_branch = git.branch_name(repo, timeout=min(10.0, _preflight_rem())) if hasattr(git, "branch_name") else ""

    scope, scope_error, base_tree = protected_paths.resolve_scope_preflight(
        config=config, git=git, repo=repo, direction_bytes=direction_bytes,
        base_head=base_head, candidate_head=candidate_head, supplied_mode=supplied_mode,
        initial_branch=initial_branch, forbidden_roots=forbidden_roots,
        preloaded_scope_error=preloaded_scope_error, timeout=min(15.0, _preflight_rem()),
        reviewer_reads=(config.reviewer.mode == "review-read"),
    )

    compat_pf_failed = (
        scope is not None
        and scope.compatibility is not None
        and preloaded_compat_preflight is not None
        and not preloaded_compat_preflight.ok
    )
    if scope_error is None and not compat_pf_failed:
        if supplied_mode:
            if candidate_head == base_head:
                raise Refused(f"HEAD ({candidate_head[:12]}) equals --review-existing base ({base_head[:12]}); nothing to review")
            if not git.is_ancestor(repo, base_head, candidate_head, timeout=min(30.0, _preflight_rem())):
                raise Refused(f"--review-existing base ({base_head[:12]}) is not an ancestor of HEAD ({candidate_head[:12]})")
            dirty_pre = git.status(repo)
            if dirty_pre:
                raise Refused(f"repository has uncommitted or untracked changes ({len(dirty_pre)} path(s)); commit or stash before --review-existing")
            git.check_export_bounds(repo, base_head, timeout=min(15.0, _preflight_rem()))
            git.check_export_bounds(repo, candidate_head, timeout=min(15.0, _preflight_rem()), label="candidate commit")
            _preflight_rem()
        else:
            git.check_export_bounds(repo, base_head, timeout=min(15.0, _preflight_rem()))

    started_at = utc_now()
    run_id = (
        preloaded_compat_preflight.run_id
        if preloaded_compat_preflight is not None
        else started_at.strftime("%Y%m%dT%H%M%SZ") + "-" + nonce_fn()[:8]
    )
    compat_fields: dict[str, Any] = {}
    if config.dry_run and scope_error is None and scope is not None and scope.compatibility is not None:
        compat_fields.update(
            compat_phase.run_loop_dry_run_compat(
                scope=scope, run_deadline=run_deadline,
                compat_runner=compat_runner, preloaded_compat_preflight=preloaded_compat_preflight, clock=clock,
            )
        )
    admit_cfg = replace(config, review_existing_base=base_head, repair_scope=scope) if supplied_mode else replace(config, repair_scope=scope)
    admit_record = admit.authorize(admit_cfg)
    supplied_fields = {"initial_commit_source": "supplied", "initial_commit_note": SUPPLIED_COMMIT_NOTE} if supplied_mode else {}
    scope_fields: dict[str, Any] = {}
    if scope is not None:
        scope_fields["repair_scope"] = scope.to_report_dict()
    if scope_error is not None:
        scope_fields["repair_scope_error"] = scope_error[1]
    protected_behaviors = scope.protected_behaviors if scope is not None else ()

    if config.out_dir is not None:
        if scope is not None and scope.protected_paths:
            protected_paths.check_out_dir_overlap(config.out_dir, repo, scope.protected_paths)
        elif config.repair_scope_path is not None or config.repair_scope is not None:
            raw_decl, raw_unparseable = repair_auth.extract_raw_protected_paths(
                config.repair_scope_path, config.repair_scope, repo, extra_forbidden_roots=forbidden_roots,
            )
            protected_paths.check_out_dir_overlap(config.out_dir, repo, raw_decl, refuse_any_in_repo=raw_unparseable)
    if config.dry_run:
        return {
            "schema": REPORT_SCHEMA, "run_id": run_id, "dry_run": True,
            "repo": str(repo), "direction": str(direction_path),
            "base_head": base_head, "final_commit": candidate_head,
            **supplied_fields, **scope_fields, **compat_fields,
            **({"pass_env": list(pass_env)} if pass_env else {}),
            "accepted": False, "accepted_not_checked": 0, "accepted_disclosed": 0,
            "stop_reason": "dry_run", "admission": admit_record,
            "builder": config.builder.to_dict(),
            "reviewer": _reviewer_report_dict(config, []),
            "same_family_review": config.same_family_review,
            "rounds_completed": 0, "repair_rounds": 0,
            "total_elapsed_seconds": 0.0, "total_builder_seconds": 0.0, "total_review_seconds": 0.0,
            "rounds": [],
        }

    if config.out_dir is not None:
        out = report_mod.OutDir(config.out_dir)
        out_path = config.out_dir if config.out_dir.is_absolute() else (Path.cwd() / config.out_dir)
    else:
        common = git.common_dir(repo)
        out_path = common / "sortie" / "runs" / run_id
        out = report_mod.OutDir(out_path, anchor=common)
    _emit(progress, f"[sortie] output: {out_path}")

    rounds: list[dict[str, Any]] = []
    builder_usages: list[dict[str, Any]] = []
    reviewer_usages: list[dict[str, Any]] = []
    total_builder_s = total_review_s = 0.0
    accepted = interrupted = had_protected_dirt = had_identity_drift = False
    accepted_not_checked = accepted_disclosed = 0
    stop_reason = ""
    host_error: str | None = None
    unexpected_exc: BaseException | None = None
    final_commit = prior_commit = candidate_head
    prior_findings: list[dict[str, Any]] = []
    builder_prompt = review.render_builder_prompt(direction_text)
    executable_review = config.reviewer.mode == "review-run"

    def _remaining() -> float:
        return run_deadline - clock() - CLEANUP_RESERVE_SECONDS

    def _add_review_seconds(seconds: float) -> None:
        nonlocal total_review_s
        total_review_s += seconds

    try:
        try:
            compat_pf_state = None
            if scope_error is not None:
                stop_reason = scope_error[0]
            elif scope is not None and scope.compatibility is not None:
                compat_pf_state, pf_stop = compat_phase.run_loop_live_compat_preflight(
                    scope=scope, run_id=run_id, run_deadline=run_deadline,
                    compat_runner=compat_runner, preloaded_compat_preflight=preloaded_compat_preflight,
                    compat_fields=compat_fields, clock=clock,
                )
                if pf_stop is not None:
                    stop_reason = pf_stop
            for rnd in ([] if stop_reason else range(0, config.max_repairs + 1)):
                if rnd == 0 and supplied_mode:
                    if _remaining() < MIN_PHASE_BUDGET_SECONDS:
                        stop_reason = "budget_exhausted"
                        break
                    head_cur = candidate_head
                    dirty_paths = []
                    diff_stats = git.diff_numstat(repo, base_head, head_cur)
                    b_unwrapped = usage.Unwrapped(None, usage.none_record("not_ended"), None, None)
                    _emit(progress, f"[sortie] round 0: supplied commit {head_cur[:12]} (base={base_head[:12]}, author unknown to sortie-kit; skipping build)")
                    rnd_record: dict[str, Any] = {
                        "round": 0, "commit": head_cur, "supplied": True, "supplied_note": SUPPLIED_COMMIT_NOTE,
                        "builder_exit": None, "builder_timed_out": False, "builder_seconds": 0.0,
                        "builder_cleanup_confirmed": True, "builder_pipe_drained": True,
                        "builder_error": None, "builder_usage": None, "builder_error_tail": [],
                        "dirty_paths": [], "diff_stats": diff_stats,
                    }
                    rounds.append(rnd_record)
                else:
                    b_budget = _remaining()
                    if b_budget < MIN_PHASE_BUDGET_SECONDS:
                        stop_reason = "budget_exhausted"
                        break
                    _emit(progress, f"[sortie] round {rnd}: builder ({config.builder.agent}:{config.builder.model}, budget {format_duration(b_budget)})...")
                    out.write_text(f"round-{rnd}-builder-prompt.md", builder_prompt)
                    b_argv = agents.render_argv(config.builder, prompt=builder_prompt, cwd=repo)
                    b_res = run_exec.run(b_argv, cwd=repo, timeout_seconds=b_budget, env=seat_env.build_seat_env(config.builder, pass_env=pass_env))
                    out.write_bytes(f"round-{rnd}-builder.stdout.log", b_res.stdout)
                    out.write_bytes(f"round-{rnd}-builder.stderr.log", b_res.stderr)
                    total_builder_s += b_res.elapsed_seconds

                    b_unwrapped = usage.unwrap(config.builder.output_form, b_res.stdout, skip_models=config.builder.skip_model_names)
                    builder_usages.append(b_unwrapped.record)
                    head_cur = git.head(repo)
                    if head_cur != base_head or rnd > 0:
                        final_commit = head_cur
                    dirty_paths = git.status(repo)
                    diff_stats = git.diff_numstat(repo, base_head, head_cur) if head_cur != base_head else {
                        "files_touched": 0, "lines_added": 0, "lines_deleted": 0,
                    }
                    _emit(progress, f"[sortie] round {rnd}: builder done (exit={b_res.exit_code}, timed_out={b_res.timed_out}, {format_duration(b_res.elapsed_seconds)}, head={head_cur[:12]})")

                    rnd_record = {
                        "round": rnd, "commit": head_cur,
                        "builder_exit": b_res.exit_code, "builder_timed_out": b_res.timed_out,
                        "builder_seconds": b_res.elapsed_seconds,
                        "builder_cleanup_confirmed": b_res.cleanup_confirmed,
                        "builder_pipe_drained": b_res.pipe_drained,
                        "builder_error": mask.mask_line(b_res.error, max_len=300) if b_res.error else None,
                        "builder_usage": b_unwrapped.record,
                        "builder_error_tail": _readable_builder_tail(config.builder.output_form, b_res, b_unwrapped),
                        "dirty_paths": [mask.mask_line(p, max_len=200) for p in dirty_paths[:32]],
                        "diff_stats": diff_stats,
                    }
                    rounds.append(rnd_record)
                    b_stop = _builder_stop_reason(rnd, b_res, head_cur, base_head, prior_commit)
                    if b_stop is not None:
                        stop_reason = b_stop
                        break
                    scope, base_tree, pb_stop = protected_paths.check_post_build_boundary(
                        rnd=rnd, scope=scope, base_tree=base_tree, git=git, repo=repo,
                        base_head=base_head, prior_commit=prior_commit, head_cur=head_cur,
                        rnd_record=rnd_record, scope_fields=scope_fields,
                        timeout=min(30.0, max(1.0, _remaining())),
                    )
                    if pb_stop is not None:
                        stop_reason = pb_stop
                        break

                live_stop = restore_guard.run_live_checkpoint(
                    repo=repo, commit=head_cur, scope=scope, git=git, checkpoint="pre_review",
                    rnd_record=rnd_record, deadline=min(run_deadline, clock() + 15.0),
                    clock=clock, expected_branch=initial_branch,
                )
                if live_stop is not None:
                    if live_stop == "repair_auth_stale":
                        had_identity_drift = True
                    else:
                        had_protected_dirt = True
                    stop_reason = live_stop
                    break

                prev_commit = None if rnd == 0 else prior_commit
                phase_stop = review_phase.run_review_phase(
                    config=config, repo=repo, direction_text=direction_text, base_head=base_head,
                    head_cur=head_cur, dirty_paths=dirty_paths, diff_stats=diff_stats,
                    b_unwrapped=b_unwrapped, prior_findings=prior_findings,
                    executable_review=executable_review, rnd=rnd, rnd_record=rnd_record,
                    out=out, git=git, run_exec=run_exec, clock=clock, run_deadline=run_deadline,
                    _remaining=_remaining, MIN_PHASE_BUDGET_SECONDS=MIN_PHASE_BUDGET_SECONDS,
                    nonce_fn=nonce_fn, progress=progress, reviewer_usages=reviewer_usages,
                    add_review_seconds=_add_review_seconds, prior_commit=prev_commit,
                    protected_behaviors=protected_behaviors, expected_branch=initial_branch,
                )
                prior_commit = head_cur
                if phase_stop is not None:
                    stop_reason = phase_stop
                    break
                rev_entry = rnd_record["review"]
                for cond, reason in (
                    (rev_entry["mutated_live_repo"], "repo_mutated"),
                    ((rev_entry.get("error") or "").startswith("review timed out"), "review_timeout"),
                    (not rev_entry["cleanup_confirmed"], "review_cleanup_failed"),
                    (not rev_entry["scratch_removed"], "scratch_cleanup_failed"),
                    (not rev_entry["valid"], "review_invalid"),
                ):
                    if cond:
                        stop_reason = reason
                        if rev_entry.get("verdict") == "ACCEPT":
                            rnd_record["accept_refused_reason"] = reason
                        break
                if stop_reason:
                    break
                if rev_entry["verdict"] == "ACCEPT":
                    if scope is not None:
                        try:
                            acc_stop = restore_guard.run_live_checkpoint(
                                repo=repo, commit=head_cur, scope=scope, git=git, checkpoint="pre_accept",
                                rnd_record=rnd_record, deadline=min(run_deadline, clock() + 15.0),
                                clock=clock, expected_branch=initial_branch,
                            )
                        except KeyboardInterrupt:
                            rnd_record["accept_refused_reason"] = "interrupted"
                            raise
                        if acc_stop is not None:
                            rnd_record["accept_refused_reason"] = acc_stop
                            if acc_stop == "repair_auth_stale":
                                had_identity_drift = True
                            else:
                                had_protected_dirt = True
                            stop_reason = acc_stop
                            break
                        if scope.compatibility is not None:
                            c_stop, c_dirt, c_drift = compat_phase.run_compat_accept_gate(
                                scope=scope, repo=repo, commit=head_cur, run_id=run_id, rnd=rnd,
                                rnd_record=rnd_record, git=git, initial_branch=initial_branch,
                                run_deadline=run_deadline, compat_runner=compat_runner,
                                preflight_state=compat_pf_state, clock=clock,
                            )
                            if c_stop is not None:
                                had_protected_dirt = had_protected_dirt or c_dirt
                                had_identity_drift = had_identity_drift or c_drift
                                stop_reason = c_stop
                                break
                    accepted = True
                    accepted_not_checked = sum(1 for r in rev_entry["requirements"] if r.get("status") == "not_checked")
                    accepted_disclosed = sum(1 for r in rev_entry["requirements"] if r.get("status") == "disclosed")
                    stop_reason = f"accepted_round_{rnd}"
                    break
                if rev_entry["verdict"] == "BLOCKED":
                    stop_reason = "review_blocked"
                    break
                if rnd >= config.max_repairs:
                    stop_reason = "max_repairs_exhausted"
                    break

                auth = repair_auth.evaluate_repair_authorization(rev_entry, scope=scope)
                rnd_record["repair_authorization"] = auth.to_dict()
                if not auth.authorized:
                    stop_reason = auth.stop_reason or "repair_scope_unresolvable"
                    break
                if scope is not None:
                    rep_live = restore_guard.run_live_checkpoint(
                        repo=repo, commit=head_cur, scope=scope, git=git, checkpoint="pre_repair",
                        rnd_record=rnd_record, deadline=min(run_deadline, clock() + 15.0),
                        clock=clock, expected_branch=initial_branch,
                    )
                    if rep_live is not None:
                        if rep_live == "repair_auth_stale":
                            had_identity_drift = True
                        else:
                            had_protected_dirt = True
                        stop_reason = rep_live
                        break

                prior_findings = repair_auth.carry_open_findings(prior_findings, rev_entry)
                builder_prompt = repair_auth.render_repair_prompt(
                    direction_text, round_num=rnd + 1, prior_commit=head_cur, review_record=rev_entry,
                    protected_behaviors=auth.protected_behaviors,
                )
        except Refused as exc:
            stop_reason = stop_reason or "host_error"
            host_error = mask.mask_line(str(exc), max_len=300)
        except KeyboardInterrupt:
            stop_reason = stop_reason or "interrupted"
            interrupted = True
        except Exception as exc:
            stop_reason = stop_reason or "host_error"
            host_error = mask.mask_line(f"{type(exc).__name__}: {exc}", max_len=300)
            unexpected_exc = exc
        finally:
            preserve_fields: dict[str, Any] = {}
            summary_commit = final_commit
            if supplied_mode and not accepted:
                final_commit, preserve_fields = repair_auth.restore_initial_commit_if_safe(
                    repo=repo, git=git, candidate_head=candidate_head, final_commit=final_commit,
                    initial_branch=initial_branch, rounds=rounds, interrupted=interrupted,
                    host_error=host_error, stop_reason=stop_reason, run_deadline=run_deadline,
                    clock=clock, scope=scope, had_protected_dirt=had_protected_dirt,
                    had_identity_drift=had_identity_drift,
                    compat_preflight=compat_fields.get("compatibility_preflight"),
                )
                if preserve_fields.get("restore_interrupted"):
                    interrupted = True
            observed_head_field: dict[str, Any] = {}
            if had_identity_drift and not interrupted:
                try:
                    obs_hd = git.head(repo)
                    if obs_hd != final_commit:
                        observed_head_field["observed_final_head"] = obs_hd
                except (Refused, OSError):
                    pass
                except KeyboardInterrupt:
                    interrupted = True
            finished_at = utc_now()
            reviewer_dict = _reviewer_report_dict(config, rounds, out_dir=out_path)
            report: dict[str, Any] = {
                "schema": REPORT_SCHEMA, "run_id": run_id, "dry_run": False,
                "repo": str(repo), "direction": str(direction_path), "out_dir": str(out_path),
                "started_at": started_at.isoformat(), "finished_at": finished_at.isoformat(),
                "base_head": base_head, "final_commit": final_commit,
                **observed_head_field, **supplied_fields, **preserve_fields, **scope_fields, **compat_fields,
                **({"pass_env": list(pass_env)} if pass_env else {}),
                "accepted": accepted, "accepted_not_checked": accepted_not_checked,
                "accepted_disclosed": accepted_disclosed, "stop_reason": stop_reason or "unknown",
                "final_review_summary": report_mod.final_review_summary(rounds, accepted=accepted, final_commit=summary_commit),
                "host_error": host_error, "admission": admit_record,
                "builder": config.builder.to_dict(), "reviewer": reviewer_dict,
                "same_family_review": config.same_family_review,
                "rounds_completed": len(rounds), "repair_rounds": max(0, len(rounds) - 1),
                "total_elapsed_seconds": round(clock() - t_start, 3),
                "total_builder_seconds": round(total_builder_s, 3),
                "total_review_seconds": round(total_review_s, 3),
                "builder_usage_summary": usage.sum_usage(builder_usages),
                "reviewer_usage_summary": usage.sum_usage(reviewer_usages),
                "rounds": rounds,
            }
            report_mod.write_final_reports(out, report)
        if interrupted:
            raise KeyboardInterrupt
        if unexpected_exc is not None:
            raise unexpected_exc
        return report
    finally:
        out.close()
