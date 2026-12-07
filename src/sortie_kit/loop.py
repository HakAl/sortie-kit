"""Core build -> executable-review -> bounded-repair loop with strict deadlines and report finalization."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import secrets
import sys
import time
from typing import Any, Callable, Protocol, TextIO

from . import agents, export, git_ops, mask, report as report_mod, review, review_phase, temp_dir, usage
from .models import REPORT_SCHEMA, Admission, LocalAdmission, Refused, RunConfig, format_duration, validate_test_cmd
from .runner import Runner, SubprocessRunner

MIN_PHASE_BUDGET_SECONDS = 5.0
CLEANUP_RESERVE_SECONDS = 2.0


class GitOps(Protocol):
    def head(self, repo: Path, *, timeout: float = 30.0) -> str: ...
    def check_export_bounds(self, repo: Path, commit: str, *, timeout: float = 15.0) -> tuple[int, int]: ...
    def common_dir(self, repo: Path) -> Path: ...
    def status(self, repo: Path) -> list[str]: ...
    def diff_numstat(self, repo: Path, base: str, candidate: str) -> dict[str, int]: ...
    def branch_and_commits(self, repo: Path, base: str, candidate: str, *, timeout: float = 5.0) -> tuple[str | None, list[tuple[str, str]] | None]: ...
    def init_throwaway_repos(self, handle: Any, *, timeout: float = 5.0) -> bool: ...
    def make_temp(self, repo: Path) -> Any: ...
    def stage_review(self, handle: Any, **kwargs: Any) -> dict[str, Any]: ...


class RealGitOps:
    def head(self, repo: Path, *, timeout: float = 30.0) -> str: return export.git_head(repo, timeout=timeout)
    def check_export_bounds(self, repo: Path, commit: str, *, timeout: float = 15.0) -> tuple[int, int]: return export.check_export_bounds(repo, commit, timeout=timeout)
    def common_dir(self, repo: Path) -> Path: return export.git_common_dir(repo)
    def status(self, repo: Path) -> list[str]: return export.git_status_porcelain(repo)
    def diff_numstat(self, repo: Path, base: str, candidate: str) -> dict[str, int]: return export.git_diff_numstat(repo, base, candidate)
    def branch_and_commits(self, repo: Path, base: str, candidate: str, *, timeout: float = 5.0) -> tuple[str | None, list[tuple[str, str]] | None]: return git_ops.git_branch_and_commits(repo, base, candidate, timeout=timeout)
    def init_throwaway_repos(self, handle: Any, *, timeout: float = 5.0) -> bool: return git_ops.init_throwaway_repos(Path(handle.path), timeout=timeout)
    def make_temp(self, repo: Path) -> temp_dir.TempDir: return temp_dir.make_temp_dir(repo)
    def stage_review(self, handle: Any, **kwargs: Any) -> dict[str, Any]: return export.stage_review_copy(handle, **kwargs)


def _readable_builder_tail(output_form: str | None, b_res: Any, b_unwrapped: usage.Unwrapped) -> list[str]:
    if not (b_res.timed_out or b_res.exit_code != 0 or b_res.error):
        return []
    if b_unwrapped.words:
        line = mask.mask_line(b_unwrapped.words, max_len=200)
        if line:
            return [line]
    if b_unwrapped.answer:
        ans = mask.mask_lines(b_unwrapped.answer, max_lines=4, max_line=200, max_total=None)
        if ans:
            return ans
    err_lines = mask.mask_tail(b_res.stderr)
    if output_form is not None:
        err_lines = [line for line in err_lines if not line.startswith("{")]
        return err_lines if any(line != mask.LEFT_OUT for line in err_lines) else []
    if any(line != mask.LEFT_OUT for line in err_lines):
        return err_lines
    out_lines = mask.mask_tail(b_res.stdout)
    if any(line != mask.LEFT_OUT for line in out_lines):
        return out_lines
    return [mask.LEFT_OUT] if (out_lines or err_lines) else []


def _carry_open_findings(prior_findings: list[dict[str, Any]], parsed: dict[str, Any]) -> list[dict[str, Any]]:
    prior_by_id = {p["id"]: p for p in prior_findings}
    carried: list[dict[str, Any]] = []
    for item in parsed.get("prior") or []:
        if not item.get("resolved") and item["id"] in prior_by_id:
            carried.append({**prior_by_id[item["id"]], "prior_review_reason": item["reason"]})
    carried.extend(dict(f) for f in (parsed.get("findings") or []) if f.get("severity") in ("blocker", "major"))
    return carried


render_report_md = report_mod.render_report_md
_emit = review_phase._emit


def _reviewer_report_dict(
    config: RunConfig, rounds: list[dict[str, Any]], *, out_dir: Path | None = None,
) -> dict[str, Any]:
    rev = config.reviewer
    reviewer_dict = rev.to_dict()
    alias_norm = {s.split("[", 1)[0].lower() for s in rev.skip_model_names}

    rev_rounds = [r for r in rounds if isinstance(r, dict) and isinstance(r.get("review"), dict)]
    observed_by_round: list[dict[str, Any]] = []
    all_obs: list[str] = []
    for rnd in rev_rounds:
        u = rnd["review"].get("usage")
        raw_obs = report_mod.round_observed_models(u)
        clean: list[str] = []
        for m in raw_obs:
            if not (rev.is_alias and m.split("[", 1)[0].lower() in alias_norm):
                masked = mask.mask_line(m, max_len=128)
                if masked not in clean:
                    clean.append(masked)
                if masked not in all_obs:
                    all_obs.append(masked)
        if clean:
            observed_by_round.append({"round": rnd.get("round"), "models": clean})

    obs_by_num = {item["round"]: item["models"] for item in observed_by_round}
    if observed_by_round:
        reviewer_dict["observed_model"] = all_obs[0] if len(observed_by_round) == 1 else observed_by_round[-1]["models"][0]
        reviewer_dict["observed_models"] = all_obs
        reviewer_dict["observed_models_by_round"] = observed_by_round
        if len(all_obs) == 1 and len(obs_by_num) == len(rev_rounds):
            reviewer_dict["model_id_status"] = all_obs[0]
        else:
            parts = [
                f"round {r.get('round')}: {', '.join(obs_by_num[r.get('round')])}" if r.get("round") in obs_by_num
                else f"round {r.get('round')}: id not observed"
                for r in rev_rounds
            ]
            reviewer_dict["model_id_status"] = "; ".join(parts)
    else:
        reviewer_dict["model_id_status"] = f"alias {rev.model}, id not observed" if rev.is_alias else "id not observed"

    hint_rounds = [
        r for r in rev_rounds
        if r["review"].get("launched")
        and (not r["review"].get("valid") or not r["review"].get("scratch_removed", True))
        and r.get("round") not in obs_by_num
    ]
    if hint_rounds:
        reviewer_dict["override_hint"] = "pass --reviewer AGENT:MODEL to override"
        base = out_dir if out_dir is not None else config.out_dir
        logs = [
            str(base / name) if base is not None else name
            for r in hint_rounds
            if isinstance(r.get("round"), int) and not isinstance(r.get("round"), bool)
            for name in (f"round-{r['round']}-review.stdout.log", f"round-{r['round']}-review.stderr.log")
        ]
        if logs:
            reviewer_dict["override_hint_logs"] = logs
    return reviewer_dict


def _builder_stop_reason(rnd: int, b_res: Any, head_cur: str, base_head: str, prior_commit: str) -> str | None:
    if not b_res.cleanup_confirmed:
        return "builder_cleanup_failed"
    if b_res.error:
        return "builder_failed"
    if b_res.timed_out:
        return "builder_timeout"
    if head_cur == base_head:
        return "builder_failed" if b_res.exit_code != 0 else "no_commit"
    if rnd > 0 and head_cur == prior_commit:
        return "builder_failed" if b_res.exit_code != 0 else "no_new_commit"
    return None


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
) -> dict[str, Any]:
    """Execute one bounded build -> review -> repair run and always finalize report.json + report.md."""
    run_exec = runner or SubprocessRunner()
    git = git_ops or RealGitOps()
    admit = admission or LocalAdmission()
    validate_test_cmd(config.test_cmd)

    repo = config.repo.resolve()
    direction_path = config.direction_path.resolve()
    if not repo.is_dir():
        raise Refused(f"repository directory does not exist: {repo}")
    if not direction_path.is_file():
        raise Refused(f"direction file does not exist: {direction_path}")
    direction_text = direction_path.read_text(encoding="utf-8")
    if not direction_text.strip():
        raise Refused(f"direction file is empty: {direction_path}")

    t_start = clock()
    run_deadline = t_start + float(config.duration_seconds)
    if run_deadline - clock() <= 0:
        raise Refused("total budget exhausted during preflight")
    base_head = git.head(repo, timeout=min(30.0, run_deadline - clock()))
    preflight_rem = run_deadline - clock()
    if preflight_rem <= 0:
        raise Refused("total budget exhausted during preflight")
    git.check_export_bounds(repo, base_head, timeout=min(15.0, preflight_rem))
    admit_record = admit.authorize(config)
    started_at = utc_now()
    run_id = started_at.strftime("%Y%m%dT%H%M%SZ") + "-" + nonce_fn()[:8]

    if config.dry_run:
        return {
            "schema": REPORT_SCHEMA, "run_id": run_id, "dry_run": True,
            "repo": str(repo), "direction": str(direction_path),
            "base_head": base_head, "final_commit": base_head,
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
    accepted = interrupted = False
    accepted_not_checked = accepted_disclosed = 0
    stop_reason = ""
    host_error: str | None = None
    unexpected_exc: BaseException | None = None
    final_commit = prior_commit = base_head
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
            for rnd in range(0, config.max_repairs + 1):
                b_budget = _remaining()
                if b_budget < MIN_PHASE_BUDGET_SECONDS:
                    stop_reason = "budget_exhausted"
                    break
                _emit(progress, f"[sortie] round {rnd}: builder ({config.builder.agent}:{config.builder.model}, budget {format_duration(b_budget)})...")
                out.write_text(f"round-{rnd}-builder-prompt.md", builder_prompt)
                b_argv = agents.render_argv(config.builder, prompt=builder_prompt, cwd=repo)
                b_res = run_exec.run(b_argv, cwd=repo, timeout_seconds=b_budget)
                out.write_bytes(f"round-{rnd}-builder.stdout.log", b_res.stdout)
                out.write_bytes(f"round-{rnd}-builder.stderr.log", b_res.stderr)
                total_builder_s += b_res.elapsed_seconds

                b_unwrapped = usage.unwrap(config.builder.output_form, b_res.stdout, skip_models=config.builder.skip_model_names)
                builder_usages.append(b_unwrapped.record)
                head_cur = git.head(repo)
                if head_cur != base_head:
                    final_commit = head_cur
                dirty_paths = git.status(repo)
                diff_stats = git.diff_numstat(repo, base_head, head_cur) if head_cur != base_head else {
                    "files_touched": 0, "lines_added": 0, "lines_deleted": 0,
                }
                _emit(progress, f"[sortie] round {rnd}: builder done (exit={b_res.exit_code}, timed_out={b_res.timed_out}, {format_duration(b_res.elapsed_seconds)}, head={head_cur[:12]})")

                rnd_record: dict[str, Any] = {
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

                prior_commit = head_cur
                phase_stop = review_phase.run_review_phase(
                    config=config, repo=repo, direction_text=direction_text, base_head=base_head,
                    head_cur=head_cur, dirty_paths=dirty_paths, diff_stats=diff_stats,
                    b_unwrapped=b_unwrapped, prior_findings=prior_findings,
                    executable_review=executable_review, rnd=rnd, rnd_record=rnd_record,
                    out=out, git=git, run_exec=run_exec, clock=clock, run_deadline=run_deadline,
                    _remaining=_remaining, MIN_PHASE_BUDGET_SECONDS=MIN_PHASE_BUDGET_SECONDS,
                    nonce_fn=nonce_fn, progress=progress, reviewer_usages=reviewer_usages,
                    add_review_seconds=_add_review_seconds,
                )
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
                        break
                if stop_reason:
                    break
                if rev_entry["verdict"] == "ACCEPT":
                    accepted = True
                    accepted_not_checked = sum(1 for r in rev_entry["requirements"] if r.get("status") == "not_checked")
                    accepted_disclosed = sum(1 for r in rev_entry["requirements"] if r.get("status") == "disclosed")
                    stop_reason = f"accepted_round_{rnd}"
                    break
                if rev_entry["verdict"] == "UNVERIFIED":
                    stop_reason = "review_unverified"
                    break
                if rnd >= config.max_repairs:
                    stop_reason = "max_repairs_exhausted"
                    break

                prior_findings = _carry_open_findings(prior_findings, rev_entry)
                builder_prompt = review.render_repair_prompt(
                    direction_text, round_num=rnd + 1, prior_commit=head_cur, review_record=rev_entry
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
            finished_at = utc_now()
            reviewer_dict = _reviewer_report_dict(config, rounds, out_dir=out_path)
            report: dict[str, Any] = {
                "schema": REPORT_SCHEMA, "run_id": run_id, "dry_run": False,
                "repo": str(repo), "direction": str(direction_path), "out_dir": str(out_path),
                "started_at": started_at.isoformat(), "finished_at": finished_at.isoformat(),
                "base_head": base_head, "final_commit": final_commit,
                "accepted": accepted, "accepted_not_checked": accepted_not_checked,
                "accepted_disclosed": accepted_disclosed, "stop_reason": stop_reason or "unknown",
                "final_review_summary": report_mod.final_review_summary(rounds, accepted=accepted, final_commit=final_commit),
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
