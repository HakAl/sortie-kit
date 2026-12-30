"""Pure unit tests for Wave 2b Part 2: live protected-path verification, provisional ACCEPT refusal, and restore veto."""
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
from unittest import mock

from sortie_kit import cli, loop, protected_live, protected_paths, repair_auth, review
from sortie_kit.models import (
    REPAIR_AUTH_STOP_REASONS, REPAIR_SCOPE_SCHEMA, REVIEW_SCHEMA,
    ExecResult, LocalAdmission, RunConfig, Seat,
)

ROOT = Path(__file__).resolve().parents[2]
SCRATCH = ROOT / ".scratch" / "unit-protected-live"

BASE = "0" * 40
C1 = "1" * 40
C2 = "2" * 40
OID1 = "a" * 40
OID2 = "b" * 40


def _row(path: str, mode: str = "100644", oid: str = OID1, size: int | None = 10) -> tuple[str, str, int | None, tuple[str, ...]]:
    return (mode, oid, size, tuple(path.split("/")))


def _codex_stdout(text: str) -> bytes:
    return (
        json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": text}}) + "\n"
        + json.dumps({"type": "turn.completed", "usage": {"input_tokens": 20, "output_tokens": 10}}) + "\n"
    ).encode("utf-8")


def _claude_stdout(text: str) -> bytes:
    return (
        json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": text, "usage": {"input_tokens": 30, "output_tokens": 12}}) + "\n"
    ).encode("utf-8")


class ProtectedLiveTests(unittest.TestCase):
    def setUp(self) -> None:
        SCRATCH.mkdir(parents=True, exist_ok=True)
        self.root = Path(tempfile.mkdtemp(dir=SCRATCH))
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.direction = self.root / "direction.md"
        self.direction.write_bytes(b"Fix bug without touching protected files.\n")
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

    def _write_scope(self, name: str, paths: list[str], *, base: str = BASE) -> Path:
        p = self.root / name
        p.write_text(json.dumps({
            "schema": REPAIR_SCOPE_SCHEMA,
            "direction_sha256": self.dir_sha,
            "base_commit": base,
            "protected_behaviors": [],
            "protected_paths": paths,
        }), encoding="utf-8")
        return p

    def test_pre_restore_requires_committed_obstructions_on_disk(self) -> None:
        from test_loop_and_cli import FakeGitOps

        protected = "tests/sub/prot.py"

        def check(tracked: str, mode: str = "100644", *, exact_dir: bool = False) -> protected_live.LiveCheckResult:
            git = FakeGitOps([C2], branch="main")
            git.trees_by_commit = {C2: [_row(tracked, mode, OID1, 3)]}
            if exact_dir:
                git.trees_by_commit[C2].append(_row("tests/sub", "040000", OID2, None))
            git.index_entries = [("h", mode, OID1, 0, tracked)]
            git.blobs_by_oid = {OID1: b"ok\n"}
            return protected_live.verify_live_protected_paths(
                self.repo, commit=C2, protected_paths=(protected,), git=git, checkpoint="pre_restore",
            )

        self.assertTrue(check("tests/unrelated").ok)
        for path in ("tests/sub", "tests/Sub", "tests/sub/Prot.py", protected + "/data"):
            with self.subTest(missing=path):
                self.assertEqual(check(path).stop_reason, "repair_protected_path_dirty")
        parent = self.repo / "tests"
        parent.mkdir()
        ancestor = parent / "sub"
        self.assertEqual(check("tests/sub").stop_reason, "repair_protected_path_dirty")
        ancestor.write_bytes(b"ok\n")
        self.assertTrue(check("tests/sub").ok)
        ancestor.rename(self.root / "moved")
        ancestor.mkdir()
        self.assertEqual(check("tests/sub").stop_reason, "repair_protected_path_dirty")
        self.assertEqual(check("tests/Sub").stop_reason, "repair_protected_path_dirty")
        self.assertTrue(check("tests/Sub", exact_dir=True).ok)
        self.assertTrue(check("tests/unrelated").ok)
        self.assertEqual(check("tests/sub", "160000").stop_reason, "repair_protected_path_unverified")
        ancestor.rename(parent / "Sub")
        self.assertIn("wrong-case parent", check("tests/sub").findings[0].reason)

    def test_verify_live_three_inputs_index_fs_and_unverified_cases(self) -> None:
        from test_loop_and_cli import FakeGitOps

        (self.repo / "tests").mkdir()
        prot = self.repo / "tests" / "test_a.py"
        prot.write_bytes(b"assert 1 == 1\n")
        os.chmod(prot, 0o644)

        g = FakeGitOps([C1], branch="main")
        g.trees_by_commit = {C1: [_row("tests/test_a.py", "100644", OID1, 14)]}
        g.index_entries = [("H", "100644", OID1, 0, "tests/test_a.py")]
        g.blobs_by_oid = {OID1: b"assert 1 == 1\n"}

        # 1. Clean match (even with 40 unrelated dirty files on disk).
        for i in range(40):
            (self.repo / f"unrelated_{i}.txt").write_text("dirty\n", encoding="utf-8")
        ok = protected_live.verify_live_protected_paths(
            self.repo, commit=C1, protected_paths=("tests/test_a.py",), git=g, checkpoint="pre_review",
        )
        self.assertTrue(ok.ok)
        self.assertIsNone(ok.stop_reason)

        # 2. Unstaged content edit on disk (even after 40 unrelated files).
        prot.write_bytes(b"assert 2 == 2\n")
        res_edit = protected_live.verify_live_protected_paths(
            self.repo, commit=C1, protected_paths=("tests/test_a.py",), git=g, checkpoint="pre_review",
        )
        self.assertEqual(res_edit.stop_reason, "repair_protected_path_dirty")
        prot.write_bytes(b"assert 1 == 1\n")

        # 3. Executable bit change on disk (including 0755 -> 0655 clearing owner S_IXUSR while group/other bits stay set).
        os.chmod(prot, 0o755)
        res_mode = protected_live.verify_live_protected_paths(
            self.repo, commit=C1, protected_paths=("tests/test_a.py",), git=g, checkpoint="pre_review",
        )
        self.assertEqual(res_mode.stop_reason, "repair_protected_path_dirty")
        g_exec = FakeGitOps([C1], branch="main")
        g_exec.trees_by_commit = {C1: [_row("tests/test_a.py", "100755", OID1, 14)]}
        g_exec.index_entries = [("H", "100755", OID1, 0, "tests/test_a.py")]
        g_exec.blobs_by_oid = {OID1: b"assert 1 == 1\n"}
        self.assertTrue(protected_live.verify_live_protected_paths(
            self.repo, commit=C1, protected_paths=("tests/test_a.py",), git=g_exec, checkpoint="pre_review",
        ).ok)
        os.chmod(prot, 0o655)
        self.assertEqual(
            protected_live.verify_live_protected_paths(
                self.repo, commit=C1, protected_paths=("tests/test_a.py",), git=g_exec, checkpoint="pre_review",
            ).stop_reason,
            "repair_protected_path_dirty",
        )
        os.chmod(prot, 0o644)

        # 4. Symlink substitution on disk.
        other = self.repo / "target.py"
        other.write_bytes(b"assert 1 == 1\n")
        prot.unlink()
        os.symlink(str(other), prot)
        res_sym = protected_live.verify_live_protected_paths(
            self.repo, commit=C1, protected_paths=("tests/test_a.py",), git=g, checkpoint="pre_review",
        )
        self.assertEqual(res_sym.stop_reason, "repair_protected_path_dirty")
        prot.unlink()
        prot.write_bytes(b"assert 1 == 1\n")

        # 5. Staged-only modification (index OID differs even though disk matches commit!).
        g.index_entries = [("H", "100644", OID2, 0, "tests/test_a.py")]
        res_stg = protected_live.verify_live_protected_paths(
            self.repo, commit=C1, protected_paths=("tests/test_a.py",), git=g, checkpoint="pre_review",
        )
        self.assertEqual(res_stg.stop_reason, "repair_protected_path_dirty")

        # 6. Unmerged / ambiguous stage != 0 in index.
        g.index_entries = [("M", "100644", OID1, 1, "tests/test_a.py"), ("M", "100644", OID2, 2, "tests/test_a.py")]
        res_unm = protected_live.verify_live_protected_paths(
            self.repo, commit=C1, protected_paths=("tests/test_a.py",), git=g, checkpoint="pre_review",
        )
        self.assertEqual(res_unm.stop_reason, "repair_protected_path_dirty")

        # 7. Sparse / skip-worktree index entry (both uppercase 'S' and lowercase 's' with assume-unchanged) -> unverified!
        for tag in ("S", "s"):
            g.index_entries = [(tag, "100644", OID1, 0, "tests/test_a.py")]
            res_sp = protected_live.verify_live_protected_paths(
                self.repo, commit=C1, protected_paths=("tests/test_a.py",), git=g, checkpoint="pre_review",
            )
            self.assertEqual(res_sp.stop_reason, "repair_protected_path_unverified")

        # 8. Sparse directory entry covering protected path -> unverified!
        for tag in ("S", "s"):
            g.index_entries = [(tag, "040000", OID1, 0, "tests/")]
            res_sdir = protected_live.verify_live_protected_paths(
                self.repo, commit=C1, protected_paths=("tests/test_a.py",), git=g, checkpoint="pre_review",
            )
            self.assertEqual(res_sdir.stop_reason, "repair_protected_path_unverified")

        # 9. Expected absent path created on disk -> dirty!
        g.index_entries = [("H", "100644", OID1, 0, "tests/test_a.py")]
        (self.repo / "tests" / "reserved.py").write_bytes(b"sneaky\n")
        res_abs = protected_live.verify_live_protected_paths(
            self.repo, commit=C1, protected_paths=("tests/reserved.py",), git=g, checkpoint="pre_review",
        )
        self.assertEqual(res_abs.stop_reason, "repair_protected_path_dirty")
        (self.repo / "tests" / "reserved.py").unlink()

        # 9b. Wrong-case parent directory on disk for reserved protected path when committed parent exists -> dirty!
        alt_repo = self.root / "alt_case_repo"
        (alt_repo / "Tests").mkdir(parents=True)
        (alt_repo / "Tests" / "future.py").write_bytes(b"wrong case parent\n")
        g_case = FakeGitOps([C1], branch="main")
        g_case.trees_by_commit = {C1: [_row("tests/other.py", "100644", OID1, 5)]}
        g_case.index_entries = [("H", "100644", OID1, 0, "tests/other.py")]
        g_case.blobs_by_oid = {OID1: b"other"}
        res_wcase = protected_live.verify_live_protected_paths(
            alt_repo, commit=C1, protected_paths=("tests/future.py",), git=g_case, checkpoint="pre_review",
        )
        self.assertEqual(res_wcase.stop_reason, "repair_protected_path_dirty")

        # 9c. Dual-case tracked siblings: staged edit on unprotected sibling must NOT fail protected exact path!
        sib_repo = self.root / "sib_repo"
        (sib_repo / "tests").mkdir(parents=True)
        (sib_repo / "tests" / "Test.py").write_bytes(b"prot\n")
        os.chmod(sib_repo / "tests" / "Test.py", 0o644)
        g_sib = FakeGitOps([C1], branch="main")
        g_sib.trees_by_commit = {
            C1: [_row("tests/Test.py", "100644", OID1, 5), _row("tests/test.py", "100644", OID1, 5)],
        }
        g_sib.index_entries = [
            ("H", "100644", OID1, 0, "tests/Test.py"),
            ("H", "100644", OID2, 0, "tests/test.py"),  # staged edit on unprotected sibling only
        ]
        g_sib.blobs_by_oid = {OID1: b"prot\n"}
        res_sib = protected_live.verify_live_protected_paths(
            sib_repo, commit=C1, protected_paths=("tests/Test.py",), git=g_sib, checkpoint="pre_review",
        )
        self.assertTrue(res_sib.ok)

        # 10. Incomplete / failing Git index inspection or shared deadline expiry -> unverified!
        g_err = FakeGitOps([C1], branch="main")
        g_err.trees_by_commit = g.trees_by_commit
        with mock.patch.object(g_err, "ls_files_index", side_effect=repair_auth.Refused("pipe not drained")):
            res_u = protected_live.verify_live_protected_paths(
                self.repo, commit=C1, protected_paths=("tests/test_a.py",), git=g_err, checkpoint="pre_review",
            )
            self.assertEqual(res_u.stop_reason, "repair_protected_path_unverified")

        now_t = [0.0]
        orig_read_blob = g.read_blob
        def _slow_blob(repo, oid, timeout=30.0, **kw):
            now_t[0] = 50.0  # exhaust deadline during final blob read
            return orig_read_blob(repo, oid, timeout=timeout, **kw)
        with mock.patch.object(g, "read_blob", side_effect=_slow_blob):
            res_to = protected_live.verify_live_protected_paths(
                self.repo, commit=C1, protected_paths=("tests/test_a.py",), git=g, checkpoint="pre_review",
                deadline=10.0, clock=lambda: now_t[0],
            )
            self.assertEqual(res_to.stop_reason, "repair_protected_path_unverified")

        self.assertIn("repair_protected_path_dirty", REPAIR_AUTH_STOP_REASONS)
        self.assertIn("repair_protected_path_unverified", REPAIR_AUTH_STOP_REASONS)

    def test_provisional_accept_refused_via_cli_and_masked_report_output(self) -> None:
        from test_loop_and_cli import FakeGitOps
        which = lambda exe: f"/usr/bin/{exe}" if exe in ("codex", "claude") else None

        sec_tok = "ghp_A1b2C3d4E5f6G7h8J9k0L1m2N3o4P5q6R7s8"
        prot_rel = f"tests/{sec_tok}.py"
        (self.repo / "tests").mkdir()
        prot_file = self.repo / prot_rel
        prot_file.write_bytes(b"orig\n")
        scope_p = self._write_scope("accept_refuse.json", [prot_rel])

        # Supplied C1 starts clean before Round 0 review; during review, an external edit dirties prot_file,
        # and reviewer returns ACCEPT with 1 disclosed caveat. Controller MUST refuse acceptance!
        g = FakeGitOps([C1, C1, C1, C1, C1], branch="main")
        g.trees_by_commit = {BASE: [_row(prot_rel, "100644", OID1, 5)], C1: [_row(prot_rel, "100644", OID1, 5)]}
        g.index_entries = [("H", "100644", OID1, 0, prot_rel)]
        g.blobs_by_oid = {OID1: b"orig\n"}

        class _DirtyDuringAcceptRunner:
            def run(self, argv, *, cwd, timeout_seconds, env=None):
                md = g.staged_calls[-1]["review_md_text"]
                nonce = md.split("===BEGIN-SORTIE-REVIEW-", 1)[1].split("===", 1)[0]
                b_m, e_m = review.make_markers(nonce)
                # Dirty the protected file right before pre_accept recheck!
                prot_file.write_bytes(b"modified-uncommitted\n")
                payload = {
                    "schema": REVIEW_SCHEMA, "verdict": "ACCEPT", "target": {"kind": "commit", "commit": C1},
                    "requirements": [
                        {"asked": "feature works", "status": "met", "where": "app.py:1"},
                        {"asked": "note", "status": "disclosed", "where": "app.py:2"},
                    ],
                    "findings": [], "prior": [],
                    "runs": [{"command": "pytest", "ran": True, "exit_code": 0, "summary": "ok", "why": ""}],
                    "examined": ["change.patch"], "not_examined": [],
                }
                return ExecResult(0, False, 1.0, _claude_stdout(f"{b_m}\n{json.dumps(payload)}\n{e_m}"), b"")

        out_dir = self.root / "out-refuse-accept"
        out_buf = io.StringIO()
        with redirect_stdout(out_buf), redirect_stderr(io.StringIO()):
            rc = cli.main(
                ["run", str(self.repo), str(self.direction), "--builder", "codex:gpt-6.1-sol", "--reviewer", "claude:claude-sonnet-5-5",
                 "--review-existing", BASE, "--repair-scope", str(scope_p), "--out", str(out_dir)],
                which=which, runner=_DirtyDuringAcceptRunner(), git_ops=g, admission=LocalAdmission(stream=io.StringIO()),
            )
        self.assertEqual(rc, 1)
        rep = json.loads((out_dir / "report.json").read_text(encoding="utf-8"))
        self.assertFalse(rep["accepted"])
        self.assertEqual(rep["accepted_not_checked"], 0)
        self.assertEqual(rep["accepted_disclosed"], 0)
        self.assertEqual(rep["stop_reason"], "repair_protected_path_dirty")
        self.assertEqual(rep["rounds"][0]["review"]["verdict"], "ACCEPT")  # raw review untouched!
        self.assertEqual(prot_file.read_bytes(), b"modified-uncommitted\n")  # local bytes preserved!
        self.assertEqual(g.restore_calls, [])  # zero destructive reset!

        md = (out_dir / "report.md").read_text(encoding="utf-8")
        self.assertIn("NOT ACCEPTED (repair_protected_path_dirty)", md)
        self.assertIn("ACCEPT (controller refused)", md)
        self.assertIn("Controller check (`pre_accept`): refused (`repair_protected_path_dirty`)", md)
        self.assertNotIn(sec_tok, (out_dir / "report.json").read_text(encoding="utf-8"))
        self.assertNotIn(sec_tok, md)

    def test_supplied_round0_pre_review_blocks_dirty_and_restore_veto_scenarios(self) -> None:
        from test_loop_and_cli import FakeGitOps

        (self.repo / "tests").mkdir()
        prot = self.repo / "tests" / "test_prot.py"
        prot.write_bytes(b"orig\n")
        scope_p = self._write_scope("veto.json", ["tests/test_prot.py"])

        # 1. Supplied round 0 pre-review catches hidden edit BEFORE launching reviewer (0 calls)!
        prot.write_bytes(b"hidden-edit\n")
        g0 = FakeGitOps([C1, C1], branch="main")
        g0.trees_by_commit = {BASE: [_row("tests/test_prot.py", "100644", OID1, 5)], C1: [_row("tests/test_prot.py", "100644", OID1, 5)]}
        g0.index_entries = [("H", "100644", OID1, 0, "tests/test_prot.py")]
        g0.blobs_by_oid = {OID1: b"orig\n"}
        calls0: list[str] = []

        class _FailIfCalled:
            def run(self, argv, **kw):
                calls0.append(Path(argv[0]).name)
                raise AssertionError("reviewer must not run when supplied round 0 protected path is dirty")

        rep0 = loop.run_loop(
            RunConfig(
                repo=self.repo, direction_path=self.direction, builder=self.builder, reviewer=self.reviewer,
                max_repairs=0, out_dir=self.root / "out-r0-dirty", review_existing_base=BASE, repair_scope_path=scope_p,
            ),
            runner=_FailIfCalled(), git_ops=g0, admission=LocalAdmission(stream=io.StringIO()), progress=io.StringIO(),
        )
        self.assertEqual(rep0["stop_reason"], "repair_protected_path_dirty")
        self.assertEqual(calls0, [])
        self.assertEqual(prot.read_bytes(), b"hidden-edit\n")

        # 2. Restore veto: hidden edit + early builder failure -> ZERO restore_commit calls!
        prot.write_bytes(b"orig\n")
        g_bf = FakeGitOps([C1] * 10, branch="main")
        g_bf.trees_by_commit = {
            BASE: [_row("tests/test_prot.py", "100644", OID1, 5)],
            C1: [_row("tests/test_prot.py", "100644", OID1, 5)],
            C2: [_row("tests/test_prot.py", "100644", OID1, 5)],
        }
        g_bf.index_entries = [("H", "100644", OID1, 0, "tests/test_prot.py")]
        g_bf.blobs_by_oid = {OID1: b"orig\n"}

        class _HiddenEditOnBuilderFail:
            def run(self, argv, *, cwd, timeout_seconds, env=None):
                exe = Path(argv[0]).name
                if exe == "codex":
                    # Builder commits C2, leaves a hidden edit, AND times out!
                    g_bf.heads = [C2] * 10
                    prot.write_bytes(b"precious-hidden-edit\n")
                    return ExecResult(None, True, 1.0, b"", b"")
                md = g_bf.staged_calls[-1]["review_md_text"]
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

        rep_bf = loop.run_loop(
            RunConfig(
                repo=self.repo, direction_path=self.direction, builder=self.builder, reviewer=self.reviewer,
                max_repairs=1, out_dir=self.root / "out-bf-hidden", review_existing_base=BASE, repair_scope_path=scope_p,
            ),
            runner=_HiddenEditOnBuilderFail(), git_ops=g_bf, admission=LocalAdmission(stream=io.StringIO()), progress=io.StringIO(),
        )
        self.assertEqual(rep_bf["stop_reason"], "builder_timeout")
        self.assertEqual(g_bf.restore_calls, [])  # ZERO reset attempts!
        self.assertFalse(rep_bf["preserved_initial_commit"])
        self.assertEqual(prot.read_bytes(), b"precious-hidden-edit\n")

        # 3. Restore veto: committed boundary violation + hidden live edit -> ZERO restore_commit calls!
        prot.write_bytes(b"orig\n")
        g_cv = FakeGitOps([C1] * 10, branch="main")
        g_cv.trees_by_commit = {
            BASE: [_row("tests/test_prot.py", "100644", OID1, 5)],
            C1: [_row("tests/test_prot.py", "100644", OID1, 5)],
            C2: [_row("tests/test_prot.py", "100644", OID2, 5)],
        }
        g_cv.index_entries = [("H", "100644", OID1, 0, "tests/test_prot.py")]
        g_cv.blobs_by_oid = {OID1: b"orig\n", OID2: b"comm\n"}
        g_cv.name_status_by_pair = {(C1, C2): [("M", "tests/test_prot.py")]}

        class _CommittedPlusHidden:
            def run(self, argv, *, cwd, timeout_seconds, env=None):
                exe = Path(argv[0]).name
                if exe == "codex":
                    g_cv.heads = [C2] * 10
                    g_cv.index_entries = [("H", "100644", OID2, 0, "tests/test_prot.py")]
                    prot.write_bytes(b"extra-uncommitted\n")
                    return ExecResult(0, False, 1.0, _codex_stdout("repaired"), b"")
                md = g_cv.staged_calls[-1]["review_md_text"]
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

        rep_cv = loop.run_loop(
            RunConfig(
                repo=self.repo, direction_path=self.direction, builder=self.builder, reviewer=self.reviewer,
                max_repairs=1, out_dir=self.root / "out-cv-hidden", review_existing_base=BASE, repair_scope_path=scope_p,
            ),
            runner=_CommittedPlusHidden(), git_ops=g_cv, admission=LocalAdmission(stream=io.StringIO()), progress=io.StringIO(),
        )
        self.assertEqual(rep_cv["stop_reason"], "repair_test_boundary_violation")
        self.assertEqual(g_cv.restore_calls, [])  # pre_restore vetoed reset!
        self.assertFalse(rep_cv["preserved_initial_commit"])
        self.assertEqual(prot.read_bytes(), b"extra-uncommitted\n")

        # 4. Restore veto: interrupted check (completed=False) -> ZERO restore_commit calls!
        g_int = FakeGitOps([C2], branch="main")
        final_c, pfields = repair_auth.restore_initial_commit_if_safe(
            repo=self.repo, git=g_int, candidate_head=C1, final_commit=C2, initial_branch="main",
            rounds=[
                {"round": 0, "supplied": True, "review": {"cleanup_confirmed": True, "mutated_live_repo": False, "launched": True, "mutation_checked": True, "scratch_removed": True}},
                {"round": 1, "builder_cleanup_confirmed": True, "protected_path_checks": [{"checkpoint": "pre_review", "started": True, "completed": False, "ok": False}]},
            ],
            interrupted=False, host_error=None, stop_reason="repair_protected_path_unverified",
            run_deadline=100.0, clock=lambda: 0.0,
        )
        self.assertEqual(g_int.restore_calls, [])
        self.assertFalse(pfields["preserved_initial_commit"])
        self.assertEqual(final_c, C2)

        # 5. Skip reset entirely when already cleanly at supplied commit C1, but check status for tracked dirt!
        g_same = FakeGitOps([C1], branch="main")
        final_s, pfields_s = repair_auth.restore_initial_commit_if_safe(
            repo=self.repo, git=g_same, candidate_head=C1, final_commit=C1, initial_branch="main",
            rounds=[
                {"round": 0, "supplied": True, "review": {"cleanup_confirmed": True, "mutated_live_repo": False, "launched": True, "mutation_checked": True, "scratch_removed": True}},
                {"round": 1, "builder_cleanup_confirmed": True},
            ],
            interrupted=False, host_error=None, stop_reason="no_new_commit",
            run_deadline=100.0, clock=lambda: 0.0,
        )
        self.assertEqual(g_same.restore_calls, [])  # Skipped reset!
        self.assertTrue(pfields_s["preserved_initial_commit"])
        self.assertEqual(final_s, C1)

        # 5b. HEAD == C1 with uncommitted tracked edit -> preserved_initial_commit=False (never claim clean preserve!).
        g_dirty_same = FakeGitOps([C1], branch="main", statuses=[[" M app.py"]])
        final_ds, pf_ds = repair_auth.restore_initial_commit_if_safe(
            repo=self.repo, git=g_dirty_same, candidate_head=C1, final_commit=C1, initial_branch="main",
            rounds=[
                {"round": 0, "supplied": True, "review": {"cleanup_confirmed": True, "mutated_live_repo": False, "launched": True, "mutation_checked": True, "scratch_removed": True}},
                {"round": 1, "builder_cleanup_confirmed": True},
            ],
            interrupted=False, host_error=None, stop_reason="no_new_commit",
            run_deadline=100.0, clock=lambda: 0.0,
        )
        self.assertEqual(g_dirty_same.restore_calls, [])
        self.assertFalse(pf_ds["preserved_initial_commit"])
        self.assertIn("tracked or staged edits", pf_ds.get("preserve_skipped_reason") or "")
        self.assertEqual(final_ds, C1)

        # 5c. HEAD == C1 with untracked-only file -> preserved_initial_commit=True and records leftover_untracked_paths.
        g_untr_same = FakeGitOps([C1], branch="main", statuses=[["?? note.txt"]])
        _, pf_us = repair_auth.restore_initial_commit_if_safe(
            repo=self.repo, git=g_untr_same, candidate_head=C1, final_commit=C1, initial_branch="main",
            rounds=[
                {"round": 0, "supplied": True, "review": {"cleanup_confirmed": True, "mutated_live_repo": False, "launched": True, "mutation_checked": True, "scratch_removed": True}},
                {"round": 1, "builder_cleanup_confirmed": True},
            ],
            interrupted=False, host_error=None, stop_reason="no_new_commit",
            run_deadline=100.0, clock=lambda: 0.0,
        )
        self.assertEqual(g_untr_same.restore_calls, [])
        self.assertTrue(pf_us["preserved_initial_commit"])
        self.assertEqual(pf_us.get("leftover_untracked_paths"), ["?? note.txt"])

        # 5d. HEAD == C1 with status error -> preserved_initial_commit=False + preserve_error.
        from sortie_kit.models import Refused
        g_err_same = FakeGitOps([C1], branch="main")
        with mock.patch.object(g_err_same, "status", side_effect=Refused("status failed")):
            _, pf_es = repair_auth.restore_initial_commit_if_safe(
                repo=self.repo, git=g_err_same, candidate_head=C1, final_commit=C1, initial_branch="main",
                rounds=[
                    {"round": 0, "supplied": True, "review": {"cleanup_confirmed": True, "mutated_live_repo": False, "launched": True, "mutation_checked": True, "scratch_removed": True}},
                    {"round": 1, "builder_cleanup_confirmed": True},
                ],
                interrupted=False, host_error=None, stop_reason="no_new_commit",
                run_deadline=100.0, clock=lambda: 0.0,
            )
        self.assertFalse(pf_es["preserved_initial_commit"])
        self.assertIn("status failed", pf_es.get("preserve_error") or "")

        # 5e. HEAD == C1 with deadline exhausted -> preserved_initial_commit=False + deadline skipped reason.
        g_dl_same = FakeGitOps([C1], branch="main")
        ticks = iter([0.0, 0.0, 0.0, 200.0])
        _, pf_dl = repair_auth.restore_initial_commit_if_safe(
            repo=self.repo, git=g_dl_same, candidate_head=C1, final_commit=C1, initial_branch="main",
            rounds=[
                {"round": 0, "supplied": True, "review": {"cleanup_confirmed": True, "mutated_live_repo": False, "launched": True, "mutation_checked": True, "scratch_removed": True}},
                {"round": 1, "builder_cleanup_confirmed": True},
            ],
            interrupted=False, host_error=None, stop_reason="no_new_commit",
            run_deadline=100.0, clock=lambda: next(ticks),
        )
        self.assertFalse(pf_dl["preserved_initial_commit"])
        self.assertIn("deadline exhausted", pf_dl.get("preserve_skipped_reason") or "")

    def test_checkpoint_pin_drift_out_overlap_interrupt_and_masked_display(self) -> None:
        from test_loop_and_cli import FakeGitOps
        from sortie_kit import review_phase

        which = lambda exe: f"/usr/bin/{exe}" if exe in ("codex", "claude") else None
        sec_tok = "ghp_Z9y8X7w6V5u4T3s2R1q0P9o8N7m6L5k4J3i2"
        prot_rel = f"results/{sec_tok}.md"
        (self.repo / "results").mkdir()
        prot_file = self.repo / prot_rel
        prot_file.write_bytes(b"precious\n")
        scope_p = self._write_scope("overlap_scope.json", [prot_rel, "results/report.json"])

        # 1. --out overlapping protected_paths inside repo is refused BEFORE creating/overwriting files (dry-run and live).
        g_ov = FakeGitOps([C1, C1], branch="main")
        g_ov.trees_by_commit = {BASE: [_row(prot_rel, "100644", OID1, 9)], C1: [_row(prot_rel, "100644", OID1, 9)]}
        for extra_flags in (["--dry-run"], []):
            err_buf = io.StringIO()
            with redirect_stdout(io.StringIO()), redirect_stderr(err_buf):
                rc_ov = cli.main(
                    ["run", str(self.repo), str(self.direction), "--builder", "codex:gpt-6.1-sol", "--reviewer", "claude:claude-sonnet-5-5",
                     "--review-existing", BASE, "--repair-scope", str(scope_p), "--out", str(self.repo / "results"), *extra_flags],
                    which=which, git_ops=g_ov, admission=LocalAdmission(stream=io.StringIO()),
                )
            self.assertEqual(rc_ov, 2)
            self.assertIn("overlaps protected path", err_buf.getvalue())
            self.assertNotIn(sec_tok, err_buf.getvalue())
            self.assertEqual(prot_file.read_bytes(), b"precious\n")
            self.assertFalse((self.repo / "results" / "report.json").exists())

        # 2. Dry-run admission and report.md render masked per-path classifications (M8).
        adm_buf = io.StringIO()
        g_dry = FakeGitOps([C1, C1], branch="main")
        g_dry.trees_by_commit = {BASE: [_row(prot_rel, "100644", OID1, 9)], C1: [_row(prot_rel, "100644", OID1, 9)]}
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            rc_dry = cli.main(
                ["run", str(self.repo), str(self.direction), "--builder", "codex:gpt-6.1-sol", "--reviewer", "claude:claude-sonnet-5-5",
                 "--review-existing", BASE, "--repair-scope", str(scope_p), "--out", str(self.root / "safe-out-dry"), "--dry-run"],
                which=which, git_ops=g_dry, admission=LocalAdmission(stream=adm_buf),
            )
        self.assertEqual(rc_dry, 0)
        adm_text = adm_buf.getvalue()
        self.assertIn("protected_path:", adm_text)
        self.assertIn("(candidate_file)", adm_text)
        self.assertIn("(reserved_future)", adm_text)
        self.assertNotIn(sec_tok, adm_text)

        # 3. HEAD drift occurring INSIDE read_blob during pre_accept -> repair_auth_stale, ACCEPT refused,
        #    round heading says ACCEPT (controller refused) + Controller refusal, and drift vetoes restore (B1 + M9)!
        (self.repo / "tests").mkdir()
        p_file = self.repo / "tests" / "a.py"
        p_file.write_bytes(b"ok\n")
        scope_drift = self._write_scope("drift_scope.json", ["tests/a.py"])
        g_drift = FakeGitOps([C1, C1, C1, C1, C1, C1], branch="main")
        g_drift.trees_by_commit = {BASE: [_row("tests/a.py", "100644", OID1, 3)], C1: [_row("tests/a.py", "100644", OID1, 3)]}
        g_drift.index_entries = [("H", "100644", OID1, 0, "tests/a.py")]
        g_drift.blobs_by_oid = {OID1: b"ok\n"}
        blob_calls = [0]
        orig_blob = g_drift.read_blob
        def _drift_on_second_blob(repo, oid, timeout=30.0, **kw):
            blob_calls[0] += 1
            if blob_calls[0] == 2:
                # HEAD moves mid-check during pre_accept!
                g_drift.heads = [C2, C2, C2]
            return orig_blob(repo, oid, timeout=timeout, **kw)
        g_drift.read_blob = _drift_on_second_blob  # type: ignore[method-assign]

        class _AcceptRunner:
            def run(self, argv, *, cwd, timeout_seconds, env=None):
                md = g_drift.staged_calls[-1]["review_md_text"]
                nonce = md.split("===BEGIN-SORTIE-REVIEW-", 1)[1].split("===", 1)[0]
                b_m, e_m = review.make_markers(nonce)
                payload = {
                    "schema": REVIEW_SCHEMA, "verdict": "ACCEPT", "target": {"kind": "commit", "commit": C1},
                    "requirements": [{"asked": "works", "status": "met", "where": "a.py:1"}],
                    "findings": [], "prior": [],
                    "runs": [{"command": "pytest", "ran": True, "exit_code": 0, "summary": "ok", "why": ""}],
                    "examined": ["change.patch"], "not_examined": [],
                }
                return ExecResult(0, False, 1.0, _claude_stdout(f"{b_m}\n{json.dumps(payload)}\n{e_m}"), b"")

        out_drift = self.root / "out-drift"
        rep_drift = loop.run_loop(
            RunConfig(
                repo=self.repo, direction_path=self.direction, builder=self.builder, reviewer=self.reviewer,
                max_repairs=0, out_dir=out_drift, review_existing_base=BASE, repair_scope_path=scope_drift,
            ),
            runner=_AcceptRunner(), git_ops=g_drift, admission=LocalAdmission(stream=io.StringIO()), progress=io.StringIO(),
        )
        self.assertFalse(rep_drift["accepted"])
        self.assertEqual(rep_drift["stop_reason"], "repair_auth_stale")
        self.assertEqual(rep_drift.get("observed_final_head"), C2)
        self.assertEqual(g_drift.restore_calls, [])
        md_drift = (out_drift / "report.md").read_text(encoding="utf-8")
        self.assertIn("ACCEPT (controller refused)", md_drift)
        self.assertIn("Controller check (`pre_accept`): refused (`repair_auth_stale`)", md_drift)
        self.assertIn("- Protected paths: `tests/a.py` (candidate_file)", md_drift)
        self.assertIn(f"- Observed final HEAD: `{C2[:12]}` (moved after review)", md_drift)
        # had_identity_drift vetoes restore even when HEAD later appears at C2 on main and stop_reason is ordinary!
        g_drift_res = FakeGitOps([C2, C2], branch="main")
        _, pf_drift = repair_auth.restore_initial_commit_if_safe(
            repo=self.repo, git=g_drift_res, candidate_head=C1, final_commit=C2, initial_branch="main",
            rounds=[
                {"round": 0, "supplied": True, "review": {"cleanup_confirmed": True, "mutated_live_repo": False, "launched": True, "mutation_checked": True, "scratch_removed": True}},
                {"round": 1, "builder_cleanup_confirmed": True},
            ],
            interrupted=False, host_error=None, stop_reason="max_repairs_exhausted",
            had_identity_drift=True, run_deadline=100.0, clock=lambda: 0.0,
        )
        self.assertEqual(g_drift_res.restore_calls, [])
        self.assertFalse(pf_drift["preserved_initial_commit"])

        # 4. KeyboardInterrupt inside pre_restore writes report.json + report.md, does zero reset, AND re-raises (M4)!
        g_ki = FakeGitOps([C1] * 10, branch="main")
        g_ki.trees_by_commit = {
            BASE: [_row("tests/a.py", "100644", OID1, 3)],
            C1: [_row("tests/a.py", "100644", OID1, 3)],
            C2: [_row("tests/a.py", "100644", OID2, 3)],
        }
        g_ki.index_entries = [("H", "100644", OID1, 0, "tests/a.py")]
        g_ki.blobs_by_oid = {OID1: b"ok\n", OID2: b"no\n"}
        g_ki.name_status_by_pair = {(C1, C2): [("M", "tests/a.py")]}

        class _ChangesThenCommit:
            def run(self, argv, *, cwd, timeout_seconds, env=None):
                exe = Path(argv[0]).name
                if exe == "codex":
                    g_ki.heads = [C2] * 10
                    g_ki.index_entries = [("H", "100644", OID2, 0, "tests/a.py")]
                    p_file.write_bytes(b"no\n")
                    return ExecResult(0, False, 1.0, _codex_stdout("repaired"), b"")
                md = g_ki.staged_calls[-1]["review_md_text"]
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

        out_ki = self.root / "out-ki"
        orig_verify = protected_live.verify_live_protected_paths
        def _ki_on_pre_restore(*args, **kwargs):
            if kwargs.get("checkpoint") == "pre_restore":
                raise KeyboardInterrupt("user ctrl-c during pre_restore")
            return orig_verify(*args, **kwargs)

        from sortie_kit import restore_guard
        with mock.patch.object(restore_guard, "verify_live_protected_paths", side_effect=_ki_on_pre_restore):
            with self.assertRaises(KeyboardInterrupt):
                loop.run_loop(
                    RunConfig(
                        repo=self.repo, direction_path=self.direction, builder=self.builder, reviewer=self.reviewer,
                        max_repairs=1, out_dir=out_ki, review_existing_base=BASE, repair_scope_path=scope_drift,
                    ),
                    runner=_ChangesThenCommit(), git_ops=g_ki, admission=LocalAdmission(stream=io.StringIO()), progress=io.StringIO(),
                )
        self.assertEqual(g_ki.restore_calls, [])
        rep_ki = json.loads((out_ki / "report.json").read_text(encoding="utf-8"))
        self.assertEqual(rep_ki["stop_reason"], "repair_test_boundary_violation")
        self.assertTrue(rep_ki["restore_interrupted"])
        self.assertFalse(rep_ki["preserved_initial_commit"])
        self.assertTrue((out_ki / "report.md").exists())

        # 5. Unstarted budget-exhausted review (_empty_review with scratch_removed=True) does NOT veto restore (M10)!
        empty_rev = review_phase._empty_review("budget_exhausted", scratch_removed=True)
        self.assertTrue(empty_rev["scratch_removed"])
        p_file.write_bytes(b"ok\n")
        g_m10 = FakeGitOps([C2, C2, C2], branch="main")
        g_m10.trees_by_commit = {C2: [_row("tests/a.py", "100644", OID1, 3)]}
        g_m10.index_entries = [("H", "100644", OID1, 0, "tests/a.py")]
        g_m10.blobs_by_oid = {OID1: b"ok\n"}
        m10_scope = repair_auth.RepairScope(
            path=scope_drift, scope_sha256="a" * 64, direction_sha256=self.dir_sha,
            base_commit=BASE, protected_behaviors=(), protected_paths=("tests/a.py",),
        )
        final_m10, pf_m10 = repair_auth.restore_initial_commit_if_safe(
            repo=self.repo, git=g_m10, candidate_head=C1, final_commit=C2, initial_branch="main",
            rounds=[
                {"round": 0, "supplied": True, "review": {"cleanup_confirmed": True, "mutated_live_repo": False, "launched": True, "mutation_checked": True, "scratch_removed": True}},
                {"round": 1, "builder_cleanup_confirmed": True, "review": empty_rev},
            ],
            interrupted=False, host_error=None, stop_reason="budget_exhausted",
            scope=m10_scope, run_deadline=100.0, clock=lambda: 0.0,
        )
        self.assertEqual(g_m10.restore_calls, [(C1, "main")])
        self.assertTrue(pf_m10["preserved_initial_commit"])
        self.assertEqual(final_m10, C1)

    def test_refused_scope_preserves_report_under_symlinked_parent(self) -> None:
        from test_loop_and_cli import FakeGitOps
        from sortie_kit.models import Refused

        for name, parent in (("local", self.repo), ("outside", self.root)):
            with self.subTest(name=name):
                out = parent / "private-destination"
                out.mkdir()
                report = out / "report.md"
                report.write_bytes(b"operator notes\n")
                (self.repo / name).symlink_to(out, target_is_directory=True)
                scope = self._write_scope(name + ".json", [name + "/report.md"])
                git = FakeGitOps([C1], branch="main")
                git.trees_by_commit = {C1: [_row(name, "120000")]}
                err = io.StringIO()
                with redirect_stdout(io.StringIO()), redirect_stderr(err):
                    rc = cli.main(
                        ["run", str(self.repo), str(self.direction), "--builder", "codex:gpt-6.1-sol",
                         "--reviewer", "claude:claude-sonnet-5-5", "--review-existing", BASE,
                         "--repair-scope", str(scope), "--out", str(out)],
                        git_ops=git, which=lambda exe: f"/usr/bin/{exe}",
                        admission=LocalAdmission(stream=io.StringIO()),
                        sandbox_check=lambda *a, **kw: self.fail("unexpected probe"),
                    )
                self.assertEqual(report.read_bytes(), b"operator notes\n")
                self.assertFalse((out / "report.json").exists())
                self.assertEqual(rc, 2)
                self.assertIn("overlaps protected path", err.getvalue())
                self.assertNotIn("private-destination", err.getvalue())
                with self.assertRaisesRegex(Refused, "overlaps protected path"):
                    protected_paths.check_out_dir_overlap(self.repo / name, self.repo, (name + "/report.md",))
                protected_paths.check_out_dir_overlap(out, self.repo, (name,))
                protected_paths.check_out_dir_overlap(out, self.repo, (name + "-other/report.md",))

    def test_codex_r2_closure_regressions(self) -> None:
        from test_loop_and_cli import FakeGitOps
        from sortie_kit import git_ops, report as report_mod, restore_guard

        which = lambda exe: f"/usr/bin/{exe}" if exe in ("codex", "claude") else None

        # 1. B3 (part A): INVALID scope (declaring directory 'tests' + 'results/report.md') STILL refuses --out <repo>/results!
        (self.repo / "tests").mkdir()
        (self.repo / "results").mkdir()
        precious_md = self.repo / "results" / "report.md"
        precious_md.write_bytes(b"DO NOT OVERWRITE\n")
        bad_scope = self._write_scope("bad_overlap.json", ["tests", "results/report.md"])
        g_b3 = FakeGitOps([C1, C1], branch="main")
        g_b3.trees_by_commit = {
            BASE: [_row("tests/a.py", "100644", OID1, 2)],
            C1: [_row("tests/a.py", "100644", OID1, 2)],
        }
        err_b3 = io.StringIO()
        with redirect_stdout(io.StringIO()), redirect_stderr(err_b3):
            rc_b3 = cli.main(
                ["run", str(self.repo), str(self.direction), "--builder", "codex:gpt-6.1-sol", "--reviewer", "claude:claude-sonnet-5-5",
                 "--review-existing", BASE, "--repair-scope", str(bad_scope), "--out", str(self.repo / "results")],
                which=which, git_ops=g_b3, admission=LocalAdmission(stream=io.StringIO()),
            )
        self.assertEqual(rc_b3, 2)
        self.assertIn("overlaps protected path", err_b3.getvalue())
        self.assertEqual(precious_md.read_bytes(), b"DO NOT OVERWRITE\n")

        # 2. B3 (part B): OutDir refuses writing if directory is renamed/moved after open!
        od_path = self.root / "movable_out"
        od = report_mod.OutDir(od_path)
        try:
            moved_path = self.root / "moved_into_protected"
            os.rename(od_path, moved_path)
            with self.assertRaises(repair_auth.Refused):
                od.write_text("report.md", "should not write through renamed fd")
            self.assertFalse((moved_path / "report.md").exists())
        finally:
            od.close()

        # 3. N1: Committed wrong-case obstruction tests/Future.py with local CRLF diff -> dirty (vetoes restore)!
        n1_repo = self.root / "n1_repo"
        (n1_repo / "tests").mkdir(parents=True)
        (n1_repo / "tests" / "Future.py").write_bytes(b"line1\r\n")
        os.chmod(n1_repo / "tests" / "Future.py", 0o644)
        g_n1 = FakeGitOps([C2], branch="main")
        g_n1.trees_by_commit = {C2: [_row("tests/Future.py", "100644", OID1, 6)]}
        g_n1.index_entries = [("H", "100644", OID1, 0, "tests/Future.py")]
        g_n1.blobs_by_oid = {OID1: b"line1\n"}  # committed LF vs disk CRLF
        res_n1 = protected_live.verify_live_protected_paths(
            n1_repo, commit=C2, protected_paths=("tests/future.py",), git=g_n1, checkpoint="pre_restore",
        )
        self.assertEqual(res_n1.stop_reason, "repair_protected_path_dirty")
        # Once disk matches committed LF bytes cleanly, pre_restore passes!
        (n1_repo / "tests" / "Future.py").write_bytes(b"line1\n")
        res_n1_ok = protected_live.verify_live_protected_paths(
            n1_repo, commit=C2, protected_paths=("tests/future.py",), git=g_n1, checkpoint="pre_restore",
        )
        self.assertTrue(res_n1_ok.ok)

        # 4. N2: Direct preloaded RepairScope with './tests/prot.py' rejected identically to file-loaded scope!
        bad_preloaded = repair_auth.RepairScope(
            path=bad_scope, scope_sha256="a" * 64, direction_sha256=self.dir_sha,
            base_commit=BASE, protected_behaviors=(), protected_paths=("./tests/a.py",),
        )
        rep_n2 = loop.run_loop(
            RunConfig(
                repo=self.repo, direction_path=self.direction, builder=self.builder, reviewer=self.reviewer,
                max_repairs=0, out_dir=self.root / "out-n2", review_existing_base=BASE, repair_scope=bad_preloaded,
            ),
            git_ops=g_b3, admission=LocalAdmission(stream=io.StringIO()), progress=io.StringIO(),
        )
        self.assertEqual(rep_n2["stop_reason"], "repair_auth_contradictory")

        # 5. M3 (Minor 1): Newly staged unrelated case sibling 'tests/test.py' when exact protected 'tests/Test.py' is unchanged -> OK!
        m3_repo = self.root / "m3_sib_repo"
        (m3_repo / "tests").mkdir(parents=True)
        (m3_repo / "tests" / "Test.py").write_bytes(b"prot\n")
        os.chmod(m3_repo / "tests" / "Test.py", 0o644)
        g_m3 = FakeGitOps([C1], branch="main")
        g_m3.trees_by_commit = {C1: [_row("tests/Test.py", "100644", OID1, 5)]}
        g_m3.index_entries = [
            ("H", "100644", OID1, 0, "tests/Test.py"),
            ("H", "100644", OID2, 0, "tests/test.py"),  # brand-new staged sibling
        ]
        g_m3.blobs_by_oid = {OID1: b"prot\n"}
        self.assertTrue(
            protected_live.verify_live_protected_paths(
                m3_repo, commit=C1, protected_paths=("tests/Test.py",), git=g_m3, checkpoint="pre_review",
            ).ok
        )

        # 6. M5: Deadline exhausted DURING post-verification git.head() -> repair_protected_path_unverified (NOT accepted)!
        clock_t = [0.0]
        g_m5 = FakeGitOps([C1, C1, C1], branch="main")
        g_m5.trees_by_commit = {C1: [_row("tests/Test.py", "100644", OID1, 5)]}
        g_m5.index_entries = [("H", "100644", OID1, 0, "tests/Test.py")]
        g_m5.blobs_by_oid = {OID1: b"prot\n"}
        hd_calls = [0]
        orig_hd = g_m5.head
        def _slow_head(repo, *, timeout=30.0):
            hd_calls[0] += 1
            res_h = orig_hd(repo, timeout=timeout)
            if hd_calls[0] == 2:
                clock_t[0] = 50.0  # exhaust deadline inside post-verification HEAD query!
            return res_h
        g_m5.head = _slow_head  # type: ignore[method-assign]
        m5_scope = repair_auth.RepairScope(
            path=bad_scope, scope_sha256="a" * 64, direction_sha256=self.dir_sha,
            base_commit=BASE, protected_behaviors=(), protected_paths=("tests/Test.py",),
        )
        rnd_m5: dict = {}
        m5_reason = restore_guard.run_live_checkpoint(
            repo=m3_repo, commit=C1, scope=m5_scope, git=g_m5, checkpoint="pre_accept",
            rnd_record=rnd_m5, deadline=10.0, clock=lambda: clock_t[0], expected_branch="main",
        )
        self.assertEqual(m5_reason, "repair_protected_path_unverified")

        # 7. M4: KeyboardInterrupt during pre-restore branch query AND during git.restore_commit both record restore_interrupted!
        g_m4a = FakeGitOps([C2], branch="main")
        with mock.patch.object(g_m4a, "branch_name", side_effect=KeyboardInterrupt("ctrl-c")):
            _, pf_m4a = restore_guard.restore_initial_commit_if_safe(
                repo=m3_repo, git=g_m4a, candidate_head=C1, final_commit=C2, initial_branch="main",
                rounds=[{"round": 0, "supplied": True}, {"round": 1, "builder_cleanup_confirmed": True}],
                interrupted=False, host_error=None, stop_reason="max_repairs_exhausted",
                run_deadline=100.0, clock=lambda: 0.0,
            )
        self.assertTrue(pf_m4a["restore_interrupted"])
        self.assertFalse(pf_m4a.get("restore_state_uncertain", False))
        g_m4b = FakeGitOps([C2, C2], branch="main")
        with mock.patch.object(g_m4b, "restore_commit", side_effect=KeyboardInterrupt("ctrl-c")):
            _, pf_m4b = restore_guard.restore_initial_commit_if_safe(
                repo=m3_repo, git=g_m4b, candidate_head=C1, final_commit=C2, initial_branch="main",
                rounds=[{"round": 0, "supplied": True}, {"round": 1, "builder_cleanup_confirmed": True}],
                interrupted=False, host_error=None, stop_reason="max_repairs_exhausted",
                run_deadline=100.0, clock=lambda: 0.0,
            )
        self.assertTrue(pf_m4b["restore_interrupted"])
        self.assertTrue(pf_m4b["restore_state_uncertain"])

        # 8. N3: pre_review catches same-commit branch switch before launching reviewer!
        g_n3 = FakeGitOps([C1, C1, C1], branch="main")
        g_n3.branches = ["main", "other-branch"]  # branch switches right before pre_review!
        g_n3.trees_by_commit = {BASE: [_row("tests/Test.py", "100644", OID1, 5)], C1: [_row("tests/Test.py", "100644", OID1, 5)]}
        g_n3.index_entries = [("H", "100644", OID1, 0, "tests/Test.py")]
        g_n3.blobs_by_oid = {OID1: b"prot\n"}
        n3_scope = self._write_scope("n3_scope.json", ["tests/Test.py"])
        rep_n3 = loop.run_loop(
            RunConfig(
                repo=m3_repo, direction_path=self.direction, builder=self.builder, reviewer=self.reviewer,
                max_repairs=0, out_dir=self.root / "out-n3", review_existing_base=BASE, repair_scope_path=n3_scope,
            ),
            git_ops=g_n3, admission=LocalAdmission(stream=io.StringIO()), progress=io.StringIO(),
        )
        self.assertEqual(rep_n3["stop_reason"], "repair_auth_stale")

        # 9. M8 (Minor 3): >16 protected paths all render in LocalAdmission and report.md (no silent 16 cutoff)!
        many_paths = [f"tests/f_{i:02d}.py" for i in range(20)]
        many_statuses = tuple({"path": p, "status": "reserved_future"} for p in many_paths)
        many_scope = repair_auth.RepairScope(
            path=bad_scope, scope_sha256="a" * 64, direction_sha256=self.dir_sha,
            base_commit=BASE, protected_behaviors=(), protected_paths=tuple(many_paths),
            path_classifications=many_statuses,
        )
        adm_s = io.StringIO()
        LocalAdmission(stream=adm_s).authorize(RunConfig(
            repo=m3_repo, direction_path=self.direction, builder=self.builder, reviewer=self.reviewer,
            max_repairs=0, review_existing_base=BASE, repair_scope=many_scope,
        ))
        self.assertIn("tests/f_19.py (reserved_future)", adm_s.getvalue())

        # 10. M9 (Minor 4): scratch_cleanup_failed on ACCEPT renders ACCEPT (controller refused) + Controller refusal!
        g_m9 = FakeGitOps([C1, C1, C1, C1], branch="main", remove_ok=False)
        g_m9.trees_by_commit = {BASE: [_row("tests/Test.py", "100644", OID1, 5)], C1: [_row("tests/Test.py", "100644", OID1, 5)]}
        g_m9.index_entries = [("H", "100644", OID1, 0, "tests/Test.py")]
        g_m9.blobs_by_oid = {OID1: b"prot\n"}

        class _AccScrRunner:
            def run(self, argv, *, cwd, timeout_seconds, env=None):
                md = g_m9.staged_calls[-1]["review_md_text"]
                nonce = md.split("===BEGIN-SORTIE-REVIEW-", 1)[1].split("===", 1)[0]
                b_m, e_m = review.make_markers(nonce)
                payload = {
                    "schema": REVIEW_SCHEMA, "verdict": "ACCEPT", "target": {"kind": "commit", "commit": C1},
                    "requirements": [{"asked": "works", "status": "met", "where": "a.py:1"}],
                    "findings": [], "prior": [],
                    "runs": [{"command": "pytest", "ran": True, "exit_code": 0, "summary": "ok", "why": ""}],
                    "examined": ["change.patch"], "not_examined": [],
                }
                return ExecResult(0, False, 1.0, _claude_stdout(f"{b_m}\n{json.dumps(payload)}\n{e_m}"), b"")

        out_m9 = self.root / "out-m9"
        rep_m9 = loop.run_loop(
            RunConfig(
                repo=m3_repo, direction_path=self.direction, builder=self.builder, reviewer=self.reviewer,
                max_repairs=0, out_dir=out_m9, review_existing_base=BASE,
            ),
            runner=_AccScrRunner(), git_ops=g_m9, admission=LocalAdmission(stream=io.StringIO()), progress=io.StringIO(),
        )
        self.assertFalse(rep_m9["accepted"])
        self.assertEqual(rep_m9["stop_reason"], "scratch_cleanup_failed")
        md_m9 = (out_m9 / "report.md").read_text(encoding="utf-8")
        self.assertIn("ACCEPT (controller refused)", md_m9)
        self.assertIn("- Controller refusal: `scratch_cleanup_failed`", md_m9)

        # 11. N3: git_branch_name refuses non-UTF-8 branch bytes instead of collapsing to U+FFFD!
        with mock.patch.object(git_ops, "git_run", return_value=(b"feat-\xff\n", b"")):
            with self.assertRaises(repair_auth.Refused):
                git_ops.git_branch_name(self.repo)

        # 12. Minor 3 Markdown check: render_report_md displays >16 protected paths without truncation!
        fake_rep = {
            "run_id": "r-many", "repo": str(m3_repo), "direction": str(self.direction), "out_dir": str(self.root),
            "base_head": BASE, "final_commit": C1, "accepted": False, "stop_reason": "max_repairs_exhausted",
            "rounds_completed": 0, "repair_rounds": 0, "total_elapsed_seconds": 0.0,
            "total_builder_seconds": 0.0, "total_review_seconds": 0.0,
            "builder": self.builder.to_dict(), "reviewer": self.reviewer.to_dict(),
            "repair_scope": many_scope.to_report_dict(), "rounds": [],
        }
        self.assertIn("`tests/f_19.py` (reserved_future)", report_mod.render_report_md(fake_rep))

        # 13. B3 Round 3: leading-space protected path on invalid scope + unparseable scope in-repo --out + symlinked OutDir parent!
        sp_dir = self.repo / " results"
        sp_dir.mkdir()
        sp_md = sp_dir / "report.md"
        sp_md.write_bytes(b"KEEP SPACE\n")
        sp_scope = self._write_scope("lead_space_scope.json", ["tests", " results/report.md"])
        err_sp = io.StringIO()
        with redirect_stdout(io.StringIO()), redirect_stderr(err_sp):
            rc_sp = cli.main(
                ["run", str(self.repo), str(self.direction), "--builder", "codex:gpt-6.1-sol", "--reviewer", "claude:claude-sonnet-5-5",
                 "--review-existing", BASE, "--repair-scope", str(sp_scope), "--out", str(sp_dir)],
                which=which, git_ops=g_b3, admission=LocalAdmission(stream=io.StringIO()),
            )
        self.assertEqual(rc_sp, 2)
        self.assertEqual(sp_md.read_bytes(), b"KEEP SPACE\n")

        bad_json_scope = self.root / "corrupt.json"
        bad_json_scope.write_text("{not valid json", encoding="utf-8")
        err_bj = io.StringIO()
        with redirect_stdout(io.StringIO()), redirect_stderr(err_bj):
            rc_bj = cli.main(
                ["run", str(self.repo), str(self.direction), "--builder", "codex:gpt-6.1-sol", "--reviewer", "claude:claude-sonnet-5-5",
                 "--review-existing", BASE, "--repair-scope", str(bad_json_scope), "--out", str(self.repo / "some_in_repo_out")],
                which=which, git_ops=g_b3, admission=LocalAdmission(stream=io.StringIO()),
            )
        self.assertEqual(rc_bj, 2)
        self.assertIn("cannot be inside the repository", err_bj.getvalue())

        anc_root = self.root / "anc_test"
        logs_dir = anc_root / "logs"
        run_dir = logs_dir / "run"
        res_dir = anc_root / "results"
        logs_dir.mkdir(parents=True)
        od_anc = report_mod.OutDir(run_dir)
        try:
            os.rename(logs_dir, res_dir)
            os.symlink(str(res_dir), str(logs_dir))
            with self.assertRaises(repair_auth.Refused):
                od_anc.write_text("report.md", "must not write through symlinked parent")
            self.assertFalse((res_dir / "run" / "report.md").exists())
        finally:
            od_anc.close()

        # 14. N1 Round 3: mixed committed obstructions (pkg/sub.py AND Pkg) refused even when pkg/ is clean!
        mix_repo = self.root / "mix_repo"
        (mix_repo / "pkg").mkdir(parents=True)
        (mix_repo / "pkg" / "sub.py").write_bytes(b"ok\n")
        g_mix = FakeGitOps([C2], branch="main")
        g_mix.trees_by_commit = {C2: [_row("pkg/sub.py", "100644", OID1, 3), _row("Pkg", "100644", OID2, 3)]}
        g_mix.index_entries = [("H", "100644", OID1, 0, "pkg/sub.py"), ("H", "100644", OID2, 0, "Pkg")]
        g_mix.blobs_by_oid = {OID1: b"ok\n", OID2: b"lf\n"}
        self.assertEqual(
            protected_live.verify_live_protected_paths(
                mix_repo, commit=C2, protected_paths=("pkg",), git=g_mix, checkpoint="pre_restore",
            ).stop_reason,
            "repair_protected_path_dirty",
        )

        # 15. N5: staged-only folded directory obstruction Pkg/sub.py for reserved pkg (with disk absent) -> dirty!
        n5_repo = self.root / "n5_repo"
        n5_repo.mkdir()
        g_n5 = FakeGitOps([C1], branch="main")
        g_n5.trees_by_commit = {C1: []}
        g_n5.index_entries = [("H", "100644", OID1, 0, "Pkg/sub.py")]
        self.assertEqual(
            protected_live.verify_live_protected_paths(
                n5_repo, commit=C1, protected_paths=("pkg",), git=g_n5, checkpoint="pre_accept",
            ).stop_reason,
            "repair_protected_path_dirty",
        )

        # 16. Additional Major 1: width-independent subtree traversal with 20 sibling subdirs passes cleanly!
        wide_repo = self.root / "wide_repo"
        wide_rows = []
        wide_idx = []
        for i in range(20):
            d = wide_repo / "pkg" / f"d{i:02d}"
            d.mkdir(parents=True)
            f = d / "a.py"
            f.write_bytes(b"x\n")
            os.chmod(f, 0o644)
            wide_rows.append(_row(f"pkg/d{i:02d}/a.py", "100644", OID1, 2))
            wide_idx.append(("H", "100644", OID1, 0, f"pkg/d{i:02d}/a.py"))
        g_wide = FakeGitOps([C2], branch="main")
        g_wide.trees_by_commit = {C2: wide_rows}
        g_wide.index_entries = wide_idx
        g_wide.blobs_by_oid = {OID1: b"x\n"}
        self.assertTrue(
            protected_live.verify_live_protected_paths(
                wide_repo, commit=C2, protected_paths=("pkg",), git=g_wide, checkpoint="pre_restore",
            ).ok
        )

        # 17. N3 Round 3: branch_and_commits observing branch switch stops BEFORE reviewer with repo_mutated!
        g_meta = FakeGitOps([C1] * 8, branch="main")
        g_meta.trees_by_commit = {BASE: [_row("tests/Test.py", "100644", OID1, 5)], C1: [_row("tests/Test.py", "100644", OID1, 5)]}
        g_meta.index_entries = [("H", "100644", OID1, 0, "tests/Test.py")]
        g_meta.blobs_by_oid = {OID1: b"prot\n"}
        g_meta.branch_and_commits = lambda repo, base, cand, timeout=5.0: ("other-branch", [])  # type: ignore[method-assign]
        meta_calls: list[str] = []
        class _NoRev:
            def run(self, argv, **kw):
                meta_calls.append(Path(argv[0]).name)
                raise AssertionError("reviewer must not run after branch_and_commits drift")
        rep_meta = loop.run_loop(
            RunConfig(
                repo=m3_repo, direction_path=self.direction, builder=self.builder, reviewer=self.reviewer,
                max_repairs=0, out_dir=self.root / "out-meta-drift", review_existing_base=BASE, repair_scope_path=n3_scope,
            ),
            runner=_NoRev(), git_ops=g_meta, admission=LocalAdmission(stream=io.StringIO()), progress=io.StringIO(),
        )
        self.assertEqual(rep_meta["stop_reason"], "repo_mutated")
        self.assertEqual(meta_calls, [])

        # 18. M4 Round 3: KeyboardInterrupt during pre_accept identity query records ACCEPT (controller refused) + writes reports!
        g_ki_acc = FakeGitOps([C1] * 10, branch="main")
        g_ki_acc.trees_by_commit = {BASE: [_row("tests/Test.py", "100644", OID1, 5)], C1: [_row("tests/Test.py", "100644", OID1, 5)]}
        g_ki_acc.index_entries = [("H", "100644", OID1, 0, "tests/Test.py")]
        g_ki_acc.blobs_by_oid = {OID1: b"prot\n"}
        class _AccRunnerKi:
            def run(self, argv, *, cwd, timeout_seconds, env=None):
                md = g_ki_acc.staged_calls[-1]["review_md_text"]
                nonce = md.split("===BEGIN-SORTIE-REVIEW-", 1)[1].split("===", 1)[0]
                b_m, e_m = review.make_markers(nonce)
                payload = {
                    "schema": REVIEW_SCHEMA, "verdict": "ACCEPT", "target": {"kind": "commit", "commit": C1},
                    "requirements": [{"asked": "works", "status": "met", "where": "a.py:1"}],
                    "findings": [], "prior": [],
                    "runs": [{"command": "pytest", "ran": True, "exit_code": 0, "summary": "ok", "why": ""}],
                    "examined": ["change.patch"], "not_examined": [],
                }
                return ExecResult(0, False, 1.0, _claude_stdout(f"{b_m}\n{json.dumps(payload)}\n{e_m}"), b"")
        out_ki_acc = self.root / "out-ki-acc"
        orig_rlc = restore_guard.run_live_checkpoint
        def _ki_on_pre_accept(**kw):
            if kw.get("checkpoint") == "pre_accept":
                raise KeyboardInterrupt("ctrl-c during pre_accept pin check")
            return orig_rlc(**kw)
        with mock.patch.object(restore_guard, "run_live_checkpoint", side_effect=_ki_on_pre_accept):
            with self.assertRaises(KeyboardInterrupt):
                loop.run_loop(
                    RunConfig(
                        repo=m3_repo, direction_path=self.direction, builder=self.builder, reviewer=self.reviewer,
                        max_repairs=0, out_dir=out_ki_acc, review_existing_base=BASE, repair_scope_path=n3_scope,
                    ),
                    runner=_AccRunnerKi(), git_ops=g_ki_acc, admission=LocalAdmission(stream=io.StringIO()), progress=io.StringIO(),
                )
        md_ki_acc = (out_ki_acc / "report.md").read_text(encoding="utf-8")
        self.assertIn("ACCEPT (controller refused)", md_ki_acc)
        self.assertIn("- Controller refusal: `interrupted`", md_ki_acc)

        # 19. B3 Round 4: device/inode alias path (e.g. macOS /System/Volumes/Data firmlink or bind mount) still caught!
        repo_st = os.stat(self.repo)
        alias_root = Path("/alias-mount/repo-mirror")
        orig_stat = os.stat
        def _alias_stat(p, *a, **kw):
            if str(p) == str(alias_root):
                return repo_st
            return orig_stat(p, *a, **kw)
        with mock.patch.object(os, "stat", side_effect=_alias_stat):
            with self.assertRaises(repair_auth.Refused):
                protected_paths.check_out_dir_overlap(alias_root / "results", self.repo, ("results/report.md",))

        # 20. R4-1: Malformed protected_paths entry ('docs/../results/report.md', '/abs/path', 'a//b') marks scope unparseable -> refuses any in-repo --out!
        for bad_entry in ("docs/../results/report.md", "/abs/results/report.md", "a//results/report.md", "a\\b"):
            mal_scope = self._write_scope("mal_entry_scope.json", [bad_entry])
            err_mal = io.StringIO()
            with redirect_stdout(io.StringIO()), redirect_stderr(err_mal):
                rc_mal = cli.main(
                    ["run", str(self.repo), str(self.direction), "--builder", "codex:gpt-6.1-sol", "--reviewer", "claude:claude-sonnet-5-5",
                     "--review-existing", BASE, "--repair-scope", str(mal_scope), "--out", str(self.repo / "results")],
                    which=which, git_ops=g_b3, admission=LocalAdmission(stream=io.StringIO()),
                )
            self.assertEqual(rc_mal, 2)
            self.assertIn("cannot be inside the repository", err_mal.getvalue())
            self.assertEqual(precious_md.read_bytes(), b"DO NOT OVERWRITE\n")

        # 21. R4-2: Staged-only wrong-case parent 'Pkg/other.py' for reserved 'pkg/foo.py' (disk absent) -> dirty!
        r42_repo = self.root / "r42_repo"
        r42_repo.mkdir()
        g_r42 = FakeGitOps([C1], branch="main")
        g_r42.trees_by_commit = {C1: []}
        g_r42.index_entries = [("H", "100644", OID1, 0, "Pkg/other.py")]
        self.assertEqual(
            protected_live.verify_live_protected_paths(
                r42_repo, commit=C1, protected_paths=("pkg/foo.py",), git=g_r42, checkpoint="pre_accept",
            ).stop_reason,
            "repair_protected_path_dirty",
        )


if __name__ == "__main__":
    unittest.main()
