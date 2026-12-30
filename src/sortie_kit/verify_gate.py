"""Opt-in host repair regression gate (--verify-repair-cmd)."""
from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, TextIO

from . import mask, restore_guard, review_phase, seat_env, temp_dir
from .models import Refused, RunConfig, format_duration, parse_duration, validate_test_cmd

DEFAULT_VERIFY_TIMEOUT = "5m"
DEFAULT_VERIFY_TIMEOUT_SECONDS = 300
# Reserve covers 15s post_verify_accept live check + 5s restore + ~15s process stop / Git checks / scratch removal.
POST_VERIFY_RESERVE_SECONDS = 35.0
# Reserve protected when bounding scratch removal so post_verify_accept (15s) + restore (5s) remain available.
RESTORE_AND_LIVE_RESERVE_SECONDS = 20.0


def validate_verify_args(
    *,
    verify_repair_cmd: str | None,
    verify_timeout: str | int | None,
    max_repairs: int,
) -> tuple[str | None, int | None]:
    """Validate --verify-repair-cmd and --verify-timeout fail-closed."""
    if verify_repair_cmd is None:
        if verify_timeout is not None:
            raise Refused("--verify-timeout requires --verify-repair-cmd")
        return None, None
    cmd = validate_test_cmd(verify_repair_cmd, flag="--verify-repair-cmd", allow_blank=False)
    if isinstance(max_repairs, bool) or not isinstance(max_repairs, int) or max_repairs < 1:
        raise Refused("--verify-repair-cmd requires --max-repairs >= 1 (pass --max-repairs N when using --review-existing)")
    t_sec = parse_duration(verify_timeout) if verify_timeout is not None else None
    return cmd, t_sec


def validate_verify_config(config: RunConfig) -> tuple[str | None, int]:
    """Validate RunConfig verify-gate fields at loop preflight and return (cmd, effective_timeout_seconds)."""
    cmd, t_sec = validate_verify_args(
        verify_repair_cmd=config.verify_repair_cmd,
        verify_timeout=config.verify_timeout_seconds,
        max_repairs=config.max_repairs,
    )
    return cmd, (DEFAULT_VERIFY_TIMEOUT_SECONDS if t_sec is None else t_sec)


def _snapshot_live(
    git: Any,
    repo: Path,
    *,
    expected_branch: str | None,
    deadline: float,
    clock: Callable[[], float],
) -> tuple[str, str | None, list[str]]:
    rem1 = deadline - clock()
    if rem1 <= 0:
        raise Refused("verify gate live-repo check timed out")
    cur_br = git.branch_name(repo, timeout=min(10.0, rem1)) if hasattr(git, "branch_name") else expected_branch
    rem2 = deadline - clock()
    if rem2 <= 0:
        raise Refused("verify gate live-repo check timed out")
    cur_hd = git.head(repo, timeout=min(15.0, rem2))
    rem3 = deadline - clock()
    if rem3 <= 0:
        raise Refused("verify gate live-repo check timed out")
    st = git.status(repo, timeout=min(15.0, rem3))
    if deadline - clock() <= 0:
        raise Refused("verify gate live-repo check timed out")
    return (cur_hd, cur_br, st)


def _new_slot(*, phase: str, commit: str, baseline_ok: bool | None) -> dict[str, Any]:
    return {
        "phase": phase,
        "commit": commit,
        "outcome": "unverified",
        "ran": False,
        "launched": False,
        "completed": False,
        "passed": False,
        "baseline_ok": baseline_ok,
        "repair_ok": None,
        "exit_code": None,
        "timed_out": False,
        "elapsed_seconds": 0.0,
        "cleanup_confirmed": False,
        "pipe_drained": False,
        "mutation_checked": False,
        "mutated_live_repo": False,
        "scratch_created": False,
        "scratch_removed": False,
        "interrupted": False,
        "operational_failure": True,
        "error": None,
        "tail": [],
        "stdout_log": None,
        "stderr_log": None,
    }


def _run_verify_in_slot(
    *,
    config: RunConfig,
    cmd: str,
    verify_timeout: int,
    repo: Path,
    commit: str,
    rnd: int,
    rnd_record: dict[str, Any],
    slot: dict[str, Any],
    is_baseline: bool,
    out: Any,
    git: Any,
    run_exec: Any,
    clock: Callable[[], float],
    run_deadline: float,
    expected_branch: str | None,
    min_phase_budget: float,
    progress: TextIO | None,
) -> tuple[bool, str | None]:
    """Execute verify_repair_cmd in a disposable candidate/ export, updating slot in place."""
    rem_exp = run_deadline - clock() - POST_VERIFY_RESERVE_SECONDS
    if rem_exp < max(min_phase_budget, 5.0):
        slot["error"] = "budget exhausted before verify export"
        slot["completed"] = True
        return False, None

    scratch: Any = None
    keep_scratch_alive = False
    exec_error: str | None = None
    stdout_log = f"round-{rnd}-verify.stdout.log"
    stderr_log = f"round-{rnd}-verify.stderr.log"

    def _after_deadline() -> float:
        return min(run_deadline - RESTORE_AND_LIVE_RESERVE_SECONDS, clock() + 15.0)

    try:
        scratch = git.make_temp(repo)
        slot["scratch_created"] = True
        staged = git.export_candidate(scratch, repo=repo, commit=commit, seconds=min(60.0, rem_exp))

        live_before = _snapshot_live(
            git, repo, expected_branch=expected_branch, deadline=_after_deadline(), clock=clock,
        )
        if live_before[0] != commit or (expected_branch is not None and live_before[1] != expected_branch):
            slot["mutated_live_repo"] = True
            slot["mutation_checked"] = True
            slot["error"] = "live repository changed before verify command started"
        else:
            setup_failed = False
            if config.setup_cmd:
                rem_setup = run_deadline - clock() - POST_VERIFY_RESERVE_SECONDS
                if rem_setup < min_phase_budget:
                    slot["error"] = "budget exhausted before verify setup_cmd"
                    setup_failed = True
                else:
                    slot["launched"] = True
                    slot["cleanup_confirmed"] = False
                    slot["mutation_checked"] = False
                    setup_res = run_exec.run(
                        ["/bin/sh", "-c", config.setup_cmd],
                        cwd=Path(staged["candidate_path"]),
                        timeout_seconds=min(300.0, rem_setup),
                        env=seat_env.build_setup_cmd_env(staged["tmp_path"], pass_env=config.pass_env),
                    )
                    slot["cleanup_confirmed"] = bool(setup_res.cleanup_confirmed)
                    if not setup_res.cleanup_confirmed:
                        keep_scratch_alive = True
                    if not setup_res.cleanup_confirmed or setup_res.error or setup_res.timed_out or setup_res.exit_code != 0:
                        setup_failed = True
                        tail = mask.mask_tail(setup_res.stderr or setup_res.stdout)
                        detail = f": {setup_res.error or tail[-1]}" if (setup_res.error or tail) else ""
                        slot["error"] = mask.mask_line(
                            f"verify setup_cmd failed (exit={setup_res.exit_code}, timed_out={setup_res.timed_out}){detail}",
                            max_len=300,
                        )
                        live_after_setup = _snapshot_live(
                            git, repo, expected_branch=expected_branch, deadline=_after_deadline(), clock=clock,
                        )
                        slot["mutated_live_repo"] = live_after_setup != live_before
                        slot["mutation_checked"] = True

            if not setup_failed:
                rem_cmd = run_deadline - clock() - POST_VERIFY_RESERVE_SECONDS
                if rem_cmd < min_phase_budget:
                    if slot["launched"]:
                        live_after_setup = _snapshot_live(
                            git, repo, expected_branch=expected_branch, deadline=_after_deadline(), clock=clock,
                        )
                        slot["mutated_live_repo"] = live_after_setup != live_before
                        slot["mutation_checked"] = True
                    slot["error"] = "budget exhausted before verify command"
                else:
                    phase_label = "baseline" if is_baseline else "repair"
                    v_budget = min(float(verify_timeout), rem_cmd)
                    review_phase._emit(
                        progress,
                        f"[sortie] round {rnd}: verify gate ({phase_label}, commit={commit[:12]}, limit {format_duration(v_budget)})...",
                    )
                    slot["launched"] = True
                    slot["ran"] = True
                    slot["cleanup_confirmed"] = False
                    slot["mutation_checked"] = False
                    res = run_exec.run(
                        ["/bin/sh", "-c", cmd],
                        cwd=Path(staged["candidate_path"]),
                        timeout_seconds=v_budget,
                        env=seat_env.build_setup_cmd_env(staged["tmp_path"], pass_env=config.pass_env),
                    )
                    slot["exit_code"] = res.exit_code
                    slot["timed_out"] = bool(res.timed_out)
                    slot["elapsed_seconds"] = round(float(res.elapsed_seconds), 3)
                    slot["cleanup_confirmed"] = bool(res.cleanup_confirmed)
                    slot["pipe_drained"] = bool(res.pipe_drained)
                    slot["tail"] = mask.mask_tail(res.stderr or res.stdout)
                    exec_error = mask.mask_line(res.error, max_len=300) if res.error else None
                    if not res.cleanup_confirmed:
                        keep_scratch_alive = True

                    after_failed = False
                    try:
                        live_after = _snapshot_live(
                            git, repo, expected_branch=expected_branch, deadline=_after_deadline(), clock=clock,
                        )
                        slot["mutated_live_repo"] = live_after != live_before
                        slot["mutation_checked"] = True
                    except BaseException:
                        after_failed = True
                        raise
                    finally:
                        try:
                            out.write_bytes(stdout_log, res.stdout)
                            out.write_bytes(stderr_log, res.stderr)
                            slot["stdout_log"] = stdout_log
                            slot["stderr_log"] = stderr_log
                        except (OSError, Refused):
                            if not after_failed:
                                raise
    except KeyboardInterrupt:
        keep_scratch_alive = True
        slot["interrupted"] = True
        slot["cleanup_confirmed"] = False
        slot["operational_failure"] = True
        slot["error"] = "verify gate interrupted before completion"
        if not is_baseline:
            rnd_record["accept_refused_reason"] = "interrupted"
        raise
    except (Refused, OSError) as exc:
        slot["operational_failure"] = True
        slot["error"] = slot["error"] or mask.mask_line(str(exc), max_len=300)
    finally:
        if scratch is not None:
            if keep_scratch_alive:
                scratch.close()
                slot["scratch_removed"] = False
            else:
                try:
                    rem_rm = min(temp_dir.REMOVE_SECONDS, max(1.0, run_deadline - clock() - RESTORE_AND_LIVE_RESERVE_SECONDS))
                    ok_rm = scratch.remove(rem_rm, clock=clock)
                    slot["scratch_removed"] = bool(ok_rm)
                    if not ok_rm:
                        slot["operational_failure"] = True
                        why = getattr(scratch, "why", None) or "scratch removal failed"
                        slot["error"] = slot["error"] or mask.mask_line(str(why), max_len=300)
                except KeyboardInterrupt:
                    slot["interrupted"] = True
                    slot["cleanup_confirmed"] = False
                    slot["scratch_removed"] = False
                    slot["operational_failure"] = True
                    slot["error"] = "verify gate interrupted during scratch removal"
                    if not is_baseline:
                        rnd_record["accept_refused_reason"] = "interrupted"
                    raise

    slot["completed"] = True
    return True, exec_error


def _finalize_outcome(
    slot: dict[str, Any],
    *,
    is_baseline: bool,
    baseline_ok: bool | None,
    exec_error: str | None,
) -> tuple[bool, str | None]:
    """Classify completed verify slot into (passed_or_baseline_ok, stop_reason_or_none)."""
    if slot["mutated_live_repo"]:
        slot["outcome"] = "repo_mutated"
        slot["operational_failure"] = True
        slot["error"] = slot["error"] or "verify command mutated live repository"
        return False, "repo_mutated"

    op_err: str | None = slot["error"] or exec_error
    if slot["launched"] and not slot["cleanup_confirmed"]:
        op_err = op_err or "verify command process cleanup not confirmed"
    elif slot["launched"] and not slot["mutation_checked"]:
        op_err = op_err or "verify live-repo after-check did not complete"
    elif slot["scratch_created"] and not slot["scratch_removed"]:
        op_err = op_err or "verify scratch directory removal failed"
    elif not slot["ran"]:
        op_err = op_err or "verify command did not run"
    elif not slot["timed_out"] and not slot["pipe_drained"]:
        op_err = op_err or "verify command output pipe did not drain cleanly"
    elif not slot["timed_out"] and slot["exit_code"] == 127:
        op_err = op_err or "verify command or a dependency not found (exit 127; check --verify-repair-cmd or --setup-cmd)"
    elif not slot["timed_out"] and slot["exit_code"] == 126:
        op_err = op_err or "verify command not executable (exit 126)"

    if op_err is not None:
        slot["error"] = op_err
        slot["operational_failure"] = True
        slot["outcome"] = "unverified"
        if is_baseline:
            slot["baseline_ok"] = False
        else:
            slot["repair_ok"] = False
        return False, "repair_gate_unverified"

    slot["operational_failure"] = False
    if slot["timed_out"]:
        if is_baseline:
            slot["baseline_ok"] = False
            slot["passed"] = False
            slot["outcome"] = "baseline_timeout"
            return False, None
        slot["repair_ok"] = False
        slot["passed"] = False
        slot["outcome"] = "timed_out"
        return False, "repair_gate_unverified"

    if slot["exit_code"] == 0:
        slot["passed"] = True
        if is_baseline:
            slot["baseline_ok"] = True
            slot["outcome"] = "baseline_passed"
            return True, None
        slot["repair_ok"] = True
        slot["outcome"] = "passed"
        return True, None

    slot["passed"] = False
    if is_baseline:
        slot["baseline_ok"] = False
        slot["outcome"] = "baseline_failed"
        return False, None

    slot["repair_ok"] = False
    if baseline_ok:
        slot["outcome"] = "regressed"
        return False, "repair_gate_regressed"
    slot["outcome"] = "baseline_already_failing"
    return False, None


def run_baseline_gate(
    *,
    config: RunConfig,
    repo: Path,
    commit: str,
    rnd_record: dict[str, Any],
    out: Any,
    git: Any,
    run_exec: Any,
    clock: Callable[[], float],
    run_deadline: float,
    initial_branch: str,
    min_phase_budget: float,
    progress: TextIO | None,
) -> tuple[bool, str | None]:
    """Run C0 baseline verification before repair round 1. Returns (baseline_ok, stop_reason_or_none)."""
    cmd, verify_timeout = validate_verify_config(config)
    assert cmd is not None
    slot = _new_slot(phase="baseline", commit=commit, baseline_ok=None)
    rnd_record["verify_gate"] = slot
    _, exec_error = _run_verify_in_slot(
        config=config, cmd=cmd, verify_timeout=verify_timeout, repo=repo, commit=commit,
        rnd=0, rnd_record=rnd_record, slot=slot, is_baseline=True, out=out, git=git,
        run_exec=run_exec, clock=clock, run_deadline=run_deadline, expected_branch=initial_branch,
        min_phase_budget=min_phase_budget, progress=progress,
    )
    ok, stop = _finalize_outcome(slot, is_baseline=True, baseline_ok=None, exec_error=exec_error)
    review_phase._emit(
        progress,
        f"[sortie] round 0: verify gate baseline done ({slot['outcome']}, exit={slot['exit_code']}, {format_duration(slot['elapsed_seconds'])})",
    )
    return ok, stop


def run_accept_gate(
    *,
    config: RunConfig,
    repo: Path,
    commit: str,
    rnd: int,
    rnd_record: dict[str, Any],
    baseline_ok: bool,
    scope: Any,
    out: Any,
    git: Any,
    run_exec: Any,
    clock: Callable[[], float],
    run_deadline: float,
    initial_branch: str,
    min_phase_budget: float,
    progress: TextIO | None,
) -> tuple[str | None, bool, bool]:
    """Gate provisional repair ACCEPT on verify_repair_cmd + post_verify_accept live recheck.

    Returns (stop_reason_or_none, had_protected_dirt, had_identity_drift).
    """
    cmd, verify_timeout = validate_verify_config(config)
    assert cmd is not None
    slot = _new_slot(phase="repair", commit=commit, baseline_ok=baseline_ok)
    rnd_record["verify_gate"] = slot
    _, exec_error = _run_verify_in_slot(
        config=config, cmd=cmd, verify_timeout=verify_timeout, repo=repo, commit=commit,
        rnd=rnd, rnd_record=rnd_record, slot=slot, is_baseline=False, out=out, git=git,
        run_exec=run_exec, clock=clock, run_deadline=run_deadline, expected_branch=initial_branch,
        min_phase_budget=min_phase_budget, progress=progress,
    )
    _, stop = _finalize_outcome(slot, is_baseline=False, baseline_ok=baseline_ok, exec_error=exec_error)
    review_phase._emit(
        progress,
        f"[sortie] round {rnd}: verify gate repair done ({slot['outcome']}, exit={slot['exit_code']}, {format_duration(slot['elapsed_seconds'])})",
    )
    if stop is not None:
        rnd_record["accept_refused_reason"] = stop
        return stop, False, False

    if scope is not None:
        try:
            post_stop = restore_guard.run_live_checkpoint(
                repo=repo, commit=commit, scope=scope, git=git, checkpoint="post_verify_accept",
                rnd_record=rnd_record, deadline=min(run_deadline, clock() + 15.0),
                clock=clock, expected_branch=initial_branch,
            )
        except KeyboardInterrupt:
            rnd_record["accept_refused_reason"] = "interrupted"
            raise
        if post_stop is not None:
            rnd_record["accept_refused_reason"] = post_stop
            return post_stop, (post_stop != "repair_auth_stale"), (post_stop == "repair_auth_stale")
    return None, False, False
