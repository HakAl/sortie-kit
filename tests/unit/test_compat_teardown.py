"""Pure unit tests for compatibility outcome decisions and runner capability checks."""
from __future__ import annotations

import os
from pathlib import Path
import sys
import threading
import unittest

from sortie_kit import compat_sandbox, compat_spec, compat_teardown
from sortie_kit.compat_spec import CompatibilityError, CompatibilitySpec

HEX_EXP = "a" * 64
HEX_OTHER = "b" * 64
HEX_RT = "c" * 64
HEX_PR = "d" * 64


def _base_outcome_kwargs(**overrides):
    kw = dict(
        expected_stdout_sha256=HEX_EXP,
        observed_stdout_sha256=HEX_EXP,
        stdout_bytes=12,
        exit_code=0,
        iso_ok=True,
        iso_failures=[],
        gate_approved=True,
        launched=True,
        leaf_created=True,
        scratch_created=True,
        scratch_removed=True,
        emptiness_confirmed=True,
        removal_confirmed=True,
        cleanup_confirmed=True,
        completed=True,
        timed_out=False,
        handshake_timed_out=False,
        deadline_exceeded=False,
        interrupted=False,
        overflow_stream=None,
        stream_read_error=None,
        pre_kill_pop_unverified=False,
        leftover_before_kill=False,
        post_git_error=False,
        repo_changed=False,
        pre_launch_reason=None,
    )
    kw.update(overrides)
    return kw


class CompatTeardownTests(unittest.TestCase):
    def test_decide_outcome_pass_and_clean_mismatch(self) -> None:
        self.assertEqual(
            compat_teardown.decide_compat_outcome(**_base_outcome_kwargs()),
            ("pass", "digest_match", True, False),
        )
        self.assertEqual(
            compat_teardown.decide_compat_outcome(**_base_outcome_kwargs(observed_stdout_sha256=HEX_OTHER)),
            ("mismatch", "digest_mismatch", False, False),
        )

    def test_decide_outcome_precedence_and_restore_veto(self) -> None:
        # Pre-launch failure with no launched child and confirmed scratch removal does NOT veto restore.
        st, rsn, acc, veto = compat_teardown.decide_compat_outcome(
            **_base_outcome_kwargs(
                launched=False, leaf_created=False, scratch_created=True, scratch_removed=True,
                iso_ok=False, gate_approved=False, pre_launch_reason="export_failed",
            ),
        )
        self.assertEqual((st, rsn, acc, veto), ("unverified", "export_failed", False, False))

        # Pre-launch failure where scratch removal failed MUST veto restore.
        st, rsn, acc, veto = compat_teardown.decide_compat_outcome(
            **_base_outcome_kwargs(
                launched=False, leaf_created=False, scratch_created=True, scratch_removed=False,
                iso_ok=False, gate_approved=False, pre_launch_reason="export_failed",
            ),
        )
        self.assertEqual((st, rsn, acc, veto), ("unverified", "export_failed", False, True))

        # Interrupted beats everything and vetoes restore.
        self.assertEqual(
            compat_teardown.decide_compat_outcome(**_base_outcome_kwargs(interrupted=True, timed_out=True)),
            ("unverified", "interrupted", False, True),
        )
        # Handshake timeout, wall timeout, stream read error, overflow.
        self.assertEqual(
            compat_teardown.decide_compat_outcome(**_base_outcome_kwargs(handshake_timed_out=True))[0:2],
            ("unverified", "handshake_timeout"),
        )
        self.assertEqual(
            compat_teardown.decide_compat_outcome(**_base_outcome_kwargs(timed_out=True))[0:2],
            ("unverified", "timeout"),
        )
        self.assertEqual(
            compat_teardown.decide_compat_outcome(**_base_outcome_kwargs(stream_read_error="stdout:5"))[0:2],
            ("unverified", "stream_read_error:stdout:5"),
        )
        self.assertEqual(
            compat_teardown.decide_compat_outcome(**_base_outcome_kwargs(overflow_stream="stdout"))[0:2],
            ("unverified", "output_overflow:stdout"),
        )
        # Unconfirmed cleanup vs unconfirmed removal both veto restore.
        self.assertEqual(
            compat_teardown.decide_compat_outcome(**_base_outcome_kwargs(cleanup_confirmed=False, emptiness_confirmed=False)),
            ("unverified", "cleanup_unconfirmed", False, True),
        )
        self.assertEqual(
            compat_teardown.decide_compat_outcome(**_base_outcome_kwargs(cleanup_confirmed=False, emptiness_confirmed=True, removal_confirmed=False)),
            ("unverified", "removal_unconfirmed", False, True),
        )
        # Pre-kill population unverified vetoes restore; confirmed leftover does NOT veto restore if cleanup confirmed.
        self.assertEqual(
            compat_teardown.decide_compat_outcome(**_base_outcome_kwargs(pre_kill_pop_unverified=True)),
            ("unverified", "pre_kill_population_unverified", False, True),
        )
        self.assertEqual(
            compat_teardown.decide_compat_outcome(**_base_outcome_kwargs(leftover_before_kill=True)),
            ("unverified", "leftover_process_detected", False, False),
        )
        # Isolation evidence missing vs containment failed.
        self.assertEqual(
            compat_teardown.decide_compat_outcome(**_base_outcome_kwargs(iso_ok=False, iso_failures=["missing_bwrap_info"]))[0:2],
            ("unverified", "isolation_evidence_missing"),
        )
        self.assertEqual(
            compat_teardown.decide_compat_outcome(**_base_outcome_kwargs(iso_ok=False, iso_failures=["namespace_not_isolated:net"]))[0:2],
            ("unverified", "containment_failed"),
        )
        # Overall deadline exceeded, post git error, repo changed, nonzero exit, empty output.
        for kw, exp_reason in (
            ({"deadline_exceeded": True}, "overall_deadline_exceeded"),
            ({"post_git_error": True}, "post_git_state_unverified"),
            ({"repo_changed": True}, "checkout_dirty_during_run"),
            ({"exit_code": 2}, "nonzero_exit:2"),
            ({"stdout_bytes": 0, "observed_stdout_sha256": None}, "empty_output"),
        ):
            st, rsn, acc, veto = compat_teardown.decide_compat_outcome(**_base_outcome_kwargs(**kw))
            self.assertEqual((st, rsn, acc, veto), ("unverified", exp_reason, False, False))

    def test_linux_runner_static_capability_and_main_thread_refusals(self) -> None:
        spec = CompatibilitySpec(
            probe_path="/ext/probe.py",
            probe_sha256=HEX_PR,
            probe_bytes=b"print('ok')\n",
            expected_stdout_sha256=HEX_EXP,
            runtime_sha256=HEX_RT,
        )
        # Non-Linux platform refuses dry_run and preflight cleanly without restore veto.
        runner_mac = compat_sandbox.LinuxBwrapCompatRunner(platform="darwin")
        with self.assertRaises(CompatibilityError) as ctx:
            runner_mac.dry_run(spec)
        self.assertEqual(ctx.exception.reason, "unsupported_platform")
        pf = runner_mac.preflight(spec, run_id="run-1")
        self.assertEqual(pf["status"], "unverified")
        self.assertEqual(pf["reason"], "unsupported_platform")
        self.assertFalse(pf["launched"])
        self.assertFalse(pf["restore_vetoed"])
        self.assertIn("stream_read_error", pf)

        # Linux with missing bwrap refuses sandbox_unavailable.
        runner_nobwrap = compat_sandbox.LinuxBwrapCompatRunner(platform="linux", bwrap_bin="/nonexistent/bwrap")
        with self.assertRaises(CompatibilityError) as ctx_bw:
            runner_nobwrap.dry_run(spec)
        self.assertEqual(ctx_bw.exception.reason, "sandbox_unavailable")

        # Linux with existing executable (use current python binary) but missing cgroup refuses cgroup_unavailable.
        runner_nocg = compat_sandbox.LinuxBwrapCompatRunner(
            platform="linux", bwrap_bin=os.path.realpath(sys.executable), cgroup_jobs_dir="/nonexistent/cgroup",
        )
        with self.assertRaises(CompatibilityError) as ctx_cg:
            runner_nocg.dry_run(spec)
        self.assertEqual(ctx_cg.exception.reason, "cgroup_unavailable")

        # Off-main-thread check returns clean not_main_thread refusal (never crashes with ValueError).
        root = Path(os.getcwd()) / ".scratch" / "unit-compat-teardown"
        root.mkdir(parents=True, exist_ok=True)
        base = root / f"rt-{os.getpid()}"
        if base.exists():
            import shutil
            for p in sorted(base.rglob("*"), reverse=True):
                if not p.is_symlink():
                    os.chmod(p, 0o755 if p.is_dir() else 0o644)
            shutil.rmtree(base)
        try:
            staging = base / "stage"
            (staging / "trusted").mkdir(parents=True)
            (staging / "usr" / "bin").mkdir(parents=True)
            (staging / "trusted" / "bootstrap.py").write_bytes(b"pass\n")
            (staging / "usr" / "bin" / "python3").write_bytes(b"ELF-stub")
            from sortie_kit import compat_runtime
            for p in sorted(staging.rglob("*"), reverse=True):
                os.chmod(p, 0o555 if p.is_dir() else 0o444)
            os.chmod(staging, 0o555)
            pin = compat_runtime.compute_rootfs_digest(staging, require_readonly=True, require_root_owner=False)["runtime_sha256"]
            os.chmod(staging, 0o755)
            pin_dir = base / pin
            pin_dir.mkdir()
            staging.rename(pin_dir / "rootfs")
            os.chmod(pin_dir / "rootfs", 0o555)
            os.chmod(pin_dir, 0o555)
            cg = base / "jobs"
            cg.mkdir()
            (cg / "cgroup.subtree_control").write_text("pids memory\n", encoding="utf-8")
            (cg / "cgroup.procs").write_text("", encoding="utf-8")
            spec_rt = CompatibilitySpec(
                probe_path="/ext/probe.py", probe_sha256=HEX_PR, probe_bytes=b"print('ok')\n",
                expected_stdout_sha256=HEX_EXP, runtime_sha256=pin,
            )
            runner_ok = compat_sandbox.LinuxBwrapCompatRunner(
                platform="linux",
                bwrap_bin=os.path.realpath(sys.executable),
                cgroup_jobs_dir=str(cg),
                base_dir=str(base),
                require_root_owner=False,
                check_mountinfo=False,
            )
            dr = runner_ok.dry_run(spec_rt)
            self.assertTrue(dr["valid"])
            self.assertEqual(dr["live_isolation"], "untested")

            out: list[dict] = []

            def _worker() -> None:
                out.append(runner_ok.preflight(spec_rt, run_id="run-bg"))

            t = threading.Thread(target=_worker)
            t.start()
            t.join(5.0)
            self.assertEqual(len(out), 1)
            self.assertEqual(out[0]["status"], "unverified")
            self.assertEqual(out[0]["reason"], "not_main_thread")
            self.assertFalse(out[0]["restore_vetoed"])
            validated = compat_spec.validate_compatibility_result(
                out[0], spec=spec_rt, run_id="run-bg", round_num=-1, expected_commit=None, inert_control=True,
            )
            self.assertEqual(validated["reason"], "not_main_thread")
            self.assertFalse(validated["restore_vetoed"])

            # M2: Popen raising SubprocessError is caught cleanly as launch_failed (with scratch & leaf cleaned up).
            from unittest import mock
            scr_root = base / "scr"
            scr_root.mkdir(mode=0o700)
            os.chmod(scr_root, 0o700)
            runner_sub = compat_sandbox.LinuxBwrapCompatRunner(
                platform="linux", bwrap_bin=os.path.realpath(sys.executable),
                cgroup_jobs_dir=str(cg), base_dir=str(base), scratch_root=scr_root,
                require_root_owner=False, check_mountinfo=False,
            )
            with mock.patch.object(compat_sandbox, "read_host_namespaces", return_value={k: f"{k}:[1]" for k in ("user", "pid", "net", "ipc", "uts", "mnt")}):
                with mock.patch.object(compat_sandbox.subprocess, "Popen", side_effect=compat_sandbox.subprocess.SubprocessError("preexec failed")):
                    res_sub = runner_sub.preflight(spec_rt, run_id="run-suberr")
            self.assertEqual(res_sub["status"], "unverified")
            self.assertEqual(res_sub["reason"], "launch_failed")
            self.assertFalse(res_sub["launched"])
            self.assertTrue(res_sub["scratch_removed"])
            # On regular filesystem leaf_dir contains written pids.max/memory.max so rmdir fails -> fail-closed veto!
            self.assertTrue(res_sub["leaf_created"])
            self.assertTrue(res_sub["restore_vetoed"])

            # Minor 3 (R2): signal arriving right before pre-launch budget check returns interrupted (never ordinary timeout!).
            import signal as _sig
            sent = [False]
            orig_sigint = _sig.getsignal(_sig.SIGINT)
            _sig.signal(_sig.SIGINT, _sig.default_int_handler)
            try:
                def _clock_with_late_sig() -> float:
                    if not sent[0] and _sig.getsignal(_sig.SIGINT) is not _sig.default_int_handler:
                        sent[0] = True
                        os.kill(os.getpid(), _sig.SIGINT)
                        return 9999.0  # also expired budget; interrupted MUST win!
                    return 10.0

                runner_sig = compat_sandbox.LinuxBwrapCompatRunner(
                    platform="linux", bwrap_bin=os.path.realpath(sys.executable),
                    cgroup_jobs_dir=str(cg), base_dir=str(base), scratch_root=scr_root,
                    require_root_owner=False, check_mountinfo=False, clock=_clock_with_late_sig,
                )
                with mock.patch.object(compat_sandbox, "read_host_namespaces", return_value={k: f"{k}:[1]" for k in ("user", "pid", "net", "ipc", "uts", "mnt")}):
                    res_sig = runner_sig.preflight(spec_rt, run_id="run-presig", deadline=30.0)
            finally:
                _sig.signal(_sig.SIGINT, orig_sigint)
            self.assertEqual(res_sig["status"], "unverified")
            self.assertEqual(res_sig["reason"], "interrupted")
            self.assertTrue(res_sig["interrupted"])
            self.assertTrue(res_sig["restore_vetoed"])
        finally:
            if base.exists():
                import shutil
                for p in sorted(base.rglob("*"), reverse=True):
                    if not p.is_symlink():
                        os.chmod(p, 0o755 if p.is_dir() else 0o644)
                shutil.rmtree(base, ignore_errors=True)

    def test_select_stream_loop_and_finalize_cgroup_and_scratch_direct(self) -> None:
        import selectors
        from sortie_kit import compat_isolation

        # 1. select_stream_loop reads bounded data and detects overflow cleanly using os.pipe().
        r_fd, w_fd = os.pipe()
        os.set_blocking(r_fd, False)
        sel = selectors.DefaultSelector()
        try:
            streams = {r_fd: {"name": "stdout", "buf": bytearray(), "cap": 8, "open": True}}
            sel.register(r_fd, selectors.EVENT_READ)
            os.write(w_fd, b"hello")
            os.close(w_fd)
            w_fd = -1
            to, intr, ov, sre, prem = compat_teardown.select_stream_loop(
                sel, streams, lambda: not streams[r_fd]["open"], 100.0, {"signum": None}, clock=lambda: 10.0,
            )
            self.assertEqual((to, intr, ov, sre, prem), (False, False, None, None, False))
            self.assertEqual(bytes(streams[r_fd]["buf"]), b"hello")
        finally:
            sel.close()
            os.close(r_fd)
            if w_fd >= 0:
                os.close(w_fd)

        # 2. finalize_cgroup_and_scratch confirms populated==0, removes leaf + TempDir, and reports cleanup_confirmed=True.
        root = Path(os.getcwd()) / ".scratch" / "unit-compat-teardown-fin"
        root.mkdir(parents=True, exist_ok=True)
        work = root / f"fin-{os.getpid()}"
        if work.exists():
            import shutil
            shutil.rmtree(work)
        work.mkdir(mode=0o700)
        os.chmod(work, 0o700)
        try:
            from unittest import mock
            leaf = work / "leaf"
            leaf.mkdir()
            os.chmod(leaf, 0o555)
            scratch = compat_isolation.make_compat_scratch(None, work)

            class _FakeProc:
                def wait(self, timeout=None):
                    return 0

                def poll(self):
                    return 0

                def kill(self):
                    return None

            sel2 = selectors.DefaultSelector()
            try:
                # Simulate cgroupfs where populated==0 and rmdir removes the empty leaf directory.
                with mock.patch.object(compat_teardown, "parse_cgroup_populated", return_value=0):
                    td = compat_teardown.finalize_cgroup_and_scratch(
                        proc=_FakeProc(), leaf_dir=leaf, scratch=scratch, sel=sel2, streams={},
                        overall_deadline=100.0, normal_completion=True, interrupted_flag={"signum": None},
                        stream_read_error=None, clock=lambda: 10.0, sleep=lambda _s: None,
                    )
            finally:
                sel2.close()
            self.assertTrue(td["cleanup_confirmed"])
            self.assertTrue(td["removal_confirmed"])
            self.assertTrue(td["leaf_removed"])
            self.assertTrue(td["scratch_removed"])
            self.assertFalse(leaf.exists())
            self.assertFalse(Path(scratch.path).exists())

            # 3. Failed teardown (populated stays 1) retains scratch & leaf and reports cleanup_confirmed=False!
            leaf_stuck = work / "leaf_stuck"
            leaf_stuck.mkdir()
            os.chmod(leaf_stuck, 0o555)
            scratch_stuck = compat_isolation.make_compat_scratch(None, work)
            now_s = [10.0]

            def _adv_clock() -> float:
                now_s[0] += 0.6
                return now_s[0]

            sel3 = selectors.DefaultSelector()
            try:
                with mock.patch.object(compat_teardown, "parse_cgroup_populated", return_value=1):
                    td_fail = compat_teardown.finalize_cgroup_and_scratch(
                        proc=_FakeProc(), leaf_dir=leaf_stuck, scratch=scratch_stuck, sel=sel3, streams={},
                        overall_deadline=11.0, normal_completion=True, interrupted_flag={"signum": None},
                        stream_read_error=None, clock=_adv_clock, sleep=lambda _s: None,
                    )
            finally:
                sel3.close()
            self.assertFalse(td_fail["emptiness_confirmed"])
            self.assertFalse(td_fail["cleanup_confirmed"])
            self.assertFalse(td_fail["scratch_removed"])
            self.assertTrue(Path(scratch_stuck.path).exists())
            self.assertTrue(scratch_stuck.remove())
        finally:
            import shutil
            shutil.rmtree(work, ignore_errors=True)
