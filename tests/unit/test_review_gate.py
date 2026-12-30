"""Pure unit tests for opt-in conditional review gating (--review-when)."""
from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import hashlib
import io
import json
from pathlib import Path
import shutil
import tempfile
import unittest

from sortie_kit import cli, loop, review_gate, review_gate_diff
from sortie_kit.models import (
    REPAIR_SCOPE_SCHEMA, REVIEW_SCHEMA, ExecResult, LocalAdmission, Refused, RunConfig, Seat,
)

ROOT = Path(__file__).resolve().parents[2]
SCRATCH = ROOT / ".scratch" / "tests"

BASE = "0" * 40
C0 = "1" * 40
OID_A = "a" * 40
OID_B = "b" * 40


def _codex_stdout(text: str) -> bytes:
    return (
        json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": text}}) + "\n"
        + json.dumps({"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 5}}) + "\n"
    ).encode("utf-8")


def _claude_accept_stdout(commit: str, nonce: str) -> bytes:
    payload = {
        "schema": REVIEW_SCHEMA,
        "target": {"kind": "commit", "commit": commit},
        "verdict": "ACCEPT",
        "requirements": [{"asked": "do work", "status": "met", "where": "app.py:1"}],
        "runs": [{"command": "pytest", "ran": True, "exit_code": 0, "summary": "1 passed", "why": ""}],
        "findings": [],
        "prior": [],
        "examined": ["app.py"],
        "not_examined": [],
    }
    body = f"===BEGIN-SORTIE-REVIEW-{nonce}===\n{json.dumps(payload)}\n===END-SORTIE-REVIEW-{nonce}===\n"
    return (
        json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": body, "usage": {"input_tokens": 15, "output_tokens": 8}}) + "\n"
    ).encode("utf-8")


def _make_gate_raw(
    entries: list[tuple[int | None, int | None, str, str, str, str]],
    *,
    patch_bytes: int = 120,
    patch_truncated: bool = False,
    patch_has_nul: bool = False,
    patch_data: bytes | None = None,
) -> dict[str, object]:
    """Build numstat_raw + raw_meta from [(add, del, old_m, new_m, status, path), ...]."""
    num_parts: list[bytes] = []
    meta_parts: list[bytes] = []
    for add, dele, old_m, new_m, st, path in entries:
        a_s = "-" if add is None else str(add)
        d_s = "-" if dele is None else str(dele)
        num_parts.append(f"{a_s}\t{d_s}\t{path}".encode("utf-8") + b"\x00")
        meta_parts.append(f":{old_m} {new_m} {OID_A} {OID_B} {st}".encode("ascii") + b"\x00" + path.encode("utf-8") + b"\x00")
    out: dict[str, object] = {
        "numstat_raw": b"".join(num_parts),
        "raw_meta": b"".join(meta_parts),
        "patch_bytes": patch_bytes,
        "patch_truncated": patch_truncated,
        "patch_has_nul": patch_has_nul,
    }
    if patch_data is not None:
        out["patch_data"] = patch_data
    return out


def _make_additive_patch(path: str, added_lines: list[str], *, old_oid: str = OID_A, new_oid: str = OID_B, mode: str = "100644") -> bytes:
    body = "".join(f"+{line}\n" for line in added_lines)
    return (
        f"diff --git a/{path} b/{path}\n"
        f"index {old_oid[:7]}..{new_oid[:7]} {mode}\n"
        f"--- a/{path}\n"
        f"+++ b/{path}\n"
        f"@@ -1,2 +1,{2 + len(added_lines)} @@\n"
        " def test_existing():\n"
        "     assert True\n"
        f"{body}"
    ).encode("utf-8")


class _FakeTemp:
    def __init__(self, path: str) -> None:
        self.path = path
        self.removed = False
        self.why = None

    def unreplaced(self) -> None:
        pass

    def close(self) -> None:
        pass

    def remove(self, *_a, **_kw) -> bool:
        self.removed = True
        return True


class _FakeGit:
    def __init__(
        self,
        repo: Path,
        *,
        gate_raw: dict[str, object] | Exception | None = None,
        status_seq: list[list[str] | Exception] | None = None,
        branch_seq: list[str] | None = None,
        is_ancestor_val: bool | Exception = True,
        head_after_build: str = C0,
        diff_numstat_val: dict[str, int] | Exception | None = None,
        blobs: dict[str, bytes] | Exception | None = None,
    ) -> None:
        self.repo = repo
        self.cur_head = BASE
        self.head_after_build = head_after_build
        self.gate_raw = gate_raw if gate_raw is not None else _make_gate_raw([(5, 2, "100644", "100644", "M", "app.py")])
        self.status_seq: list[list[str] | Exception] = list(status_seq) if status_seq is not None else [[], []]
        self.branch_seq = list(branch_seq) if branch_seq is not None else ["main", "main", "main"]
        self.is_ancestor_val = is_ancestor_val
        self.diff_numstat_val = diff_numstat_val
        self.blobs = blobs
        self.diff_gate_calls: list[dict[str, object]] = []
        self.common = repo / ".git"
        self.common.mkdir(exist_ok=True)
        self.tree_files: dict[str, list[tuple[str, str, int | None, tuple[str, ...]]]] = {}

    def head(self, repo: Path, *, timeout: float = 30.0) -> str:
        return self.cur_head

    def resolve_commit(self, repo: Path, ref: str, *, timeout: float = 30.0) -> str:
        return BASE

    def is_ancestor(self, repo: Path, ancestor: str, descendant: str, *, timeout: float = 30.0) -> bool:
        if isinstance(self.is_ancestor_val, Exception):
            raise self.is_ancestor_val
        return self.is_ancestor_val

    def check_export_bounds(self, repo: Path, commit: str, *, timeout: float = 15.0, label: str = "baseline commit") -> tuple[int, int]:
        return (1, 10)

    def list_tree(self, repo: Path, commit: str, *, timeout: float = 15.0, label: str = "commit"):
        return list(self.tree_files.get(commit, [("100644", OID_A, 10, ("app.py",))]))

    def ls_files_index(self, repo: Path, *, timeout: float = 15.0):
        return [("H", "100644", OID_A, 0, "app.py")]

    def read_blob(self, repo: Path, oid: str, *, timeout: float = 15.0, max_bytes: int = 8 * 1024 * 1024) -> bytes:
        if isinstance(self.blobs, Exception):
            raise self.blobs
        if isinstance(self.blobs, dict) and oid in self.blobs:
            return self.blobs[oid]
        return b"print(1)\n"

    def common_dir(self, repo: Path) -> Path:
        return self.common

    def toplevel(self, repo: Path, *, timeout: float = 10.0) -> Path:
        return self.repo

    def status(self, repo: Path, *, timeout: float = 30.0) -> list[str]:
        nxt = self.status_seq.pop(0) if len(self.status_seq) > 1 else (self.status_seq[0] if self.status_seq else [])
        if isinstance(nxt, Exception):
            raise nxt
        return list(nxt)

    def diff_numstat(self, repo: Path, base: str, candidate: str) -> dict[str, int]:
        if isinstance(self.diff_numstat_val, list):
            nxt = self.diff_numstat_val.pop(0) if len(self.diff_numstat_val) > 1 else self.diff_numstat_val[0]
            if isinstance(nxt, Exception):
                raise nxt
            return dict(nxt)
        if isinstance(self.diff_numstat_val, Exception):
            raise self.diff_numstat_val
        if isinstance(self.diff_numstat_val, dict):
            return dict(self.diff_numstat_val)
        return {"files_touched": 1, "lines_added": 5, "lines_deleted": 2}

    def diff_name_status(self, repo: Path, base: str, candidate: str, *, timeout: float = 30.0) -> list[tuple[str, str]]:
        return [("M", "app.py")]

    def diff_gate_raw(
        self, repo: Path, base: str, candidate: str, *, max_patch_bytes: int, include_patch: bool = True, timeout: float = 30.0,
    ) -> dict[str, object]:
        self.diff_gate_calls.append({"max_patch_bytes": max_patch_bytes, "include_patch": include_patch, "timeout": timeout})
        if isinstance(self.gate_raw, Exception):
            raise self.gate_raw
        return dict(self.gate_raw)

    def branch_and_commits(self, repo: Path, base: str, candidate: str, *, timeout: float = 5.0):
        return ("main", [(candidate, "work")])

    def branch_name(self, repo: Path, *, timeout: float = 10.0) -> str:
        if len(self.branch_seq) > 1:
            return self.branch_seq.pop(0)
        return self.branch_seq[0]

    def restore_commit(self, repo: Path, commit: str, *, expected_branch: str, expected_head: str | None = None, timeout: float = 30.0) -> str:
        self.cur_head = commit
        return commit

    def init_throwaway_repos(self, handle, *, timeout: float = 5.0) -> bool:
        return True

    def make_temp(self, repo: Path) -> _FakeTemp:
        td = Path(tempfile.mkdtemp(dir=SCRATCH))
        return _FakeTemp(str(td))

    def stage_review(self, handle, **kwargs) -> dict[str, object]:
        p = Path(handle.path)
        (p / "candidate").mkdir(exist_ok=True)
        (p / "tmp").mkdir(exist_ok=True)
        (p / "REVIEW.md").write_text(kwargs["review_md_text"], encoding="utf-8")
        return {"path": handle.path, "candidate_path": str(p / "candidate"), "tmp_path": str(p / "tmp"), "skipped": 0, "diff_stats": {"files_touched": 1, "lines_added": 5, "lines_deleted": 2}}

    def export_candidate(self, handle, *, repo: Path, commit: str, seconds: float = 60.0) -> dict[str, object]:
        p = Path(handle.path)
        (p / "candidate").mkdir(exist_ok=True)
        (p / "tmp").mkdir(exist_ok=True)
        return {"path": handle.path, "candidate_path": str(p / "candidate"), "tmp_path": str(p / "tmp"), "skipped": 0}


class _FakeRunner:
    def __init__(
        self,
        git: _FakeGit,
        *,
        builder_exit: int = 0,
        builder_stdout: bytes | None = None,
        builder_timed_out: bool = False,
        builder_cleanup_confirmed: bool = True,
        builder_stdout_truncated: bool = False,
        builder_pipe_drained: bool = True,
    ) -> None:
        self.git = git
        self.builder_exit = builder_exit
        self.builder_stdout = builder_stdout
        self.builder_timed_out = builder_timed_out
        self.builder_cleanup_confirmed = builder_cleanup_confirmed
        self.builder_stdout_truncated = builder_stdout_truncated
        self.builder_pipe_drained = builder_pipe_drained
        self.builder_calls = 0
        self.reviewer_calls = 0

    def run(self, argv, *, cwd, timeout_seconds, env=None) -> ExecResult:
        if argv[0].endswith("codex"):
            self.builder_calls += 1
            self.git.cur_head = self.git.head_after_build
            out_b = self.builder_stdout if self.builder_stdout is not None else _codex_stdout("done")
            return ExecResult(
                exit_code=self.builder_exit, timed_out=self.builder_timed_out, elapsed_seconds=1.2,
                stdout=out_b, stderr=b"",
                stdout_truncated=self.builder_stdout_truncated,
                pipe_drained=self.builder_pipe_drained,
                cleanup_confirmed=self.builder_cleanup_confirmed,
            )
        self.reviewer_calls += 1
        review_md = (Path(cwd) / "REVIEW.md").read_text(encoding="utf-8")
        marker = "===BEGIN-SORTIE-REVIEW-"
        nonce = review_md.split(marker, 1)[1].split("===", 1)[0]
        return ExecResult(
            exit_code=0, timed_out=False, elapsed_seconds=0.8,
            stdout=_claude_accept_stdout(self.git.cur_head, nonce), stderr=b"",
        )


class ReviewGateTests(unittest.TestCase):
    def setUp(self) -> None:
        SCRATCH.mkdir(parents=True, exist_ok=True)
        self.root = Path(tempfile.mkdtemp(dir=SCRATCH))
        self.repo = self.root / "repo"
        self.repo.mkdir()
        (self.repo / "app.py").write_text("print(1)\n", encoding="utf-8")
        self.direction = self.root / "direction.md"
        self.direction.write_bytes(b"Make a tiny safe change to app.py.\n")
        self.builder = Seat(
            role="builder", agent="codex", model="gpt-6.1-sol", family="gpt", mode="builder",
            executable="/usr/bin/codex", argv_template=("exec", "--json", "{prompt}"), output_form="codex-jsonl",
        )
        self.reviewer = Seat(
            role="reviewer", agent="claude", model="claude-sonnet-5-5", family="claude", mode="review-run",
            executable="/usr/bin/claude", argv_template=("--print", "{prompt}"), output_form="claude-stream",
        )
        self._out_seq = 0

    def tearDown(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)

    def _cfg(self, **overrides) -> RunConfig:
        self._out_seq += 1
        base = dict(
            repo=self.repo, direction_path=self.direction, builder=self.builder, reviewer=self.reviewer,
            out_dir=self.root / f"out_{self._out_seq}",
        )
        base.update(overrides)
        return RunConfig(**base)

    def _run_case(
        self, git: _FakeGit, *, builder_exit: int = 0, builder_stdout: bytes | None = None,
        builder_timed_out: bool = False, builder_cleanup_confirmed: bool = True,
        builder_stdout_truncated: bool = False, builder_pipe_drained: bool = True, **cfg_kw,
    ) -> tuple[dict, _FakeRunner, str]:
        runner = _FakeRunner(
            git, builder_exit=builder_exit, builder_stdout=builder_stdout,
            builder_timed_out=builder_timed_out, builder_cleanup_confirmed=builder_cleanup_confirmed,
            builder_stdout_truncated=builder_stdout_truncated, builder_pipe_drained=builder_pipe_drained,
        )
        admit_buf = io.StringIO()
        rep = loop.run_loop(
            self._cfg(**cfg_kw), runner=runner, git_ops=git,
            admission=LocalAdmission(stream=admit_buf), progress=io.StringIO(),
        )
        return rep, runner, admit_buf.getvalue()

    def test_validation_refusals_cli_and_loop(self) -> None:
        probe_called = [False]
        which = lambda name: f"/usr/bin/{name}" if name in ("codex", "claude") else None

        def _probe(seat, **_kw):
            probe_called[0] = True
            return seat

        scope = self.root / "scope.json"
        scope.write_text("{}", encoding="utf-8")
        bad_cases = [
            ["run", str(self.repo), str(self.direction), "--builder", "codex:gpt-6.1-sol", "--review-existing", BASE, "--review-when", "auto"],
            ["run", str(self.repo), str(self.direction), "--builder", "codex:gpt-6.1-sol", "--review-existing", BASE, "--review-when", "never"],
            ["run", str(self.repo), str(self.direction), "--builder", "codex:gpt-6.1-sol", "--repair-scope", str(scope), "--review-when", "never"],
            ["run", str(self.repo), str(self.direction), "--builder", "codex:gpt-6.1-sol", "--review-min-lines", "10"],
            ["run", str(self.repo), str(self.direction), "--builder", "codex:gpt-6.1-sol", "--review-when", "never", "--review-min-bytes", "100"],
            ["run", str(self.repo), str(self.direction), "--builder", "codex:gpt-6.1-sol", "--review-when", "auto", "--review-min-lines", "-1"],
            ["run", str(self.repo), str(self.direction), "--builder", "codex:gpt-6.1-sol", "--review-when", "auto", "--review-min-bytes", str(review_gate.MAX_REVIEW_MIN_BYTES + 1)],
            ["run", str(self.repo), str(self.direction), "--builder", "codex:gpt-6.1-sol", "--review-when", "auto", "--review-max-skip-files", str(review_gate.MAX_REVIEW_MAX_SKIP_FILES + 1)],
        ]
        for argv in bad_cases:
            err = io.StringIO()
            with redirect_stderr(err):
                rc = cli.main(argv, which=which, sandbox_check=_probe)
            self.assertEqual(rc, 2, (argv, err.getvalue()))
            self.assertFalse(probe_called[0], argv)

        # Direct loop.run_loop catches threshold passed without auto and booleans.
        with self.assertRaises(Refused):
            loop.run_loop(self._cfg(review_when="always", review_min_lines=5), git_ops=_FakeGit(self.repo))
        with self.assertRaises(Refused):
            loop.run_loop(self._cfg(review_when="auto", review_min_lines=True), git_ops=_FakeGit(self.repo))

    def test_strict_parsers_and_test_path_heuristics(self) -> None:
        # Valid numstat with tab inside filename.
        rows = review_gate.parse_numstat_z(b"3\t1\tdir/a\tb.py\x00-\t-\timg.png\x00")
        self.assertEqual(rows, [(3, 1, "dir/a\tb.py"), (None, None, "img.png")])
        for bad in (b"3\t1\ta.py", b"3\t1\x00", b"x\t1\ta.py\x00", b"-\t1\ta.py\x00", b"1\t1\ta.py\x002\t2\ta.py\x00"):
            with self.assertRaises(Refused):
                review_gate.parse_numstat_z(bad)

        raw_ok = f":100644 100644 {OID_A} {OID_B} M\x00app.py\x00".encode("ascii")
        self.assertEqual(review_gate.parse_raw_z(raw_ok), [("100644", "100644", OID_A, OID_B, "M", "app.py")])
        for bad in (
            raw_ok[:-1],
            f":100644 100644 {OID_A} {OID_B} M\x00".encode("ascii"),
            f"100644 100644 {OID_A} {OID_B} M\x00a.py\x00".encode("ascii"),
            f":999999 100644 {OID_A} {OID_B} M\x00a.py\x00".encode("ascii"),
            f":100644 100644 {OID_A} {OID_B} Z\x00a.py\x00".encode("ascii"),
            raw_ok + raw_ok,
        ):
            with self.assertRaises(Refused):
                review_gate.parse_raw_z(bad)

        for p in (
            "tests/test_a.py", "spec/foo.rb", "pkg/foo_spec.ts", "conftest.py", "app/tests.py",
            "src/FooTest.java", "src/FooTests.cs", "__snapshots__/a.snap", "pytest.ini", ".pytest.ini",
            "tox.ini", "noxfile.py", "pyproject.toml", "setup.cfg", "package.json",
            "jest.config.js", "vitest.config.ts", ".mocharc.json",
        ):
            self.assertTrue(review_gate.is_test_or_fixture_path(p), p)
        self.assertTrue(review_gate.is_test_config_path(".pytest.ini"))
        self.assertTrue(review_gate.is_test_config_path("pyproject.toml"))
        self.assertTrue(review_gate.is_test_config_path("setup.cfg"))
        self.assertTrue(review_gate.is_test_config_path("package.json"))
        self.assertFalse(review_gate.is_test_or_fixture_path("src/contest.py"))
        self.assertFalse(review_gate.is_test_or_fixture_path("src/app.py"))

    def test_always_default_unchanged_and_auto_clean_skip(self) -> None:
        # Default always reviews even a 7-line diff and omits gate fields.
        git1 = _FakeGit(self.repo)
        rep1, runner1, adm1 = self._run_case(git1)
        self.assertTrue(rep1["accepted"])
        self.assertEqual(runner1.reviewer_calls, 1)
        self.assertNotIn("review_skipped", rep1)
        self.assertNotIn("review_gate", rep1)
        self.assertNotIn("review_when", adm1)

        # Auto skips clean tiny diff with accepted=False, review_skipped=True, exit 0 via CLI.
        git2 = _FakeGit(self.repo, gate_raw=_make_gate_raw([(20, 19, "100644", "100644", "M", "app.py")], patch_bytes=3071))
        runner2 = _FakeRunner(git2)
        out_dir = self.root / "out_cli_skip"
        stdout_buf, stderr_buf = io.StringIO(), io.StringIO()
        which = lambda name: f"/usr/bin/{name}" if name in ("codex", "claude") else None
        with redirect_stdout(stdout_buf), redirect_stderr(stderr_buf):
            rc = cli.main(
                ["run", str(self.repo), str(self.direction), "--builder", "codex:gpt-6.1-sol", "--reviewer", "claude:claude-sonnet-5-5", "--review-when", "auto", "--out", str(out_dir)],
                which=which, runner=runner2, git_ops=git2, admission=LocalAdmission(stream=stderr_buf),
                sandbox_check=lambda seat, **_kw: seat,
            )
        self.assertEqual(rc, 0)
        self.assertEqual(runner2.builder_calls, 1)
        self.assertEqual(runner2.reviewer_calls, 0)
        rep2 = json.loads((out_dir / "report.json").read_text(encoding="utf-8"))
        self.assertFalse(rep2["accepted"])
        self.assertTrue(rep2["review_skipped"])
        self.assertEqual(rep2["stop_reason"], "review_skipped_by_policy")
        self.assertEqual(rep2["review_gate"]["decision"], "skip")
        self.assertIn("Review skipped by policy", stdout_buf.getvalue())
        rep_md = (out_dir / "report.md").read_text(encoding="utf-8")
        self.assertIn("# sortie-kit Report: REVIEW SKIPPED BY POLICY", rep_md)
        self.assertIn("## Round 0 (`111111111111`): review skipped by policy", rep_md)
        self.assertIn("review_when: auto (min_lines=40, min_bytes=3072, max_skip_files=2)", stderr_buf.getvalue())

    def test_auto_triggers_on_all_guard_conditions(self) -> None:
        cases: list[tuple[str, dict, dict]] = [
            ("lines_at_or_above_threshold", {"gate_raw": _make_gate_raw([(20, 20, "100644", "100644", "M", "app.py")])}, {}),
            ("bytes_at_or_above_threshold", {"gate_raw": _make_gate_raw([(1, 0, "100644", "100644", "M", "app.py")], patch_bytes=3072)}, {}),
            ("bytes_at_or_above_threshold", {"gate_raw": _make_gate_raw([(1, 0, "100644", "100644", "M", "app.py")], patch_bytes=100, patch_truncated=True)}, {}),
            ("files_above_threshold", {"gate_raw": _make_gate_raw([(1, 0, "100644", "100644", "M", f"f{i}.py") for i in range(3)])}, {}),
            ("binary_files_changed", {"gate_raw": _make_gate_raw([(None, None, "100644", "100644", "M", "a.bin")])}, {}),
            ("binary_files_changed", {"gate_raw": _make_gate_raw([(1, 0, "100644", "100644", "M", "a.bin")], patch_has_nul=True)}, {}),
            ("symlink_or_gitlink_changed", {"gate_raw": _make_gate_raw([(1, 0, "000000", "120000", "A", "lnk")])}, {}),
            ("symlink_or_gitlink_changed", {"gate_raw": _make_gate_raw([(1, 0, "160000", "160000", "M", "sub")])}, {}),
            ("preexisting_test_or_fixture_edited", {"gate_raw": _make_gate_raw([(1, 0, "100644", "100644", "M", "tests/test_app.py")])}, {}),
            ("preexisting_test_or_fixture_edited", {"gate_raw": _make_gate_raw([(1, 0, "000000", "100644", "A", "conftest.py")])}, {}),
            ("preexisting_test_or_fixture_edited", {"gate_raw": _make_gate_raw([(1, 0, "000000", "100644", "A", "pytest.ini")])}, {}),
            ("preexisting_test_or_fixture_edited", {"gate_raw": _make_gate_raw([(1, 0, "100644", "100644", "M", "pyproject.toml")])}, {}),
            ("preexisting_test_or_fixture_edited", {"gate_raw": _make_gate_raw([(1, 0, "000000", "100644", "A", ".pytest.ini")])}, {}),
            ("empty_diff", {"gate_raw": _make_gate_raw([])}, {}),
            ("builder_exit_nonzero", {}, {"builder_exit": 1}),
            ("builder_reported_failure", {}, {"builder_exit": 0, "builder_stdout": (json.dumps({"type": "turn.failed", "error": {"message": "failed"}}) + "\n").encode("utf-8")}),
            ("builder_reported_failure", {}, {"builder_exit": 0, "builder_stdout": (json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "partial"}}) + "\n").encode("utf-8")}),
            ("tracked_or_staged_dirt", {"status_seq": [[], [" M app.py"]]}, {}),
            ("new_untracked_files", {"status_seq": [["?? old.txt"], ["?? old.txt", "?? forgotten.py"]]}, {}),
            ("branch_or_history_changed", {"is_ancestor_val": False}, {}),
            ("git_diff_inspection_failed", {"gate_raw": Refused("git failed")}, {}),
            ("git_diff_inspection_failed", {"gate_raw": {"numstat_raw": b"bad", "raw_meta": b"", "patch_bytes": 0, "patch_truncated": False}}, {}),
        ]
        for expected_reason, git_kw, extra_kw in cases:
            git = _FakeGit(self.repo, **git_kw)
            rep, run, _ = self._run_case(git, review_when="auto", **extra_kw)
            self.assertEqual(run.reviewer_calls, 1, expected_reason)
            self.assertTrue(rep["accepted"], expected_reason)
            self.assertNotIn("review_skipped", rep)
            self.assertIn(expected_reason, rep["review_gate"]["reasons"], (expected_reason, rep["review_gate"]))

        # Branch switch under auto triggers review (never skips) and review_phase stops on repo_mutated.
        git_br = _FakeGit(self.repo, branch_seq=["main", "other", "other"])
        rep_br, _run_br, _ = self._run_case(git_br, review_when="auto")
        self.assertFalse(rep_br["accepted"])
        self.assertNotIn("review_skipped", rep_br)
        self.assertEqual(rep_br["review_gate"]["decision"], "review")
        self.assertIn("branch_or_history_changed", rep_br["review_gate"]["reasons"])
        self.assertEqual(rep_br["stop_reason"], "repo_mutated")

        # Newly added ordinary test file below thresholds CAN skip under auto.
        git_add_test = _FakeGit(self.repo, gate_raw=_make_gate_raw([(10, 0, "000000", "100644", "A", "tests/test_new.py")]))
        rep_at, run_at, _ = self._run_case(git_add_test, review_when="auto")
        self.assertEqual(run_at.reviewer_calls, 0)
        self.assertTrue(rep_at["review_skipped"])

    def test_cli_exit_code_requires_skip_stop_reason_and_no_host_error(self) -> None:
        from unittest import mock
        which = lambda name: f"/usr/bin/{name}" if name in ("codex", "claude") else None
        fake_base_rep = {
            "accepted": False, "review_skipped": True, "stop_reason": "review_skipped_by_policy",
            "host_error": "boom", "run_id": "x", "repo": str(self.repo), "base_head": BASE, "final_commit": C0,
            "builder": self.builder.to_dict(), "reviewer": self.reviewer.to_dict(),
            "rounds_completed": 1, "repair_rounds": 0, "total_elapsed_seconds": 0.1,
            "total_builder_seconds": 0.1, "total_review_seconds": 0.0, "rounds": [],
        }
        for bad_rep in (
            fake_base_rep,
            {**fake_base_rep, "host_error": None, "stop_reason": "builder_failed"},
        ):
            with mock.patch.object(loop, "run_loop", return_value=bad_rep), redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                rc = cli.main(
                    ["run", str(self.repo), str(self.direction), "--builder", "codex:gpt-6.1-sol", "--reviewer", "claude:claude-sonnet-5-5", "--review-when", "auto"],
                    which=which, sandbox_check=lambda seat, **_kw: seat,
                )
            self.assertEqual(rc, 1)

    def test_auto_with_repair_scope_triggers_review(self) -> None:
        scope_path = self.root / "scope.json"
        scope_data = {
            "schema": REPAIR_SCOPE_SCHEMA,
            "direction_sha256": hashlib.sha256(self.direction.read_bytes()).hexdigest(),
            "base_commit": BASE,
            "protected_behaviors": ["preserve behavior"],
            "protected_paths": ["app.py"],
        }
        scope_path.write_text(json.dumps(scope_data), encoding="utf-8")
        git = _FakeGit(self.repo, gate_raw=_make_gate_raw([(1, 0, "100644", "100644", "M", "other.py")]))
        git.tree_files[BASE] = [("100644", OID_A, 9, ("app.py",))]
        git.tree_files[C0] = [("100644", OID_A, 9, ("app.py",)), ("100644", OID_B, 4, ("other.py",))]
        rep, run, _ = self._run_case(git, review_when="auto", repair_scope_path=scope_path)
        self.assertEqual(run.reviewer_calls, 1)
        self.assertIn("repair_scope_present", rep["review_gate"]["reasons"])
        self.assertTrue(rep["accepted"])

    def test_out_dir_exemption_is_exact_three_files_only(self) -> None:
        in_repo_out_1 = self.repo / "out_inside_1"
        # Exact three round-0 kit files do not trigger new_untracked_files.
        git_ok = _FakeGit(
            self.repo,
            status_seq=[
                [],
                [
                    "?? out_inside_1/round-0-builder-prompt.md",
                    "?? out_inside_1/round-0-builder.stdout.log",
                    "?? out_inside_1/round-0-builder.stderr.log",
                ],
            ],
        )
        rep_ok, run_ok, _ = self._run_case(git_ok, review_when="auto", out_dir=in_repo_out_1)
        self.assertEqual(run_ok.reviewer_calls, 0)
        self.assertTrue(rep_ok["review_skipped"])

        # Another untracked file inside --out (e.g., if --out is repo root) MUST trigger review!
        in_repo_out_2 = self.repo / "out_inside_2"
        git_bad = _FakeGit(
            self.repo,
            status_seq=[[], ["?? out_inside_2/round-0-builder.stdout.log", "?? out_inside_2/extra_module.py"]],
        )
        rep_bad, run_bad, _ = self._run_case(git_bad, review_when="auto", out_dir=in_repo_out_2)
        self.assertEqual(run_bad.reviewer_calls, 1)
        self.assertIn("new_untracked_files", rep_bad["review_gate"]["reasons"])

    def test_never_mode_invariants_preflight_and_no_reviewer_probe(self) -> None:
        # Clean never run skips review, skips --binary patch diff, and exits 0.
        git_clean = _FakeGit(self.repo)
        rep, run, adm = self._run_case(git_clean, review_when="never")
        self.assertEqual(run.reviewer_calls, 0)
        self.assertTrue(rep["review_skipped"])
        self.assertFalse(rep["accepted"])
        self.assertEqual(rep["stop_reason"], "review_skipped_by_policy")
        self.assertEqual(git_clean.diff_gate_calls[0]["include_patch"], False)
        self.assertIn("review_when: never", adm)

        # Preflight refuses pre-existing tracked dirt under never before launching builder.
        git_pre_dirty = _FakeGit(self.repo, status_seq=[[" M app.py"]])
        with self.assertRaises(Refused):
            self._run_case(git_pre_dirty, review_when="never")

        # Never stops (nonzero) and NEVER falls through to reviewer on failure, dirt, empty diff, or history drift.
        for expected_stop, git_kw, extra_kw in (
            ("builder_failed", {}, {"builder_exit": 1}),
            ("builder_failed", {}, {"builder_exit": 0, "builder_stdout": (json.dumps({"type": "turn.failed", "error": {"message": "failed"}}) + "\n").encode("utf-8")}),
            ("builder_failed", {}, {"builder_exit": 0, "builder_stdout": (json.dumps({"type": "turn.completed", "usage": {"input_tokens": 1, "output_tokens": 1}}) + "\n" + json.dumps({"type": "turn.failed", "error": {"message": "late"}}) + "\n").encode("utf-8")}),
            ("builder_dirty_tree", {"status_seq": [[], [" M app.py"]]}, {}),
            ("builder_dirty_tree", {"status_seq": [[], ["?? leaked.py"]]}, {}),
            ("empty_commit", {"gate_raw": _make_gate_raw([])}, {}),
            ("builder_history_changed", {"branch_seq": ["main", "switched", "switched"]}, {}),
            ("review_gate_inspection_failed", {"gate_raw": Refused("boom")}, {}),
        ):
            git = _FakeGit(self.repo, **git_kw)
            rep_s, run_s, _ = self._run_case(git, review_when="never", **extra_kw)
            self.assertEqual(run_s.reviewer_calls, 0, expected_stop)
            self.assertFalse(rep_s["accepted"], expected_stop)
            self.assertNotIn("review_skipped", rep_s)
            self.assertEqual(rep_s["stop_reason"], expected_stop)

        # Under --review-when never --local-sockets with codex reviewer, CLI does NOT live-probe reviewer
        # and sets local_sockets_enabled=False with an explicit note.
        which = lambda name: f"/usr/bin/{name}" if name in ("claude", "codex") else None
        git_n = _FakeGit(self.repo)
        runner_n = _FakeRunner(git_n)

        def _builder_only_run(argv, *, cwd, timeout_seconds, env=None):
            git_n.cur_head = C0
            return ExecResult(exit_code=0, timed_out=False, elapsed_seconds=0.5, stdout=b'{"type":"result","subtype":"success","is_error":false,"result":"ok"}\n', stderr=b"")

        runner_n.run = _builder_only_run  # type: ignore[assignment]
        out_n = self.root / "out_never_codex"
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            rc = cli.main(
                ["run", str(self.repo), str(self.direction), "--builder", "claude:claude-sonnet-5-5", "--reviewer", "codex:gpt-6.3-astra", "--local-sockets", "--review-when", "never", "--out", str(out_n)],
                which=which, runner=runner_n, git_ops=git_n, admission=LocalAdmission(stream=io.StringIO()),
            )
        self.assertEqual(rc, 0)
        rep_n = json.loads((out_n / "report.json").read_text(encoding="utf-8"))
        self.assertFalse(rep_n["reviewer"]["local_sockets_enabled"])
        self.assertIn("reviewer sandbox not probed", rep_n["reviewer"].get("local_sockets_note") or "")

        # Dry-run under never also shows "not probed" and marks setup_cmd/test_cmd ignored (and omits from admission JSON).
        dry_err = io.StringIO()
        with redirect_stdout(io.StringIO()), redirect_stderr(dry_err):
            rc_dry = cli.main(
                [
                    "run", str(self.repo), str(self.direction),
                    "--builder", "claude:claude-sonnet-5-5", "--reviewer", "codex:gpt-6.3-astra",
                    "--local-sockets", "--review-when", "never",
                    "--setup-cmd", "echo hi", "--test-cmd", "pytest -q", "--dry-run",
                ],
                which=which, git_ops=_FakeGit(self.repo), admission=LocalAdmission(stream=dry_err),
            )
        self.assertEqual(rc_dry, 0)
        self.assertIn("reviewer sandbox not probed", dry_err.getvalue())
        self.assertIn("ignored (--review-when never)", dry_err.getvalue())
        adm_never = LocalAdmission(stream=io.StringIO()).authorize(
            self._cfg(review_when="never", setup_cmd="echo hi", test_cmd="pytest -q")
        )
        self.assertNotIn("setup_cmd", adm_never)
        self.assertNotIn("test_cmd", adm_never)

        # m3: --review-when never --dry-run refuses pre-existing tracked dirt with exit 2 and launches 0 builders.
        git_dry_dirty = _FakeGit(self.repo, status_seq=[[" M app.py"]])
        runner_dry_dirty = _FakeRunner(git_dry_dirty)
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            rc_dd = cli.main(
                ["run", str(self.repo), str(self.direction), "--builder", "codex:gpt-6.1-sol", "--reviewer", "claude:claude-sonnet-5-5", "--review-when", "never", "--dry-run"],
                which=which, runner=runner_dry_dirty, git_ops=git_dry_dirty,
                admission=LocalAdmission(stream=io.StringIO()), sandbox_check=lambda seat, **_kw: seat,
            )
        self.assertEqual(rc_dd, 2)
        self.assertEqual(runner_dry_dirty.builder_calls, 0)

    def test_m1_m2_and_minors_blob_scan_incomplete_output_status_and_timeout(self) -> None:
        which = lambda name: f"/usr/bin/{name}" if name in ("codex", "claude") else None

        # M1: committed blob contains NUL even when numstat/patch look text-only -> auto routes to review.
        git_blob_nul = _FakeGit(self.repo, blobs={OID_A: b"hdr\x00rest\n", OID_B: b"hdr\x00rest2\n"})
        rep_bn, runner_bn, _ = self._run_case(git_blob_nul, review_when="auto")
        self.assertEqual(runner_bn.reviewer_calls, 1)
        self.assertIn("binary_files_changed", rep_bn["review_gate"]["reasons"])
        self.assertTrue(rep_bn["review_gate"]["observed"]["blob_has_nul"])

        # M1: over-budget/failing blob read routes to review (fail closed).
        git_blob_err = _FakeGit(self.repo, blobs=Refused("blob too large"))
        rep_be, runner_be, _ = self._run_case(git_blob_err, review_when="auto")
        self.assertEqual(runner_be.reviewer_calls, 1)
        self.assertIn("git_diff_inspection_failed", rep_be["review_gate"]["reasons"])

        # M2: incomplete builder output (diagnostic + turn.failed, invalid UTF-8, truncated, undrained pipe)
        # NEVER skips in auto or never through CLI.
        diag_then_fail = b"plain diagnostic line\n" + json.dumps({"type": "turn.failed", "error": {"message": "boom"}}).encode("utf-8") + b"\n"
        m2_cases = [
            ("diag_then_fail", {"builder_stdout": diag_then_fail}),
            ("invalid_utf8", {"builder_stdout": b"\xff\xfe\n"}),
            ("truncated", {"builder_stdout_truncated": True}),
            ("undrained", {"builder_pipe_drained": False}),
        ]
        for label, r_kw in m2_cases:
            # auto -> calls reviewer (never skips)
            git_a = _FakeGit(self.repo)
            run_a = _FakeRunner(git_a, **r_kw)
            out_a = self.root / f"m2_auto_{label}"
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                rc_a = cli.main(
                    ["run", str(self.repo), str(self.direction), "--builder", "codex:gpt-6.1-sol", "--reviewer", "claude:claude-sonnet-5-5", "--review-when", "auto", "--out", str(out_a)],
                    which=which, runner=run_a, git_ops=git_a, admission=LocalAdmission(stream=io.StringIO()),
                    sandbox_check=lambda seat, **_kw: seat,
                )
            self.assertEqual(rc_a, 0, label)
            self.assertEqual(run_a.reviewer_calls, 1, label)
            rep_a = json.loads((out_a / "report.json").read_text(encoding="utf-8"))
            self.assertNotIn("review_skipped", rep_a)

            # never -> stops nonzero without reviewer
            git_n = _FakeGit(self.repo)
            run_n = _FakeRunner(git_n, **r_kw)
            out_n = self.root / f"m2_never_{label}"
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                rc_n = cli.main(
                    ["run", str(self.repo), str(self.direction), "--builder", "codex:gpt-6.1-sol", "--reviewer", "claude:claude-sonnet-5-5", "--review-when", "never", "--out", str(out_n)],
                    which=which, runner=run_n, git_ops=git_n, admission=LocalAdmission(stream=io.StringIO()),
                    sandbox_check=lambda seat, **_kw: seat,
                )
            self.assertEqual(rc_n, 1, label)
            self.assertEqual(run_n.reviewer_calls, 0, label)
            rep_n = json.loads((out_n / "report.json").read_text(encoding="utf-8"))
            self.assertEqual(rep_n["stop_reason"], "builder_failed", label)

        # M2 control: completed envelope with no_answer still cleanly skips in auto and never.
        no_ans = (json.dumps({"type": "turn.completed", "usage": {"input_tokens": 1, "output_tokens": 1}}) + "\n").encode("utf-8")
        for mode in ("auto", "never"):
            rep_ok, runner_ok, _ = self._run_case(_FakeGit(self.repo), review_when=mode, builder_stdout=no_ans)
            self.assertEqual(runner_ok.reviewer_calls, 0, mode)
            self.assertTrue(rep_ok["review_skipped"], mode)

        # m1a: failed initial status read under auto must NOT skip even with clean final status.
        git_init_err = _FakeGit(self.repo, status_seq=[Refused("init status failed"), []])
        rep_ie, runner_ie, _ = self._run_case(git_init_err, review_when="auto")
        self.assertEqual(runner_ie.reviewer_calls, 1)
        self.assertIn("initial_status_unverified", rep_ie["review_gate"]["reasons"])

        # m1b + R2-M1: one-time diff_numstat fault preserves host_error for omitted/explicit always,
        # while round-0 auto routes to review with diff_summary_unavailable.
        ok_ns = {"files_touched": 1, "lines_added": 1, "lines_deleted": 0}
        for label, extra_cli in (("omitted", []), ("explicit_always", ["--review-when", "always"])):
            git_def_err = _FakeGit(self.repo, diff_numstat_val=[Refused("numstat boom"), ok_ns])
            runner_def_err = _FakeRunner(git_def_err)
            out_def_err = self.root / f"r2_m1_{label}"
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                rc_def = cli.main(
                    ["run", str(self.repo), str(self.direction), "--builder", "codex:gpt-6.1-sol", "--reviewer", "claude:claude-sonnet-5-5", *extra_cli, "--out", str(out_def_err)],
                    which=which, runner=runner_def_err, git_ops=git_def_err,
                    admission=LocalAdmission(stream=io.StringIO()), sandbox_check=lambda seat, **_kw: seat,
                )
            self.assertEqual(rc_def, 1, label)
            self.assertEqual(runner_def_err.reviewer_calls, 0, label)
            rep_def = json.loads((out_def_err / "report.json").read_text(encoding="utf-8"))
            self.assertEqual(rep_def["stop_reason"], "host_error", label)
            self.assertIn("numstat boom", rep_def["host_error"] or "", label)
            self.assertFalse(rep_def["accepted"], label)

        git_ns_err = _FakeGit(self.repo, diff_numstat_val=[Refused("numstat boom"), ok_ns])
        rep_ne, runner_ne, _ = self._run_case(git_ns_err, review_when="auto")
        self.assertEqual(runner_ne.reviewer_calls, 1)
        self.assertIsNone(rep_ne["host_error"])
        self.assertTrue(rep_ne["accepted"])
        self.assertTrue(rep_ne["rounds"][0]["diff_stats"]["unavailable"])
        self.assertIn("diff_summary_unavailable", rep_ne["review_gate"]["reasons"])

        # m2: committed builder timeout with confirmed cleanup & ample budget reaches auto gate and reviews!
        git_to = _FakeGit(self.repo)
        rep_to, runner_to, _ = self._run_case(git_to, review_when="auto", builder_timed_out=True, builder_cleanup_confirmed=True)
        self.assertEqual(runner_to.reviewer_calls, 1)
        self.assertIn("builder_timed_out", rep_to["review_gate"]["reasons"])
        self.assertTrue(rep_to["accepted"])

        # m2 safety: unconfirmed cleanup on timeout still stops immediately with builder_cleanup_failed.
        git_to_bad = _FakeGit(self.repo)
        rep_tb, runner_tb, _ = self._run_case(git_to_bad, review_when="auto", builder_timed_out=True, builder_cleanup_confirmed=False)
        self.assertEqual(runner_tb.reviewer_calls, 0)
        self.assertEqual(rep_tb["stop_reason"], "builder_cleanup_failed")

        # m2 safety: timeout under never, or under auto with exhausted remaining budget, still stops as builder_timeout.
        git_to_never = _FakeGit(self.repo)
        rep_tn, runner_tn, _ = self._run_case(git_to_never, review_when="never", builder_timed_out=True, builder_cleanup_confirmed=True)
        self.assertEqual(runner_tn.reviewer_calls, 0)
        self.assertEqual(rep_tn["stop_reason"], "builder_timeout")

        now = [0.0]

        def _low_budget_clock() -> float:
            return now[0]

        git_to_low = _FakeGit(self.repo)
        runner_to_low = _FakeRunner(git_to_low, builder_timed_out=True, builder_cleanup_confirmed=True)
        orig_run = runner_to_low.run

        def _advancing_run(argv, *, cwd, timeout_seconds, env=None):
            now[0] += 97.0  # leaves < MIN_PHASE_BUDGET_SECONDS after CLEANUP_RESERVE_SECONDS
            return orig_run(argv, cwd=cwd, timeout_seconds=timeout_seconds, env=env)

        runner_to_low.run = _advancing_run  # type: ignore[assignment]
        rep_tl = loop.run_loop(
            self._cfg(review_when="auto", duration_seconds=100),
            runner=runner_to_low, git_ops=git_to_low, clock=_low_budget_clock,
            admission=LocalAdmission(stream=io.StringIO()), progress=io.StringIO(),
        )
        self.assertEqual(runner_to_low.reviewer_calls, 0)
        self.assertEqual(rep_tl["stop_reason"], "builder_timeout")

    def test_review_when_and_verify_repair_cmd_interaction(self) -> None:
        which = lambda name: f"/usr/bin/{name}" if name in ("codex", "claude") else None

        # 1. --review-when never combined with --verify-repair-cmd is refused (CLI exit 2 and loop Refused).
        probe_hit = [False]
        with redirect_stderr(io.StringIO()):
            rc_nv = cli.main(
                ["run", str(self.repo), str(self.direction), "--builder", "codex:gpt-6.1-sol", "--review-when", "never", "--verify-repair-cmd", "pytest"],
                which=which, sandbox_check=lambda seat, **_kw: (probe_hit.__setitem__(0, True) or seat),
            )
        self.assertEqual(rc_nv, 2)
        self.assertFalse(probe_hit[0])
        with self.assertRaises(Refused):
            loop.run_loop(self._cfg(review_when="never", verify_repair_cmd="pytest"), git_ops=_FakeGit(self.repo))

        def _make_interaction_runner(git_obj: _FakeGit, *, verdicts: list[str], verify_results: list[ExecResult]):
            c1 = "2" * 40

            class _IRunner:
                def __init__(self) -> None:
                    self.b_calls = 0
                    self.r_calls = 0
                    self.v_calls = 0

                def run(self, argv, *, cwd, timeout_seconds, env=None) -> ExecResult:
                    if argv[0].endswith("codex"):
                        git_obj.cur_head = C0 if self.b_calls == 0 else c1
                        self.b_calls += 1
                        return ExecResult(0, False, 0.2, _codex_stdout("built"), b"")
                    if argv[0].endswith("claude"):
                        verdict = verdicts[self.r_calls]
                        prior = [] if self.r_calls == 0 else [{"id": "F1", "resolved": True, "reason": "ok"}]
                        findings = [{"id": "F1", "severity": "major", "location": "app.py:1", "claim": "bug", "evidence": "e", "recommendation": "r", "requirement": 1}] if verdict == "CHANGES" else []
                        reqs = [{"asked": "do work", "status": "not_met" if verdict == "CHANGES" else "met", "where": "app.py:1"}]
                        self.r_calls += 1
                        review_md = (Path(cwd) / "REVIEW.md").read_text(encoding="utf-8")
                        nonce = review_md.split("===BEGIN-SORTIE-REVIEW-", 1)[1].split("===", 1)[0]
                        payload = {
                            "schema": REVIEW_SCHEMA, "target": {"kind": "commit", "commit": git_obj.cur_head},
                            "verdict": verdict, "requirements": reqs,
                            "runs": [{"command": "pytest", "ran": True, "exit_code": 0, "summary": "ok", "why": ""}],
                            "findings": findings, "prior": prior, "examined": ["app.py"], "not_examined": [],
                        }
                        body = f"===BEGIN-SORTIE-REVIEW-{nonce}===\n{json.dumps(payload)}\n===END-SORTIE-REVIEW-{nonce}===\n"
                        return ExecResult(0, False, 0.2, (json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": body}) + "\n").encode("utf-8"), b"")
                    self.v_calls += 1
                    return verify_results.pop(0)
            return _IRunner()

        # 2. auto + verify_repair_cmd: tiny clean C0 PASSES verify -> skips review cleanly (1 verify call, 0 reviews).
        git_pass = _FakeGit(self.repo)
        r_pass = _make_interaction_runner(git_pass, verdicts=[], verify_results=[ExecResult(0, False, 0.1, b"ok\n", b"")])
        adm_buf = io.StringIO()
        rep_pass = loop.run_loop(
            self._cfg(review_when="auto", verify_repair_cmd="pytest -q"),
            runner=r_pass, git_ops=git_pass, admission=LocalAdmission(stream=adm_buf), progress=io.StringIO(),
        )
        self.assertIn("skip requires verify_repair_cmd pass on C0", adm_buf.getvalue())
        self.assertFalse(rep_pass["accepted"])
        self.assertTrue(rep_pass["review_skipped"])
        self.assertEqual(rep_pass["stop_reason"], "review_skipped_by_policy")
        self.assertEqual(r_pass.v_calls, 1)
        self.assertEqual(r_pass.r_calls, 0)
        self.assertTrue(rep_pass["review_gate"]["verify_gate_checked"])
        self.assertEqual(rep_pass["rounds"][0]["verify_gate"]["outcome"], "baseline_passed")

        # 3. auto + verify_repair_cmd: tiny clean C0 FAILS verify cleanly -> triggers review -> CHANGES -> C1 repair -> ACCEPT.
        # C0 baseline result MUST be reused (verify called ONCE on C0, ONCE on C1 = 2 total, NOT 3!).
        git_fail = _FakeGit(self.repo)
        r_fail = _make_interaction_runner(
            git_fail, verdicts=["CHANGES", "ACCEPT"],
            verify_results=[ExecResult(1, False, 0.1, b"", b"fail c0\n"), ExecResult(0, False, 0.1, b"pass c1\n", b"")],
        )
        rep_fail = loop.run_loop(
            self._cfg(review_when="auto", verify_repair_cmd="pytest -q"),
            runner=r_fail, git_ops=git_fail, admission=LocalAdmission(stream=io.StringIO()), progress=io.StringIO(),
        )
        self.assertTrue(rep_fail["accepted"])
        self.assertNotIn("review_skipped", rep_fail)
        self.assertEqual(r_fail.v_calls, 2)
        self.assertEqual(r_fail.r_calls, 2)
        self.assertIn("verify_repair_cmd_failed", rep_fail["review_gate"]["reasons"])
        self.assertEqual(rep_fail["rounds"][0]["verify_gate"]["outcome"], "baseline_failed")
        self.assertEqual(rep_fail["rounds"][1]["verify_gate"]["outcome"], "passed")
        self.assertFalse(rep_fail["rounds"][1]["verify_gate"]["baseline_ok"])
        self.assertTrue(rep_fail["rounds"][1]["verify_gate"]["repair_ok"])

        # 4. auto + verify_repair_cmd: C0 operational failure (exit 127) stops fail-closed (never skips, 0 reviews).
        git_op = _FakeGit(self.repo)
        r_op = _make_interaction_runner(git_op, verdicts=[], verify_results=[ExecResult(127, False, 0.1, b"", b"not found\n")])
        rep_op = loop.run_loop(
            self._cfg(review_when="auto", verify_repair_cmd="missing_cmd"),
            runner=r_op, git_ops=git_op, admission=LocalAdmission(stream=io.StringIO()), progress=io.StringIO(),
        )
        self.assertFalse(rep_op["accepted"])
        self.assertNotIn("review_skipped", rep_op)
        self.assertEqual(rep_op["stop_reason"], "repair_gate_unverified")
        self.assertEqual(r_op.v_calls, 1)
        self.assertEqual(r_op.r_calls, 0)

        # 5. auto + verify_repair_cmd: diff already above line threshold -> reviews directly; round-0 ACCEPT runs 0 verify calls.
        git_big = _FakeGit(self.repo, gate_raw=_make_gate_raw([(45, 0, "100644", "100644", "M", "app.py")]))
        r_big = _make_interaction_runner(git_big, verdicts=["ACCEPT"], verify_results=[])
        rep_big = loop.run_loop(
            self._cfg(review_when="auto", verify_repair_cmd="pytest -q"),
            runner=r_big, git_ops=git_big, admission=LocalAdmission(stream=io.StringIO()), progress=io.StringIO(),
        )
        self.assertTrue(rep_big["accepted"])
        self.assertEqual(r_big.r_calls, 1)
        self.assertEqual(r_big.v_calls, 0)

    def test_additive_test_source_edits_and_fail_closed_guards(self) -> None:
        # 1. Path classification separates configs, fixtures/snapshots, helpers/setup/uncovered langs, and covered test source.
        for src_p in (
            "tests/test_app.py", "openlibrary/tests/core/test_valkey_cache.py",
            "pkg/foo_test.go", "src/FooTest.java", "src/app.spec.ts", "tests/tests.rs",
        ):
            self.assertTrue(review_gate_diff.is_test_source_path(src_p), src_p)
        for non_src in (
            "tests/conftest.py", "pytest.ini", "tests/fixtures/data.py", "tests/fixtures.py",
            "src/__tests__/__fixtures__/data.js", "testdata/sample.go", "__snapshots__/a.snap",
            "foo.snap.json", "tests/expected.json", "tests/golden.txt", "tests/helpers.py",
            "tests/__init__.py", "tests/setup.ts", "src/setupTests.js", "spec/spec_helper.rb",
            "tests/test_app.rb", "tests/test_app.php", "tests/run.sh", "test.sh",
        ):
            self.assertFalse(review_gate_diff.is_test_source_path(non_src), non_src)
            self.assertTrue(review_gate.is_test_or_fixture_path(non_src), non_src)
        for fix_p in (
            "tests/fixtures/data.py", "tests/fixtures.py", "src/__tests__/__fixtures__/data.js",
            "testdata/sample.go", "__snapshots__/a.snap", "a.snap",
        ):
            self.assertTrue(review_gate_diff.is_fixture_or_snapshot_path(fix_p), fix_p)

        # 2. Purely additive unit test in pre-existing test source skips review when within thresholds.
        clean_lines = ["", "def test_new_case():", "    assert 2 + 2 == 4"]
        clean_patch = _make_additive_patch("tests/test_app.py", clean_lines)
        git_ok = _FakeGit(
            self.repo,
            gate_raw=_make_gate_raw([(len(clean_lines), 0, "100644", "100644", "M", "tests/test_app.py")], patch_bytes=len(clean_patch), patch_data=clean_patch),
        )
        rep_ok, runner_ok, _ = self._run_case(git_ok, review_when="auto")
        self.assertEqual(runner_ok.reviewer_calls, 0)
        self.assertTrue(rep_ok["review_skipped"])

        # 2b. Purely additive test with \x0c (form feed) and "\ No newline at end of file" skips cleanly.
        ff_lines = ["def test_ff():", '    assert "\\x0c" != "\x0c"']
        ff_patch = _make_additive_patch("tests/test_app.py", ff_lines) + b"\\ No newline at end of file\n"
        git_ff = _FakeGit(
            self.repo,
            gate_raw=_make_gate_raw([(len(ff_lines), 0, "100644", "100644", "M", "tests/test_app.py")], patch_bytes=len(ff_patch), patch_data=ff_patch),
        )
        rep_ff, runner_ff, _ = self._run_case(git_ff, review_when="auto")
        self.assertEqual(runner_ff.reviewer_calls, 0)
        self.assertTrue(rep_ff["review_skipped"])

        # 3. Purely additive test above line threshold triggers lines_at_or_above_threshold (not preexisting_test_or_fixture_edited).
        big_lines = [f"def test_case_{i}(): assert {i} == {i}" for i in range(42)]
        big_patch = _make_additive_patch("tests/test_app.py", big_lines)
        git_big = _FakeGit(
            self.repo,
            gate_raw=_make_gate_raw([(len(big_lines), 0, "100644", "100644", "M", "tests/test_app.py")], patch_bytes=len(big_patch), patch_data=big_patch),
        )
        rep_big, runner_big, _ = self._run_case(git_big, review_when="auto")
        self.assertEqual(runner_big.reviewer_calls, 1)
        self.assertIn("lines_at_or_above_threshold", rep_big["review_gate"]["reasons"])
        self.assertNotIn("preexisting_test_or_fixture_edited", rep_big["review_gate"]["reasons"])

        # 4. Skip/disable/xfail directives (single-line, qualified, spaced, multiline, real-language paths) trigger review.
        for target_path, added_directive in (
            ("tests/test_app.py", "@pytest.mark.skip(reason='later')"),
            ("tests/test_app.py", "@pytest.mark.xfail"),
            ("tests/test_app.py", "@unittest.skip('no')"),
            ("tests/test_app.py", "@unittest. skip('pending')"),
            ("tests/test_app.py", "    __unittest_skip__ = True"),
            ("tests/test_app.py", "    __unittest_expecting_failure__ = True"),
            ("tests/test_app.py", "        raise SkipTest"),
            ("tests/test_app.py", "@m.skip"),
            ("tests/test_app.py", "pytest.importorskip('foo')"),
            ("tests/test_app.py", "__test__ = False"),
            ("tests/test_app.py", "collect_ignore = ['test_old.py']"),
            ("pkg/app_test.go", "t.Skip('slow')"),
            ("pkg/app_test.go", "//go:build ignore"),
            ("pkg/app_test.go", "// +build ignore"),
            ("src/app.spec.ts", "it.skip('works', () => {})"),
            ("src/app.spec.ts", "it.skipIf(true)('works', () => {})"),
            ("src/app.spec.ts", "it.skip.each([1])('works', () => {})"),
            ("src/app.spec.ts", "test.failing('broken', () => {})"),
            ("src/app.spec.ts", "describe.only('subset', () => {})"),
            ("src/app.spec.ts", "  .skip"),
            ("src/app.spec.ts", "  skip: true,"),
            ("src/app.spec.ts", '  "skip": true,'),
            ("src/app.spec.ts", "  'skip': true,"),
            ("src/app.spec.ts", '  ["skip"]: true,'),
            ("src/app.spec.ts", "  skip /* pending */: true,"),
            ("src/app.spec.ts", '  "skip" /* pending */: true,'),
            ("src/app.spec.ts", '  [ /* pending */ "skip" ]: true,'),
            ("src/app.spec.ts", "  skip // pending\r: true,"),
            ("src/app.spec.ts", "  skip // pending\u2028: true,"),
            ("src/app.spec.ts", "  skip // pending\u2029: true,"),
            ("src/app.spec.ts", "  skip\ufeff: true,"),
            ("src/app.spec.ts", "  skip <!-- pending\r: true,"),
            ("src/app.spec.ts", "  skip /* unclosed"),
            ("src/app.spec.ts", "  const x = a / b */"),
            ("src/app.spec.ts", "  const x = i++ / b */"),
            ("src/app.spec.ts", '  const s = "a\u2028b"; /*'),
            ("src/app.spec.ts", "  a.of /1/*"),
            ("src/app.spec.ts", "  a.return /1/*"),
            ("src/app.spec.ts", '  const x = of / 1; const s = "a/b"; /*'),
            ("src/app.spec.mjs", "  const x = a<!--b; /*"),
            ("src/app.spec.ts", "  assert.match('foo', /^foo.*/); test('a',{skip /*c*/:true},f)"),
            ("src/app.spec.ts", r"  s.replace(/\//g,''); test('a',{skip /*c*/:true},f)"),
            ("src/app.spec.ts", r"  s.replace(/\/*/g,''); test('a',{skip /*c*/:true},f)"),
            ("src/app.spec.ts", "  s.split(/'/); test('a',{skip /*c*/:true},f)"),
            ("src/app.spec.ts", "  test /* c */ . /* c */ skip("),
            ("tests/tests.rs", "#[ /* c */ ignore ]"),
            ("src/FooTest.java", "@org.junit.jupiter.api /* c */ .Disabled"),
            ("src/app.spec.ts", "test('x', { 'skip': true }, () => {})"),
            ("src/app.spec.ts", 'describe("g", () => { test("x", { "skip": true }, () => {}); });'),
            ("src/app.spec.ts", 'describe("g", () => { check("x", { skip: true }, () => {}); });'),
            ("src/app.spec.ts", 'describe("g", () => { check("x", { skip: true }, existingFn); });'),
            ("src/app.spec.ts", 'describe("g", () => { check("x", { skip: true }); });'),
            ("src/app.spec.ts", 'describe("g", () => { Object.assign(options, { skip: true }); });'),
            ("src/app.spec.ts", 'describe("g", () => { Object.assign(options, { skip: 1 }); });'),
            ("src/app.spec.ts", 'describe("g", () => { check("x", Object.freeze({ skip: true }), fn); });'),
            ("src/app.spec.ts", 'describe("g", () => { assert.ok(Object.freeze({ skip: 1 })); });'),
            ("src/app.spec.ts", 'describe("g", () => { assert.ok(Object.assign(options, structuredClone({ skip: 1 }))); });'),
            ("src/app.spec.ts", 'describe("g", () => { assert.ok(configure({ skip: 1 })); });'),
            ("src/app.spec.ts", 'test("p", () => { assert.deepEqual(page({ skip: 2, limit: 2 }), [3, 4]); });'),
            ("src/app.spec.ts", 'test("p", () => { assert.deepEqual(page({ skip: true }), []); });'),
            ("src/app.spec.ts", "test('a => { foo(', { skip: true }, () => {})"),
            ("src/app.spec.ts", "const opts = { skip: true };"),
            ("src/app.spec.ts", "xit('old', () => {})"),
            ("src/app.spec.ts", "xdescribe('suite', () => {})"),
            ("tests/tests.rs", "#[ignore]"),
            ("tests/tests.rs", "#[cfg(any())]"),
            ("src/FooTest.java", "@org.junit.jupiter.api.Disabled"),
            ("src/FooTest.java", "@org.junit.Ignore"),
            ("src/FooTest.java", "@org.testng.annotations.Test(enabled = false)"),
            ("src/FooTests.cs", '    Skip = "pending",'),
            ("src/FooTests.cs", "#if false"),
        ):
            p_bytes = _make_additive_patch(target_path, [added_directive])
            g_dir = _FakeGit(
                self.repo,
                gate_raw=_make_gate_raw([(1, 0, "100644", "100644", "M", target_path)], patch_bytes=len(p_bytes), patch_data=p_bytes),
            )
            rep_d, runner_d, _ = self._run_case(g_dir, review_when="auto")
            self.assertEqual(runner_d.reviewer_calls, 1, (target_path, added_directive))
            self.assertIn("preexisting_test_or_fixture_edited", rep_d["review_gate"]["reasons"], (target_path, added_directive))

        # 4b. Multiline token-span overlap catches directives split across context+added (even when added line alone is benign)
        #     and resists net-count cancellation when an existing skip in context is broken in the same hunk.
        ml_py_span_patch = (
            f"diff --git a/tests/test_app.py b/tests/test_app.py\n"
            f"index {OID_A[:7]}..{OID_B[:7]} 100644\n"
            "--- a/tests/test_app.py\n"
            "+++ b/tests/test_app.py\n"
            "@@ -1,3 +1,4 @@\n"
            " @\n"
            "+skip\n"
            " ('split')\n"
            " def test_a(): pass\n"
        ).encode("utf-8")
        ml_rs_span_patch = (
            f"diff --git a/tests/tests.rs b/tests/tests.rs\n"
            f"index {OID_A[:7]}..{OID_B[:7]} 100644\n"
            "--- a/tests/tests.rs\n"
            "+++ b/tests/tests.rs\n"
            "@@ -1,3 +1,4 @@\n"
            " #[\n"
            "+  ignore\n"
            " ]\n"
            " fn test_a() {}\n"
        ).encode("utf-8")
        # Sanity: neither added line alone matches without hunk token-span overlap.
        self.assertFalse(review_gate_diff.has_test_skip_directive("skip", path="tests/test_app.py"))
        self.assertFalse(review_gate_diff.has_test_skip_directive("  ignore", path="tests/tests.rs"))
        net_zero_js_patch = (
            f"diff --git a/src/app.test.js b/src/app.test.js\n"
            f"index {OID_A[:7]}..{OID_B[:7]} 100644\n"
            "--- a/src/app.test.js\n"
            "+++ b/src/app.test.js\n"
            "@@ -1,4 +1,6 @@\n"
            " test.skip\n"
            "+// comment breaking old adjacent paren\n"
            " ('already_skipped', () => {})\n"
            " test\n"
            "+.skip\n"
            " ('was_failing', () => {})\n"
        ).encode("utf-8")
        lone_dot_skip_patch = (
            f"diff --git a/src/app.test.js b/src/app.test.js\n"
            f"index {OID_A[:7]}..{OID_B[:7]} 100644\n"
            "--- a/src/app.test.js\n"
            "+++ b/src/app.test.js\n"
            "@@ -1,4 +1,5 @@\n"
            " test\n"
            "+.skip\n"
            " \n"
            " \n"
            " \n"
        ).encode("utf-8")
        mid_tpl_comment_patch = (
            f"diff --git a/src/app.test.js b/src/app.test.js\n"
            f"index {OID_A[:7]}..{OID_B[:7]} 100644\n"
            "--- a/src/app.test.js\n"
            "+++ b/src/app.test.js\n"
            "@@ -1,2 +1,3 @@\n"
            "   end of tpl`;\n"
            " test('fails', {\n"
            "+  skip /* pending */: true,\n"
        ).encode("utf-8")
        wrap_existing_comment_patch = (
            f"diff --git a/src/app.test.js b/src/app.test.js\n"
            f"index {OID_A[:7]}..{OID_B[:7]} 100644\n"
            "--- a/src/app.test.js\n"
            "+++ b/src/app.test.js\n"
            "@@ -1,1 +1,3 @@\n"
            "+/*\n"
            " test('fails', () => { throw new Error('x'); });\n"
            "+*/\n"
        ).encode("utf-8")
        mid_tpl_line_comment_patch = (
            f"diff --git a/src/app.test.js b/src/app.test.js\n"
            f"index {OID_A[:7]}..{OID_B[:7]} 100644\n"
            "--- a/src/app.test.js\n"
            "+++ b/src/app.test.js\n"
            "@@ -1,2 +1,4 @@\n"
            "   end of tpl`;\n"
            " test('fails', {\n"
            "+  skip // pending\n"
            "+  : true,\n"
        ).encode("utf-8")
        mid_tpl_wrap_comment_patch = (
            f"diff --git a/src/app.test.js b/src/app.test.js\n"
            f"index {OID_A[:7]}..{OID_B[:7]} 100644\n"
            "--- a/src/app.test.js\n"
            "+++ b/src/app.test.js\n"
            "@@ -1,2 +1,4 @@\n"
            "   end of tpl`;\n"
            "+/*\n"
            " test('fails', () => { throw new Error('x'); });\n"
            "+*/\n"
        ).encode("utf-8")
        mid_tpl_unclosed_comment_patch = (
            f"diff --git a/src/app.test.js b/src/app.test.js\n"
            f"index {OID_A[:7]}..{OID_B[:7]} 100644\n"
            "--- a/src/app.test.js\n"
            "+++ b/src/app.test.js\n"
            "@@ -1,2 +1,3 @@\n"
            "   end of tpl`;\n"
            "+/*\n"
            " test('fails', () => { throw new Error('x'); });\n"
        ).encode("utf-8")
        multiline_div_unclosed_patch = (
            f"diff --git a/src/app.test.js b/src/app.test.js\n"
            f"index {OID_A[:7]}..{OID_B[:7]} 100644\n"
            "--- a/src/app.test.js\n"
            "+++ b/src/app.test.js\n"
            "@@ -1,2 +1,4 @@\n"
            " const x = a\n"
            '+/ 2; const s = "a/b"; /*\n'
            "+const y = 1;\n"
            " test('fails', () => { throw new Error('x'); });\n"
        ).encode("utf-8")
        for label, path_m, patch_m, n_add in (
            ("multiline_py_span_only", "tests/test_app.py", ml_py_span_patch, 1),
            ("multiline_rs_span_only", "tests/tests.rs", ml_rs_span_patch, 1),
            ("net_zero_replaced_skip_js", "src/app.test.js", net_zero_js_patch, 2),
            ("lone_dot_skip_outside_ctx", "src/app.test.js", lone_dot_skip_patch, 1),
            ("mid_template_comment_skip", "src/app.test.js", mid_tpl_comment_patch, 1),
            ("mid_template_line_comment_skip", "src/app.test.js", mid_tpl_line_comment_patch, 2),
            ("block_comment_wraps_existing_test", "src/app.test.js", wrap_existing_comment_patch, 2),
            ("mid_template_block_comment_wraps_test", "src/app.test.js", mid_tpl_wrap_comment_patch, 2),
            ("mid_template_unclosed_block_comment", "src/app.test.js", mid_tpl_unclosed_comment_patch, 1),
            ("multiline_div_unclosed_block_comment", "src/app.test.js", multiline_div_unclosed_patch, 2),
        ):
            g_ml = _FakeGit(
                self.repo,
                gate_raw=_make_gate_raw([(n_add, 0, "100644", "100644", "M", path_m)], patch_bytes=len(patch_m), patch_data=patch_m),
            )
            rep_ml, runner_ml, _ = self._run_case(g_ml, review_when="auto")
            self.assertEqual(runner_ml.reviewer_calls, 1, label)
            self.assertIn("preexisting_test_or_fixture_edited", rep_ml["review_gate"]["reasons"], label)

        ctx_skip_patch = (
            f"diff --git a/tests/test_app.py b/tests/test_app.py\n"
            f"index {OID_A[:7]}..{OID_B[:7]} 100644\n"
            "--- a/tests/test_app.py\n"
            "+++ b/tests/test_app.py\n"
            "@@ -1,3 +1,5 @@\n"
            " @pytest.mark.skip(reason='old')\n"
            " def test_old():\n"
            "     assert False\n"
            "+def test_new():\n"
            "+    assert True\n"
        ).encode("utf-8")
        ctx_skip_js_patch = (
            f"diff --git a/src/app.test.js b/src/app.test.js\n"
            f"index {OID_A[:7]}..{OID_B[:7]} 100644\n"
            "--- a/src/app.test.js\n"
            "+++ b/src/app.test.js\n"
            "@@ -1,2 +1,3 @@\n"
            " test.skip('old', () => {})\n"
            " test('ok', () => {})\n"
            "+test('new_case', () => {})\n"
        ).encode("utf-8")
        page_offset_js_patch = (
            f"diff --git a/src/app.test.js b/src/app.test.js\n"
            f"index {OID_A[:7]}..{OID_B[:7]} 100644\n"
            "--- a/src/app.test.js\n"
            "+++ b/src/app.test.js\n"
            "@@ -1,2 +1,3 @@\n"
            " test('ok', () => { assert.equal(1, 1); });\n"
            "+test('paginates', () => { /* clean */ assert.deepEqual(page({ offset: 2, limit: 2 }), [3, 4]); });\n"
            " test('after', () => { assert.equal(2, 2); });\n"
        ).encode("utf-8")
        jsdoc_inside_block_patch = (
            f"diff --git a/src/app.test.js b/src/app.test.js\n"
            f"index {OID_A[:7]}..{OID_B[:7]} 100644\n"
            "--- a/src/app.test.js\n"
            "+++ b/src/app.test.js\n"
            "@@ -1,3 +1,4 @@\n"
            " /**\n"
            "  * Existing suite doc.\n"
            "+ * @param a first\n"
            "  */\n"
        ).encode("utf-8")
        new_multiline_jsdoc_patch = (
            f"diff --git a/src/app.test.js b/src/app.test.js\n"
            f"index {OID_A[:7]}..{OID_B[:7]} 100644\n"
            "--- a/src/app.test.js\n"
            "+++ b/src/app.test.js\n"
            "@@ -1,2 +1,6 @@\n"
            " test('ok', () => { assert.equal(1, 1); });\n"
            "+/**\n"
            "+ * New case.\n"
            "+ */\n"
            "+test('more', () => { assert.equal(2, 2); });\n"
            " test('after', () => { assert.equal(3, 3); });\n"
        ).encode("utf-8")
        # 4c. Full JS/TS line-comment terminator sweep (8 exts x 3 keys x 6 forms x 5 terminators = 720 combos),
        #     both plain and with NEL (U+0085) inside the comment, plus per-language terminator boundaries.
        for ext_j in (".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts"):
            p_j = f"src/app.test{ext_j}"
            for key_j in ("skip", "todo", "only"):
                for form_j in (key_j, f"'{key_j}'", f'"{key_j}"', f"`{key_j}`", f"['{key_j}']", f'["{key_j}"]'):
                    for term_j in ("\n", "\r\n", "\r", "\u2028", "\u2029"):
                        self.assertTrue(
                            review_gate_diff.has_test_skip_directive(f"  {form_j} // c{term_j}: true,", path=p_j),
                            (ext_j, form_j, repr(term_j)),
                        )
                        self.assertTrue(
                            review_gate_diff.has_test_skip_directive(f"  {form_j} // part\u0085two{term_j}: true,", path=p_j),
                            ("nel_in_comment", ext_j, form_j, repr(term_j)),
                        )
        self.assertTrue(review_gate_diff.has_test_skip_directive("  skip <!-- part\u0085two\n: true,", path="src/app.test.js"))
        self.assertTrue(review_gate_diff.has_test_skip_directive("  skip\n  --> part\u0085two\n: true,", path="src/app.test.js"))
        self.assertTrue(review_gate_diff.has_test_skip_directive('  Skip // c\u0085= "pending",', path="src/FooTests.cs"))
        for cs_break in ("\n", "\r", "\u0085", "\u2028", "\u2029"):
            self.assertTrue(
                review_gate_diff.has_test_skip_directive(f"const int Marker = 1; // note{cs_break}#if false", path="src/FooTests.cs"),
                repr(cs_break),
            )
            self.assertTrue(
                review_gate_diff.has_test_skip_directive(f"const int Marker = 1; // note{cs_break}  # if false", path="src/FooTests.cs"),
                ("spaced", repr(cs_break)),
            )
        self.assertFalse(review_gate_diff.has_test_skip_directive('Assert.Equal("foo#if", s);', path="src/FooTests.cs"))
        for j_line in (
            r"  @org.junit.jupiter.api // note\u000a.Disabled",
            r"  @org.junit.jupiter.api // note\u000d.Disabled",
            r"  @org.junit.jupiter.api // note\uuuu000A.Disabled",
            r"  @org.junit.jupiter.api // note\u000D.Disabled",
            r"  @org.junit.jupiter.api // note\\\u000a.Disabled",
            r"  @org.junit.jupiter.api // note\u005c\u000a.Disabled",
            r"  @org.junit.jupiter.api // note\u005c\\u000a.Disabled",
            r"  @org.junit.jupiter.api // note\u005c\\uu000d.Disabled",
            r"  @org.junit.jupiter.api // note\u005c\\\\u000a.Disabled",
            r"  @org.junit.jupiter.api // note\u005c\u005c\u000a.Disabled",
            r"  @org.junit.jupiter.api // note\\\u005c\u000a.Disabled",
            r"  @\u0044isabled",
            r"  \u002f* unclosed",
        ):
            self.assertTrue(review_gate_diff.has_test_skip_directive(j_line, path="src/FooTest.java"), j_line)
        self.assertFalse(review_gate_diff.has_test_skip_directive(r'assertEquals("\u00e9", x);', path="src/FooTest.java"))
        self.assertFalse(review_gate_diff.has_test_skip_directive(r"  // note\\u000a.Disabled", path="src/FooTest.java"))
        self.assertFalse(review_gate_diff.has_test_skip_directive(r"  // note\u005cu000a.Disabled", path="src/FooTest.java"))
        self.assertFalse(review_gate_diff.has_test_skip_directive(r"  // note\u005c\\\u000a.Disabled", path="src/FooTest.java"))
        self.assertFalse(review_gate_diff.has_test_skip_directive(r"  // note\u005c\u005c\\u000a.Disabled", path="src/FooTest.java"))
        # Java-only: Kotlin does not translate pre-lex Unicode escapes inside comments.
        self.assertFalse(review_gate_diff.has_test_skip_directive(r"  @org.junit.jupiter.api // note\u000a.Disabled", path="src/FooTest.kt"))
        self.assertTrue(review_gate_diff.has_test_skip_directive("@org.junit.jupiter.api // part\u2028two\n.Disabled", path="src/FooTest.java"))
        self.assertTrue(review_gate_diff.has_test_skip_directive("#[ // part\u2028two\n ignore ]", path="tests/tests.rs"))
        self.assertFalse(review_gate_diff.has_test_skip_directive("assert.match('foo123', /^foo.*/)", path="src/app.test.js"))

        regex_star_slash_js_patch = (
            f"diff --git a/src/app.test.js b/src/app.test.js\n"
            f"index {OID_A[:7]}..{OID_B[:7]} 100644\n"
            "--- a/src/app.test.js\n"
            "+++ b/src/app.test.js\n"
            "@@ -1,2 +1,4 @@\n"
            " test('ok', () => { assert.equal(1, 1); });\n"
            "+test('regex', () => { assert.match('foo123', /^foo.*/); });\n"
            "+test('regex_class', () => { assert.match('ab', /* pat */ /[a/b]*/gi); });\n"
            " test('after', () => { assert.equal(3, 3); });\n"
        ).encode("utf-8")
        for label_c, path_c, patch_c, n_c in (
            ("ctx_py", "tests/test_app.py", ctx_skip_patch, 2),
            ("ctx_js", "src/app.test.js", ctx_skip_js_patch, 1),
            ("page_offset_js", "src/app.test.js", page_offset_js_patch, 1),
            ("jsdoc_inside_block", "src/app.test.js", jsdoc_inside_block_patch, 1),
            ("new_multiline_jsdoc", "src/app.test.js", new_multiline_jsdoc_patch, 4),
            ("regex_star_slash_js", "src/app.test.js", regex_star_slash_js_patch, 2),
        ):
            g_ctx = _FakeGit(
                self.repo,
                gate_raw=_make_gate_raw([(n_c, 0, "100644", "100644", "M", path_c)], patch_bytes=len(patch_c), patch_data=patch_c),
            )
            rep_ctx, runner_ctx, _ = self._run_case(g_ctx, review_when="auto")
            self.assertEqual(runner_ctx.reviewer_calls, 0, label_c)
            self.assertTrue(rep_ctx["review_skipped"], label_c)

        # 5. Removals, mode/type changes, parser anomalies (incl. duplicate headers & bad hunk counts),
        #    bare suffix paths outside tests/, fixtures, helpers/setup, uncovered langs, and configs always flag.
        del_patch = (
            f"diff --git a/tests/test_app.py b/tests/test_app.py\n"
            f"index {OID_A[:7]}..{OID_B[:7]} 100644\n"
            "--- a/tests/test_app.py\n"
            "+++ b/tests/test_app.py\n"
            "@@ -1,2 +1,3 @@\n"
            " def test_existing():\n"
            "-    assert True\n"
            "+    assert 1 == 1\n"
            "+    assert 2 == 2\n"
        ).encode("utf-8")
        path_mismatch_patch = clean_patch.replace(b"--- a/tests/test_app.py\n", b"--- a/tests/other.py\n")
        dup_old_hdr_patch = clean_patch.replace(b"--- a/tests/test_app.py\n", b"--- a/tests/other.py\n--- a/tests/test_app.py\n")
        dup_new_hdr_patch = clean_patch.replace(b"+++ b/tests/test_app.py\n", b"+++ b/tests/other.py\n+++ b/tests/test_app.py\n")
        dup_idx_hdr_patch = clean_patch.replace(
            f"index {OID_A[:7]}..{OID_B[:7]} 100644\n".encode("ascii"),
            f"index 1111111..2222222 100644\nindex {OID_A[:7]}..{OID_B[:7]} 100644\n".encode("ascii"),
        )
        bad_hunk_count_patch = clean_patch.replace(b"@@ -1,2 +1,5 @@\n", b"@@ -1,2 +1,900 @@\n")
        dup_patch = clean_patch + clean_patch
        bad_hunk_hdr_patch = clean_patch.replace(b"@@ -1,2 +1,5 @@\n", b"@@ bad hunk @@\n")
        bad_hunk_line_patch = clean_patch + b"?unexpected\n"
        bad_raws: list[tuple[str, dict[str, object]]] = [
            ("deleted_gt_0", _make_gate_raw([(2, 1, "100644", "100644", "M", "tests/test_app.py")], patch_bytes=len(del_patch), patch_data=del_patch)),
            ("mode_changed", _make_gate_raw([(len(clean_lines), 0, "100644", "100755", "M", "tests/test_app.py")], patch_data=clean_patch)),
            ("deleted_file", _make_gate_raw([(0, 2, "100644", "000000", "D", "tests/test_app.py")])),
            ("deleted_bare_suffix_outside_tests", _make_gate_raw([(0, 4, "100644", "000000", "D", "pkg/_test.py")])),
            ("replaced_bare_spec_outside_tests", _make_gate_raw([(1, 1, "100644", "100644", "M", "pkg/_spec.rb")])),
            ("edited_dot_test_outside_tests", _make_gate_raw([(1, 0, "100644", "100644", "M", "pkg/.test.js")])),
            ("type_changed", _make_gate_raw([(1, 0, "100644", "120000", "T", "tests/test_app.py")])),
            ("missing_patch_data", _make_gate_raw([(len(clean_lines), 0, "100644", "100644", "M", "tests/test_app.py")])),
            ("truncated_patch", _make_gate_raw([(len(clean_lines), 0, "100644", "100644", "M", "tests/test_app.py")], patch_bytes=len(clean_patch), patch_truncated=True, patch_data=clean_patch)),
            ("oid_mismatch", _make_gate_raw([(len(clean_lines), 0, "100644", "100644", "M", "tests/test_app.py")], patch_data=_make_additive_patch("tests/test_app.py", clean_lines, new_oid="f" * 40))),
            ("count_mismatch", _make_gate_raw([(len(clean_lines) + 1, 0, "100644", "100644", "M", "tests/test_app.py")], patch_data=clean_patch)),
            ("old_new_path_mismatch", _make_gate_raw([(len(clean_lines), 0, "100644", "100644", "M", "tests/test_app.py")], patch_data=path_mismatch_patch)),
            ("duplicate_old_path_hdr", _make_gate_raw([(len(clean_lines), 0, "100644", "100644", "M", "tests/test_app.py")], patch_data=dup_old_hdr_patch)),
            ("duplicate_new_path_hdr", _make_gate_raw([(len(clean_lines), 0, "100644", "100644", "M", "tests/test_app.py")], patch_data=dup_new_hdr_patch)),
            ("duplicate_index_hdr", _make_gate_raw([(len(clean_lines), 0, "100644", "100644", "M", "tests/test_app.py")], patch_data=dup_idx_hdr_patch)),
            ("hunk_declared_count_mismatch", _make_gate_raw([(len(clean_lines), 0, "100644", "100644", "M", "tests/test_app.py")], patch_data=bad_hunk_count_patch)),
            ("duplicate_section", _make_gate_raw([(len(clean_lines), 0, "100644", "100644", "M", "tests/test_app.py")], patch_data=dup_patch)),
            ("malformed_hunk_hdr", _make_gate_raw([(len(clean_lines), 0, "100644", "100644", "M", "tests/test_app.py")], patch_data=bad_hunk_hdr_patch)),
            ("unexpected_hunk_prefix", _make_gate_raw([(len(clean_lines), 0, "100644", "100644", "M", "tests/test_app.py")], patch_data=bad_hunk_line_patch)),
            ("fixture_dir_mod", _make_gate_raw([(len(clean_lines), 0, "100644", "100644", "M", "tests/fixtures/data.py")], patch_data=_make_additive_patch("tests/fixtures/data.py", clean_lines))),
            ("fixture_file_mod", _make_gate_raw([(len(clean_lines), 0, "100644", "100644", "M", "tests/fixtures.py")], patch_data=_make_additive_patch("tests/fixtures.py", clean_lines))),
            ("jest_fixtures_mod", _make_gate_raw([(len(clean_lines), 0, "100644", "100644", "M", "src/__tests__/__fixtures__/data.js")], patch_data=_make_additive_patch("src/__tests__/__fixtures__/data.js", clean_lines))),
            ("testdata_mod", _make_gate_raw([(len(clean_lines), 0, "100644", "100644", "M", "testdata/cases.go")], patch_data=_make_additive_patch("testdata/cases.go", clean_lines))),
            ("snapshot_mod", _make_gate_raw([(len(clean_lines), 0, "100644", "100644", "M", "__snapshots__/a.snap")], patch_data=_make_additive_patch("__snapshots__/a.snap", clean_lines))),
            ("test_json_mod", _make_gate_raw([(len(clean_lines), 0, "100644", "100644", "M", "tests/expected.json")], patch_data=_make_additive_patch("tests/expected.json", clean_lines))),
            ("helper_mod", _make_gate_raw([(len(clean_lines), 0, "100644", "100644", "M", "tests/helpers.py")], patch_data=_make_additive_patch("tests/helpers.py", clean_lines))),
            ("init_mod", _make_gate_raw([(len(clean_lines), 0, "100644", "100644", "M", "tests/__init__.py")], patch_data=_make_additive_patch("tests/__init__.py", clean_lines))),
            ("setup_tests_mod", _make_gate_raw([(len(clean_lines), 0, "100644", "100644", "M", "src/setupTests.js")], patch_data=_make_additive_patch("src/setupTests.js", clean_lines))),
            ("uncovered_ruby_mod", _make_gate_raw([(len(clean_lines), 0, "100644", "100644", "M", "tests/test_app.rb")], patch_data=_make_additive_patch("tests/test_app.rb", clean_lines))),
            ("shell_test_mod", _make_gate_raw([(len(clean_lines), 0, "100644", "100644", "M", "test.sh")], patch_data=_make_additive_patch("test.sh", clean_lines))),
            ("conftest_mod", _make_gate_raw([(len(clean_lines), 0, "100644", "100644", "M", "tests/conftest.py")], patch_data=_make_additive_patch("tests/conftest.py", clean_lines))),
        ]
        for label, g_raw in bad_raws:
            g_bad = _FakeGit(self.repo, gate_raw=g_raw)
            rep_b, runner_b, _ = self._run_case(g_bad, review_when="auto")
            self.assertEqual(runner_b.reviewer_calls, 1, label)
            self.assertIn("preexisting_test_or_fixture_edited", rep_b["review_gate"]["reasons"], label)


if __name__ == "__main__":
    unittest.main()
