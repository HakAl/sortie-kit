"""Pure unit tests for effective protected-path validation against pinned Git trees."""
from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import hashlib
import io
import json
from pathlib import Path
import shutil
import tempfile
import unittest

from sortie_kit import cli, loop, protected_paths, repair_auth, review
from sortie_kit.models import REPAIR_SCOPE_SCHEMA, REVIEW_SCHEMA, ExecResult, LocalAdmission, RunConfig, Seat

ROOT = Path(__file__).resolve().parents[2]
SCRATCH = ROOT / ".scratch" / "unit-protected-paths"

BASE = "0" * 40
C1 = "1" * 40
C2 = "2" * 40


def _row(path: str, mode: str = "100644", oid: str = "a" * 40, size: int | None = 10) -> tuple[str, str, int | None, tuple[str, ...]]:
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


class ProtectedPathsTests(unittest.TestCase):
    def setUp(self) -> None:
        SCRATCH.mkdir(parents=True, exist_ok=True)
        self.root = Path(tempfile.mkdtemp(dir=SCRATCH))
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.direction = self.root / "direction.md"
        self.direction.write_bytes(b"Implement feature without breaking protected paths.\n")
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

    def test_classify_all_m3_cases_and_tree_transitions(self) -> None:
        # 1. Exact candidate-only file, removed_since_base, reserved_future, and two spellings differing only by case.
        base_tree = protected_paths.build_tree_snapshot([
            _row("tests/old_removed.py"),
            _row("tests/Test.py"),
            _row("tests/test.py"),
            _row("dir_to_file/nested.py"),
        ])
        cand_tree = protected_paths.build_tree_snapshot([
            _row("tests/unit/test_repair_auth.py"),  # candidate-only
            _row("tests/Test.py"),
            _row("tests/test.py"),
            _row("dir_to_file"),  # directory in base -> exact file in candidate!
        ])
        res = protected_paths.classify_protected_paths(
            (
                "tests/unit/test_repair_auth.py",
                "tests/old_removed.py",
                "tests/future_new.py",
                "tests/Test.py",
                "dir_to_file",
            ),
            base_tree=base_tree,
            candidate_tree=cand_tree,
        )
        self.assertEqual(
            [(c.path, c.status) for c in res],
            [
                ("tests/unit/test_repair_auth.py", "candidate_only"),
                ("tests/old_removed.py", "removed_since_base"),
                ("tests/future_new.py", "reserved_future"),
                ("tests/Test.py", "candidate_file"),  # exact match wins over sibling tests/test.py!
                ("dir_to_file", "candidate_only"),    # exact file in supplied candidate wins over base directory!
            ],
        )

        # 2. Ordinary mode (candidate_tree=None): base directory MUST be rejected, while absent is provisional_absent.
        ord_ok = protected_paths.classify_protected_paths(("tests/old_removed.py", "tests/future_new.py"), base_tree=base_tree)
        self.assertEqual([(c.path, c.status) for c in ord_ok], [("tests/old_removed.py", "base_file"), ("tests/future_new.py", "provisional_absent")])
        with self.assertRaises(repair_auth.RepairScopeError) as ctx_dir_ord:
            protected_paths.classify_protected_paths(("dir_to_file",), base_tree=base_tree)
        self.assertEqual(ctx_dir_ord.exception.stop_reason, "repair_auth_contradictory")

        # 3. Directory, empty subtree (M6), gitlink, non-directory ancestor, wrong-case file, wrong-case parent (including secret-shaped masking!).
        sec_tok = "ghp_A1b2C3d4E5f6G7h8J9k0L1m2N3o4P5q6R7s8"
        bad_tree = protected_paths.build_tree_snapshot([
            _row("tests/unit/test_a.py"),
            _row("empty_sub", mode="040000", size=None),
            _row("submod", mode="160000", size=None),
            _row("a_file"),
            _row("a_link", mode="120000"),
            _row(f"dir_{sec_tok}/inside.py"),
        ])
        for label, bad_path in (
            ("dir", "tests"),
            ("empty_subtree", "empty_sub"),
            ("nested_dir", "tests/unit"),
            ("gitlink", "submod"),
            ("file_ancestor", "a_file/child.py"),
            ("link_ancestor", "a_link/child.py"),
            ("wrong_case_leaf", "tests/unit/TEST_A.py"),
            ("wrong_case_parent", "Tests/unit/test_a.py"),
            ("wrong_case_parent_absent_leaf", "Tests/future.py"),
            ("secret_dir", f"dir_{sec_tok}"),
        ):
            with self.assertRaises(repair_auth.RepairScopeError, msg=label) as ctx:
                protected_paths.classify_protected_paths((bad_path,), base_tree=bad_tree, candidate_tree=bad_tree)
            self.assertEqual(ctx.exception.stop_reason, "repair_auth_contradictory", label)
            self.assertNotIn(sec_tok, str(ctx.exception))

        # 4. Absent in candidate, but directory or wrong-case in base -> STILL rejected!
        empty_cand = protected_paths.build_tree_snapshot([])
        for bad_base_path in ("tests", "Tests/unit/test_a.py", "submod", "a_file/child.py"):
            with self.assertRaises(repair_auth.RepairScopeError) as ctx_b:
                protected_paths.classify_protected_paths((bad_base_path,), base_tree=bad_tree, candidate_tree=empty_cand)
            self.assertEqual(ctx_b.exception.stop_reason, "repair_auth_contradictory")

    def test_cli_pre_probe_rejects_ineffective_paths_and_branch_switch_at_same_commit(self) -> None:
        from test_loop_and_cli import FakeGitOps
        which = lambda exe: f"/usr/bin/{exe}" if exe in ("codex", "claude") else None
        probed: list[str] = []

        def _probe(seat, *, requested, live_probe):
            probed.append(seat.agent)
            return seat

        # 1. Ordinary --dry-run rejects base directory before probes (exit 2).
        scope_dir = self._write_scope("dir_scope.json", ["tests"])
        g_dir = FakeGitOps([BASE, BASE], branch="main")
        g_dir.trees_by_commit = {BASE: [_row("tests/test_a.py")]}
        err = io.StringIO()
        with redirect_stderr(err):
            rc = cli.main(
                ["run", str(self.repo), str(self.direction), "--builder", "codex:gpt-6.1-sol", "--repair-scope", str(scope_dir), "--probe-sandbox", "--dry-run"],
                which=which, git_ops=g_dir, admission=LocalAdmission(stream=io.StringIO()), sandbox_check=_probe,
            )
        self.assertEqual(rc, 2)
        self.assertEqual(probed, [])
        self.assertIn("repair_auth_contradictory", err.getvalue())

        # 2. Live run with wrong-case path writes 0-round report (exit 1, repair_auth_contradictory, 0 probes).
        scope_case = self._write_scope("case_scope.json", ["Tests/test_a.py"])
        g_case = FakeGitOps([C1, C1], branch="main")
        g_case.trees_by_commit = {BASE: [_row("tests/test_a.py")], C1: [_row("tests/test_a.py")]}
        out_case = self.root / "out-case"
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            rc_live = cli.main(
                ["run", str(self.repo), str(self.direction), "--builder", "codex:gpt-6.1-sol", "--reviewer", "claude:claude-sonnet-5-5",
                 "--review-existing", BASE, "--repair-scope", str(scope_case), "--probe-sandbox", "--out", str(out_case)],
                which=which, git_ops=g_case, admission=LocalAdmission(stream=io.StringIO()), sandbox_check=_probe,
            )
        self.assertEqual(rc_live, 1)
        self.assertEqual(probed, [])
        rep = json.loads((out_case / "report.json").read_text(encoding="utf-8"))
        self.assertEqual(rep["stop_reason"], "repair_auth_contradictory")
        self.assertEqual(rep["rounds_completed"], 0)

        # 3. Branch switch at the EXACT SAME commit SHA between CLI preflight and loop triggers repair_auth_stale!
        scope_ok = self._write_scope("ok_scope.json", ["tests/test_a.py"])
        g_sw = FakeGitOps([BASE, BASE], branch="main")
        g_sw.branches = ["main", "other-branch"]
        g_sw.trees_by_commit = {BASE: [_row("tests/test_a.py")]}
        sw_err = io.StringIO()
        with redirect_stderr(sw_err):
            rc_sw = cli.main(
                ["run", str(self.repo), str(self.direction), "--builder", "codex:gpt-6.1-sol", "--repair-scope", str(scope_ok), "--dry-run"],
                which=which, git_ops=g_sw, admission=LocalAdmission(stream=io.StringIO()),
            )
        self.assertEqual(rc_sw, 2)
        self.assertIn("repair_auth_stale", sw_err.getvalue())

    def test_reclassification_catches_obstructed_reserved_path_on_build_and_repair(self) -> None:
        from test_loop_and_cli import FakeGitOps

        # 1. Ordinary build: reserved path 'foo/bar.py' becomes obstructed when round-0 builder creates file 'foo'!
        scope_res = self._write_scope("res.json", ["foo/bar.py"])
        g_ord = FakeGitOps([BASE, C1], branch="main")
        g_ord.trees_by_commit = {BASE: [], C1: [_row("foo")]}

        class _BuildOnlyRunner:
            def run(self, argv, *, cwd, timeout_seconds, env=None):
                return ExecResult(0, False, 1.0, _codex_stdout("built"), b"")

        rep_ord = loop.run_loop(
            RunConfig(
                repo=self.repo, direction_path=self.direction, builder=self.builder, reviewer=self.reviewer,
                max_repairs=1, out_dir=self.root / "out-ord-obs", repair_scope_path=scope_res,
            ),
            runner=_BuildOnlyRunner(), git_ops=g_ord, admission=LocalAdmission(stream=io.StringIO()), progress=io.StringIO(),
        )
        self.assertEqual(rep_ord["stop_reason"], "repair_auth_contradictory")
        self.assertEqual(rep_ord["rounds_completed"], 1)
        self.assertNotIn("review", rep_ord["rounds"][0])  # Stopped before review!

        # 2. Repair round: reserved name 'pkg' becomes a directory 'pkg/sub.py' (not an exact path hit on 'pkg' in diff_name_status!) -> reclassification catches it as repair_test_boundary_violation!
        # Populate index + disk for pkg/sub.py cleanly (M1) so pre_restore verifies committed obstructing tree and STILL restores C1!
        scope_pkg = self._write_scope("pkg.json", ["pkg"])
        g_rep = FakeGitOps([C1] * 10, branch="main")
        g_rep.trees_by_commit = {BASE: [], C1: [], C2: [_row("pkg/sub.py", "100644", "c" * 40, 4)]}
        g_rep.blobs_by_oid = {"c" * 40: b"sub\n"}
        g_rep.name_status_by_pair = {(C1, C2): [("A", "pkg/sub.py")]}  # Exact diff does NOT list "pkg"!

        class _RepairRunner:
            def run(self, argv, *, cwd, timeout_seconds, env=None):
                exe = Path(argv[0]).name
                if exe == "codex":
                    g_rep.heads = [C2] * 10
                    (self.repo_path / "pkg").mkdir(exist_ok=True)
                    (self.repo_path / "pkg" / "sub.py").write_bytes(b"sub\n")
                    g_rep.index_entries = [("H", "100644", "c" * 40, 0, "pkg/sub.py")]
                    return ExecResult(0, False, 1.0, _codex_stdout("repaired"), b"")
                md = g_rep.staged_calls[-1]["review_md_text"]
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

        rr = _RepairRunner()
        rr.repo_path = self.repo
        rep_r = loop.run_loop(
            RunConfig(
                repo=self.repo, direction_path=self.direction, builder=self.builder, reviewer=self.reviewer,
                max_repairs=1, out_dir=self.root / "out-rep-dir", review_existing_base=BASE, repair_scope_path=scope_pkg,
            ),
            runner=rr, git_ops=g_rep, admission=LocalAdmission(stream=io.StringIO()), progress=io.StringIO(),
        )
        self.assertEqual(rep_r["stop_reason"], "repair_test_boundary_violation")
        self.assertTrue(rep_r["preserved_initial_commit"])
        self.assertEqual(rep_r["final_commit"], C1)
        self.assertEqual(g_rep.restore_calls, [(C1, "main")])

        # 2b. M1 negative control: committed pkg/sub.py PLUS an extra hidden edit inside pkg/sub.py vetoes restore!
        g_rep_dirty = FakeGitOps([C1] * 10, branch="main")
        g_rep_dirty.trees_by_commit = g_rep.trees_by_commit
        g_rep_dirty.blobs_by_oid = g_rep.blobs_by_oid
        g_rep_dirty.name_status_by_pair = g_rep.name_status_by_pair
        shutil.rmtree(self.repo / "pkg", ignore_errors=True)

        class _RepairDirtySubRunner(_RepairRunner):
            def run(self, argv, *, cwd, timeout_seconds, env=None):
                exe = Path(argv[0]).name
                if exe == "codex":
                    g_rep_dirty.heads = [C2] * 10
                    (self.repo_path / "pkg").mkdir(exist_ok=True)
                    (self.repo_path / "pkg" / "sub.py").write_bytes(b"hidden-extra\n")
                    g_rep_dirty.index_entries = [("H", "100644", "c" * 40, 0, "pkg/sub.py")]
                    return ExecResult(0, False, 1.0, _codex_stdout("repaired"), b"")
                md = g_rep_dirty.staged_calls[-1]["review_md_text"]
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

        rrd = _RepairDirtySubRunner()
        rrd.repo_path = self.repo
        rep_rd = loop.run_loop(
            RunConfig(
                repo=self.repo, direction_path=self.direction, builder=self.builder, reviewer=self.reviewer,
                max_repairs=1, out_dir=self.root / "out-rep-dir-dirty", review_existing_base=BASE, repair_scope_path=scope_pkg,
            ),
            runner=rrd, git_ops=g_rep_dirty, admission=LocalAdmission(stream=io.StringIO()), progress=io.StringIO(),
        )
        self.assertEqual(rep_rd["stop_reason"], "repair_test_boundary_violation")
        self.assertFalse(rep_rd["preserved_initial_commit"])
        self.assertEqual(g_rep_dirty.restore_calls, [])
        self.assertEqual((self.repo / "pkg" / "sub.py").read_bytes(), b"hidden-extra\n")

        # 4. M11: Forged path_classifications on preloaded RepairScope cannot bypass tree validation!
        forged_scope = repair_auth.RepairScope(
            path=self.root / "forged.json", scope_sha256="f" * 64, direction_sha256=self.dir_sha,
            base_commit=BASE, protected_behaviors=(), protected_paths=("tests",),
            pinned_branch="main", pinned_head=C1,
            path_classifications=({"path": "tests", "status": "candidate_file"},),
        )
        g_forged = FakeGitOps([C1], branch="main")
        g_forged.trees_by_commit = {BASE: [_row("tests/a.py")], C1: [_row("tests/a.py")]}
        rep_forged = loop.run_loop(
            RunConfig(
                repo=self.repo, direction_path=self.direction, builder=self.builder, reviewer=self.reviewer,
                max_repairs=1, out_dir=self.root / "out-forged", review_existing_base=BASE, repair_scope=forged_scope,
            ),
            runner=_BuildOnlyRunner(), git_ops=g_forged, admission=LocalAdmission(stream=io.StringIO()), progress=io.StringIO(),
        )
        self.assertEqual(rep_forged["stop_reason"], "repair_auth_contradictory")

        # 3. Direct loop.run_loop caller also rejects directory in protected_paths without going through CLI!
        g_direct = FakeGitOps([C1], branch="main")
        g_direct.trees_by_commit = {BASE: [_row("tests/a.py")], C1: [_row("tests/a.py")]}
        rep_dir = loop.run_loop(
            RunConfig(
                repo=self.repo, direction_path=self.direction, builder=self.builder, reviewer=self.reviewer,
                max_repairs=1, out_dir=self.root / "out-direct", review_existing_base=BASE,
                repair_scope_path=self._write_scope("direct_dir.json", ["tests"]),
            ),
            runner=_BuildOnlyRunner(), git_ops=g_direct, admission=LocalAdmission(stream=io.StringIO()), progress=io.StringIO(),
        )
        self.assertEqual(rep_dir["stop_reason"], "repair_auth_contradictory")
        self.assertEqual(rep_dir["rounds_completed"], 0)


if __name__ == "__main__":
    unittest.main()
