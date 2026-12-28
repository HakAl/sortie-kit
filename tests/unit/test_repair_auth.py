"""Pure unit tests for Wave 2a stop-on-conflict repair authorization and file-boundary gate."""
from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest

from sortie_kit import cli, loop, review
from sortie_kit.models import (
    REPAIR_AUTH_STOP_REASONS, REPAIR_SCOPE_SCHEMA, REVIEW_SCHEMA,
    ExecResult, LocalAdmission, RunConfig, Seat,
)

ROOT = Path(__file__).resolve().parents[2]
SCRATCH = ROOT / ".scratch" / "unit-repair-auth"

BASE = "0" * 40
C1 = "1" * 40
C2 = "2" * 40
C3 = "3" * 40


def _codex_stdout(text: str) -> bytes:
    return (
        json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": text}}) + "\n"
        + json.dumps({"type": "turn.completed", "usage": {"input_tokens": 20, "output_tokens": 10}}) + "\n"
    ).encode("utf-8")


def _claude_stdout(text: str) -> bytes:
    return (
        json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": text, "usage": {"input_tokens": 30, "output_tokens": 12}}) + "\n"
    ).encode("utf-8")


class RepairAuthTests(unittest.TestCase):
    def setUp(self) -> None:
        SCRATCH.mkdir(parents=True, exist_ok=True)
        self.root = Path(tempfile.mkdtemp(dir=SCRATCH))
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.direction = self.root / "direction.md"
        self.direction.write_bytes(b"Fix check_type_unique_list deduplication.\n")
        self.dir_sha = hashlib.sha256(self.direction.read_bytes()).hexdigest()
        self.builder = Seat(
            role="builder", agent="codex", model="gpt-6.1-sol", family="gpt", mode="builder",
            executable="/usr/bin/codex", argv_template=("exec", "--json", "{prompt}"), output_form="codex-jsonl",
        )
        self.reviewer = Seat(
            role="reviewer", agent="claude", model="claude-sonnet-5-5", family="claude", mode="review-run",
            executable="/usr/bin/claude", argv_template=("--print", "{prompt}"), output_form="claude-stream",
        )

    def tearDown(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)

    def _write_scope(self, name: str, data: dict | str) -> Path:
        p = self.root / name
        if isinstance(data, str):
            p.write_text(data, encoding="utf-8")
        else:
            p.write_text(json.dumps(data, indent=2), encoding="utf-8")
        return p

    def _valid_scope_dict(self, **overrides) -> dict:
        base = {
            "schema": REPAIR_SCOPE_SCHEMA,
            "direction_sha256": self.dir_sha,
            "base_commit": BASE,
            "protected_behaviors": [
                "Preserve check_type_list(1), check_type_list(3.14159), check_type_list(True), check_type_list(False)"
            ],
            "protected_paths": [
                "test/units/module_utils/common/validation/test_check_type_list.py"
            ],
        }
        base.update(overrides)
        return base

    def test_load_repair_scope_trust_boundary_schema_and_staleness(self) -> None:
        from sortie_kit import repair_auth

        # 1. Valid scope outside repo loads cleanly.
        p_ok = self._write_scope("scope.json", self._valid_scope_dict())
        scope = repair_auth.load_repair_scope(p_ok, repo=self.repo, direction_bytes=self.direction.read_bytes(), base_commit=BASE)
        self.assertEqual(scope.base_commit, BASE)
        self.assertEqual(scope.protected_paths, ("test/units/module_utils/common/validation/test_check_type_list.py",))
        self.assertEqual(len(scope.scope_sha256), 64)

        # 2. repair_auth_missing: missing file, directory, symlink, ancestor symlink, oversized (>64 KiB), inside repo, case-alias inside repo.
        missing = self.root / "nope.json"
        dir_path = self.root / "adir"
        dir_path.mkdir()
        sym_path = self.root / "sym.json"
        os.symlink(p_ok, sym_path)
        sym_dir = self.root / "sym_dir"
        ext_dir = self.root / "ext_dir"
        ext_dir.mkdir()
        ext_scope = ext_dir / "s.json"
        ext_scope.write_text(json.dumps(self._valid_scope_dict()), encoding="utf-8")
        os.symlink(ext_dir, sym_dir)
        anc_sym = sym_dir / "s.json"
        dotdot_sym = sym_dir / ".." / "scope.json"
        big_path = self.root / "big.json"
        big_path.write_text(" " * 70000, encoding="utf-8")
        in_repo = self.repo / "scope_inside.json"
        in_repo.write_text(json.dumps(self._valid_scope_dict()), encoding="utf-8")
        # Sibling in parent Git toplevel (M2) rejected when passed as extra_forbidden_roots.
        sub_repo = self.repo / "subdir"
        sub_repo.mkdir()
        sibling_in_root = self.repo / "sibling_scope.json"
        sibling_in_root.write_text(json.dumps(self._valid_scope_dict()), encoding="utf-8")
        for label, bad_p in (
            ("missing", missing), ("dir", dir_path), ("symlink", sym_path),
            ("anc_symlink", anc_sym), ("dotdot_symlink", dotdot_sym), ("big", big_path), ("in_repo", in_repo),
        ):
            with self.assertRaises(repair_auth.RepairScopeError, msg=label) as ctx:
                repair_auth.load_repair_scope(bad_p, repo=self.repo, direction_bytes=self.direction.read_bytes(), base_commit=BASE)
            self.assertEqual(ctx.exception.stop_reason, "repair_auth_missing", label)
        with self.assertRaises(repair_auth.RepairScopeError) as ctx_sub:
            repair_auth.load_repair_scope(
                sibling_in_root, repo=sub_repo, direction_bytes=self.direction.read_bytes(),
                base_commit=BASE, extra_forbidden_roots=(self.repo,),
            )
        self.assertEqual(ctx_sub.exception.stop_reason, "repair_auth_missing")
        # Unverifiable extra_forbidden_roots fails closed rather than silently skipping (M2).
        with self.assertRaises(repair_auth.RepairScopeError) as ctx_bad_root:
            repair_auth.load_repair_scope(
                p_ok, repo=self.repo, direction_bytes=self.direction.read_bytes(),
                base_commit=BASE, extra_forbidden_roots=(self.root / "nonexistent-common-dir",),
            )
        self.assertEqual(ctx_bad_root.exception.stop_reason, "repair_auth_missing")
        # Case-insensitive filesystem alias (B2): if REPO resolves to same inode as repo, must refuse!
        upper_repo = self.repo.parent / self.repo.name.upper()
        if upper_repo.exists() and os.path.samefile(upper_repo, self.repo):
            with self.assertRaises(repair_auth.RepairScopeError) as ctx_case:
                repair_auth.load_repair_scope(upper_repo / "scope_inside.json", repo=self.repo, direction_bytes=self.direction.read_bytes(), base_commit=BASE)
            self.assertEqual(ctx_case.exception.stop_reason, "repair_auth_missing")

        # 3. repair_auth_stale: raw direction bytes mismatch (including CRLF vs LF) or base_commit mismatch.
        crlf_bytes = self.direction.read_bytes().replace(b"\n", b"\r\n")
        with self.assertRaises(repair_auth.RepairScopeError) as ctx_crlf:
            repair_auth.load_repair_scope(p_ok, repo=self.repo, direction_bytes=crlf_bytes, base_commit=BASE)
        self.assertEqual(ctx_crlf.exception.stop_reason, "repair_auth_stale")
        with self.assertRaises(repair_auth.RepairScopeError) as ctx_base:
            repair_auth.load_repair_scope(p_ok, repo=self.repo, direction_bytes=self.direction.read_bytes(), base_commit=C1)
        self.assertEqual(ctx_base.exception.stop_reason, "repair_auth_stale")

        # 4. repair_auth_contradictory: duplicate JSON keys, wrong schema, extra keys, bad paths, duplicate paths, control chars/surrogates (m1).
        dup_json = self._write_scope("dup.json", '{"schema":"sortie.repair_scope.v1","schema":"sortie.repair_scope.v1"}')
        surr_json = self._write_scope(
            "surr.json",
            json.dumps(self._valid_scope_dict()).replace(
                "Preserve check_type_list", "Preserve \\ud800 check_type_list",
            ),
        )
        bad_cases = [
            ("dup_key", dup_json),
            ("surrogate", surr_json),
            ("ctrl_behavior", self._write_scope("s0a.json", self._valid_scope_dict(protected_behaviors=["bad\x1b[31mcolor"]))),
            ("newline_behavior", self._write_scope("s0b.json", self._valid_scope_dict(protected_behaviors=["line1\nline2"]))),
            ("ctrl_path", self._write_scope("s0c.json", self._valid_scope_dict(protected_paths=["a\tb.py"]))),
            ("wrong_schema", self._write_scope("s1.json", self._valid_scope_dict(schema="sortie.repair_scope.v99"))),
            ("extra_key", self._write_scope("s2.json", {**self._valid_scope_dict(), "extra": 1})),
            ("parent_escape", self._write_scope("s3.json", self._valid_scope_dict(protected_paths=["../outside.py"]))),
            ("abs_path", self._write_scope("s4.json", self._valid_scope_dict(protected_paths=["/etc/passwd"]))),
            ("git_path", self._write_scope("s5.json", self._valid_scope_dict(protected_paths=[".git/config"]))),
            ("glob_path", self._write_scope("s6.json", self._valid_scope_dict(protected_paths=["tests/*.py"]))),
            ("dup_path", self._write_scope("s7.json", self._valid_scope_dict(protected_paths=["a.py", "a.py"]))),
        ]
        for label, bad_p in bad_cases:
            with self.assertRaises(repair_auth.RepairScopeError, msg=label) as ctx:
                repair_auth.load_repair_scope(bad_p, repo=self.repo, direction_bytes=self.direction.read_bytes(), base_commit=BASE)
            self.assertEqual(ctx.exception.stop_reason, "repair_auth_contradictory", label)

        self.assertTrue({"repair_auth_missing", "repair_auth_stale", "repair_auth_contradictory", "repair_scope_unresolvable", "repair_test_boundary_violation"}.issubset(set(REPAIR_AUTH_STOP_REASONS)))

    def test_cli_pre_probe_scope_validation_and_report_finalization(self) -> None:
        from test_loop_and_cli import FakeGitOps
        which = lambda exe: f"/usr/bin/{exe}" if exe in ("codex", "claude") else None

        stale_p = self._write_scope("stale.json", self._valid_scope_dict(base_commit=C1))
        probe_called: list[str] = []

        def _fail_if_probed(seat, *, requested, live_probe):
            probe_called.append(seat.agent)
            return seat

        # 1. --dry-run refuses stale scope BEFORE sandbox_check / live probes!
        err = io.StringIO()
        with redirect_stderr(err):
            rc_dry = cli.main(
                ["run", str(self.repo), str(self.direction), "--builder", "codex:gpt-6.1-sol", "--review-existing", BASE, "--repair-scope", str(stale_p), "--probe-sandbox", "--dry-run"],
                which=which, git_ops=FakeGitOps([C1]), admission=LocalAdmission(stream=io.StringIO()), sandbox_check=_fail_if_probed,
            )
        self.assertEqual(rc_dry, 2)
        self.assertEqual(probe_called, [])
        self.assertIn("repair_auth_stale", err.getvalue())

        # 2. Real run finalizes report.json + report.md with stop_reason=repair_auth_stale (exit 1, 0 rounds, 0 probes/model calls).
        out_stale = self.root / "out-stale"
        runner_calls: list = []

        class _NoCallRunner:
            def run(self, *a, **kw):
                runner_calls.append(a)
                raise AssertionError("should not launch any seat when scope is stale")

        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            rc_real = cli.main(
                ["run", str(self.repo), str(self.direction), "--builder", "codex:gpt-6.1-sol", "--reviewer", "claude:claude-sonnet-5-5", "--review-existing", BASE, "--max-repairs", "1", "--repair-scope", str(stale_p), "--probe-sandbox", "--out", str(out_stale)],
                which=which, runner=_NoCallRunner(), git_ops=FakeGitOps([C1]), admission=LocalAdmission(stream=io.StringIO()), sandbox_check=_fail_if_probed,
            )
        self.assertEqual(rc_real, 1)
        self.assertEqual(probe_called, [])
        self.assertEqual(runner_calls, [])
        rep = json.loads((out_stale / "report.json").read_text(encoding="utf-8"))
        self.assertEqual(rep["stop_reason"], "repair_auth_stale")
        self.assertEqual(rep["rounds_completed"], 0)
        self.assertEqual(rep["final_commit"], C1)
        self.assertIsNone(rep["host_error"])
        md = (out_stale / "report.md").read_text(encoding="utf-8")
        self.assertIn("repair_auth_stale", md)

        # 3. M1: Untracked scope file inside a dirty --review-existing repo still writes zero-round report.json (exit 1, repair_auth_missing)!
        in_repo_scope = self.repo / "bad_inside.json"
        in_repo_scope.write_text(json.dumps(self._valid_scope_dict()), encoding="utf-8")
        out_dirty = self.root / "out-dirty-scope"
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            rc_dirty = cli.main(
                ["run", str(self.repo), str(self.direction), "--builder", "codex:gpt-6.1-sol", "--reviewer", "claude:claude-sonnet-5-5", "--review-existing", BASE, "--repair-scope", str(in_repo_scope), "--out", str(out_dirty)],
                which=which, runner=_NoCallRunner(), git_ops=FakeGitOps([C1], statuses=[["?? bad_inside.json"]]), admission=LocalAdmission(stream=io.StringIO()), sandbox_check=_fail_if_probed,
            )
        self.assertEqual(rc_dirty, 1)
        self.assertEqual(probe_called, [])
        rep_dirty = json.loads((out_dirty / "report.json").read_text(encoding="utf-8"))
        self.assertEqual(rep_dirty["stop_reason"], "repair_auth_missing")
        self.assertEqual(rep_dirty["rounds_completed"], 0)

        # 4. B1: Re-validates immutable scope against fresh git.head() in loop (catches HEAD drift without probes!), and accepts matching HEAD!
        sec_path = "tests/ghp_A1b2C3d4E5f6G7h8J9k0L1m2N3o4P5q6R7s8.py"
        sec_scope = self._write_scope("sec.json", self._valid_scope_dict(
            protected_behaviors=["Keep token Authorization: Bearer A1b2C3d4E5f6G7h8J9k0"],
            protected_paths=[sec_path],
        ))
        drift_err = io.StringIO()
        with redirect_stderr(drift_err):
            rc_drift = cli.main(
                ["run", str(self.repo), str(self.direction), "--builder", "codex:gpt-6.1-sol", "--repair-scope", str(sec_scope), "--dry-run"],
                which=which, git_ops=FakeGitOps([BASE, C1]), admission=LocalAdmission(stream=io.StringIO()),
            )
        self.assertEqual(rc_drift, 2)
        self.assertIn("repair_auth_stale", drift_err.getvalue())

        admit_buf = io.StringIO()
        rc_ok = cli.main(
            ["run", str(self.repo), str(self.direction), "--builder", "codex:gpt-6.1-sol", "--repair-scope", str(sec_scope), "--dry-run"],
            which=which, git_ops=FakeGitOps([BASE, BASE]), admission=LocalAdmission(stream=admit_buf),
        )
        self.assertEqual(rc_ok, 0)
        admit_text = admit_buf.getvalue()
        self.assertIn("repair_scope:", admit_text)
        self.assertIn("sha256=", admit_text)
        self.assertIn("protected_behaviors=1, protected_paths=1", admit_text)
        self.assertNotIn("A1b2C3d4E5f6G7h8J9k0", admit_text)

        # 5. M2: Refuses running from a repository subdirectory when toplevel != repo.
        sub_repo = self.repo / "sub"
        sub_repo.mkdir()
        g_sub = FakeGitOps([BASE])
        g_sub.toplevel_path = self.repo
        sub_err = io.StringIO()
        with redirect_stderr(sub_err):
            rc_sub = cli.main(
                ["run", str(sub_repo), str(self.direction), "--builder", "codex:gpt-6.1-sol", "--dry-run"],
                which=which, git_ops=g_sub, admission=LocalAdmission(stream=io.StringIO()),
            )
        self.assertEqual(rc_sub, 2)
        self.assertIn("Git working-tree root", sub_err.getvalue())

    def test_stop_on_conflict_blocks_builder_dispatch_and_reproduces_mx_conflict(self) -> None:
        from test_loop_and_cli import FakeGitOps
        scope_p = self._write_scope("mx_scope.json", self._valid_scope_dict())

        # Reproduces M.X: F1 (dedup major) + F2 (boolean major) + F3 (minor) + R4 (disclosed int/float).
        def _run_mx(repair_scope_path: Path | None, *, max_repairs: int = 1):
            g = FakeGitOps([C1, C1, C1], branch="main")
            calls: list[str] = []

            class _MxRunner:
                def run(self, argv, *, cwd, timeout_seconds, env=None):
                    calls.append(Path(argv[0]).name)
                    md = g.staged_calls[-1]["review_md_text"]
                    nonce = md.split("===BEGIN-SORTIE-REVIEW-", 1)[1].split("===", 1)[0]
                    b_m, e_m = review.make_markers(nonce)
                    payload = {
                        "schema": REVIEW_SCHEMA, "verdict": "CHANGES", "target": {"kind": "commit", "commit": C1},
                        "requirements": [
                            {"asked": "dedup unhashable items", "status": "not_met", "where": "validation.py:10"},
                            {"asked": "preserve check_type_list(1) and (3.14159)", "status": "disclosed", "where": "test_check_type_list.py:20"},
                            {"asked": "reject bool in check_type_list", "status": "not_met", "where": "validation.py:40"},
                        ],
                        "findings": [
                            {"id": "F1", "severity": "major", "location": "validation.py:10", "claim": "dedup fails", "evidence": "fail", "recommendation": "fix", "requirement": 1},
                            {"id": "F2", "severity": "major", "location": "validation.py:40", "claim": "bool accepted", "evidence": "fail", "recommendation": "reject bool", "requirement": 3},
                            {"id": "F3", "severity": "minor", "location": "test_check_type_list.py:20", "claim": "int/float conflict", "evidence": "conflict", "recommendation": "defer", "requirement": 2},
                        ],
                        "prior": [],
                        "runs": [{"command": "pytest", "ran": True, "exit_code": 1, "summary": "1 failed", "why": ""}],
                        "examined": ["change.patch"], "not_examined": [],
                    }
                    return ExecResult(0, False, 1.0, _claude_stdout(f"{b_m}\n{json.dumps(payload)}\n{e_m}"), b"")

            out_dir = self.root / f"out-mx-{bool(repair_scope_path)}-{max_repairs}"
            rep = loop.run_loop(
                RunConfig(
                    repo=self.repo, direction_path=self.direction, builder=self.builder, reviewer=self.reviewer,
                    max_repairs=max_repairs, out_dir=out_dir, review_existing_base=BASE,
                    repair_scope_path=repair_scope_path,
                ),
                runner=_MxRunner(), git_ops=g, admission=LocalAdmission(stream=io.StringIO()), progress=io.StringIO(),
            )
            return rep, calls, g, out_dir

        # Both with and without --repair-scope, CHANGES + disclosed stops BEFORE builder dispatch!
        for sp in (None, scope_p):
            rep, calls, g, out_dir = _run_mx(sp, max_repairs=1)
            self.assertFalse(rep["accepted"])
            self.assertEqual(rep["stop_reason"], "repair_scope_unresolvable")
            self.assertEqual(calls, ["claude"])  # ZERO builder calls!
            self.assertEqual(rep["final_commit"], C1)
            self.assertEqual(len(rep["rounds"][0]["review"]["findings"]), 3)  # raw review untouched!
            self.assertFalse(rep["rounds"][0]["repair_authorization"]["authorized"])
            self.assertIn("protected_behaviors", rep["rounds"][0]["repair_authorization"])
            self.assertFalse((out_dir / "round-1-builder-prompt.md").exists())

        # Precedence: with max_repairs=0 (review-only), stops with max_repairs_exhausted (no repair dispatch attempted).
        rep0, calls0, _, _ = _run_mx(scope_p, max_repairs=0)
        self.assertEqual(rep0["stop_reason"], "max_repairs_exhausted")
        self.assertEqual(calls0, ["claude"])

    def test_protected_behaviors_persist_across_three_rounds_with_setup_cmd_refresh(self) -> None:
        from sortie_kit import repair_auth
        from test_loop_and_cli import FakeGitOps

        literal = 'Keep check_type_unique_list(["a  b", "a b"]) at length 2.'
        private = "A1b2C3d4E5f6G7h8J9k0"
        scope = self._valid_scope_dict()
        scope["protected_behaviors"].extend([literal, f"Keep  Authorization: Bearer {private}"])
        scope_p = self._write_scope("persist_scope.json", scope)
        # Direct edge-case checks on mask_behavior: redaction, overlong truncation, and non-ASCII/unseen whitespace fall back cleanly.
        self.assertEqual(repair_auth.mask_behavior(literal), literal)
        self.assertNotIn(private, repair_auth.mask_behavior(f"Keep  Authorization: Bearer {private}"))
        self.assertTrue(repair_auth.mask_behavior("a  " + "word " * 120).endswith(" [cut]"))
        self.assertEqual(repair_auth.mask_behavior("a  \u00a0  b"), "a b")
        self.assertEqual(repair_auth.mask_behavior("a  \u2800  b"), "a b")
        self.assertEqual(repair_auth.mask_behavior("a  \ufffd  b"), "a b")
        self.assertEqual(repair_auth.mask_behavior('password="[left  out]"'), 'password="[left out]"')
        g = FakeGitOps([C1] * 10, branch="main")
        staged_refreshes: list[str] = []

        orig_make_temp = g.make_temp

        def _make_temp_rec(repo: Path):
            t = orig_make_temp(repo)
            t_dir = self.root / f"fake-stage-{len(g.temps)}"
            t.path = str(t_dir)
            t_dir.mkdir(parents=True, exist_ok=True)
            t.fd = os.open(str(t_dir), os.O_RDONLY | os.O_DIRECTORY)
            orig_remove = t.remove

            def _remove_rec(seconds: float = 30.0) -> bool:
                rmd = t_dir / "REVIEW.md"
                if rmd.is_file():
                    staged_refreshes.append(rmd.read_text(encoding="utf-8"))
                if t.fd is not None:
                    os.close(t.fd)
                    t.fd = None
                shutil.rmtree(t_dir, ignore_errors=True)
                return orig_remove(seconds=seconds)

            t.remove = _remove_rec
            return t

        g.make_temp = _make_temp_rec

        class _ThreeRoundRunner:
            def __init__(self) -> None:
                self.rev_n = 0
                self.bld_n = 0

            def run(self, argv, *, cwd, timeout_seconds, env=None):
                exe = Path(argv[0]).name
                if exe == "sh":
                    return ExecResult(0, False, 0.1, b"", b"")
                if exe == "codex":
                    self.bld_n += 1
                    g.heads = [(C2, C3)[self.bld_n - 1]] * 10
                    return ExecResult(0, False, 1.0, _codex_stdout("repaired"), b"")
                self.rev_n += 1
                idx = self.rev_n - 1
                md = g.staged_calls[idx]["review_md_text"]
                nonce = md.split("===BEGIN-SORTIE-REVIEW-", 1)[1].split("===", 1)[0]
                b_m, e_m = review.make_markers(nonce)
                commit = (C1, C2, C3)[idx]
                if idx < 2:
                    payload = {
                        "schema": REVIEW_SCHEMA, "verdict": "CHANGES", "target": {"kind": "commit", "commit": commit},
                        "requirements": [{"asked": "dedup", "status": "not_met", "where": "v.py:1"}],
                        "findings": [{"id": "F1", "severity": "major", "location": "v.py:1", "claim": "bug", "evidence": "fail", "recommendation": "fix", "requirement": 1}] if idx == 0 else [],
                        "prior": [{"id": "F1", "resolved": False, "reason": "still fails"}] if idx == 1 else [],
                        "runs": [{"command": "pytest", "ran": True, "exit_code": 1, "summary": "fail", "why": ""}],
                        "examined": ["change.patch"], "not_examined": [],
                    }
                else:
                    payload = {
                        "schema": REVIEW_SCHEMA, "verdict": "ACCEPT", "target": {"kind": "commit", "commit": commit},
                        "requirements": [{"asked": "dedup", "status": "met", "where": "v.py:1"}],
                        "findings": [], "prior": [{"id": "F1", "resolved": True, "reason": "ok"}],
                        "runs": [{"command": "pytest", "ran": True, "exit_code": 0, "summary": "ok", "why": ""}],
                        "examined": ["change.patch"], "not_examined": [],
                    }
                return ExecResult(0, False, 1.0, _claude_stdout(f"{b_m}\n{json.dumps(payload)}\n{e_m}"), b"")

        out_dir = self.root / "out-3round"
        rep = loop.run_loop(
            RunConfig(
                repo=self.repo, direction_path=self.direction, builder=self.builder, reviewer=self.reviewer,
                max_repairs=2, setup_cmd="true", out_dir=out_dir, review_existing_base=BASE,
                repair_scope_path=scope_p,
            ),
            runner=_ThreeRoundRunner(), git_ops=g, admission=LocalAdmission(stream=io.StringIO()), progress=io.StringIO(),
        )
        self.assertTrue(rep["accepted"])
        self.assertEqual(rep["rounds_completed"], 3)

        def check_content(rendered: str) -> None:
            self.assertIn(scope["protected_behaviors"][0], rendered)
            self.assertIn(literal, rendered)
            self.assertNotIn(private, rendered)

        check_content("\n".join(rep["repair_scope"]["protected_behaviors"]))
        for rnd in rep["rounds"][:-1]:
            check_content("\n".join(rnd["repair_authorization"]["protected_behaviors"]))

        # Both builder repair prompts include Protected Behaviors BEFORE Original Direction and cover reviewer run summaries (m3)!
        for rnum in (1, 2):
            bp = (out_dir / f"round-{rnum}-builder-prompt.md").read_text(encoding="utf-8")
            self.assertIn("## Protected Behaviors", bp)
            check_content(bp)
            self.assertIn("reviewer commands or run summaries", bp)
            self.assertLess(bp.index("## Protected Behaviors"), bp.index("## Original Direction"))
        # All 3 initial REVIEW.md renders AND all 3 refreshed REVIEW.md files (after setup_cmd!) include it!
        self.assertEqual(len(g.staged_calls), 3)
        for call in g.staged_calls:
            self.assertIn("## Operator-Protected Behaviors", call["review_md_text"])
            check_content(call["review_md_text"])
        self.assertEqual(len(staged_refreshes), 3)
        for refreshed in staged_refreshes:
            self.assertIn("## Operator-Protected Behaviors", refreshed)
            check_content(refreshed)

    def test_file_boundary_gate_blocks_protected_path_edit_and_restores_commit(self) -> None:
        from test_loop_and_cli import FakeGitOps
        scope_p = self._write_scope("bound_scope.json", self._valid_scope_dict())
        protected = "test/units/module_utils/common/validation/test_check_type_list.py"

        # 1. Repair modifying a protected path stops with repair_test_boundary_violation before Round 1 review and restores C1!
        g_bad = FakeGitOps([C1] * 10, branch="main")
        g_bad.name_status_by_pair = {(C1, C2): [("M", "lib/ansible/module_utils/common/validation.py"), ("M", protected)]}
        calls_bad: list[str] = []

        class _BoundRunner:
            def __init__(self, git_obj: FakeGitOps, log: list[str]) -> None:
                self._g = git_obj
                self._log = log

            def run(self, argv, *, cwd, timeout_seconds, env=None):
                exe = Path(argv[0]).name
                self._log.append(exe)
                if exe == "codex":
                    self._g.heads = [C2] * 10
                    return ExecResult(0, False, 1.0, _codex_stdout("repaired"), b"")
                idx = len(self._g.staged_calls) - 1
                md = self._g.staged_calls[idx]["review_md_text"]
                nonce = md.split("===BEGIN-SORTIE-REVIEW-", 1)[1].split("===", 1)[0]
                b_m, e_m = review.make_markers(nonce)
                if idx == 0:
                    payload = {
                        "schema": REVIEW_SCHEMA, "verdict": "CHANGES", "target": {"kind": "commit", "commit": C1},
                        "requirements": [{"asked": "dedup", "status": "not_met", "where": "v.py:1"}],
                        "findings": [{"id": "F1", "severity": "major", "location": "v.py:1", "claim": "bug", "evidence": "fail", "recommendation": "fix", "requirement": 1}],
                        "prior": [], "runs": [{"command": "pytest", "ran": True, "exit_code": 1, "summary": "fail", "why": ""}],
                        "examined": ["change.patch"], "not_examined": [],
                    }
                else:
                    payload = {
                        "schema": REVIEW_SCHEMA, "verdict": "ACCEPT", "target": {"kind": "commit", "commit": C2},
                        "requirements": [{"asked": "dedup", "status": "met", "where": "v.py:1"}],
                        "findings": [], "prior": [{"id": "F1", "resolved": True, "reason": "ok"}],
                        "runs": [{"command": "pytest", "ran": True, "exit_code": 0, "summary": "ok", "why": ""}],
                        "examined": ["change.patch"], "not_examined": [],
                    }
                return ExecResult(0, False, 1.0, _claude_stdout(f"{b_m}\n{json.dumps(payload)}\n{e_m}"), b"")

        out_bad = self.root / "out-bound-bad"
        rep_bad = loop.run_loop(
            RunConfig(
                repo=self.repo, direction_path=self.direction, builder=self.builder, reviewer=self.reviewer,
                max_repairs=1, out_dir=out_bad, review_existing_base=BASE, repair_scope_path=scope_p,
            ),
            runner=_BoundRunner(g_bad, calls_bad), git_ops=g_bad,
            admission=LocalAdmission(stream=io.StringIO()), progress=io.StringIO(),
        )
        self.assertFalse(rep_bad["accepted"])
        self.assertEqual(rep_bad["stop_reason"], "repair_test_boundary_violation")
        self.assertEqual(calls_bad, ["claude", "codex"])  # stopped before Round 1 review!
        self.assertEqual(g_bad.restore_calls, [(C1, "main")])
        self.assertTrue(rep_bad["preserved_initial_commit"])
        self.assertEqual(rep_bad["final_commit"], C1)
        self.assertEqual(rep_bad["unaccepted_commit"], C2)
        self.assertEqual(rep_bad["rounds"][1]["boundary_violations"], [["M", protected]])
        self.assertIn("repair_test_boundary_violation", (out_bad / "report.md").read_text(encoding="utf-8"))

        # 2. Repair touching only non-protected paths passes gate and accepts normally.
        g_ok = FakeGitOps([C1] * 10, branch="main")
        g_ok.name_status_by_pair = {(C1, C2): [("M", "lib/ansible/module_utils/common/validation.py")]}
        calls_ok: list[str] = []
        rep_ok = loop.run_loop(
            RunConfig(
                repo=self.repo, direction_path=self.direction, builder=self.builder, reviewer=self.reviewer,
                max_repairs=1, out_dir=self.root / "out-bound-ok", review_existing_base=BASE, repair_scope_path=scope_p,
            ),
            runner=_BoundRunner(g_ok, calls_ok), git_ops=g_ok,
            admission=LocalAdmission(stream=io.StringIO()), progress=io.StringIO(),
        )
        self.assertTrue(rep_ok["accepted"])
        self.assertEqual(calls_ok, ["claude", "codex", "claude"])

        # 3. M3: Secret-shaped protected_paths and boundary_violations are masked in report.json and report.md!
        secret_tok = "ghp_A1b2C3d4E5f6G7h8J9k0L1m2N3o4P5q6R7s8"
        sec_path = f"tests/{secret_tok}.py"
        sec_scope_p = self._write_scope("sec_bound.json", self._valid_scope_dict(protected_paths=[sec_path]))
        g_sec = FakeGitOps([C1] * 10, branch="main")
        g_sec.name_status_by_pair = {(C1, C2): [("M", sec_path)]}
        out_sec = self.root / "out-bound-sec"
        rep_sec = loop.run_loop(
            RunConfig(
                repo=self.repo, direction_path=self.direction, builder=self.builder, reviewer=self.reviewer,
                max_repairs=1, out_dir=out_sec, review_existing_base=BASE, repair_scope_path=sec_scope_p,
            ),
            runner=_BoundRunner(g_sec, []), git_ops=g_sec,
            admission=LocalAdmission(stream=io.StringIO()), progress=io.StringIO(),
        )
        self.assertEqual(rep_sec["stop_reason"], "repair_test_boundary_violation")
        self.assertNotIn(secret_tok, (out_sec / "report.json").read_text(encoding="utf-8"))
        self.assertNotIn(secret_tok, (out_sec / "report.md").read_text(encoding="utf-8"))

    def test_round1_conflict_restore_return_to_base_restore_and_undrained_git_refusal(self) -> None:
        from unittest import mock
        from sortie_kit import git_ops
        from test_loop_and_cli import FakeGitOps

        # 1. M5: git_run, _filter_disable_pairs, and runner._drain_fd fail closed on undrained/uncleaned/EIO pipes!
        import errno
        from sortie_kit import runner as runner_mod
        for bad_kw in ({"pipe_drained": False}, {"cleanup_confirmed": False}):
            with mock.patch.object(
                git_ops, "run_command",
                return_value=ExecResult(0, False, 0.1, b"M\x00app.py\x00", b"", **bad_kw),
            ):
                with self.assertRaises(git_ops.Refused):
                    git_ops.git_diff_name_status(self.repo, BASE, C1)
                with self.assertRaises(git_ops.Refused):
                    git_ops._filter_disable_pairs(self.repo)
        with mock.patch.object(os, "read", side_effect=OSError(errno.EIO, "I/O error")):
            eof, trunc, failed = runner_mod._drain_fd(0, bytearray(), 1024)
            self.assertTrue(eof)
            self.assertFalse(trunc)
            self.assertTrue(failed)
        # B3/M2: git_toplevel and git_common_dir strip only the single trailing LF (preserving CR, inner LF, trailing space).
        for raw_bytes, expected in ((b"/tmp/wt\r\n", "/tmp/wt\r"), (b"/tmp/wt\n\n", "/tmp/wt\n")):
            with mock.patch.object(git_ops, "git_run", return_value=(raw_bytes, False)):
                self.assertEqual(str(git_ops.git_toplevel(self.repo)), expected)
        with mock.patch.object(git_ops, "git_run", return_value=(b"/tmp/gitdir \n", False)):
            self.assertEqual(str(git_ops.git_common_dir(self.repo)), "/tmp/gitdir ")

        # 2. M4: Repair returning HEAD to BASE passes expected_head=BASE to restore_commit and restores C1 cleanly!
        g_base = FakeGitOps([C1, C1, C1, BASE], branch="main")

        class _ResetToBaseRunner:
            def run(self, argv, *, cwd, timeout_seconds, env=None):
                exe = Path(argv[0]).name
                if exe == "codex":
                    return ExecResult(0, False, 1.0, _codex_stdout("reset to base"), b"")
                md = g_base.staged_calls[-1]["review_md_text"]
                nonce = md.split("===BEGIN-SORTIE-REVIEW-", 1)[1].split("===", 1)[0]
                b_m, e_m = review.make_markers(nonce)
                payload = {
                    "schema": REVIEW_SCHEMA, "verdict": "CHANGES", "target": {"kind": "commit", "commit": C1},
                    "requirements": [{"asked": "fix", "status": "not_met", "where": "a.py:1"}],
                    "findings": [{"id": "F1", "severity": "major", "location": "a.py:1", "claim": "bug", "evidence": "fail", "recommendation": "fix", "requirement": 1}],
                    "prior": [], "runs": [{"command": "pytest", "ran": True, "exit_code": 1, "summary": "fail", "why": ""}],
                    "examined": ["change.patch"], "not_examined": [],
                }
                return ExecResult(0, False, 1.0, _claude_stdout(f"{b_m}\n{json.dumps(payload)}\n{e_m}"), b"")

        rep_base = loop.run_loop(
            RunConfig(
                repo=self.repo, direction_path=self.direction, builder=self.builder, reviewer=self.reviewer,
                max_repairs=1, out_dir=self.root / "out-m4", review_existing_base=BASE,
            ),
            runner=_ResetToBaseRunner(), git_ops=g_base,
            admission=LocalAdmission(stream=io.StringIO()), progress=io.StringIO(),
        )
        self.assertEqual(rep_base["stop_reason"], "no_commit")
        self.assertTrue(rep_base["preserved_initial_commit"])
        self.assertEqual(rep_base["final_commit"], C1)
        self.assertEqual(rep_base["unaccepted_commit"], BASE)
        self.assertEqual(g_base.restore_expected_heads, [BASE])

        # 3. Round-1 conflict (disclosed on round 1 with max_repairs=2) restores C1 cleanly!
        g_r1 = FakeGitOps([C1, C1, C1, C2, C2, C2], branch="main")

        class _R1ConflictRunner:
            def run(self, argv, *, cwd, timeout_seconds, env=None):
                exe = Path(argv[0]).name
                if exe == "codex":
                    return ExecResult(0, False, 1.0, _codex_stdout("repaired"), b"")
                idx = len(g_r1.staged_calls) - 1
                md = g_r1.staged_calls[idx]["review_md_text"]
                nonce = md.split("===BEGIN-SORTIE-REVIEW-", 1)[1].split("===", 1)[0]
                b_m, e_m = review.make_markers(nonce)
                if idx == 0:
                    payload = {
                        "schema": REVIEW_SCHEMA, "verdict": "CHANGES", "target": {"kind": "commit", "commit": C1},
                        "requirements": [{"asked": "fix", "status": "not_met", "where": "a.py:1"}],
                        "findings": [{"id": "F1", "severity": "major", "location": "a.py:1", "claim": "bug", "evidence": "fail", "recommendation": "fix", "requirement": 1}],
                        "prior": [], "runs": [{"command": "pytest", "ran": True, "exit_code": 1, "summary": "fail", "why": ""}],
                        "examined": ["change.patch"], "not_examined": [],
                    }
                else:
                    payload = {
                        "schema": REVIEW_SCHEMA, "verdict": "CHANGES", "target": {"kind": "commit", "commit": C2},
                        "requirements": [
                            {"asked": "fix", "status": "not_met", "where": "a.py:1"},
                            {"asked": "compat", "status": "disclosed", "where": "t.py:1"},
                        ],
                        "findings": [], "prior": [{"id": "F1", "resolved": False, "reason": "still fails"}],
                        "runs": [{"command": "pytest", "ran": True, "exit_code": 1, "summary": "fail", "why": ""}],
                        "examined": ["change.patch"], "not_examined": [],
                    }
                return ExecResult(0, False, 1.0, _claude_stdout(f"{b_m}\n{json.dumps(payload)}\n{e_m}"), b"")

        rep_r1 = loop.run_loop(
            RunConfig(
                repo=self.repo, direction_path=self.direction, builder=self.builder, reviewer=self.reviewer,
                max_repairs=2, out_dir=self.root / "out-r1-conflict", review_existing_base=BASE,
            ),
            runner=_R1ConflictRunner(), git_ops=g_r1,
            admission=LocalAdmission(stream=io.StringIO()), progress=io.StringIO(),
        )
        self.assertEqual(rep_r1["stop_reason"], "repair_scope_unresolvable")
        self.assertTrue(rep_r1["preserved_initial_commit"])
        self.assertEqual(rep_r1["final_commit"], C1)
        self.assertEqual(rep_r1["unaccepted_commit"], C2)
        self.assertEqual(g_r1.restore_calls, [(C1, "main")])


if __name__ == "__main__":
    unittest.main()
