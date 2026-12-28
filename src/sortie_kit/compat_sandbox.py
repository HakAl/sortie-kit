"""Linux Bubblewrap + delegated cgroup v2 compatibility check runner.

Ported from a standalone runner that passed a separate Linux qualification.
Packaged runner requires its own Linux qualification run (preflight + 12 matrix
cells + negative controls) before live production claims.
"""
from __future__ import annotations

import os
from pathlib import Path
import secrets
import selectors
import signal
import subprocess
import sys
import time
from typing import Any, Callable

from .compat_isolation import (
    DEFAULT_TMPFS_BYTES,
    capture_repo_state,
    check_cgroup_jobs_dir,
    discover_cgroup_jobs_dir,
    export_clean_candidate,
    make_compat_scratch,
    read_host_namespaces,
    stage_probe_bytes,
    verify_isolation_evidence,
)
from .compat_runtime import RUNTIME_BASE_DIR, RuntimePinError, verify_runtime_installation
from .compat_spec import (
    CompatibilityError,
    CompatibilitySpec,
    DEFAULT_COMPAT_WALL_SECONDS,
    INERT_CONTROL_EXPECTED_STDOUT_SHA256,
    INERT_CONTROL_PROBE_BYTES,
    sha256_bytes,
)
from .compat_teardown import (
    CLEANUP_RESERVE_SECONDS,
    apply_pre_launch_failure,
    base_compat_receipt,
    build_bwrap_argv,
    cleanup_unfinalized,
    close_sandbox_handles,
    decide_compat_outcome,
    finalize_cgroup_and_scratch,
    leftover_paths_detail,
    select_stream_loop,
    try_parse_json_dict,
    write_gate_and_close,
)
from .models import Refused

MAX_STDOUT_BYTES = 64 * 1024
MAX_STDERR_BYTES = 64 * 1024
MAX_CTRL_BYTES = 64 * 1024
MAX_INFO_BYTES = 16 * 1024
DEFAULT_PIDS_MAX = 32
DEFAULT_MEMORY_MAX_BYTES = 256 * 1024 * 1024
MIN_LAUNCH_BUDGET_SECONDS = 0.5
HANDSHAKE_MAX_SECONDS = 5.0


class LinuxBwrapCompatRunner:
    """Default host compatibility check provider using Linux Bubblewrap + delegated cgroup v2."""

    def __init__(
        self,
        *,
        base_dir: str = RUNTIME_BASE_DIR,
        bwrap_bin: str = "/usr/bin/bwrap",
        cgroup_jobs_dir: str | None = None,
        scratch_root: Path | None = None,
        pids_max: int = DEFAULT_PIDS_MAX,
        memory_max_bytes: int = DEFAULT_MEMORY_MAX_BYTES,
        tmpfs_bytes: int = DEFAULT_TMPFS_BYTES,
        require_root_owner: bool = True,
        check_mountinfo: bool = True,
        platform: str | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.base_dir = base_dir
        self.bwrap_bin = bwrap_bin
        self.cgroup_jobs_dir = cgroup_jobs_dir
        self.scratch_root = scratch_root
        self.pids_max = pids_max
        self.memory_max_bytes = memory_max_bytes
        self.tmpfs_bytes = tmpfs_bytes
        self.require_root_owner = require_root_owner
        self.check_mountinfo = check_mountinfo
        self.platform = sys.platform if platform is None else platform
        self.clock = clock

    def _check_static_caps(self) -> tuple[str | None, str | None]:
        if self.platform != "linux":
            return None, "unsupported_platform"
        if not (os.path.isfile(self.bwrap_bin) and os.access(self.bwrap_bin, os.X_OK)):
            return None, "sandbox_unavailable"
        jobs = self.cgroup_jobs_dir if self.cgroup_jobs_dir is not None else discover_cgroup_jobs_dir()
        if jobs is None or not check_cgroup_jobs_dir(jobs):
            return None, "cgroup_unavailable"
        return jobs, None

    def dry_run(self, spec: CompatibilitySpec, *, deadline: float | None = None) -> dict[str, Any]:
        """Validate platform, bwrap, delegated cgroup v2, and runtime pin without launching code."""
        jobs, err = self._check_static_caps()
        if err is not None or jobs is None:
            raise CompatibilityError(err or "cgroup_unavailable", f"compatibility sandbox unavailable: {err}")
        try:
            rt = verify_runtime_installation(
                spec.runtime_sha256,
                base_dir=self.base_dir,
                require_root_owner=self.require_root_owner,
                require_readonly=True,
                check_mountinfo=self.check_mountinfo,
                deadline=deadline,
                clock=self.clock,
            )
        except RuntimePinError as exc:
            raise CompatibilityError(exc.reason, str(exc)) from exc
        return {
            "mode": "dry_run",
            "valid": True,
            "live_isolation": "untested",
            "platform": self.platform,
            "runtime_sha256": spec.runtime_sha256,
            "runtime_identity": {
                "runtime_sha256": rt["runtime_sha256"],
                "st_dev": rt["st_dev"],
                "st_ino": rt["st_ino"],
                "mount_id": (rt.get("mount") or {}).get("mount_id"),
            },
        }

    def preflight(self, spec: CompatibilitySpec, *, run_id: str, deadline: float | None = None) -> dict[str, Any]:
        """Run the inert-control probe under real Bubblewrap + cgroup v2 isolation."""
        dl = deadline if deadline is not None else self.clock() + DEFAULT_COMPAT_WALL_SECONDS
        return self._run_sandbox(
            spec=spec, repo=None, commit=None, run_id=run_id, round_num=-1,
            overall_deadline=dl, expected_runtime_identity=None, inert_control=True,
        )

    def check_commit(
        self,
        spec: CompatibilitySpec,
        *,
        repo: Path,
        commit: str,
        run_id: str,
        round_num: int,
        deadline: float,
        expected_runtime_identity: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Export commit into isolated scratch and run the pinned compatibility probe."""
        return self._run_sandbox(
            spec=spec, repo=repo, commit=commit, run_id=run_id, round_num=round_num,
            overall_deadline=deadline, expected_runtime_identity=expected_runtime_identity, inert_control=False,
        )

    def _run_sandbox(
        self,
        *,
        spec: CompatibilitySpec,
        repo: Path | None,
        commit: str | None,
        run_id: str,
        round_num: int,
        overall_deadline: float,
        expected_runtime_identity: dict[str, Any] | None,
        inert_control: bool,
    ) -> dict[str, Any]:
        started = self.clock()
        work_deadline = overall_deadline - CLEANUP_RESERVE_SECONDS
        rec = base_compat_receipt(
            spec=spec, run_id=run_id, round_num=round_num, commit=commit, inert_control=inert_control,
        )
        probe_bytes = INERT_CONTROL_PROBE_BYTES if inert_control else spec.probe_bytes
        exp_stdout = INERT_CONTROL_EXPECTED_STDOUT_SHA256 if inert_control else spec.expected_stdout_sha256

        def _pre_launch_fail(
            reason: str, detail: str | None = None, *, timed_out: bool = False, interrupted: bool = False,
        ) -> dict[str, Any]:
            return apply_pre_launch_failure(
                rec, expected_stdout_sha256=exp_stdout, reason=reason, started=started,
                detail=detail, timed_out=timed_out, interrupted=interrupted, clock=self.clock,
            )

        jobs_dir, cap_err = self._check_static_caps()
        if cap_err is not None or jobs_dir is None:
            return _pre_launch_fail(cap_err or "cgroup_unavailable")

        try:
            rt = verify_runtime_installation(
                spec.runtime_sha256,
                base_dir=self.base_dir,
                require_root_owner=self.require_root_owner,
                require_readonly=True,
                check_mountinfo=self.check_mountinfo,
                expected_identity=expected_runtime_identity,
                deadline=work_deadline,
                clock=self.clock,
            )
        except RuntimePinError as exc:
            return _pre_launch_fail(exc.reason, str(exc), timed_out=(exc.reason == "runtime_digest_timeout"))

        rootfs = rt["rootfs_path"]
        rec["runtime_identity"] = {
            "runtime_sha256": rt["runtime_sha256"],
            "st_dev": rt["st_dev"],
            "st_ino": rt["st_ino"],
            "mount_id": (rt.get("mount") or {}).get("mount_id"),
        }

        repo_before: dict[str, Any] | None = None
        if repo is not None:
            try:
                repo_before = capture_repo_state(repo, timeout=work_deadline - self.clock(), clock=self.clock)
            except CompatibilityError as exc:
                return _pre_launch_fail(exc.reason, str(exc), timed_out=(exc.reason == "budget_exhausted"))

        try:
            old_sigterm = signal.getsignal(signal.SIGTERM)
            old_sigint = signal.getsignal(signal.SIGINT)
            signal.signal(signal.SIGTERM, old_sigterm)
        except ValueError:
            return _pre_launch_fail("not_main_thread", "compatibility runner requires main thread for signal handling")

        try:
            scratch = make_compat_scratch(repo, self.scratch_root)
        except (Refused, OSError) as exc:
            return _pre_launch_fail("scratch_create_failed", str(exc))
        rec["scratch_created"] = True

        scratch_dir = Path(scratch.path)
        leaf_dir = Path(jobs_dir) / f"leaf-{os.getpid()}-{secrets.token_hex(4)}"
        leaf_created = False
        launched = False
        cleanup_finalized = False
        signals_installed = False
        interrupted_flag: dict[str, int | None] = {"signum": None}
        proc: subprocess.Popen[bytes] | None = None
        sel: selectors.BaseSelector | None = None
        info_r = info_w = ctrl_r = ctrl_w = gate_r = gate_w = -1

        def _on_signal(signum: int, _frame: Any) -> None:
            interrupted_flag["signum"] = signum

        try:
            if inert_control:
                cand_dir = scratch_dir / "candidate"
                cand_dir.mkdir(mode=0o500)
                candidate_path = str(cand_dir)
            else:
                if repo is None or commit is None:
                    rec["scratch_removed"] = scratch.remove(seconds=CLEANUP_RESERVE_SECONDS, clock=self.clock)
                    return _pre_launch_fail("missing_repo_or_commit")
                try:
                    exp = export_clean_candidate(
                        repo=repo, commit=commit, scratch_dir=scratch_dir,
                        work_deadline=work_deadline, clock=self.clock,
                    )
                    candidate_path = exp["candidate_path"]
                except (CompatibilityError, Refused, OSError) as exc:
                    reason = exc.reason if isinstance(exc, CompatibilityError) else "export_failed"
                    rec["scratch_removed"] = scratch.remove(seconds=CLEANUP_RESERVE_SECONDS, clock=self.clock)
                    return _pre_launch_fail(reason, str(exc), timed_out=(reason == "insufficient_export_budget"))

            if (work_deadline - self.clock()) < MIN_LAUNCH_BUDGET_SECONDS:
                rec["scratch_removed"] = scratch.remove(seconds=CLEANUP_RESERVE_SECONDS, clock=self.clock)
                return _pre_launch_fail("budget_exhausted_before_launch", timed_out=True)

            def _cleanup_pre_launch(reason: str, detail: str | None = None, *, timed_out: bool = False) -> dict[str, Any]:
                nonlocal leaf_created, signals_installed
                if leaf_created:
                    try:
                        leaf_dir.rmdir()
                        leaf_created = False
                        rec["leaf_created"] = False
                    except OSError:
                        pass
                rec["scratch_removed"] = scratch.remove(seconds=CLEANUP_RESERVE_SECONDS, clock=self.clock)
                if signals_installed:
                    signal.signal(signal.SIGTERM, old_sigterm)
                    signal.signal(signal.SIGINT, old_sigint)
                    signals_installed = False
                was_intr = interrupted_flag["signum"] is not None
                return _pre_launch_fail("interrupted" if was_intr else reason, detail, timed_out=timed_out, interrupted=was_intr)

            try:
                staged_probe = stage_probe_bytes(scratch_dir, probe_bytes)
                leaf_dir.mkdir(mode=0o755)
                leaf_created = True
                rec["leaf_created"] = True
                (leaf_dir / "pids.max").write_text(f"{self.pids_max}\n", encoding="utf-8")
                (leaf_dir / "memory.max").write_text(f"{self.memory_max_bytes}\n", encoding="utf-8")
                host_ns = read_host_namespaces()
                expected_uid, expected_gid, expected_groups = os.getuid(), os.getgid(), sorted(os.getgroups())
                info_r, info_w = os.pipe()
                ctrl_r, ctrl_w = os.pipe()
                gate_r, gate_w = os.pipe()
                os.set_blocking(info_r, False)
                os.set_blocking(ctrl_r, False)
            except (OSError, Refused) as exc:
                return _cleanup_pre_launch("launch_setup_failed", str(exc))

            argv = build_bwrap_argv(self.bwrap_bin, rootfs, staged_probe, candidate_path, info_w, self.tmpfs_bytes)
            leaf_procs = str(leaf_dir / "cgroup.procs")

            def _enter_leaf() -> None:
                fd_cg = os.open(leaf_procs, os.O_WRONLY | os.O_CLOEXEC)
                try:
                    os.write(fd_cg, f"{os.getpid()}\n".encode("ascii"))
                finally:
                    os.close(fd_cg)

            signal.signal(signal.SIGTERM, _on_signal)
            signal.signal(signal.SIGINT, _on_signal)
            signals_installed = True

            if interrupted_flag["signum"] is not None:
                return _cleanup_pre_launch("interrupted")
            if (work_deadline - self.clock()) < MIN_LAUNCH_BUDGET_SECONDS:
                return _cleanup_pre_launch("budget_exhausted_before_launch", timed_out=True)

            try:
                proc = subprocess.Popen(
                    argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    close_fds=True, pass_fds=(info_w, ctrl_w, gate_r), preexec_fn=_enter_leaf,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                return _cleanup_pre_launch("launch_failed", str(exc))
            launched = True
            rec["launched"] = True
            expected_ctrl_fd, expected_gate_fd = ctrl_w, gate_r
            for child_fd in (info_w, ctrl_w, gate_r):
                os.close(child_fd)
            info_w = ctrl_w = gate_r = -1

            assert proc.stdout is not None and proc.stderr is not None
            stdout_fd, stderr_fd = proc.stdout.fileno(), proc.stderr.fileno()
            os.set_blocking(stdout_fd, False)
            os.set_blocking(stderr_fd, False)

            sel = selectors.DefaultSelector()
            streams: dict[int, dict[str, Any]] = {
                stdout_fd: {"name": "stdout", "buf": bytearray(), "cap": MAX_STDOUT_BYTES, "open": True},
                stderr_fd: {"name": "stderr", "buf": bytearray(), "cap": MAX_STDERR_BYTES, "open": True},
                info_r: {"name": "info", "buf": bytearray(), "cap": MAX_INFO_BYTES, "open": True},
                ctrl_r: {"name": "ctrl", "buf": bytearray(), "cap": MAX_CTRL_BYTES, "open": True},
            }
            for fd in streams:
                sel.register(fd, selectors.EVENT_READ)

            hs_to, interrupted, overflow_stream, sre, premature = select_stream_loop(
                sel, streams, lambda: not (streams[info_r]["open"] or streams[ctrl_r]["open"]),
                min(work_deadline, self.clock() + HANDSHAKE_MAX_SECONDS), interrupted_flag,
                watch_premature=(stdout_fd, stderr_fd), clock=self.clock,
            )
            iso_ok, iso_failures, _ = verify_isolation_evidence(
                host_namespaces=host_ns,
                bwrap_info=try_parse_json_dict(bytes(streams[info_r]["buf"])),
                bootstrap_evidence=try_parse_json_dict(bytes(streams[ctrl_r]["buf"])),
                expected_uid=expected_uid, expected_gid=expected_gid, expected_groups=expected_groups,
                expected_ctrl_fd=expected_ctrl_fd, expected_gate_fd=expected_gate_fd,
                expected_tmpfs_size=self.tmpfs_bytes,
            )
            if premature:
                iso_ok = False
                iso_failures.append("premature_output_before_gate")
            if interrupted_flag["signum"] is not None:
                interrupted = True

            can_go = (
                iso_ok and not interrupted and not hs_to and overflow_stream is None
                and sre is None and (work_deadline - self.clock()) > 0.1
            )
            gate_approved, sre = write_gate_and_close(gate_w, approve=can_go, stream_read_error=sre)
            gate_w = -1
            rec["gate_approved"] = gate_approved

            timed_out = False
            if gate_approved:
                timed_out, intr2, ov2, sre2, _ = select_stream_loop(
                    sel, streams, lambda: not any(s["open"] for s in streams.values()),
                    work_deadline, interrupted_flag, clock=self.clock,
                )
                interrupted = interrupted or intr2
                overflow_stream = overflow_stream or ov2
                sre = sre or sre2
                if not timed_out and not interrupted and overflow_stream is None and sre is None:
                    while proc.poll() is None:
                        if interrupted_flag["signum"] is not None:
                            interrupted = True
                            break
                        if self.clock() >= work_deadline:
                            timed_out = True
                            break
                        time.sleep(0.01)

            normal_done = (
                gate_approved and not timed_out and not interrupted
                and interrupted_flag["signum"] is None and overflow_stream is None and sre is None
            )
            td = finalize_cgroup_and_scratch(
                proc=proc, leaf_dir=leaf_dir, scratch=scratch, sel=sel, streams=streams,
                overall_deadline=overall_deadline, normal_completion=normal_done,
                interrupted_flag=interrupted_flag, stream_read_error=sre, clock=self.clock,
            )
            cleanup_finalized = True
            interrupted = interrupted or td["interrupted"]
            sre = td["stream_read_error"]

            repo_changed = False
            post_git_error = False
            deadline_exceeded = self.clock() > overall_deadline
            if repo is not None and repo_before is not None and not deadline_exceeded:
                rem_post = overall_deadline - self.clock()
                if rem_post <= 0.1:
                    deadline_exceeded = True
                else:
                    try:
                        repo_after = capture_repo_state(repo, timeout=rem_post, clock=self.clock)
                        repo_changed = repo_after != repo_before
                    except CompatibilityError:
                        post_git_error = True

            signal.signal(signal.SIGTERM, old_sigterm)
            signal.signal(signal.SIGINT, old_sigint)
            signals_installed = False
            if interrupted_flag["signum"] is not None:
                interrupted = True

            out_b = bytes(streams[stdout_fd]["buf"])
            err_b = bytes(streams[stderr_fd]["buf"])
            obs_out = sha256_bytes(out_b) if out_b else None
            obs_err = sha256_bytes(err_b) if err_b else None
            if self.clock() > overall_deadline:
                deadline_exceeded = True

            status, reason, accepted, vetoed = decide_compat_outcome(
                expected_stdout_sha256=exp_stdout, observed_stdout_sha256=obs_out,
                stdout_bytes=len(out_b), exit_code=proc.returncode,
                iso_ok=iso_ok, iso_failures=iso_failures, gate_approved=gate_approved,
                launched=launched, leaf_created=leaf_created, scratch_created=True,
                scratch_removed=td["scratch_removed"], emptiness_confirmed=td["emptiness_confirmed"],
                removal_confirmed=td["removal_confirmed"], cleanup_confirmed=td["cleanup_confirmed"],
                completed=True, timed_out=timed_out, handshake_timed_out=hs_to,
                deadline_exceeded=deadline_exceeded, interrupted=interrupted,
                overflow_stream=overflow_stream, stream_read_error=sre,
                pre_kill_pop_unverified=td["pre_kill_pop_unverified"],
                leftover_before_kill=td["leftover_before_kill"],
                post_git_error=post_git_error, repo_changed=repo_changed,
            )
            rec.update(
                status=status, reason=reason, accepted=accepted, restore_vetoed=vetoed,
                isolation_confirmed=iso_ok, scratch_removed=td["scratch_removed"],
                cleanup_confirmed=td["cleanup_confirmed"], removal_confirmed=td["removal_confirmed"],
                timed_out=(timed_out or hs_to or deadline_exceeded), interrupted=interrupted,
                overflow=(overflow_stream is not None), stream_read_error=sre,
                leftover_before_kill=td["leftover_before_kill"],
                pre_kill_pop_unverified=td["pre_kill_pop_unverified"],
                checkout_dirty_during_run=repo_changed, exit_code=proc.returncode,
                stdout_bytes=len(out_b), stderr_bytes=len(err_b),
                observed_stdout_sha256=obs_out, stderr_sha256=obs_err,
            )
            if iso_failures:
                rec["isolation_failures"] = list(iso_failures[:16])
            if not td["cleanup_confirmed"]:
                left_d = leftover_paths_detail(
                    leaf_dir=leaf_dir, leaf_removed=td["leaf_removed"],
                    scratch_path=scratch.path, scratch_removed=td["scratch_removed"],
                )
                if left_d:
                    rec["detail"] = left_d
            return rec
        finally:
            if signals_installed:
                signal.signal(signal.SIGTERM, old_sigterm)
                signal.signal(signal.SIGINT, old_sigint)
            close_sandbox_handles(sel, (info_r, info_w, ctrl_r, ctrl_w, gate_r, gate_w), proc)
            if not cleanup_finalized:
                cleanup_unfinalized(
                    rec=rec, leaf_dir=leaf_dir, leaf_created=leaf_created,
                    scratch=scratch, proc=proc, clock=self.clock,
                )
            rec["elapsed_seconds"] = round(self.clock() - started, 4)
