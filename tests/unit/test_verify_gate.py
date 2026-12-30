"""Pure unit tests for opt-in host repair regression gate (--verify-repair-cmd)."""
from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import hashlib
import io
import json
from pathlib import Path
import shutil
import tempfile
import unittest

from sortie_kit import cli, loop, verify_gate
from sortie_kit.models import (
    REPAIR_AUTH_STOP_REASONS, REPAIR_SCOPE_SCHEMA, REVIEW_SCHEMA,
    ExecResult, LocalAdmission, Refused, RunConfig, Seat,
)

ROOT = Path(__file__).resolve().parents[2]
SCRATCH = ROOT / ".scratch" / "tests"

BASE = "0" * 40
C0 = "1" * 40
C1 = "2" * 40
OID_A = "a" * 40
OID_B = "b" * 40


def _codex_stdout(text: str) -> bytes:
    return (
        json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": text}}) + "\n"
        + json.dumps({"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 5}}) + "\n"
    ).encode("utf-8")


def _claude_review_stdout(commit: str, nonce: str, *, verdict: str, prior_id: str | None = None) -> bytes:
    findings = []
    prior = []
    reqs = [{"asked": "do work", "status": "met" if verdict == "ACCEPT" else "not_met", "where": "app.py:1"}]
    if verdict == "CHANGES":
        findings = [{
            "id": "F1", "severity": "major", "location": "app.py:1",
            "claim": "bug", "evidence": "pytest failed", "recommendation": "fix bug", "requirement": 1,
        }]
    if prior_id is not None:
        prior = [{"id": prior_id, "resolved": verdict == "ACCEPT", "reason": "fixed" if verdict == "ACCEPT" else "still broken"}]
    payload = {
        "schema": REVIEW_SCHEMA,
        "target": {"kind": "commit", "commit": commit},
        "verdict": verdict,
        "requirements": reqs,
        "runs": [{"command": "pytest", "ran": True, "exit_code": 0 if verdict == "ACCEPT" else 1, "summary": "done", "why": ""}],
        "findings": findings,
        "prior": prior,
        "examined": ["app.py"],
        "not_examined": [],
    }
    body = f"===BEGIN-SORTIE-REVIEW-{nonce}===\n{json.dumps(payload)}\n===END-SORTIE-REVIEW-{nonce}===\n"
    return (
        json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": body, "usage": {"input_tokens": 15, "output_tokens": 8}}) + "\n"
    ).encode("utf-8")


class _FakeTemp:
    def __init__(self, path: str, *, remove_ok: bool = True, interrupt_on_remove: bool = False) -> None:
        self.path = path
        self.remove_ok = remove_ok
        self.interrupt_on_remove = interrupt_on_remove
        self.removed = False
        self.closed = False
        self.why: str | None = None if remove_ok else "simulated remove failure"
        self.remove_seconds: list[float] = []

    def unreplaced(self) -> None:
        pass

    def close(self) -> None:
        self.closed = True

    def remove(self, seconds: float = 30.0, *, clock=None) -> bool:
        self.remove_seconds.append(seconds)
        if self.interrupt_on_remove:
            raise KeyboardInterrupt
        self.removed = self.remove_ok
        return self.remove_ok


class _FakeGit:
    def __init__(
        self,
        repo: Path,
        *,
        make_temp_error_on_call: int | None = None,
        remove_ok_seq: list[bool] | None = None,
        interrupt_remove_on_call: int | None = None,
        after_check_error_on_status_call: int | None = None,
        after_check_interrupt_on_status_call: int | None = None,
    ) -> None:
        self.repo = repo
        self.cur_head = BASE
        self.cur_status: list[str] = []
        self.cur_branch = "main"
        self.common = repo / ".git"
        self.common.mkdir(exist_ok=True)
        self.temp_calls = 0
        self.status_calls = 0
        self.temps: list[_FakeTemp] = []
        self.restore_calls: list[str] = []
        self.make_temp_error_on_call = make_temp_error_on_call
        self.remove_ok_seq = list(remove_ok_seq or [])
        self.interrupt_remove_on_call = interrupt_remove_on_call
        self.after_check_error_on_status_call = after_check_error_on_status_call
        self.after_check_interrupt_on_status_call = after_check_interrupt_on_status_call
        self.tree_files: dict[str, list[tuple[str, str, int | None, tuple[str, ...]]]] = {}
        self.blobs: dict[str, bytes] = {OID_A: b"print(1)\n", OID_B: b"print(2)\n"}

    def head(self, repo: Path, *, timeout: float = 30.0) -> str:
        return self.cur_head

    def resolve_commit(self, repo: Path, ref: str, *, timeout: float = 30.0) -> str:
        return BASE

    def is_ancestor(self, repo: Path, ancestor: str, descendant: str, *, timeout: float = 30.0) -> bool:
        return True

    def check_export_bounds(self, repo: Path, commit: str, *, timeout: float = 15.0, label: str = "baseline commit") -> tuple[int, int]:
        return (1, 10)

    def list_tree(self, repo: Path, commit: str, *, timeout: float = 15.0, label: str = "commit"):
        return list(self.tree_files.get(commit, [("100644", OID_A, 9, ("app.py",))]))

    def ls_files_index(self, repo: Path, *, timeout: float = 15.0):
        return [("H", "100644", OID_A, 0, "app.py")]

    def read_blob(self, repo: Path, oid: str, *, timeout: float = 15.0, max_bytes: int = 8 * 1024 * 1024) -> bytes:
        return self.blobs.get(oid, b"print(1)\n")

    def common_dir(self, repo: Path) -> Path:
        return self.common

    def toplevel(self, repo: Path, *, timeout: float = 10.0) -> Path:
        return self.repo

    def status(self, repo: Path, *, timeout: float = 30.0) -> list[str]:
        self.status_calls += 1
        if self.after_check_interrupt_on_status_call == self.status_calls:
            raise KeyboardInterrupt
        if self.after_check_error_on_status_call == self.status_calls:
            raise Refused("simulated git status failure")
        return list(self.cur_status)

    def diff_numstat(self, repo: Path, base: str, candidate: str) -> dict[str, int]:
        return {"files_touched": 1, "lines_added": 2, "lines_deleted": 1}

    def diff_name_status(self, repo: Path, base: str, candidate: str, *, timeout: float = 30.0) -> list[tuple[str, str]]:
        return [("M", "other.py")]

    def branch_and_commits(self, repo: Path, base: str, candidate: str, *, timeout: float = 5.0):
        return (self.cur_branch, [(candidate, "work")])

    def branch_name(self, repo: Path, *, timeout: float = 10.0) -> str:
        return self.cur_branch

    def restore_commit(self, repo: Path, commit: str, *, expected_branch: str, expected_head: str | None = None, timeout: float = 30.0) -> str:
        self.restore_calls.append(commit)
        self.cur_head = commit
        return commit

    def init_throwaway_repos(self, handle, *, timeout: float = 5.0) -> bool:
        return True

    def make_temp(self, repo: Path) -> _FakeTemp:
        self.temp_calls += 1
        if self.make_temp_error_on_call == self.temp_calls:
            raise Refused("simulated make_temp failure")
        td = Path(tempfile.mkdtemp(dir=SCRATCH))
        rem_ok = self.remove_ok_seq.pop(0) if self.remove_ok_seq else True
        ft = _FakeTemp(str(td), remove_ok=rem_ok, interrupt_on_remove=(self.interrupt_remove_on_call == self.temp_calls))
        self.temps.append(ft)
        return ft

    def stage_review(self, handle, **kwargs) -> dict[str, object]:
        p = Path(handle.path)
        (p / "candidate").mkdir(exist_ok=True)
        (p / "tmp").mkdir(exist_ok=True)
        (p / "REVIEW.md").write_text(kwargs["review_md_text"], encoding="utf-8")
        return {"path": handle.path, "candidate_path": str(p / "candidate"), "tmp_path": str(p / "tmp"), "skipped": 0, "diff_stats": {"files_touched": 1, "lines_added": 2, "lines_deleted": 1}}

    def export_candidate(self, handle, *, repo: Path, commit: str, seconds: float = 60.0) -> dict[str, object]:
        p = Path(handle.path)
        (p / "candidate").mkdir(exist_ok=True)
        (p / "tmp").mkdir(exist_ok=True)
        return {"path": handle.path, "candidate_path": str(p / "candidate"), "tmp_path": str(p / "tmp"), "skipped": 0}


class _ScriptedRunner:
    def __init__(
        self,
        git: _FakeGit,
        *,
        verdicts: list[str],
        verify_handlers: list[object] | None = None,
        setup_handlers: list[object] | None = None,
    ) -> None:
        self.git = git
        self.verdicts = list(verdicts)
        self.verify_handlers = list(verify_handlers or [])
        self.setup_handlers = list(setup_handlers or [])
        self.builder_round = 0
        self.review_round = 0
        self.verify_calls: list[dict[str, object]] = []
        self.setup_calls: list[dict[str, object]] = []
        self.all_cmds: list[list[str]] = []

    def run(self, argv, *, cwd, timeout_seconds, env=None) -> ExecResult:
        self.all_cmds.append(list(argv))
        if argv[0].endswith("codex"):
            self.git.cur_head = C0 if self.builder_round == 0 else C1
            self.builder_round += 1
            return ExecResult(exit_code=0, timed_out=False, elapsed_seconds=0.5, stdout=_codex_stdout("built"), stderr=b"")
        if argv[0].endswith("claude"):
            verdict = self.verdicts[self.review_round]
            prior_id = "F1" if self.review_round > 0 else None
            self.review_round += 1
            review_md = (Path(cwd) / "REVIEW.md").read_text(encoding="utf-8")
            nonce = review_md.split("===BEGIN-SORTIE-REVIEW-", 1)[1].split("===", 1)[0]
            return ExecResult(
                exit_code=0, timed_out=False, elapsed_seconds=0.4,
                stdout=_claude_review_stdout(self.git.cur_head, nonce, verdict=verdict, prior_id=prior_id), stderr=b"",
            )
        if argv[:2] == ["/bin/sh", "-c"]:
            cmd_str = argv[2]
            if cmd_str.startswith("SETUP"):
                self.setup_calls.append({"cmd": cmd_str, "cwd": str(cwd), "env": dict(env or {}), "timeout": timeout_seconds})
                handler = self.setup_handlers.pop(0) if self.setup_handlers else ExecResult(0, False, 0.1, b"setup ok\n", b"")
                return handler(self.git, cwd, timeout_seconds) if callable(handler) else handler
            self.verify_calls.append({"cmd": cmd_str, "cwd": str(cwd), "env": dict(env or {}), "timeout": timeout_seconds})
            handler = self.verify_handlers.pop(0) if self.verify_handlers else ExecResult(0, False, 0.2, b"ok\n", b"")
            return handler(self.git, cwd, timeout_seconds) if callable(handler) else handler
        raise AssertionError(f"unexpected command: {argv}")


class VerifyGateTests(unittest.TestCase):
    def setUp(self) -> None:
        SCRATCH.mkdir(parents=True, exist_ok=True)
        self.root = Path(tempfile.mkdtemp(dir=SCRATCH))
        self.repo = self.root / "repo"
        self.repo.mkdir()
        (self.repo / "app.py").write_text("print(1)\n", encoding="utf-8")
        self.direction = self.root / "direction.md"
        self.direction.write_bytes(b"Repair bug without regressing tests.\n")
        self.builder = Seat(
            role="builder", agent="codex", model="gpt-6.1-sol", family="gpt", mode="builder",
            executable="/usr/bin/codex", argv_template=("exec", "--json", "{prompt}"), output_form="codex-jsonl",
        )
        self.reviewer = Seat(
            role="reviewer", agent="claude", model="claude-sonnet-5-5", family="claude", mode="review-run",
            executable="/usr/bin/claude", argv_template=("--print", "{prompt}"), output_form="claude-stream",
        )
        self._seq = 0

    def tearDown(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)

    def _cfg(self, **overrides) -> RunConfig:
        self._seq += 1
        base = dict(
            repo=self.repo, direction_path=self.direction, builder=self.builder, reviewer=self.reviewer,
            out_dir=self.root / f"out_{self._seq}", max_repairs=2,
        )
        base.update(overrides)
        return RunConfig(**base)

    def test_validation_refusals_cli_and_loop(self) -> None:
        self.assertIn("repair_gate_regressed", REPAIR_AUTH_STOP_REASONS)
        self.assertIn("repair_gate_unverified", REPAIR_AUTH_STOP_REASONS)
        probe_called = [False]
        which = lambda name: f"/usr/bin/{name}" if name in ("codex", "claude") else None

        def _probe(seat, **_kw):
            probe_called[0] = True
            return seat

        bad_cases = [
            ["run", str(self.repo), str(self.direction), "--builder", "codex:gpt-6.1-sol", "--verify-repair-cmd", ""],
            ["run", str(self.repo), str(self.direction), "--builder", "codex:gpt-6.1-sol", "--verify-repair-cmd", "   "],
            ["run", str(self.repo), str(self.direction), "--builder", "codex:gpt-6.1-sol", "--verify-repair-cmd", "pytest `id`"],
            ["run", str(self.repo), str(self.direction), "--builder", "codex:gpt-6.1-sol", "--verify-timeout", "2m"],
            ["run", str(self.repo), str(self.direction), "--builder", "codex:gpt-6.1-sol", "--max-repairs", "0", "--verify-repair-cmd", "pytest"],
            ["run", str(self.repo), str(self.direction), "--builder", "codex:gpt-6.1-sol", "--review-existing", BASE, "--verify-repair-cmd", "pytest"],
            ["run", str(self.repo), str(self.direction), "--builder", "codex:gpt-6.1-sol", "--verify-repair-cmd", "pytest", "--verify-timeout", "0s"],
        ]
        for argv in bad_cases:
            err = io.StringIO()
            with redirect_stderr(err):
                rc = cli.main(argv, which=which, sandbox_check=_probe)
            self.assertEqual(rc, 2, (argv, err.getvalue()))
            self.assertFalse(probe_called[0], argv)

        # Direct loop.run_loop catches verify_timeout_seconds without verify_repair_cmd (N5) and max_repairs=0.
        with self.assertRaises(Refused):
            loop.run_loop(self._cfg(verify_timeout_seconds=60), git_ops=_FakeGit(self.repo))
        with self.assertRaises(Refused):
            loop.run_loop(self._cfg(verify_repair_cmd="pytest", max_repairs=0), git_ops=_FakeGit(self.repo))

    def test_test_cmd_never_executed_and_round0_accept_skips_verify(self) -> None:
        git = _FakeGit(self.repo)
        runner = _ScriptedRunner(git, verdicts=["ACCEPT"])
        rep = loop.run_loop(
            self._cfg(test_cmd="MY_TEST_CMD", verify_repair_cmd="VERIFY_CMD"),
            runner=runner, git_ops=git, admission=LocalAdmission(stream=io.StringIO()), progress=io.StringIO(),
        )
        self.assertTrue(rep["accepted"])
        self.assertEqual(runner.verify_calls, [])
        self.assertFalse(any("MY_TEST_CMD" in " ".join(c) for c in runner.all_cmds))

    def test_c0_pass_c1_pass_and_c0_pass_c1_regress_restores_c0(self) -> None:
        # 1. C0 passes, C1 passes -> accepted, logs saved mode 0600.
        git_ok = _FakeGit(self.repo)
        runner_ok = _ScriptedRunner(
            git_ok, verdicts=["CHANGES", "ACCEPT"],
            verify_handlers=[ExecResult(0, False, 0.2, b"base ok\n", b""), ExecResult(0, False, 0.3, b"rep ok\n", b"")],
        )
        out_ok = self.root / "out_pass"
        rep_ok = loop.run_loop(
            self._cfg(out_dir=out_ok, verify_repair_cmd="VERIFY_PASS", test_cmd="NEVER_RUN_TEST_CMD"),
            runner=runner_ok, git_ops=git_ok, admission=LocalAdmission(stream=io.StringIO()), progress=io.StringIO(),
        )
        self.assertTrue(rep_ok["accepted"])
        self.assertEqual(len(runner_ok.verify_calls), 2)
        self.assertFalse(any("NEVER_RUN_TEST_CMD" in " ".join(c) for c in runner_ok.all_cmds))
        self.assertEqual(rep_ok["rounds"][0]["verify_gate"]["outcome"], "baseline_passed")
        self.assertEqual(rep_ok["rounds"][1]["verify_gate"]["outcome"], "passed")
        self.assertTrue((out_ok / "round-0-verify.stdout.log").is_file())
        self.assertTrue((out_ok / "round-1-verify.stdout.log").is_file())

        # 2. C0 passes, C1 fails -> vetoed (repair_gate_regressed) and C0 restored cleanly!
        git_reg = _FakeGit(self.repo)
        runner_reg = _ScriptedRunner(
            git_reg, verdicts=["CHANGES", "ACCEPT"],
            verify_handlers=[ExecResult(0, False, 0.2, b"base ok\n", b""), ExecResult(1, False, 0.4, b"", b"FAILED test_foo\n")],
        )
        out_reg = self.root / "out_reg"
        rep_reg = loop.run_loop(
            self._cfg(out_dir=out_reg, verify_repair_cmd="VERIFY_REG"),
            runner=runner_reg, git_ops=git_reg, admission=LocalAdmission(stream=io.StringIO()), progress=io.StringIO(),
        )
        self.assertFalse(rep_reg["accepted"])
        self.assertEqual(rep_reg["stop_reason"], "repair_gate_regressed")
        self.assertEqual(rep_reg["rounds"][1]["accept_refused_reason"], "repair_gate_regressed")
        self.assertTrue(rep_reg["preserved_initial_commit"])
        self.assertEqual(rep_reg["final_commit"], C0)
        self.assertEqual(rep_reg["unaccepted_commit"], C1)
        self.assertEqual(git_reg.restore_calls, [C0])
        md = (out_reg / "report.md").read_text(encoding="utf-8")
        self.assertIn("NOT ACCEPTED (repair_gate_regressed)", md)
        self.assertIn("Verify gate (repair): `regressed`", md)

    def test_baseline_failing_and_baseline_timeout_continue_without_veto(self) -> None:
        # 1. C0 already failing -> C1 failing does NOT veto ACCEPT.
        git_red = _FakeGit(self.repo)
        runner_red = _ScriptedRunner(
            git_red, verdicts=["CHANGES", "ACCEPT"],
            verify_handlers=[ExecResult(1, False, 0.2, b"", b"red\n"), ExecResult(1, False, 0.2, b"", b"still red\n")],
        )
        rep_red = loop.run_loop(
            self._cfg(verify_repair_cmd="VERIFY_RED"),
            runner=runner_red, git_ops=git_red, admission=LocalAdmission(stream=io.StringIO()), progress=io.StringIO(),
        )
        self.assertTrue(rep_red["accepted"])
        self.assertEqual(rep_red["rounds"][0]["verify_gate"]["outcome"], "baseline_failed")
        self.assertEqual(rep_red["rounds"][1]["verify_gate"]["outcome"], "baseline_already_failing")
        self.assertFalse(rep_red["rounds"][1]["verify_gate"]["baseline_ok"])
        self.assertFalse(rep_red["rounds"][1]["verify_gate"]["repair_ok"])

        # 2. C0 times out cleanly -> baseline_ok=False, continues to repair, C1 passes -> ACCEPT (M1).
        git_to = _FakeGit(self.repo)
        runner_to = _ScriptedRunner(
            git_to, verdicts=["CHANGES", "ACCEPT"],
            verify_handlers=[ExecResult(None, True, 5.0, b"", b"timeout\n"), ExecResult(0, False, 0.3, b"fixed\n", b"")],
        )
        rep_to = loop.run_loop(
            self._cfg(verify_repair_cmd="VERIFY_TO"),
            runner=runner_to, git_ops=git_to, admission=LocalAdmission(stream=io.StringIO()), progress=io.StringIO(),
        )
        self.assertTrue(rep_to["accepted"])
        self.assertEqual(rep_to["rounds"][0]["verify_gate"]["outcome"], "baseline_timeout")
        self.assertEqual(rep_to["rounds"][1]["verify_gate"]["outcome"], "passed")

        # 3. C0 failing followed by C1 clean timeout still vetoes ACCEPT (repair_gate_unverified) and restores C0 (m1/m4).
        git_ft = _FakeGit(self.repo)
        runner_ft = _ScriptedRunner(
            git_ft, verdicts=["CHANGES", "ACCEPT"],
            verify_handlers=[ExecResult(1, False, 0.2, b"", b"red\n"), ExecResult(None, True, 5.0, b"", b"hung\n")],
        )
        rep_ft = loop.run_loop(
            self._cfg(verify_repair_cmd="VERIFY_FT"),
            runner=runner_ft, git_ops=git_ft, admission=LocalAdmission(stream=io.StringIO()), progress=io.StringIO(),
        )
        self.assertFalse(rep_ft["accepted"])
        self.assertEqual(rep_ft["stop_reason"], "repair_gate_unverified")
        self.assertEqual(rep_ft["rounds"][1]["verify_gate"]["outcome"], "timed_out")
        self.assertTrue(rep_ft["preserved_initial_commit"])
        self.assertEqual(rep_ft["final_commit"], C0)

    def test_c1_clean_timeout_clean_setup_fail_and_make_temp_fail_restore_c0(self) -> None:
        # 1. C1 clean timeout near deadline still leaves headroom and restores C0 (B5/N2).
        now = [100.0]

        def _clock() -> float:
            return now[0]

        def _c1_timeout_handler(_git, _cwd, timeout_s):
            # Verify budget respected 35s reserve (total 100s -> <= 65s).
            self.assertLessEqual(timeout_s, 65.0)
            now[0] += 60.0
            return ExecResult(None, True, 60.0, b"", b"hung\n", cleanup_confirmed=True)

        git_t = _FakeGit(self.repo)
        runner_t = _ScriptedRunner(
            git_t, verdicts=["CHANGES", "ACCEPT"],
            verify_handlers=[ExecResult(0, False, 0.2, b"ok\n", b""), _c1_timeout_handler],
        )
        rep_t = loop.run_loop(
            self._cfg(duration_seconds=100, verify_repair_cmd="VERIFY_HANG"),
            runner=runner_t, git_ops=git_t, clock=_clock,
            admission=LocalAdmission(stream=io.StringIO()), progress=io.StringIO(),
        )
        self.assertFalse(rep_t["accepted"])
        self.assertEqual(rep_t["stop_reason"], "repair_gate_unverified")
        self.assertEqual(rep_t["rounds"][1]["verify_gate"]["outcome"], "timed_out")
        self.assertTrue(rep_t["preserved_initial_commit"])
        self.assertEqual(rep_t["final_commit"], C0)

        # 2. Clean setup_cmd failure on C1 restores C0 cleanly (N1).
        git_s = _FakeGit(self.repo)
        runner_s = _ScriptedRunner(
            git_s, verdicts=["CHANGES", "ACCEPT"],
            setup_handlers=[
                ExecResult(0, False, 0.1, b"ok\n", b""),  # r0 review setup
                ExecResult(0, False, 0.1, b"ok\n", b""),  # r0 verify setup
                ExecResult(0, False, 0.1, b"ok\n", b""),  # r1 review setup
                ExecResult(2, False, 0.1, b"", b"setup failed\n", cleanup_confirmed=True),  # r1 verify setup
            ],
            verify_handlers=[ExecResult(0, False, 0.2, b"ok\n", b"")],
        )
        rep_s = loop.run_loop(
            self._cfg(setup_cmd="SETUP_CMD", verify_repair_cmd="VERIFY_CMD"),
            runner=runner_s, git_ops=git_s, admission=LocalAdmission(stream=io.StringIO()), progress=io.StringIO(),
        )
        self.assertFalse(rep_s["accepted"])
        self.assertEqual(rep_s["stop_reason"], "repair_gate_unverified")
        self.assertIsNone(rep_s["host_error"])
        self.assertTrue(rep_s["preserved_initial_commit"])
        self.assertEqual(rep_s["final_commit"], C0)

        # 3. make_temp failure on C1 (4th temp call: r0 rev, r0 verify, r1 rev, r1 verify) restores C0 cleanly (N1/m4).
        git_mt = _FakeGit(self.repo, make_temp_error_on_call=4)
        runner_mt = _ScriptedRunner(
            git_mt, verdicts=["CHANGES", "ACCEPT"],
            verify_handlers=[ExecResult(0, False, 0.2, b"ok\n", b"")],
        )
        rep_mt = loop.run_loop(
            self._cfg(verify_repair_cmd="VERIFY_CMD"),
            runner=runner_mt, git_ops=git_mt, admission=LocalAdmission(stream=io.StringIO()), progress=io.StringIO(),
        )
        self.assertFalse(rep_mt["accepted"])
        self.assertEqual(rep_mt["stop_reason"], "repair_gate_unverified")
        self.assertIsNone(rep_mt["host_error"])
        self.assertFalse(rep_mt["rounds"][1]["verify_gate"]["scratch_created"])
        self.assertTrue(rep_mt["preserved_initial_commit"])
        self.assertEqual(rep_mt["final_commit"], C0)

    def test_unconfirmed_cleanup_unremoved_scratch_mutation_aftercheck_fail_veto_restore(self) -> None:
        # 1. Unconfirmed cleanup on C1 vetoes restore and leaves scratch closed/unremoved.
        git_uc = _FakeGit(self.repo)
        runner_uc = _ScriptedRunner(
            git_uc, verdicts=["CHANGES", "ACCEPT"],
            verify_handlers=[ExecResult(0, False, 0.2, b"ok\n", b""), ExecResult(1, False, 0.2, b"", b"err", cleanup_confirmed=False)],
        )
        rep_uc = loop.run_loop(
            self._cfg(verify_repair_cmd="VERIFY_UC"),
            runner=runner_uc, git_ops=git_uc, admission=LocalAdmission(stream=io.StringIO()), progress=io.StringIO(),
        )
        self.assertEqual(rep_uc["stop_reason"], "repair_gate_unverified")
        self.assertFalse(rep_uc["preserved_initial_commit"])
        self.assertEqual(git_uc.restore_calls, [])
        self.assertTrue(git_uc.temps[-1].closed)
        self.assertFalse(git_uc.temps[-1].removed)

        # 2. Failed scratch removal on C1 vetoes restore.
        git_sr = _FakeGit(self.repo, remove_ok_seq=[True, True, True, False])
        runner_sr = _ScriptedRunner(
            git_sr, verdicts=["CHANGES", "ACCEPT"],
            verify_handlers=[ExecResult(0, False, 0.2, b"ok\n", b""), ExecResult(0, False, 0.2, b"ok\n", b"")],
        )
        rep_sr = loop.run_loop(
            self._cfg(verify_repair_cmd="VERIFY_SR"),
            runner=runner_sr, git_ops=git_sr, admission=LocalAdmission(stream=io.StringIO()), progress=io.StringIO(),
        )
        self.assertEqual(rep_sr["stop_reason"], "repair_gate_unverified")
        self.assertFalse(rep_sr["preserved_initial_commit"])

        # 3. Setup mutates live repo on C1 -> detected (snapshot taken before setup!) and vetoes restore (B3).
        def _mutating_setup(g, _cwd, _to):
            g.cur_status = [" M app.py"]
            return ExecResult(0, False, 0.1, b"ok\n", b"")

        git_sm = _FakeGit(self.repo)
        runner_sm = _ScriptedRunner(
            git_sm, verdicts=["CHANGES", "ACCEPT"],
            setup_handlers=[
                ExecResult(0, False, 0.1, b"ok\n", b""),
                ExecResult(0, False, 0.1, b"ok\n", b""),
                ExecResult(0, False, 0.1, b"ok\n", b""),
                _mutating_setup,
            ],
            verify_handlers=[ExecResult(0, False, 0.2, b"ok\n", b""), ExecResult(0, False, 0.2, b"ok\n", b"")],
        )
        rep_sm = loop.run_loop(
            self._cfg(setup_cmd="SETUP_MUT", verify_repair_cmd="VERIFY_MUT"),
            runner=runner_sm, git_ops=git_sm, admission=LocalAdmission(stream=io.StringIO()), progress=io.StringIO(),
        )
        self.assertEqual(rep_sm["stop_reason"], "repo_mutated")
        self.assertFalse(rep_sm["preserved_initial_commit"])
        self.assertTrue(rep_sm["rounds"][1]["verify_gate"]["mutated_live_repo"])

        # 4. Git failure during after-check on C1 -> mutation_checked=False -> vetoes restore (B3).
        # Count status calls on clean 2-round flow first to target C1 verify after-check accurately.
        git_probe = _FakeGit(self.repo)
        loop.run_loop(
            self._cfg(verify_repair_cmd="VERIFY_CNT"),
            runner=_ScriptedRunner(git_probe, verdicts=["CHANGES", "ACCEPT"], verify_handlers=[ExecResult(0, False, 0.1, b"", b""), ExecResult(0, False, 0.1, b"", b"")]),
            git_ops=git_probe, admission=LocalAdmission(stream=io.StringIO()), progress=io.StringIO(),
        )
        c1_after_status_call = git_probe.status_calls  # final status call in clean 2-round flow is C1 verify after-check!
        git_af = _FakeGit(self.repo, after_check_error_on_status_call=c1_after_status_call)
        runner_af = _ScriptedRunner(
            git_af, verdicts=["CHANGES", "ACCEPT"],
            verify_handlers=[ExecResult(0, False, 0.2, b"ok\n", b""), ExecResult(0, False, 0.2, b"ok\n", b"")],
        )
        rep_af = loop.run_loop(
            self._cfg(verify_repair_cmd="VERIFY_AF"),
            runner=runner_af, git_ops=git_af, admission=LocalAdmission(stream=io.StringIO()), progress=io.StringIO(),
        )
        self.assertEqual(rep_af["stop_reason"], "repair_gate_unverified")
        self.assertFalse(rep_af["rounds"][1]["verify_gate"]["mutation_checked"])
        self.assertFalse(rep_af["preserved_initial_commit"])

    def test_exit_126_127_and_pipe_not_drained_fail_closed(self) -> None:
        # Exit 127 on C0 fails closed as repair_gate_unverified with actionable hint (N6/m2).
        git_127 = _FakeGit(self.repo)
        runner_127 = _ScriptedRunner(git_127, verdicts=["CHANGES"], verify_handlers=[ExecResult(127, False, 0.1, b"", b"not found\n")])
        rep_127 = loop.run_loop(
            self._cfg(verify_repair_cmd="typo_pytest"),
            runner=runner_127, git_ops=git_127, admission=LocalAdmission(stream=io.StringIO()), progress=io.StringIO(),
        )
        self.assertFalse(rep_127["accepted"])
        self.assertEqual(rep_127["stop_reason"], "repair_gate_unverified")
        self.assertIn("--setup-cmd", rep_127["rounds"][0]["verify_gate"]["error"])

        # pipe_drained=False with exit 0 fails closed as repair_gate_unverified (m3).
        git_pd = _FakeGit(self.repo)
        runner_pd = _ScriptedRunner(
            git_pd, verdicts=["CHANGES", "ACCEPT"],
            verify_handlers=[ExecResult(0, False, 0.1, b"ok\n", b""), ExecResult(0, False, 0.1, b"ok\n", b"", pipe_drained=False)],
        )
        rep_pd = loop.run_loop(
            self._cfg(verify_repair_cmd="VERIFY_PD"),
            runner=runner_pd, git_ops=git_pd, admission=LocalAdmission(stream=io.StringIO()), progress=io.StringIO(),
        )
        self.assertFalse(rep_pd["accepted"])
        self.assertEqual(rep_pd["stop_reason"], "repair_gate_unverified")
        self.assertIn("pipe did not drain", rep_pd["rounds"][1]["verify_gate"]["error"])

    def test_interrupts_at_all_stages_preserve_evidence_and_veto_restore(self) -> None:
        def _raise_kb(_g, _c, _t):
            raise KeyboardInterrupt

        # 1. Interrupt during C1 verify command (B4).
        git_ic = _FakeGit(self.repo)
        out_ic = self.root / "out_ic"
        runner_ic = _ScriptedRunner(
            git_ic, verdicts=["CHANGES", "ACCEPT"],
            verify_handlers=[ExecResult(0, False, 0.1, b"ok\n", b""), _raise_kb],
        )
        with self.assertRaises(KeyboardInterrupt):
            loop.run_loop(
                self._cfg(out_dir=out_ic, verify_repair_cmd="VERIFY_IC"),
                runner=runner_ic, git_ops=git_ic, admission=LocalAdmission(stream=io.StringIO()), progress=io.StringIO(),
            )
        rep_ic = json.loads((out_ic / "report.json").read_text(encoding="utf-8"))
        self.assertTrue(rep_ic["rounds"][1]["verify_gate"]["interrupted"])
        self.assertEqual(rep_ic["rounds"][1]["accept_refused_reason"], "interrupted")
        self.assertFalse(rep_ic["preserved_initial_commit"])
        self.assertTrue(git_ic.temps[-1].closed)
        self.assertFalse(git_ic.temps[-1].removed)

        # 2. Interrupt during C1 verify setup_cmd.
        git_is = _FakeGit(self.repo)
        out_is = self.root / "out_is"
        runner_is = _ScriptedRunner(
            git_is, verdicts=["CHANGES", "ACCEPT"],
            setup_handlers=[
                ExecResult(0, False, 0.1, b"", b""),
                ExecResult(0, False, 0.1, b"", b""),
                ExecResult(0, False, 0.1, b"", b""),
                _raise_kb,
            ],
            verify_handlers=[ExecResult(0, False, 0.1, b"ok\n", b"")],
        )
        with self.assertRaises(KeyboardInterrupt):
            loop.run_loop(
                self._cfg(out_dir=out_is, setup_cmd="SETUP_IS", verify_repair_cmd="VERIFY_IS"),
                runner=runner_is, git_ops=git_is, admission=LocalAdmission(stream=io.StringIO()), progress=io.StringIO(),
            )
        rep_is = json.loads((out_is / "report.json").read_text(encoding="utf-8"))
        self.assertTrue(rep_is["rounds"][1]["verify_gate"]["interrupted"])
        self.assertFalse(rep_is["preserved_initial_commit"])

        # 3. Interrupt during C1 scratch removal.
        git_ir = _FakeGit(self.repo, interrupt_remove_on_call=4)
        out_ir = self.root / "out_ir"
        runner_ir = _ScriptedRunner(
            git_ir, verdicts=["CHANGES", "ACCEPT"],
            verify_handlers=[ExecResult(0, False, 0.1, b"ok\n", b""), ExecResult(0, False, 0.1, b"ok\n", b"")],
        )
        with self.assertRaises(KeyboardInterrupt):
            loop.run_loop(
                self._cfg(out_dir=out_ir, verify_repair_cmd="VERIFY_IR"),
                runner=runner_ir, git_ops=git_ir, admission=LocalAdmission(stream=io.StringIO()), progress=io.StringIO(),
            )
        rep_ir = json.loads((out_ir / "report.json").read_text(encoding="utf-8"))
        self.assertTrue(rep_ir["rounds"][1]["verify_gate"]["interrupted"])
        self.assertFalse(rep_ir["rounds"][1]["verify_gate"]["scratch_removed"])
        self.assertFalse(rep_ir["preserved_initial_commit"])

        # 4. Interrupt during C1 after-check (m4): marks interrupted, keeps accept_refused_reason, vetoes restore.
        git_cnt = _FakeGit(self.repo)
        loop.run_loop(
            self._cfg(verify_repair_cmd="VERIFY_CNT2"),
            runner=_ScriptedRunner(git_cnt, verdicts=["CHANGES", "ACCEPT"], verify_handlers=[ExecResult(0, False, 0.1, b"", b""), ExecResult(0, False, 0.1, b"", b"")]),
            git_ops=git_cnt, admission=LocalAdmission(stream=io.StringIO()), progress=io.StringIO(),
        )
        git_ia = _FakeGit(self.repo, after_check_interrupt_on_status_call=git_cnt.status_calls)
        out_ia = self.root / "out_ia"
        runner_ia = _ScriptedRunner(
            git_ia, verdicts=["CHANGES", "ACCEPT"],
            verify_handlers=[ExecResult(0, False, 0.1, b"ok\n", b""), ExecResult(0, False, 0.1, b"ok\n", b"")],
        )
        with self.assertRaises(KeyboardInterrupt):
            loop.run_loop(
                self._cfg(out_dir=out_ia, verify_repair_cmd="VERIFY_IA"),
                runner=runner_ia, git_ops=git_ia, admission=LocalAdmission(stream=io.StringIO()), progress=io.StringIO(),
            )
        rep_ia = json.loads((out_ia / "report.json").read_text(encoding="utf-8"))
        self.assertTrue(rep_ia["rounds"][1]["verify_gate"]["interrupted"])
        self.assertEqual(rep_ia["rounds"][1]["accept_refused_reason"], "interrupted")
        self.assertFalse(rep_ia["rounds"][1]["verify_gate"]["mutation_checked"])
        self.assertFalse(rep_ia["preserved_initial_commit"])

    def test_reviewer_reads_setup_disclosure_and_post_verify_protected_check(self) -> None:
        ro_reviewer = Seat(
            role="reviewer", agent="claude", model="claude-sonnet-5-5", family="claude", mode="review-read",
            executable="/usr/bin/claude", argv_template=("--print", "{prompt}"), output_form="claude-stream",
        )
        # B2: --reviewer-reads + --setup-cmd + --verify-repair-cmd discloses, records, AND runs setup_cmd in the verify gate!
        buf_on = io.StringIO()
        adm_on = LocalAdmission(stream=buf_on).authorize(
            self._cfg(reviewer=ro_reviewer, setup_cmd="SETUP_RO", verify_repair_cmd="VERIFY_RO")
        )
        self.assertIn("for --verify-repair-cmd only", buf_on.getvalue())
        self.assertEqual(adm_on["setup_cmd"], "SETUP_RO")
        self.assertEqual(adm_on["verify_repair_cmd"], "VERIFY_RO")

        git_ro = _FakeGit(self.repo)
        runner_ro = _ScriptedRunner(
            git_ro, verdicts=["CHANGES", "ACCEPT"],
            setup_handlers=[ExecResult(0, False, 0.1, b"ok\n", b""), ExecResult(0, False, 0.1, b"ok\n", b"")],
            verify_handlers=[ExecResult(0, False, 0.1, b"ok\n", b""), ExecResult(0, False, 0.1, b"ok\n", b"")],
        )
        rep_ro = loop.run_loop(
            self._cfg(reviewer=ro_reviewer, setup_cmd="SETUP_RO", verify_repair_cmd="VERIFY_RO"),
            runner=runner_ro, git_ops=git_ro, admission=LocalAdmission(stream=io.StringIO()), progress=io.StringIO(),
        )
        self.assertTrue(rep_ro["accepted"])
        # Read-only review skips setup_cmd, so the 2 setup calls came strictly from baseline + repair verify gate!
        self.assertEqual(len(runner_ro.setup_calls), 2)
        self.assertEqual(len(runner_ro.verify_calls), 2)

        # Without --verify-repair-cmd, existing read-only wording stays unchanged.
        buf_off = io.StringIO()
        adm_off = LocalAdmission(stream=buf_off).authorize(self._cfg(reviewer=ro_reviewer, setup_cmd="SETUP_RO"))
        self.assertIn("(ignored in read-only review)", buf_off.getvalue())
        self.assertNotIn("setup_cmd", adm_off)

        # M2 + N4: With --repair-scope, post_verify_accept runs unconditionally and catches live protected-file edit!
        scope_path = self.root / "scope.json"
        scope_data = {
            "schema": REPAIR_SCOPE_SCHEMA,
            "direction_sha256": hashlib.sha256(self.direction.read_bytes()).hexdigest(),
            "base_commit": BASE,
            "protected_behaviors": ["keep app.py intact"],
            "protected_paths": ["app.py"],
        }
        scope_path.write_text(json.dumps(scope_data), encoding="utf-8")

        def _edit_protected_on_disk(_g, _cwd, _to):
            # Simulates an ignored/live modification of protected file on disk without porcelain status change.
            (self.repo / "app.py").write_text("MUTATED_BY_VERIFY\n", encoding="utf-8")
            return ExecResult(0, False, 0.1, b"ok\n", b"")

        git_p = _FakeGit(self.repo)
        git_p.tree_files[BASE] = [("100644", OID_A, 9, ("app.py",))]
        git_p.tree_files[C0] = [("100644", OID_A, 9, ("app.py",))]
        git_p.tree_files[C1] = [("100644", OID_A, 9, ("app.py",))]
        runner_p = _ScriptedRunner(
            git_p, verdicts=["CHANGES", "ACCEPT"],
            verify_handlers=[ExecResult(0, False, 0.1, b"ok\n", b""), _edit_protected_on_disk],
        )
        rep_p = loop.run_loop(
            self._cfg(repair_scope_path=scope_path, verify_repair_cmd="VERIFY_PROT"),
            runner=runner_p, git_ops=git_p, admission=LocalAdmission(stream=io.StringIO()), progress=io.StringIO(),
        )
        self.assertFalse(rep_p["accepted"])
        self.assertEqual(rep_p["stop_reason"], "repair_protected_path_dirty")
        self.assertFalse(rep_p["preserved_initial_commit"])
        chks = [c["checkpoint"] for c in rep_p["rounds"][1]["protected_path_checks"]]
        self.assertIn("post_verify_accept", chks)


if __name__ == "__main__":
    unittest.main()
