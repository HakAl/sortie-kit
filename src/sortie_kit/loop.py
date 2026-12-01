"""Core build -> executable-review -> bounded-repair loop with strict deadlines and report finalization."""
from __future__ import annotations

from datetime import datetime, timezone
import os
from pathlib import Path
import secrets
import sys
import time
from typing import Any, Callable, Protocol, TextIO

from . import agents, export, mask, report as report_mod, review, temp_dir, usage
from .models import REPORT_SCHEMA, Admission, LocalAdmission, Refused, RunConfig, format_duration
from .runner import Runner, SubprocessRunner

MIN_PHASE_BUDGET_SECONDS = 5.0
CLEANUP_RESERVE_SECONDS = 2.0
MAX_CLAIM_CHARS = 12_000


class GitOps(Protocol):
    def head(self, repo: Path, *, timeout: float = 30.0) -> str: ...
    def check_export_bounds(self, repo: Path, commit: str, *, timeout: float = 15.0) -> tuple[int, int]: ...
    def common_dir(self, repo: Path) -> Path: ...
    def status(self, repo: Path) -> list[str]: ...
    def diff_numstat(self, repo: Path, base: str, candidate: str) -> dict[str, int]: ...
    def make_temp(self, repo: Path) -> Any: ...
    def stage_review(self, handle: Any, **kwargs: Any) -> dict[str, Any]: ...


class RealGitOps:
    def head(self, repo: Path, *, timeout: float = 30.0) -> str: return export.git_head(repo, timeout=timeout)
    def check_export_bounds(self, repo: Path, commit: str, *, timeout: float = 15.0) -> tuple[int, int]: return export.check_export_bounds(repo, commit, timeout=timeout)
    def common_dir(self, repo: Path) -> Path: return export.git_common_dir(repo)
    def status(self, repo: Path) -> list[str]: return export.git_status_porcelain(repo)
    def diff_numstat(self, repo: Path, base: str, candidate: str) -> dict[str, int]: return export.git_diff_numstat(repo, base, candidate)
    def make_temp(self, repo: Path) -> temp_dir.TempDir: return temp_dir.make_temp_dir(repo)
    def stage_review(self, handle: Any, **kwargs: Any) -> dict[str, Any]: return export.stage_review_copy(handle, **kwargs)


def _clean_review_env(tmp_path: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_TERMINAL_PROMPT="0", TMPDIR=tmp_path, TMP=tmp_path, TEMP=tmp_path)
    return env


def _host_md(base: str, candidate: str, dirty: list[str], diff_stats: dict[str, int], mode: str) -> str:
    wt = "clean" if not dirty else f"dirty ({len(dirty)} path(s))"
    lines = [
        "# Host Repository Facts", "",
        f"- Base commit: `{base}`", f"- Candidate commit: `{candidate}`",
        f"- Review mode: `{mode}`", f"- Live working tree after builder turn: {wt}",
        f"- Diff summary: +{diff_stats.get('lines_added', 0)}/-{diff_stats.get('lines_deleted', 0)} "
        f"lines across {diff_stats.get('files_touched', 0)} file(s)", "",
    ]
    if dirty:
        lines.append("## Uncommitted / Untracked Paths in Live Repo (Not Exported)")
        lines.extend(f"- `{mask.mask_line(item, max_len=200)}`" for item in dirty[:32])
        lines.append("")
    return "\n".join(lines)


def _mask_multiline(text: str, limit: int = MAX_CLAIM_CHARS) -> str:
    """Mask lines from tail of text, dropping a potentially cut first line when truncated."""
    if not text:
        return ""
    lines = text[-limit:].splitlines()
    if len(text) > limit:
        lines = lines[1:]
    return "\n".join(mask.mask_line(line, max_len=500) for line in lines if line.strip())


def _readable_builder_tail(output_form: str | None, b_res: Any, b_unwrapped: usage.Unwrapped) -> list[str]:
    if not (b_res.timed_out or b_res.exit_code != 0 or b_res.error):
        return []
    if b_unwrapped.words:
        line = mask.mask_line(b_unwrapped.words, max_len=200)
        if line:
            return [line]
    if b_unwrapped.answer:
        ans = [mask.mask_line(x, max_len=200) for x in b_unwrapped.answer.splitlines() if x.strip()]
        if ans:
            return ans[-4:]
    err_lines = mask.mask_tail(b_res.stderr)
    if output_form is not None:
        err_lines = [line for line in err_lines if not line.startswith("{")]
    if err_lines:
        return err_lines
    return mask.mask_tail(b_res.stdout) if output_form is None else []


def _carry_open_findings(prior_findings: list[dict[str, Any]], parsed: dict[str, Any]) -> list[dict[str, Any]]:
    prior_by_id = {p["id"]: p for p in prior_findings}
    carried: list[dict[str, Any]] = []
    for item in parsed.get("prior") or []:
        if not item.get("resolved") and item["id"] in prior_by_id:
            carried.append({**prior_by_id[item["id"]], "prior_review_reason": item["reason"]})
    carried.extend(dict(f) for f in (parsed.get("findings") or []) if f.get("severity") in ("blocker", "major"))
    return carried


render_report_md = report_mod.render_report_md


def _empty_review(error: str, *, elapsed: float = 0.0, cleanup: bool = True, scratch_removed: bool = True) -> dict[str, Any]:
    return {
        "valid": False, "mutated_live_repo": False, "verdict": None,
        "elapsed_seconds": elapsed, "cleanup_confirmed": cleanup, "pipe_drained": True,
        "scratch_removed": scratch_removed, "usage": usage.none_record("not_ended"),
        "error": mask.mask_line(error, max_len=300),
        "requirements": [], "findings": [], "prior": [], "runs": [], "examined": [], "not_examined": [],
    }


def _emit(stream: TextIO | None, msg: str) -> None:
    if stream is not None:
        try:
            stream.write(msg + "\n")
            stream.flush()
        except OSError:
            pass


def _evaluate_review(
    r_res: Any, r_unwrapped: usage.Unwrapped, *, mutated: bool, begin_m: str, end_m: str,
    head_cur: str, prior_findings: list[dict[str, Any]], executable_review: bool,
) -> dict[str, Any]:
    rev_error: str | None = None
    parsed: dict[str, Any] | None = None
    if r_res.error:
        rev_error = f"reviewer failed to start: {mask.mask_line(r_res.error, max_len=200)}"
    elif r_res.timed_out:
        rev_error = "review timed out"
    elif not r_res.cleanup_confirmed:
        rev_error = "reviewer process cleanup not confirmed"
    elif not r_res.pipe_drained or r_res.stdout_truncated:
        rev_error = "reviewer output incomplete or truncated"
    elif r_res.exit_code != 0:
        tail = mask.mask_tail(r_res.stderr or r_res.stdout)
        rev_error = f"reviewer exited {r_res.exit_code}" + (f": {tail[-1]}" if tail else "")
    elif mutated:
        rev_error = "live repository changed while review was running"
    elif r_unwrapped.answer is None:
        why = r_unwrapped.why or "missing_answer"
        words = mask.mask_line(r_unwrapped.words, max_len=200) if r_unwrapped.words else ""
        rev_error = f"could not unwrap reviewer output ({why})" + (f": {words}" if words else "")
    else:
        try:
            parsed = review.parse_review(
                r_unwrapped.answer, begin_marker=begin_m, end_marker=end_m,
                expected_commit=head_cur, prior_findings=prior_findings, executable=executable_review,
            )
        except Refused as exc:
            rev_error = mask.mask_line(str(exc), max_len=300)
    valid = (parsed is not None) and (rev_error is None) and not mutated
    return {
        "valid": valid, "mutated_live_repo": mutated,
        "verdict": parsed["verdict"] if parsed else None,
        "elapsed_seconds": r_res.elapsed_seconds,
        "cleanup_confirmed": r_res.cleanup_confirmed, "pipe_drained": r_res.pipe_drained,
        "usage": r_unwrapped.record, "error": rev_error,
        "requirements": parsed["requirements"] if parsed else [],
        "findings": parsed["findings"] if parsed else [],
        "prior": parsed["prior"] if parsed else [],
        "runs": parsed["runs"] if parsed else [],
        "examined": parsed["examined"] if parsed else [],
        "not_examined": parsed["not_examined"] if parsed else [],
    }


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


def _refresh_review_md(scratch: Any, text: str) -> None:
    fd = getattr(scratch, "fd", None)
    if fd is None:
        return
    try:
        os.unlink("REVIEW.md", dir_fd=fd)
    except FileNotFoundError:
        pass
    export.write_file_fd(fd, "REVIEW.md", text.encode("utf-8"), 0o600)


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
            "builder": config.builder.to_dict(), "reviewer": config.reviewer.to_dict(),
            "same_family_review": config.same_family_review,
            "rounds_completed": 0, "repair_rounds": 0,
            "total_elapsed_seconds": 0.0, "total_builder_seconds": 0.0, "total_review_seconds": 0.0,
            "rounds": [],
        }

    if config.out_dir is not None:
        out_path = config.out_dir
        out = report_mod.OutDir(out_path)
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

                b_unwrapped = usage.unwrap(config.builder.output_form, b_res.stdout)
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
                stage_budget = _remaining()
                if stage_budget < MIN_PHASE_BUDGET_SECONDS:
                    rnd_record["review"] = _empty_review("total budget exhausted before review")
                    stop_reason = "budget_exhausted"
                    break

                nonce = nonce_fn()
                begin_m, end_m = review.make_markers(nonce)
                review_md = review.render_review_prompt(
                    commit=head_cur, nonce=nonce, executable=executable_review,
                    prior_findings=prior_findings, review_limit_seconds=min(float(config.review_limit_seconds), stage_budget),
                )
                host_md = _host_md(base_head, head_cur, dirty_paths, diff_stats, config.reviewer.mode)
                claim_text = _mask_multiline(b_unwrapped.answer or "")

                scratch: Any = None
                keep_scratch_alive = False
                rev_entry: dict[str, Any] = _empty_review("review interrupted before completion", cleanup=False)
                phase_stop: str | None = None
                try:
                    scratch = git.make_temp(repo)
                    staged = git.stage_review(
                        scratch, repo=repo, base_commit=base_head, candidate_commit=head_cur,
                        direction_text=direction_text, review_md_text=review_md, host_md_text=host_md,
                        builder_claim_text=claim_text, allow_incomplete=not executable_review,
                        seconds=min(60.0, stage_budget),
                    )
                    if executable_review and config.setup_cmd:
                        setup_budget = min(300.0, _remaining())
                        if setup_budget < MIN_PHASE_BUDGET_SECONDS:
                            raise Refused("total budget exhausted before setup_cmd")
                        setup_res = run_exec.run(
                            ["/bin/sh", "-c", config.setup_cmd], cwd=Path(staged["candidate_path"]),
                            timeout_seconds=setup_budget, env=_clean_review_env(staged["tmp_path"]),
                        )
                        if not setup_res.cleanup_confirmed:
                            keep_scratch_alive = True
                            raise Refused("setup_cmd process cleanup not confirmed")
                        if setup_res.error or setup_res.timed_out or setup_res.exit_code != 0:
                            tail = mask.mask_tail(setup_res.stderr or setup_res.stdout)
                            detail = f": {setup_res.error or tail[-1]}" if (setup_res.error or tail) else ""
                            raise Refused(f"setup_cmd failed (exit={setup_res.exit_code}, timed_out={setup_res.timed_out}){detail}")

                    rev_budget = min(float(config.review_limit_seconds), _remaining())
                    if rev_budget < MIN_PHASE_BUDGET_SECONDS:
                        phase_stop = "budget_exhausted"
                        rev_entry = _empty_review("total budget exhausted before starting reviewer")
                    else:
                        if executable_review and config.setup_cmd:
                            updated_md = review.render_review_prompt(
                                commit=head_cur, nonce=nonce, executable=executable_review,
                                prior_findings=prior_findings, review_limit_seconds=rev_budget,
                            )
                            _refresh_review_md(scratch, updated_md)
                        if hasattr(scratch, "unreplaced"):
                            scratch.unreplaced()
                        live_before = (git.head(repo), git.status(repo))
                        cli_prompt = review.render_reviewer_cli_prompt(staged["path"], executable=executable_review)
                        r_argv = agents.render_argv(config.reviewer, prompt=cli_prompt, cwd=Path(staged["path"]))
                        _emit(progress, f"[sortie] round {rnd}: reviewer ({config.reviewer.agent}:{config.reviewer.model}, {config.reviewer.mode}, limit {format_duration(rev_budget)})...")
                        r_res = run_exec.run(
                            r_argv, cwd=Path(staged["path"]), timeout_seconds=rev_budget,
                            env=_clean_review_env(staged["tmp_path"]),
                        )
                        total_review_s += r_res.elapsed_seconds
                        if not r_res.cleanup_confirmed:
                            keep_scratch_alive = True
                        mutated = (git.head(repo), git.status(repo)) != live_before
                        out.write_bytes(f"round-{rnd}-review.stdout.log", r_res.stdout)
                        out.write_bytes(f"round-{rnd}-review.stderr.log", r_res.stderr)
                        r_unwrapped = usage.unwrap(config.reviewer.output_form, r_res.stdout)
                        reviewer_usages.append(r_unwrapped.record)
                        rev_entry = _evaluate_review(
                            r_res, r_unwrapped, mutated=mutated, begin_m=begin_m, end_m=end_m,
                            head_cur=head_cur, prior_findings=prior_findings, executable_review=executable_review,
                        )
                        _emit(progress, f"[sortie] round {rnd}: reviewer done ({rev_entry['verdict'] or rev_entry['error']}, {format_duration(r_res.elapsed_seconds)}, {len(rev_entry['runs'])} runs)")
                except KeyboardInterrupt:
                    keep_scratch_alive = True
                    raise
                except Refused as exc:
                    phase_stop = "stage_or_setup_failed"
                    rev_entry = _empty_review(str(exc), cleanup=not keep_scratch_alive)
                finally:
                    scratch_why: str | None = None
                    if scratch is None:
                        scratch_removed = True
                    elif keep_scratch_alive:
                        if hasattr(scratch, "close"):
                            scratch.close()
                        scratch_removed = False
                        scratch_why = "process cleanup unconfirmed or interrupted; scratch left untouched"
                    else:
                        rem_cleanup = run_deadline - clock()
                        if rem_cleanup < 0.05:
                            if hasattr(scratch, "close"):
                                scratch.close()
                            scratch_removed = False
                            scratch_why = "total budget exhausted before scratch cleanup"
                        else:
                            scratch_removed = bool(scratch.remove(seconds=min(temp_dir.REMOVE_SECONDS, rem_cleanup))) if hasattr(scratch, "remove") else True
                            if not scratch_removed and getattr(scratch, "why", None):
                                scratch_why = mask.mask_line(str(scratch.why), max_len=300)
                    rev_entry["scratch_removed"] = scratch_removed
                    if scratch_why:
                        rev_entry["scratch_remove_error"] = scratch_why
                    rnd_record["review"] = rev_entry

                if phase_stop is not None:
                    stop_reason = phase_stop
                    break
                for cond, reason in (
                    (rev_entry["mutated_live_repo"], "repo_mutated"),
                    (rev_entry["error"] == "review timed out", "review_timeout"),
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
            report: dict[str, Any] = {
                "schema": REPORT_SCHEMA, "run_id": run_id, "dry_run": False,
                "repo": str(repo), "direction": str(direction_path), "out_dir": str(out_path),
                "started_at": started_at.isoformat(), "finished_at": finished_at.isoformat(),
                "base_head": base_head, "final_commit": final_commit,
                "accepted": accepted, "accepted_not_checked": accepted_not_checked,
                "accepted_disclosed": accepted_disclosed, "stop_reason": stop_reason or "unknown",
                "final_review_summary": report_mod.final_review_summary(rounds, accepted=accepted, final_commit=final_commit),
                "host_error": host_error, "admission": admit_record,
                "builder": config.builder.to_dict(), "reviewer": config.reviewer.to_dict(),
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
