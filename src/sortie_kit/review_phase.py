"""Single-round review phase: staging, optional setup_cmd, reviewer execution, evaluation, and scratch cleanup."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Callable, TextIO

from . import agents, export, mask, review, temp_dir, usage
from .models import Refused, RunConfig, format_duration

MAX_CLAIM_CHARS = 12_000


def _clean_review_env(tmp_path: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_TERMINAL_PROMPT="0", TMPDIR=tmp_path, TMP=tmp_path, TEMP=tmp_path)
    return env


def _host_md(
    base: str, candidate: str, dirty: list[str], diff_stats: dict[str, int], mode: str,
    branch: str | None = None, commits: list[tuple[str, str]] | None = None,
    throwaway_repos: bool | None = None,
) -> str:
    wt = "clean" if not dirty else f"dirty ({len(dirty)} path(s))"
    branch_val = f"`{mask.mask_line(branch, max_len=200)}`" if branch else "unavailable"
    lines = [
        "# Host Repository Facts", "",
        f"- Base commit: `{base}`", f"- Candidate commit: `{candidate}`",
        f"- Live branch: {branch_val}",
        f"- Review mode: `{mode}`", f"- Live working tree after builder turn: {wt}",
        f"- Diff summary: +{diff_stats.get('lines_added', 0)}/-{diff_stats.get('lines_deleted', 0)} "
        f"lines across {diff_stats.get('files_touched', 0)} file(s)",
        *(["- Throwaway Git repositories: unavailable"] if throwaway_repos is False else []), "",
        "## Commits from base to candidate (oldest first; subjects are builder-written)",
    ]
    if commits is None:
        lines.append("Commit list unavailable.")
    else:
        lines.append(f"Total commits: {len(commits)}")
        lines.extend(f"- `{sha[:12]}` {mask.mask_line(subj, max_len=200)}" for sha, subj in commits[:32])
        if len(commits) > 32:
            lines.append(f"- ... ({len(commits) - 32} more commit(s) not listed)")
    lines.append("")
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


def _empty_review(error: str, *, cleanup: bool = True) -> dict[str, Any]:
    return {
        "valid": False, "mutated_live_repo": False, "launched": False, "verdict": None,
        "elapsed_seconds": 0.0, "cleanup_confirmed": cleanup, "pipe_drained": True,
        "scratch_removed": False, "usage": usage.none_record("not_ended"),
        "error": mask.mask_line(error, max_len=300),
        "requirements": [], "findings": [], "prior": [], "runs": [], "examined": [], "not_examined": [],
        "truncated_fields": [],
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
        rev_error = f"reviewer exited {r_res.exit_code}"
    elif mutated:
        rev_error = "live repository changed while review was running"
    elif r_unwrapped.answer is None:
        why = r_unwrapped.why or "missing_answer"
        rev_error = f"could not unwrap reviewer output ({why})"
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
        "valid": valid, "mutated_live_repo": mutated, "launched": True,
        "verdict": parsed["verdict"] if parsed else None,
        "elapsed_seconds": r_res.elapsed_seconds,
        "cleanup_confirmed": r_res.cleanup_confirmed, "pipe_drained": r_res.pipe_drained,
        "scratch_removed": False, "usage": r_unwrapped.record, "error": rev_error,
        "requirements": parsed["requirements"] if parsed else [],
        "findings": parsed["findings"] if parsed else [],
        "prior": parsed["prior"] if parsed else [],
        "runs": parsed["runs"] if parsed else [],
        "examined": parsed["examined"] if parsed else [],
        "not_examined": parsed["not_examined"] if parsed else [],
        "truncated_fields": parsed["truncated_fields"] if parsed else [],
    }


def _refresh_review_md(scratch: Any, text: str) -> None:
    fd = getattr(scratch, "fd", None)
    if fd is None:
        return
    try:
        os.unlink("REVIEW.md", dir_fd=fd)
    except FileNotFoundError:
        pass
    export.write_file_fd(fd, "REVIEW.md", text.encode("utf-8"), 0o600)


def run_review_phase(
    *, config: RunConfig, repo: Path, direction_text: str, base_head: str, head_cur: str,
    dirty_paths: list[str], diff_stats: dict[str, int], b_unwrapped: usage.Unwrapped,
    prior_findings: list[dict[str, Any]], executable_review: bool, rnd: int,
    rnd_record: dict[str, Any], out: Any, git: Any, run_exec: Any,
    clock: Callable[[], float], run_deadline: float, _remaining: Callable[[], float],
    MIN_PHASE_BUDGET_SECONDS: float, nonce_fn: Callable[[], str], progress: TextIO | None,
    reviewer_usages: list[dict[str, Any]], add_review_seconds: Callable[[float], None],
) -> str | None:
    """Stage candidate commit, run optional setup_cmd and reviewer, attach review record, and clean up scratch."""
    branch, commits = git.branch_and_commits(repo, base_head, head_cur, timeout=mb) if (mb := min(5.0, _remaining() - MIN_PHASE_BUDGET_SECONDS)) > 0 else (None, None)
    stage_budget = _remaining()
    if stage_budget < MIN_PHASE_BUDGET_SECONDS:
        rnd_record["review"] = _empty_review("total budget exhausted before review")
        return "budget_exhausted"

    nonce = nonce_fn()
    begin_m, end_m = review.make_markers(nonce)
    claim_text = _mask_multiline(b_unwrapped.answer or "")

    scratch: Any = None
    keep_scratch_alive = False
    rev_entry: dict[str, Any] = _empty_review("review interrupted before completion", cleanup=False)
    phase_stop: str | None = None
    try:
        scratch = git.make_temp(repo)
        repos_ok = (git.init_throwaway_repos(scratch, timeout=rb) if (rb := min(5.0, _remaining() - MIN_PHASE_BUDGET_SECONDS)) > 0 else False) if executable_review else None
        review_md = review.render_review_prompt(
            commit=head_cur, nonce=nonce, executable=executable_review,
            prior_findings=prior_findings, review_limit_seconds=min(float(config.review_limit_seconds), stage_budget),
            throwaway_repos=bool(repos_ok), test_cmd=config.test_cmd,
        )
        host_md = _host_md(base_head, head_cur, dirty_paths, diff_stats, config.reviewer.mode, branch=branch, commits=commits, throwaway_repos=repos_ok)
        staged = git.stage_review(
            scratch, repo=repo, base_commit=base_head, candidate_commit=head_cur,
            direction_text=direction_text, review_md_text=review_md, host_md_text=host_md,
            builder_claim_text=claim_text, allow_incomplete=not executable_review,
            seconds=min(60.0, max(0.1, _remaining())),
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
                    prior_findings=prior_findings, review_limit_seconds=rev_budget, throwaway_repos=bool(repos_ok), test_cmd=config.test_cmd,
                )
                _refresh_review_md(scratch, updated_md)
            if hasattr(scratch, "unreplaced"):
                scratch.unreplaced()
            live_before = (git.head(repo), git.status(repo))
            cli_prompt = review.render_reviewer_cli_prompt(staged["path"], executable=executable_review)
            r_argv = agents.render_argv(config.reviewer, prompt=cli_prompt, cwd=Path(staged["path"]))
            _emit(progress, f"[sortie] round {rnd}: reviewer ({config.reviewer.agent}:{config.reviewer.model}, {config.reviewer.mode}, limit {format_duration(rev_budget)})...")
            rev_entry["launched"] = True
            r_res = run_exec.run(
                r_argv, cwd=Path(staged["path"]), timeout_seconds=rev_budget,
                env=_clean_review_env(staged["tmp_path"]),
            )
            add_review_seconds(r_res.elapsed_seconds)
            if not r_res.cleanup_confirmed:
                keep_scratch_alive = True
            r_unwrapped = usage.unwrap(config.reviewer.output_form, r_res.stdout, skip_models=config.reviewer.skip_model_names)
            rev_entry["usage"] = r_unwrapped.record
            reviewer_usages.append(r_unwrapped.record)
            git_failed = False
            try:
                mutated = (git.head(repo), git.status(repo)) != live_before
            except BaseException:
                git_failed = True
                raise
            finally:
                try:
                    out.write_bytes(f"round-{rnd}-review.stdout.log", r_res.stdout)
                    out.write_bytes(f"round-{rnd}-review.stderr.log", r_res.stderr)
                except OSError:
                    if not git_failed:
                        raise
            rev_entry = _evaluate_review(
                r_res, r_unwrapped, mutated=mutated, begin_m=begin_m, end_m=end_m,
                head_cur=head_cur, prior_findings=prior_findings, executable_review=executable_review,
            )
            _emit(progress, f"[sortie] round {rnd}: reviewer done ({rev_entry['verdict'] or rev_entry['error']}, {format_duration(r_res.elapsed_seconds)}, {len(rev_entry['runs'])} runs)")
    except KeyboardInterrupt:
        keep_scratch_alive = True
        rev_entry["cleanup_confirmed"] = False
        rev_entry["error"] = "review interrupted before completion"
        raise
    except Refused as exc:
        phase_stop = "stage_or_setup_failed"
        rev_entry["cleanup_confirmed"] = not keep_scratch_alive
        rev_entry["error"] = mask.mask_line(str(exc), max_len=300)
    except Exception as exc:
        rev_entry["error"] = mask.mask_line(f"{type(exc).__name__}: {exc}", max_len=300)
        raise
    finally:
        rnd_record["review"] = rev_entry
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
    return phase_stop
