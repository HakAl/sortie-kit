"""Fail-closed outcome decision, stream I/O, and cgroup/scratch teardown for compatibility checks.

Keeps the pure outcome precedence, bwrap argv construction, nonblocking stream loop,
and cgroup/scratch teardown separate from runner orchestration so every module stays
small and verifiable in pure unit tests.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import selectors
import subprocess
import time
from typing import Any, Callable

from .compat_isolation import parse_cgroup_populated
from .compat_spec import CompatibilitySpec, make_unverified_receipt
from .temp_dir import TempDir

CLEANUP_RESERVE_SECONDS = 3.0
PRE_KILL_GRACE_SECONDS = 0.25
MIN_CLEANUP_POLL_SECONDS = 1.0


def build_bwrap_argv(
    bwrap_bin: str, rootfs: str, staged_probe: Path, candidate_path: str, info_w: int, tmpfs_bytes: int,
) -> list[str]:
    """Return the fixed Bubblewrap argv for isolated compatibility execution."""
    return [
        bwrap_bin,
        "--unshare-user",
        "--unshare-pid",
        "--unshare-net",
        "--unshare-ipc",
        "--unshare-uts",
        "--new-session",
        "--die-with-parent",
        "--cap-drop", "ALL",
        "--clearenv",
        "--setenv", "LC_ALL", "C",
        "--setenv", "PYTHONDONTWRITEBYTECODE", "1",
        "--setenv", "PYTHONNOUSERSITE", "1",
        "--setenv", "TMPDIR", "/tmp",
        "--info-fd", str(info_w),
        "--ro-bind", f"{rootfs}/usr", "/usr",
        "--symlink", "usr/lib", "/lib",
        "--symlink", "usr/lib64", "/lib64",
        "--ro-bind", f"{rootfs}/trusted", "/trusted",
        "--ro-bind", str(staged_probe), "/probe/check.py",
        "--ro-bind", candidate_path, "/candidate",
        "--proc", "/proc",
        "--dev", "/dev",
        "--size", str(tmpfs_bytes),
        "--tmpfs", "/tmp",
        "--remount-ro", "/",
        "--chdir", "/tmp",
        "--",
        "/usr/bin/python3", "-I", "-B", "/trusted/bootstrap.py",
    ]


def base_compat_receipt(
    *,
    spec: CompatibilitySpec,
    run_id: str,
    round_num: int,
    commit: str | None,
    inert_control: bool,
) -> dict[str, Any]:
    """Construct the initial fail-closed compatibility receipt dict."""
    return make_unverified_receipt(
        spec, run_id=run_id, round_num=round_num, commit=commit, inert_control=inert_control,
        reason="not_completed", restore_vetoed=True,
    )


def select_stream_loop(
    sel: selectors.BaseSelector,
    streams: dict[int, dict[str, Any]],
    stop_when: Callable[[], bool],
    deadline: float,
    interrupted_flag: dict[str, int | None],
    *,
    watch_premature: tuple[int, ...] = (),
    clock: Callable[[], float] = time.monotonic,
) -> tuple[bool, bool, str | None, str | None, bool]:
    """Drive nonblocking reads until stop_when(), deadline, signal, overflow, or read error."""
    timed_out = False
    interrupted = False
    overflow_stream: str | None = None
    stream_read_error: str | None = None
    premature_output = False
    while not stop_when():
        if interrupted_flag["signum"] is not None:
            interrupted = True
            break
        rem = deadline - clock()
        if rem <= 0:
            timed_out = True
            break
        try:
            events = sel.select(timeout=min(0.05, rem))
        except InterruptedError:
            if interrupted_flag["signum"] is not None:
                interrupted = True
                break
            continue
        for key, _mask in events:
            fd = key.fd
            st_obj = streams[fd]
            try:
                chunk = os.read(fd, 8192)
            except BlockingIOError:
                continue
            except OSError as exc:
                stream_read_error = f"{st_obj['name']}:{exc.errno}"
                break
            if not chunk:
                sel.unregister(fd)
                st_obj["open"] = False
            else:
                st_obj["buf"].extend(chunk)
                if fd in watch_premature:
                    premature_output = True
                if len(st_obj["buf"]) > st_obj["cap"]:
                    overflow_stream = st_obj["name"]
                    break
        if overflow_stream is not None or stream_read_error is not None:
            break
    return timed_out, interrupted, overflow_stream, stream_read_error, premature_output


def decide_compat_outcome(
    *,
    expected_stdout_sha256: str,
    observed_stdout_sha256: str | None,
    stdout_bytes: int,
    exit_code: int | None,
    iso_ok: bool,
    iso_failures: list[str],
    gate_approved: bool,
    launched: bool,
    leaf_created: bool,
    scratch_created: bool,
    scratch_removed: bool,
    emptiness_confirmed: bool,
    removal_confirmed: bool,
    cleanup_confirmed: bool,
    completed: bool,
    timed_out: bool,
    handshake_timed_out: bool,
    deadline_exceeded: bool,
    interrupted: bool,
    overflow_stream: str | None,
    stream_read_error: str | None,
    pre_kill_pop_unverified: bool,
    leftover_before_kill: bool,
    post_git_error: bool,
    repo_changed: bool,
    pre_launch_reason: str | None = None,
) -> tuple[str, str, bool, bool]:
    """Return (status, reason, accepted, restore_vetoed) with strict fail-closed precedence."""
    restore_vetoed = (
        interrupted
        or not completed
        or pre_kill_pop_unverified
        or (launched and not cleanup_confirmed)
        or (leaf_created and not cleanup_confirmed)
        or (scratch_created and not scratch_removed)
    )

    if interrupted:
        return "unverified", "interrupted", False, restore_vetoed
    if pre_launch_reason is not None and not launched:
        return "unverified", pre_launch_reason, False, restore_vetoed
    if handshake_timed_out:
        return "unverified", "handshake_timeout", False, restore_vetoed
    if timed_out:
        return "unverified", "timeout", False, restore_vetoed
    if stream_read_error is not None:
        return "unverified", f"stream_read_error:{stream_read_error}", False, restore_vetoed
    if overflow_stream is not None:
        return "unverified", f"output_overflow:{overflow_stream}", False, restore_vetoed
    if not cleanup_confirmed:
        why = "cleanup_unconfirmed" if not emptiness_confirmed else "removal_unconfirmed"
        return "unverified", why, False, restore_vetoed
    if pre_kill_pop_unverified:
        return "unverified", "pre_kill_population_unverified", False, restore_vetoed
    if leftover_before_kill:
        return "unverified", "leftover_process_detected", False, restore_vetoed
    if not iso_ok or not gate_approved:
        missing = "missing_bootstrap_evidence" in iso_failures or "missing_bwrap_info" in iso_failures
        return "unverified", ("isolation_evidence_missing" if missing else "containment_failed"), False, restore_vetoed
    if deadline_exceeded:
        return "unverified", "overall_deadline_exceeded", False, restore_vetoed
    if post_git_error:
        return "unverified", "post_git_state_unverified", False, restore_vetoed
    if repo_changed:
        return "unverified", "checkout_dirty_during_run", False, restore_vetoed
    if exit_code != 0:
        return "unverified", f"nonzero_exit:{exit_code}", False, restore_vetoed
    if stdout_bytes <= 0 or not isinstance(observed_stdout_sha256, str):
        return "unverified", "empty_output", False, restore_vetoed
    if observed_stdout_sha256 == expected_stdout_sha256:
        return "pass", "digest_match", True, restore_vetoed
    return "mismatch", "digest_mismatch", False, restore_vetoed


def _drain_open_streams(
    sel: selectors.BaseSelector,
    streams: dict[int, dict[str, Any]],
    stream_read_error: str | None,
) -> str | None:
    """Drain remaining bounded bytes from any still-open nonblocking pipes."""
    for fd, st_obj in streams.items():
        if not st_obj["open"]:
            continue
        try:
            sel.unregister(fd)
        except Exception:
            pass
        while len(st_obj["buf"]) <= st_obj["cap"]:
            try:
                chunk = os.read(fd, 4096)
            except BlockingIOError:
                break
            except OSError as exc:
                if stream_read_error is None:
                    stream_read_error = f"drain:{st_obj['name']}:{exc.errno}"
                break
            if not chunk:
                break
            st_obj["buf"].extend(chunk)
        st_obj["open"] = False
    return stream_read_error


def finalize_cgroup_and_scratch(
    *,
    proc: subprocess.Popen[bytes],
    leaf_dir: Path,
    scratch: TempDir,
    sel: selectors.BaseSelector,
    streams: dict[int, dict[str, Any]],
    overall_deadline: float,
    normal_completion: bool,
    interrupted_flag: dict[str, int | None],
    stream_read_error: str | None,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Perform bounded cgroup.kill, wait, pipe drain, emptiness confirmation, and removal."""
    interrupted = False
    pop_before = parse_cgroup_populated(leaf_dir / "cgroup.events")
    if normal_completion and pop_before != 0:
        grace_end = min(overall_deadline, clock() + PRE_KILL_GRACE_SECONDS)
        while clock() < grace_end:
            if interrupted_flag["signum"] is not None:
                interrupted = True
                break
            sleep(0.005)
            pop_before = parse_cgroup_populated(leaf_dir / "cgroup.events")
            if pop_before == 0:
                break

    pre_kill_pop_unverified = bool(normal_completion and pop_before is None)
    leftover_before_kill = bool(normal_completion and pop_before is not None and pop_before != 0)

    kill_write_ok = False
    try:
        (leaf_dir / "cgroup.kill").write_text("1\n", encoding="utf-8")
        kill_write_ok = True
    except OSError:
        kill_write_ok = False

    wait_sec = max(0.5, min(CLEANUP_RESERVE_SECONDS, max(0.5, overall_deadline - clock())))
    try:
        proc.wait(timeout=wait_sec)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
            proc.wait(timeout=1.0)
        except Exception:
            pass

    stream_read_error = _drain_open_streams(sel, streams, stream_read_error)

    cleanup_deadline = max(overall_deadline, clock() + MIN_CLEANUP_POLL_SECONDS)
    populated_after: int | None = None
    while clock() < cleanup_deadline:
        populated_after = parse_cgroup_populated(leaf_dir / "cgroup.events")
        if populated_after == 0:
            break
        try:
            (leaf_dir / "cgroup.kill").write_text("1\n", encoding="utf-8")
        except OSError:
            pass
        sleep(0.02)

    emptiness_confirmed = (populated_after == 0) and (proc.poll() is not None)
    leaf_removed = False
    scratch_removed = False
    if emptiness_confirmed:
        try:
            leaf_dir.rmdir()
            leaf_removed = not leaf_dir.exists()
        except OSError:
            leaf_removed = False
        rem_remove = max(1.0, min(CLEANUP_RESERVE_SECONDS, overall_deadline - clock()))
        scratch_removed = scratch.remove(seconds=rem_remove, clock=clock)
    removal_confirmed = leaf_removed and scratch_removed
    cleanup_confirmed = emptiness_confirmed and removal_confirmed
    return {
        "interrupted": interrupted,
        "pop_before": pop_before,
        "populated_after": populated_after,
        "pre_kill_pop_unverified": pre_kill_pop_unverified,
        "leftover_before_kill": leftover_before_kill,
        "kill_write_ok": kill_write_ok,
        "stream_read_error": stream_read_error,
        "emptiness_confirmed": emptiness_confirmed,
        "leaf_removed": leaf_removed,
        "scratch_removed": scratch_removed,
        "removal_confirmed": removal_confirmed,
        "cleanup_confirmed": cleanup_confirmed,
    }


def leftover_paths_detail(
    *, leaf_dir: Path, leaf_removed: bool, scratch_path: str, scratch_removed: bool,
) -> str | None:
    """Summarize any unremoved cgroup leaf or scratch path for operator diagnostics (A2)."""
    left: list[str] = []
    if not leaf_removed:
        left.append(f"leaf={leaf_dir}")
    if not scratch_removed:
        left.append(f"scratch={scratch_path}")
    return ("leftover: " + ", ".join(left)) if left else None


def _append_detail(rec: dict[str, Any], extra: str | None) -> None:
    if not extra:
        return
    prev = rec.get("detail")
    rec["detail"] = f"{prev}; {extra}" if (isinstance(prev, str) and prev.strip()) else extra


def cleanup_unfinalized(
    *,
    rec: dict[str, Any],
    leaf_dir: Path,
    leaf_created: bool,
    scratch: TempDir,
    proc: subprocess.Popen[bytes] | None,
    clock: Callable[[], float] = time.monotonic,
) -> None:
    """Best-effort fail-closed teardown on early return or exception before Phase 3."""
    if proc is not None and proc.poll() is None:
        if leaf_created:
            try:
                (leaf_dir / "cgroup.kill").write_text("1\n", encoding="utf-8")
            except OSError:
                pass
        try:
            proc.kill()
            proc.wait(timeout=1.0)
        except Exception:
            pass
    if leaf_created:
        if parse_cgroup_populated(leaf_dir / "cgroup.events") == 0:
            leaf_rm = False
            try:
                leaf_dir.rmdir()
                leaf_rm = not leaf_dir.exists()
            except OSError:
                leaf_rm = False
            scr_rm = True if scratch.state == "removed" else (scratch.remove(seconds=CLEANUP_RESERVE_SECONDS, clock=clock) if scratch.state == "in_use" else False)
            rec["scratch_removed"] = scr_rm
            rec["cleanup_confirmed"] = leaf_rm and scr_rm
            rec["removal_confirmed"] = leaf_rm and scr_rm
            if not (leaf_rm and scr_rm):
                rec["restore_vetoed"] = True
                _append_detail(
                    rec,
                    leftover_paths_detail(
                        leaf_dir=leaf_dir, leaf_removed=leaf_rm, scratch_path=scratch.path, scratch_removed=scr_rm,
                    ),
                )
        else:
            scr_rm = bool(rec.get("scratch_removed")) or (scratch.state == "removed")
            rec["cleanup_confirmed"] = False
            rec["restore_vetoed"] = True
            _append_detail(
                rec,
                leftover_paths_detail(
                    leaf_dir=leaf_dir, leaf_removed=False, scratch_path=scratch.path, scratch_removed=scr_rm,
                ),
            )
    elif scratch.state == "in_use":
        scr_rm = scratch.remove(seconds=CLEANUP_RESERVE_SECONDS, clock=clock)
        rec["scratch_removed"] = scr_rm
        if not scr_rm:
            rec["restore_vetoed"] = True
            _append_detail(rec, f"leftover: scratch={scratch.path}")
    elif scratch.state == "left":
        rec["scratch_removed"] = False
        rec["restore_vetoed"] = True
        _append_detail(rec, f"leftover: scratch={scratch.path}")


def try_parse_json_dict(raw: bytes) -> dict[str, Any] | None:
    if not raw:
        return None
    try:
        parsed = json.loads(raw.decode("utf-8"))
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        return None


def write_gate_and_close(gate_w: int, *, approve: bool, stream_read_error: str | None) -> tuple[bool, str | None]:
    """Write GO/NO decision to bootstrap gate_w and close the descriptor."""
    approved = False
    try:
        os.write(gate_w, b"GO\n" if approve else b"NO\n")
        approved = approve
    except OSError as exc:
        if approve and stream_read_error is None:
            stream_read_error = f"gate_write:{exc.errno}"
    finally:
        try:
            os.close(gate_w)
        except OSError:
            pass
    return approved, stream_read_error


def close_sandbox_handles(
    sel: selectors.BaseSelector | None,
    fds: tuple[int, ...],
    proc: subprocess.Popen[bytes] | None,
) -> None:
    """Close selector, open pipe fds, and child stdio streams ignoring already-closed errors."""
    if sel is not None:
        try:
            sel.close()
        except Exception:
            pass
    for fd in fds:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
    for stream in ((proc.stdout, proc.stderr) if proc is not None else ()):
        if stream is not None:
            try:
                stream.close()
            except OSError:
                pass


def apply_pre_launch_failure(
    rec: dict[str, Any],
    *,
    expected_stdout_sha256: str,
    reason: str,
    started: float,
    detail: str | None = None,
    timed_out: bool = False,
    interrupted: bool = False,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Populate a fail-closed receipt for a refusal before Bubblewrap is spawned."""
    clean_ok = (rec["scratch_removed"] or not rec["scratch_created"]) and not rec["leaf_created"]
    rec["status"], rec["reason"], rec["accepted"], rec["restore_vetoed"] = decide_compat_outcome(
        expected_stdout_sha256=expected_stdout_sha256, observed_stdout_sha256=None, stdout_bytes=0, exit_code=None,
        iso_ok=False, iso_failures=[], gate_approved=False, launched=False, leaf_created=rec["leaf_created"],
        scratch_created=rec["scratch_created"], scratch_removed=rec["scratch_removed"],
        emptiness_confirmed=not rec["leaf_created"], removal_confirmed=clean_ok, cleanup_confirmed=clean_ok,
        completed=True, timed_out=timed_out, handshake_timed_out=False, deadline_exceeded=False,
        interrupted=interrupted, overflow_stream=None, stream_read_error=None, pre_kill_pop_unverified=False,
        leftover_before_kill=False, post_git_error=False, repo_changed=False, pre_launch_reason=reason,
    )
    rec["timed_out"] = timed_out
    rec["interrupted"] = interrupted
    rec["cleanup_confirmed"] = clean_ok
    rec["removal_confirmed"] = clean_ok
    if detail:
        rec["detail"] = detail
    rec["elapsed_seconds"] = round(clock() - started, 4)
    return rec
