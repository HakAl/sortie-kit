"""Pure unit tests for Wave 2b Part 3b: compat_runtime, compat_spec, and compat_isolation."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import shutil
import tempfile
import unittest

from sortie_kit import compat_isolation, compat_runtime, compat_spec

ROOT = Path(__file__).resolve().parents[2]
SCRATCH = ROOT / ".scratch" / "unit-compat-runtime"
HEX_A = "a" * 64
HEX_B = "b" * 64
HEX_C = "c" * 64
C1 = "1" * 40


def _valid_raw_result(
    spec: compat_spec.CompatibilitySpec,
    *,
    status: str = "pass",
    observed: str | None = None,
    run_id: str = "r1",
    round_num: int = 0,
    commit: str | None = C1,
    inert_control: bool = False,
) -> dict:
    exp_out = compat_spec.INERT_CONTROL_EXPECTED_STDOUT_SHA256 if inert_control else spec.expected_stdout_sha256
    exp_probe = compat_spec.INERT_CONTROL_PROBE_SHA256 if inert_control else spec.probe_sha256
    obs = exp_out if (observed is None and status == "pass") else (observed or HEX_C)
    return {
        "completed": True,
        "run_id": run_id,
        "round": round_num,
        "commit": commit,
        "inert_control": inert_control,
        "runtime_sha256": spec.runtime_sha256,
        "probe_sha256": exp_probe,
        "expected_stdout_sha256": exp_out,
        "status": status,
        "reason": "digest_match" if status == "pass" else "digest_mismatch",
        "accepted": status == "pass",
        "launched": True,
        "leaf_created": True,
        "scratch_created": True,
        "scratch_removed": True,
        "isolation_confirmed": True,
        "gate_approved": True,
        "cleanup_confirmed": True,
        "removal_confirmed": True,
        "restore_vetoed": False,
        "timed_out": False,
        "interrupted": False,
        "overflow": False,
        "stream_read_error": None,
        "leftover_before_kill": False,
        "pre_kill_pop_unverified": False,
        "checkout_dirty_during_run": False,
        "exit_code": 0,
        "stdout_bytes": 42,
        "stderr_bytes": 0,
        "observed_stdout_sha256": obs,
        "stderr_sha256": None,
        "elapsed_seconds": 0.12,
        "runtime_identity": {"runtime_sha256": spec.runtime_sha256, "st_dev": 10, "st_ino": 20, "mount_id": 80},
        "raw_stdout": "MUST NOT APPEAR IN ALLOWLISTED RESULT",
    }


class CompatRuntimeAndSpecTests(unittest.TestCase):
    def setUp(self) -> None:
        SCRATCH.mkdir(parents=True, exist_ok=True)
        self.root = Path(tempfile.mkdtemp(dir=SCRATCH))
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.probe = self.root / "probe.py"
        self.probe.write_bytes(b"print('ok')\n")
        self.probe_sha = hashlib.sha256(self.probe.read_bytes()).hexdigest()

    def tearDown(self) -> None:
        # Ensure read-only test rootfs dirs can be cleaned up.
        for p in sorted(self.root.rglob("*"), reverse=True):
            try:
                if not p.is_symlink():
                    os.chmod(p, 0o700 if p.is_dir() else 0o600)
            except OSError:
                pass
        shutil.rmtree(self.root, ignore_errors=True)

    def test_runtime_v2_digest_verification_and_failure_modes(self) -> None:
        base = self.root / "opt_compat"
        base.mkdir()
        staging = self.root / "stage_rootfs"
        (staging / "usr" / "bin").mkdir(parents=True)
        (staging / "trusted").mkdir(parents=True)
        (staging / "usr" / "bin" / "python3").write_bytes(b"ELF-stub")
        (staging / "trusted" / "bootstrap.py").write_bytes(b"print('boot')\n")
        os.symlink("python3", staging / "usr" / "bin" / "py")
        for p in sorted(staging.rglob("*"), reverse=True):
            if not p.is_symlink():
                os.chmod(p, 0o555 if p.is_dir() else 0o444)
        os.chmod(staging, 0o555)

        dinfo = compat_runtime.compute_rootfs_digest(staging, require_readonly=True, require_root_owner=False)
        pin = dinfo["runtime_sha256"]
        self.assertEqual(dinfo["digest_version"], "SORTIE-COMPAT-ROOTFS-V2")
        self.assertEqual(dinfo["file_count"], 2)
        self.assertEqual(dinfo["link_count"], 1)

        pin_dir = base / pin
        pin_dir.mkdir()
        final_rootfs = pin_dir / "rootfs"
        os.chmod(staging, 0o755)
        shutil.move(str(staging), str(final_rootfs))
        os.chmod(final_rootfs, 0o555)
        os.chmod(pin_dir, 0o555)

        ident = compat_runtime.verify_runtime_installation(
            pin, base_dir=str(base), require_root_owner=False, require_readonly=True, check_mountinfo=False,
        )
        self.assertEqual(ident["runtime_sha256"], pin)
        # Re-verifying with matching expected_identity passes; changed st_ino fails!
        compat_runtime.verify_runtime_installation(
            pin, base_dir=str(base), require_root_owner=False, require_readonly=True, check_mountinfo=False,
            expected_identity=ident,
        )
        with self.assertRaises(compat_runtime.RuntimePinError) as ctx_id:
            compat_runtime.verify_runtime_installation(
                pin, base_dir=str(base), require_root_owner=False, require_readonly=True, check_mountinfo=False,
                expected_identity={**ident, "st_ino": ident["st_ino"] + 1},
            )
        self.assertEqual(ctx_id.exception.reason, "runtime_identity_changed")

        # Expired deadline fails closed!
        with self.assertRaises(compat_runtime.RuntimePinError) as ctx_dl:
            compat_runtime.verify_runtime_installation(
                pin, base_dir=str(base), require_root_owner=False, require_readonly=True, check_mountinfo=False,
                deadline=10.0, clock=lambda: 10.5,
            )
        self.assertEqual(ctx_dl.exception.reason, "runtime_digest_timeout")

        # Mountinfo descendant submount rejection!
        mi = (
            f"10 1 8:1 / / rw,relatime - ext4 /dev/sda1 rw\n"
            f"20 10 8:2 / {pin_dir}/rootfs/trusted rw,relatime - tmpfs tmpfs rw\n"
        )
        mi_file = self.root / "mountinfo"
        mi_file.write_text(mi, encoding="utf-8")
        with self.assertRaises(compat_runtime.RuntimePinError) as ctx_dm:
            compat_runtime.verify_runtime_installation(
                pin, base_dir=str(base), require_root_owner=False, require_readonly=True,
                check_mountinfo=True, mountinfo_path=str(mi_file),
            )
        self.assertEqual(ctx_dm.exception.reason, "runtime_descendant_mount")

        # Forbidden shell detection!
        sh_root = self.root / "shell_rootfs"
        (sh_root / "bin").mkdir(parents=True)
        (sh_root / "bin" / "sh").write_bytes(b"nope")
        os.chmod(sh_root / "bin" / "sh", 0o444)
        os.chmod(sh_root / "bin", 0o555)
        os.chmod(sh_root, 0o555)
        with self.assertRaises(compat_runtime.RuntimePinError) as ctx_sh:
            compat_runtime.compute_rootfs_digest(sh_root, require_readonly=True, require_root_owner=False)
        self.assertEqual(ctx_sh.exception.reason, "runtime_contains_shell")

    def test_load_compatibility_spec_read_once_toctou_and_rejections(self) -> None:
        raw_obj = {
            "probe_path": str(self.probe),
            "probe_sha256": self.probe_sha,
            "expected_stdout_sha256": HEX_A,
            "runtime_sha256": HEX_B,
        }
        spec = compat_spec.load_compatibility_spec(raw_obj, repo_root=self.repo)
        self.assertEqual(spec.probe_bytes, b"print('ok')\n")
        self.assertNotIn("print('ok')", repr(spec))  # probe_bytes has repr=False
        self.assertNotIn("probe_bytes", spec.to_report_dict())

        # TOCTOU: mutating disk file does NOT change retained in-memory bytes; fresh load fails!
        self.probe.write_bytes(b"print('tampered')\n")
        self.assertEqual(spec.probe_bytes, b"print('ok')\n")
        with self.assertRaises(compat_spec.CompatibilityError) as ctx_pin:
            compat_spec.load_compatibility_spec(raw_obj, repo_root=self.repo)
        self.assertEqual(ctx_pin.exception.reason, "probe_pin_mismatch")
        self.probe.write_bytes(b"print('ok')\n")

        # Reject --reviewer-reads, extra/missing keys, in-repo probe, symlink probe, FIFO probe!
        with self.assertRaises(compat_spec.CompatibilityError) as ctx_rr:
            compat_spec.load_compatibility_spec(raw_obj, repo_root=self.repo, reviewer_reads=True)
        self.assertEqual(ctx_rr.exception.reason, "incompatible_reviewer_reads")

        with self.assertRaises(compat_spec.CompatibilityError):
            compat_spec.load_compatibility_spec({**raw_obj, "extra": 1}, repo_root=self.repo)

        in_repo = self.repo / "p.py"
        in_repo.write_bytes(b"print('ok')\n")
        with self.assertRaises(compat_spec.CompatibilityError) as ctx_in:
            compat_spec.load_compatibility_spec({**raw_obj, "probe_path": str(in_repo)}, repo_root=self.repo)
        self.assertEqual(ctx_in.exception.reason, "probe_inside_repo")

        sym = self.root / "sym_probe.py"
        os.symlink(str(self.probe), sym)
        with self.assertRaises(compat_spec.CompatibilityError):
            compat_spec.load_compatibility_spec({**raw_obj, "probe_path": str(sym)}, repo_root=self.repo)

        fifo = self.root / "fifo_probe.py"
        os.mkfifo(fifo)
        with self.assertRaises(compat_spec.CompatibilityError) as ctx_fifo:
            compat_spec.load_compatibility_spec({**raw_obj, "probe_path": str(fifo)}, repo_root=self.repo)
        self.assertEqual(ctx_fifo.exception.reason, "probe_not_regular")

        # Preloaded verification rejects tampered in-memory bytes and reviewer_reads.
        compat_spec.verify_preloaded_compatibility(spec, reviewer_reads=False)
        bad_pre = compat_spec.CompatibilitySpec(str(self.probe), self.probe_sha, b"wrong", HEX_A, HEX_B)
        with self.assertRaises(compat_spec.CompatibilityError):
            compat_spec.verify_preloaded_compatibility(bad_pre)

    def test_validate_compatibility_result_allowlist_mismatch_invariants_and_stream_read_error(self) -> None:
        spec = compat_spec.CompatibilitySpec(str(self.probe), self.probe_sha, b"print('ok')\n", HEX_A, HEX_B)
        exp_id = {"runtime_sha256": HEX_B, "st_dev": 10, "st_ino": 20, "mount": {"mount_id": 80}}

        # 1. Valid pass and valid mismatch both strip raw_stdout and preserve explicit stream_read_error!
        v_pass = compat_spec.validate_compatibility_result(
            _valid_raw_result(spec, status="pass"),
            spec=spec, run_id="r1", round_num=0, expected_commit=C1, expected_runtime_identity=exp_id,
        )
        self.assertEqual(v_pass["status"], "pass")
        self.assertTrue(v_pass["accepted"])
        self.assertIn("stream_read_error", v_pass)
        self.assertIsNone(v_pass["stream_read_error"])
        self.assertNotIn("raw_stdout", v_pass)

        v_mis = compat_spec.validate_compatibility_result(
            _valid_raw_result(spec, status="mismatch", observed=HEX_C),
            spec=spec, run_id="r1", round_num=0, expected_commit=C1, expected_runtime_identity=exp_id,
        )
        self.assertEqual(v_mis["status"], "mismatch")
        self.assertFalse(v_mis["accepted"])
        self.assertFalse(v_mis["restore_vetoed"])

        # 2. Missing explicit 'stream_read_error' key -> unverified!
        no_sre = _valid_raw_result(spec, status="pass")
        del no_sre["stream_read_error"]
        v_nosre = compat_spec.validate_compatibility_result(
            no_sre, spec=spec, run_id="r1", round_num=0, expected_commit=C1,
        )
        self.assertEqual(v_nosre["status"], "unverified")
        self.assertEqual(v_nosre["reason"], "missing_stream_read_error_field")

        # 3. Mismatch combined with ANY failed operational invariant or binding mismatch -> downgraded to unverified!
        bad_overrides = [
            {"timed_out": True},
            {"exit_code": 1},
            {"isolation_confirmed": False},
            {"gate_approved": False},
            {"cleanup_confirmed": False},
            {"removal_confirmed": False},
            {"overflow": True},
            {"stream_read_error": "stdout:5"},
            {"leftover_before_kill": True},
            {"pre_kill_pop_unverified": True},
            {"checkout_dirty_during_run": True},
            {"restore_vetoed": True},
            {"launched": False},
            {"leaf_created": False},
            {"scratch_removed": False},
            {"completed": False},
            {"stdout_bytes": 0},
            {"commit": "2" * 40},
            {"round": 1},
            {"run_id": "other"},
            {"probe_sha256": HEX_C},
            {"runtime_sha256": HEX_C},
            {"expected_stdout_sha256": HEX_C},
            {"runtime_identity": {"st_dev": 10, "st_ino": 999, "mount_id": 80}},
            {"observed_stdout_sha256": HEX_A},  # matches expected despite status="mismatch"
        ]
        for ov in bad_overrides:
            with self.subTest(override=ov):
                raw = _valid_raw_result(spec, status="mismatch", observed=HEX_C)
                raw.update(ov)
                res = compat_spec.validate_compatibility_result(
                    raw, spec=spec, run_id="r1", round_num=0, expected_commit=C1, expected_runtime_identity=exp_id,
                )
                self.assertEqual(res["status"], "unverified")
                self.assertFalse(res["accepted"])

        # 4. Unknown status rejected!
        bad_st = _valid_raw_result(spec, status="pass")
        bad_st["status"] = "bogus"
        self.assertEqual(
            compat_spec.validate_compatibility_result(bad_st, spec=spec, run_id="r1", round_num=0, expected_commit=C1)["status"],
            "unverified",
        )

    def test_verify_isolation_evidence_and_cgroup_discovery(self) -> None:
        host_ns = {ns: f"{ns}:[{100 + i}]" for i, ns in enumerate(("user", "pid", "net", "ipc", "uts", "mnt"))}
        bwrap_info = {
            "child-pid": 1234,
            "mnt-namespace": 205, "net-namespace": 202, "pid-namespace": 201,
            "ipc-namespace": 203, "uts-namespace": 204, "user-namespace": 200,
        }
        boot = {
            "schema": compat_isolation.BOOTSTRAP_PROTOCOL,
            "uid": 1001, "euid": 1001, "gid": 1001, "egid": 1001, "groups": [],
            "namespaces": {ns: f"{ns}:[{200 + i}]" for i, ns in enumerate(("user", "pid", "net", "ipc", "uts", "mnt"))},
            "pid": 2,
            "status": {"CapEff": "0000000000000000", "CapPrm": "0000000000000000", "CapInh": "0000000000000000", "CapAmb": "0000000000000000"},
            "network": {"interfaces": ["lo"], "route_count": 0},
            "mounts": [
                *[{"mount_point": mp, "mount_options": ["ro", "nosuid"], "fs_type": "ext4", "super_options": []} for mp in compat_isolation.REQUIRED_RO_MOUNTS],
                {"mount_point": "/tmp", "mount_options": ["rw"], "fs_type": "tmpfs", "super_options": ["size=16384k"]},
            ],
            "ro_probes": {
                k: {"refused": True, "errno_name": "EROFS" if k.endswith("_create") else "EACCES"}
                for k in compat_isolation.REQUIRED_RO_PROBES
            },
            "tmp_writable": True,
            "path_presence": {p: False for p in compat_isolation.REQUIRED_ABSENT_PATHS},
            "stdin_devnull": True,
            "environ": dict(compat_isolation.ALLOWED_SANDBOX_ENV),
            "control_fd": 5, "gate_fd": 6, "open_fds": [0, 1, 2, 5, 6],
        }
        ok, fails, _ = compat_isolation.verify_isolation_evidence(
            host_namespaces=host_ns, bwrap_info=bwrap_info, bootstrap_evidence=boot,
            expected_uid=1001, expected_gid=1001, expected_groups=[], expected_ctrl_fd=5, expected_gate_fd=6,
        )
        self.assertTrue(ok, fails)

        # Shared net namespace fails closed!
        bad_boot = {**boot, "namespaces": {**boot["namespaces"], "net": host_ns["net"]}}
        ok2, fails2, _ = compat_isolation.verify_isolation_evidence(
            host_namespaces=host_ns, bwrap_info=bwrap_info, bootstrap_evidence=bad_boot,
            expected_uid=1001, expected_gid=1001, expected_groups=[], expected_ctrl_fd=5, expected_gate_fd=6,
        )
        self.assertFalse(ok2)
        self.assertIn("namespace_not_isolated:net", fails2)

        # cgroup discovery derives <parent>/jobs from 0::<parent>/ctrl and checks pids + memory!
        cg_root = self.root / "sys_cg"
        jobs = cg_root / "sortie-compat-w1" / "jobs"
        jobs.mkdir(parents=True)
        (jobs / "cgroup.subtree_control").write_text("memory pids\n", encoding="utf-8")
        (jobs / "cgroup.procs").write_text("", encoding="utf-8")
        proc_cg = self.root / "proc_cgroup"
        proc_cg.write_text("0::/sortie-compat-w1/ctrl\n", encoding="utf-8")
        self.assertEqual(compat_isolation.discover_cgroup_jobs_dir(str(proc_cg), str(cg_root)), str(jobs))

        # Missing pids controller or non-ctrl cgroup returns None.
        (jobs / "cgroup.subtree_control").write_text("memory\n", encoding="utf-8")
        self.assertIsNone(compat_isolation.discover_cgroup_jobs_dir(str(proc_cg), str(cg_root)))
        self.assertEqual(compat_spec.INERT_CONTROL_PROBE_SHA256, "cbd6ba9b1f4e2519353aae81021c14105c7f979131988cbfd57dba20fbf8bb2d")

    def test_r1_fixes_flat_runtime_identity_strict_bools_masking_and_scratch_root(self) -> None:
        # M1: flat runtime_identity emitted by preflight/validator matches verify_runtime_installation with check_mountinfo=True.
        base = self.root / "rt_m1"
        base.mkdir()
        staging = self.root / "stage_m1"
        (staging / "usr" / "bin").mkdir(parents=True)
        (staging / "trusted").mkdir(parents=True)
        (staging / "usr" / "bin" / "python3").write_bytes(b"ELF")
        (staging / "trusted" / "bootstrap.py").write_bytes(b"pass\n")
        for p in sorted(staging.rglob("*"), reverse=True):
            os.chmod(p, 0o555 if p.is_dir() else 0o444)
        os.chmod(staging, 0o555)
        pin = compat_runtime.compute_rootfs_digest(staging, require_readonly=True, require_root_owner=False)["runtime_sha256"]
        os.chmod(staging, 0o755)
        pin_dir = base / pin
        pin_dir.mkdir()
        final_rt = pin_dir / "rootfs"
        shutil.move(str(staging), str(final_rt))
        os.chmod(final_rt, 0o555)
        os.chmod(pin_dir, 0o555)

        real_rt = os.path.realpath(str(final_rt))
        mi_ok_p = self.root / "mountinfo_ok"
        mi_ok_p.write_text(
            f"10 1 8:1 / / rw,relatime - ext4 /dev/sda1 rw\n80 10 8:1 / {real_rt} ro,nosuid - ext4 /dev/sda1 ro\n",
            encoding="utf-8",
        )
        ident_pf = compat_runtime.verify_runtime_installation(
            pin, base_dir=str(base), require_root_owner=False, require_readonly=True,
            check_mountinfo=True, mountinfo_path=str(mi_ok_p),
        )
        # Flat handoff shape produced by compat_sandbox.py and preserved by validate_compatibility_result.
        flat_id = {
            "rootfs_path": ident_pf["rootfs_path"],
            "runtime_sha256": ident_pf["runtime_sha256"],
            "st_dev": ident_pf["st_dev"],
            "st_ino": ident_pf["st_ino"],
            "mount_id": ident_pf["mount"]["mount_id"],
        }
        compat_runtime.verify_runtime_installation(
            pin, base_dir=str(base), require_root_owner=False, require_readonly=True,
            check_mountinfo=True, mountinfo_path=str(mi_ok_p), expected_identity=flat_id,
        )
        # Changed mount_id fails closed!
        mi_chg_p = self.root / "mountinfo_changed"
        mi_chg_p.write_text(
            f"10 1 8:1 / / rw,relatime - ext4 /dev/sda1 rw\n81 10 8:1 / {real_rt} ro,nosuid - ext4 /dev/sda1 ro\n",
            encoding="utf-8",
        )
        with self.assertRaises(compat_runtime.RuntimePinError) as ctx_mid:
            compat_runtime.verify_runtime_installation(
                pin, base_dir=str(base), require_root_owner=False, require_readonly=True,
                check_mountinfo=True, mountinfo_path=str(mi_chg_p), expected_identity=flat_id,
            )
        self.assertEqual(ctx_mid.exception.reason, "runtime_identity_changed")

        # Minor 2 & 3 & 7: strict booleans (missing completed, non-bool timed_out=1 / interrupted='yes'),
        # sanitized runtime_identity (rejecting unmasked/malformed values), and bounded masked isolation_failures.
        exp_hex = "a" * 64
        commit_a = "1" * 40
        probe = self.root / "probe_r1.py"
        probe.write_bytes(b"print('ok')\n")
        spec = compat_spec.load_compatibility_spec(
            {
                "probe_path": str(probe),
                "probe_sha256": compat_spec.sha256_bytes(b"print('ok')\n"),
                "expected_stdout_sha256": exp_hex,
                "runtime_sha256": pin,
            },
            repo_root=self.repo,
        )
        good_raw = {
            "started": True, "completed": True, "run_id": "r1", "round": 0, "commit": commit_a,
            "inert_control": False, "runtime_sha256": pin, "probe_sha256": spec.probe_sha256,
            "expected_stdout_sha256": exp_hex, "status": "pass", "reason": "digest_match", "accepted": True,
            "launched": True, "leaf_created": True, "scratch_created": True, "scratch_removed": True,
            "isolation_confirmed": True, "gate_approved": True, "cleanup_confirmed": True,
            "removal_confirmed": True, "restore_vetoed": False, "timed_out": False, "interrupted": False,
            "overflow": False, "stream_read_error": None, "leftover_before_kill": False,
            "pre_kill_pop_unverified": False, "checkout_dirty_during_run": False,
            "exit_code": 0, "stdout_bytes": 4, "stderr_bytes": 0,
            "observed_stdout_sha256": exp_hex, "stderr_sha256": None, "elapsed_seconds": 0.1,
            "runtime_identity": flat_id,
        }
        v_ok = compat_spec.validate_compatibility_result(
            good_raw, spec=spec, run_id="r1", round_num=0, expected_commit=commit_a, expected_runtime_identity=flat_id,
        )
        self.assertEqual(v_ok["status"], "pass")
        self.assertEqual(v_ok["runtime_identity"]["mount_id"], 80)
        self.assertNotIn("rootfs_path", v_ok["runtime_identity"])
        # M1 end-to-end validator -> verifier handoff: validated runtime_identity passes mountinfo verification!
        compat_runtime.verify_runtime_installation(
            pin, base_dir=str(base), require_root_owner=False, require_readonly=True,
            check_mountinfo=True, mountinfo_path=str(mi_ok_p), expected_identity=v_ok["runtime_identity"],
        )
        with self.assertRaises(compat_runtime.RuntimePinError) as ctx_v_mid:
            compat_runtime.verify_runtime_installation(
                pin, base_dir=str(base), require_root_owner=False, require_readonly=True,
                check_mountinfo=True, mountinfo_path=str(mi_chg_p), expected_identity=v_ok["runtime_identity"],
            )
        self.assertEqual(ctx_v_mid.exception.reason, "runtime_identity_changed")

        for bad_mut in (
            {k: v for k, v in good_raw.items() if k != "completed"},
            {**good_raw, "timed_out": 1},
            {**good_raw, "interrupted": "yes"},
            {**good_raw, "status": ["pass"]},
            {**good_raw, "runtime_identity": {"st_dev": "not-an-int"}},
            {**good_raw, "runtime_identity": {"runtime_sha256": "secret-token-leak"}},
        ):
            v_bad = compat_spec.validate_compatibility_result(
                bad_mut, spec=spec, run_id="r1", round_num=0, expected_commit=commit_a,
            )
            self.assertEqual(v_bad["status"], "unverified")
            self.assertTrue(v_bad["restore_vetoed"])

        # Huge/non-finite elapsed_seconds never raises OverflowError!
        v_el = compat_spec.validate_compatibility_result(
            {**good_raw, "elapsed_seconds": 10**400}, spec=spec, run_id="r1", round_num=0, expected_commit=commit_a,
        )
        self.assertEqual(v_el["elapsed_seconds"], 0.0)

        # Minor 7: isolation_failures kept bounded and masked.
        v_iso = compat_spec.validate_compatibility_result(
            {**good_raw, "status": "unverified", "reason": "containment_failed", "isolation_confirmed": False,
             "isolation_failures": ["namespace_not_isolated:net", "secret=ghp_123456789012345678901234567890123456"]},
            spec=spec, run_id="r1", round_num=0, expected_commit=commit_a,
        )
        self.assertEqual(v_iso["isolation_failures"][0], "namespace_not_isolated:net")
        self.assertNotIn("ghp_1234567890", v_iso["isolation_failures"][1])

        # Minor 4: make_compat_scratch works with an explicit short 0700 scratch_root and rejects 0755!
        short_root = Path(tempfile.mkdtemp(dir=str(self.root)))
        os.chmod(short_root, 0o700)
        td = compat_isolation.make_compat_scratch(self.repo, short_root)
        try:
            self.assertTrue(Path(td.path).is_dir())
        finally:
            self.assertTrue(td.remove())
        os.chmod(short_root, 0o755)
        with self.assertRaises(compat_isolation.Refused):
            compat_isolation.make_compat_scratch(self.repo, short_root)

    def test_sk_jhry_n13_runtime_identity_and_m2_strict_receipts(self) -> None:
        spec = compat_spec.CompatibilitySpec(str(self.probe), self.probe_sha, b"print('ok')\n", HEX_A, HEX_B)
        full_id = {"runtime_sha256": HEX_B, "st_dev": 2096, "st_ino": 7802893, "mount_id": 80}
        base_pf = _valid_raw_result(
            spec, status="pass", observed=compat_spec.INERT_CONTROL_EXPECTED_STDOUT_SHA256,
        )
        base_pf.update(
            round=-1, commit=None, inert_control=True,
            probe_sha256=compat_spec.INERT_CONTROL_PROBE_SHA256,
            expected_stdout_sha256=compat_spec.INERT_CONTROL_EXPECTED_STDOUT_SHA256,
            runtime_identity=full_id,
        )
        # Positive control: complete canonical 4-field identity clears live inert preflight.
        ok_pf = compat_spec.validate_compatibility_result(
            base_pf, spec=spec, run_id="r1", round_num=-1, expected_commit=None, inert_control=True,
        )
        self.assertEqual(ok_pf["status"], "pass")
        self.assertEqual(ok_pf["runtime_identity"], full_id)

        # N13: all 8 malformed variants (absent, None, {}, 4 omitted keys, nested digest mismatch) fail closed!
        n13_variants = {
            "absent": {k: v for k, v in base_pf.items() if k != "runtime_identity"},
            "null": {**base_pf, "runtime_identity": None},
            "empty": {**base_pf, "runtime_identity": {}},
            "omit_runtime_sha256": {**base_pf, "runtime_identity": {k: v for k, v in full_id.items() if k != "runtime_sha256"}},
            "omit_st_dev": {**base_pf, "runtime_identity": {k: v for k, v in full_id.items() if k != "st_dev"}},
            "omit_st_ino": {**base_pf, "runtime_identity": {k: v for k, v in full_id.items() if k != "st_ino"}},
            "omit_mount_id": {**base_pf, "runtime_identity": {k: v for k, v in full_id.items() if k != "mount_id"}},
            "nested_digest_differs": {**base_pf, "runtime_identity": {**full_id, "runtime_sha256": HEX_C}},
        }
        for label, raw_v in n13_variants.items():
            with self.subTest(n13=label):
                res = compat_spec.validate_compatibility_result(
                    raw_v, spec=spec, run_id="r1", round_num=-1, expected_commit=None, inert_control=True,
                )
                self.assertEqual(res["status"], "unverified")
                self.assertFalse(res["accepted"])

        # All 3 boolean integer fields rejected as invalid_runtime_identity.
        for key in ("st_dev", "st_ino", "mount_id"):
            for bval in (True, False):
                with self.subTest(bool_field=key, val=bval):
                    raw_b = {**base_pf, "runtime_identity": {**full_id, key: bval}}
                    res = compat_spec.validate_compatibility_result(
                        raw_b, spec=spec, run_id="r1", round_num=-1, expected_commit=None, inert_control=True,
                    )
                    self.assertEqual(res["status"], "unverified")
                    self.assertEqual(res["reason"], "invalid_runtime_identity")

        # Unsuccessful receipt without runtime_identity keeps original refusal reason & non-veto semantics.
        unver_pf = {
            **base_pf, "status": "unverified", "reason": "unsupported_platform", "accepted": False,
            "launched": False, "leaf_created": False, "scratch_created": False, "scratch_removed": False,
            "isolation_confirmed": False, "gate_approved": False, "cleanup_confirmed": True, "removal_confirmed": True,
        }
        del unver_pf["runtime_identity"]
        res_unver = compat_spec.validate_compatibility_result(
            unver_pf, spec=spec, run_id="r1", round_num=-1, expected_commit=None, inert_control=True,
        )
        self.assertEqual(res_unver["status"], "unverified")
        self.assertEqual(res_unver["reason"], "unsupported_platform")
        self.assertFalse(res_unver["restore_vetoed"])

        # M2: boolean round (False vs 0, True vs 1) and scratch_created=False rejected on BOTH pass and mismatch!
        base_cm = _valid_raw_result(spec, status="pass")
        base_cm["runtime_identity"] = full_id
        for status_kind, obs in (("pass", HEX_A), ("mismatch", HEX_C)):
            cm_row = {**base_cm, "status": status_kind, "observed_stdout_sha256": obs, "accepted": status_kind == "pass"}
            r_false = compat_spec.validate_compatibility_result(
                {**cm_row, "round": False}, spec=spec, run_id="r1", round_num=0, expected_commit=C1, expected_runtime_identity=full_id,
            )
            r_true = compat_spec.validate_compatibility_result(
                {**cm_row, "round": True}, spec=spec, run_id="r1", round_num=1, expected_commit=C1, expected_runtime_identity=full_id,
            )
            r_noscr = compat_spec.validate_compatibility_result(
                {**cm_row, "scratch_created": False, "scratch_removed": True},
                spec=spec, run_id="r1", round_num=0, expected_commit=C1, expected_runtime_identity=full_id,
            )
            self.assertEqual(r_false["status"], "unverified", (status_kind, "round=False"))
            self.assertEqual(r_true["status"], "unverified", (status_kind, "round=True"))
            self.assertEqual(r_noscr["status"], "unverified", (status_kind, "scratch_created=False"))


if __name__ == "__main__":
    unittest.main()
