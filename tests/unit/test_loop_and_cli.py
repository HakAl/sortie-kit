"""Pure unit tests for loop.py and cli.py (zero subprocesses, zero git, zero sleeps)."""
from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from sortie_kit import agents, cli, loop, mask, review
from sortie_kit.models import REVIEW_SCHEMA, ExecResult, LocalAdmission, Refused, RunConfig, Seat

ROOT = Path(__file__).resolve().parents[2]
SCRATCH = ROOT / ".scratch" / "unit-loop"

BASE = "0" * 40
C1 = "1" * 40
C2 = "2" * 40


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeTemp:
    def __init__(self, path: str, *, remove_ok: bool = True, remove_why: str | None = None) -> None:
        self.path = path
        self.removed = False
        self.closed = 0
        self.remove_ok = remove_ok
        self.why = remove_why
        self.last_remove_seconds: float | None = None

    def unreplaced(self) -> None:
        return None

    def close(self) -> None:
        self.closed += 1

    def remove(self, seconds: float = 30.0) -> bool:
        self.last_remove_seconds = seconds
        self.removed = self.remove_ok
        return self.remove_ok


class FakeGitOps:
    def __init__(
        self,
        heads: list[str],
        statuses: list[list[str]] | None = None,
        *,
        remove_ok: bool = True,
        bounds_error: str | None = None,
        resolved_refs: dict[str, str] | None = None,
        ancestor_ok: bool = True,
        branch: str = "main",
        restore_error: str | None = None,
    ) -> None:
        self.heads = list(heads)
        self.statuses = list(statuses or [])
        self.temps: list[FakeTemp] = []
        self.staged_calls: list[dict] = []
        self.bounds_calls: list[tuple[str, float]] = []
        self.throwaway_calls: list[float] = []
        self.restore_calls: list[tuple[str, str]] = []
        self.restore_expected_heads: list[str | None] = []
        self.last_head: str | None = None
        self.toplevel_path: Path | None = None
        self.trees_by_commit: dict[str, list[tuple[str, str, int | None, tuple[str, ...]]]] = {}
        self.index_entries: list[tuple[str, str, str, int, str]] = []
        self.blobs_by_oid: dict[str, bytes] = {}
        self.branches: list[str] = []
        self.throwaway_ok = True
        self.remove_ok = remove_ok
        self.bounds_error = bounds_error
        self.resolved_refs = dict(resolved_refs or {})
        self.ancestor_ok = ancestor_ok
        self.branch = branch
        self.restore_error = restore_error

    def head(self, repo: Path, *, timeout: float = 30.0) -> str:
        h = self.heads.pop(0) if len(self.heads) > 1 else self.heads[0]
        self.last_head = h
        return h

    def resolve_commit(self, repo: Path, ref: str, *, timeout: float = 30.0) -> str:
        if ref in self.resolved_refs:
            return self.resolved_refs[ref]
        if len(ref) == 40 and all(c in "0123456789abcdef" for c in ref):
            return ref
        from sortie_kit.models import Refused
        raise Refused(f"could not resolve commit reference: {ref!r}")

    def is_ancestor(self, repo: Path, ancestor: str, descendant: str, *, timeout: float = 30.0) -> bool:
        return self.ancestor_ok

    def check_export_bounds(self, repo: Path, commit: str, *, timeout: float = 15.0, label: str = "baseline commit") -> tuple[int, int]:
        self.bounds_calls.append((commit, timeout))
        self.bounds_labels = getattr(self, "bounds_labels", []) + [(commit, label)]
        if self.bounds_error:
            from sortie_kit.models import Refused
            raise Refused(self.bounds_error)
        return (10, 1024)

    def list_tree(self, repo: Path, commit: str, *, timeout: float = 15.0, label: str = "commit") -> list[tuple[str, str, int | None, tuple[str, ...]]]:
        return list(self.trees_by_commit.get(commit, []))

    def ls_files_index(self, repo: Path, *, timeout: float = 15.0) -> list[tuple[str, str, str, int, str]]:
        return list(self.index_entries)

    def read_blob(self, repo: Path, oid: str, *, timeout: float = 15.0, max_bytes: int = 8 * 1024 * 1024) -> bytes:
        return self.blobs_by_oid.get(oid, b"")

    def common_dir(self, repo: Path) -> Path:
        d = repo / ".git"
        d.mkdir(exist_ok=True)
        return d

    def toplevel(self, repo: Path, *, timeout: float = 10.0) -> Path:
        return self.toplevel_path or repo

    def status(self, repo: Path) -> list[str]:
        if not self.statuses:
            return []
        return self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]

    def diff_numstat(self, repo: Path, base: str, candidate: str) -> dict[str, int]:
        return {"files_touched": 1, "lines_added": 10, "lines_deleted": 2}

    def diff_name_status(self, repo: Path, base: str, candidate: str, *, timeout: float = 30.0) -> list[tuple[str, str]]:
        return list(getattr(self, "name_status_by_pair", {}).get((base, candidate), []))

    def branch_and_commits(self, repo: Path, base: str, candidate: str, *, timeout: float = 5.0) -> tuple[str | None, list[tuple[str, str]] | None]:
        return None, None

    def branch_name(self, repo: Path, *, timeout: float = 10.0) -> str:
        if self.branches:
            return self.branches.pop(0) if len(self.branches) > 1 else self.branches[0]
        return self.branch

    def restore_commit(self, repo: Path, commit: str, *, expected_branch: str, expected_head: str | None = None, timeout: float = 30.0) -> str:
        self.restore_calls.append((commit, expected_branch))
        self.restore_expected_heads.append(expected_head)
        if expected_head is not None and self.last_head is not None and expected_head != self.last_head:
            from sortie_kit.models import Refused
            raise Refused(f"refusing to restore commit: HEAD moved from {expected_head[:12]} to {self.last_head[:12]}")
        if self.restore_error:
            from sortie_kit.models import Refused
            raise Refused(self.restore_error)
        self.heads = [commit]
        self.last_head = commit
        return commit

    def init_throwaway_repos(self, handle, *, timeout: float = 5.0) -> bool:
        self.throwaway_calls.append(timeout)
        return self.throwaway_ok

    def make_temp(self, repo: Path) -> FakeTemp:
        t = FakeTemp(
            f"/tmp/sortie-fake-{len(self.temps)}",
            remove_ok=self.remove_ok,
            remove_why=None if self.remove_ok else "temp directory entry was replaced",
        )
        self.temps.append(t)
        return t

    def stage_review(self, handle, **kwargs) -> dict:
        self.staged_calls.append(kwargs)
        return {
            "path": handle.path,
            "candidate_path": handle.path + "/candidate",
            "tmp_path": handle.path + "/tmp",
            "skipped": 0,
            "diff_stats": {"files_touched": 1, "lines_added": 10, "lines_deleted": 2},
        }


class FakeRunner:
    def __init__(self, responses: list[ExecResult], clock: FakeClock | None = None) -> None:
        self.responses = list(responses)
        self.clock = clock
        self.calls: list[dict] = []

    def run(self, argv: list[str], *, cwd: Path, timeout_seconds: float, env=None) -> ExecResult:
        self.calls.append({"argv": argv, "cwd": cwd, "timeout": timeout_seconds, "env": env})
        res = self.responses.pop(0)
        if self.clock is not None:
            self.clock.advance(res.elapsed_seconds)
        return res


def _codex_stdout(text: str, tokens_in: int = 100, tokens_out: int = 40) -> bytes:
    lines = [
        json.dumps({"type": "turn.started"}),
        json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": text}}),
        json.dumps({"type": "turn.completed", "usage": {"input_tokens": tokens_in, "output_tokens": tokens_out}}),
    ]
    return ("\n".join(lines) + "\n").encode()


def _claude_stdout(text: str) -> bytes:
    line = json.dumps({
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "result": text,
        "total_cost_usd": 0.05,
        "usage": {"input_tokens": 200, "output_tokens": 50},
    })
    return (line + "\n").encode()


def _review_payload(commit: str, nonce: str, *, verdict: str = "ACCEPT", findings=None, prior=None, req_status="met") -> str:
    begin, end = review.make_markers(nonce)
    obj = {
        "schema": REVIEW_SCHEMA,
        "verdict": verdict,
        "target": {"kind": "commit", "commit": commit},
        "requirements": [{"asked": "do task", "status": req_status, "where": "a.py:1"}],
        "findings": findings or [],
        "prior": prior or [],
        "runs": [{"command": "pytest", "ran": True, "exit_code": 0, "summary": "ok", "why": ""}],
        "examined": ["change.patch"],
        "not_examined": [],
    }
    return f"Reviewed.\n{begin}\n{json.dumps(obj)}\n{end}\n"


class LoopAndCliTests(unittest.TestCase):
    def setUp(self) -> None:
        SCRATCH.mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(dir=SCRATCH)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.direction = self.root / "direction.md"
        self.direction.write_text("Implement feature X cleanly.\n", encoding="utf-8")
        self.out_dir = self.root / "out"

    def _config(self, **overrides) -> RunConfig:
        builder = Seat("builder", "codex", "gpt-6.1-sol", "gpt", "builder", "/bin/codex", ("exec", "{model}", "{cwd}", "{prompt}"), "codex-jsonl")
        reviewer = Seat("reviewer", "claude", "claude-sonnet-5-5", "claude", "review-run", "/bin/claude", ("--print", "{model}", "{prompt}"), "claude-stream")
        kw = dict(
            repo=self.repo,
            direction_path=self.direction,
            builder=builder,
            reviewer=reviewer,
            duration_seconds=1800,
            review_limit_seconds=600,
            max_repairs=2,
            out_dir=self.out_dir,
        )
        kw.update(overrides)
        return RunConfig(**kw)

    def test_round0_changes_then_round1_repair_accepts(self) -> None:
        clock = FakeClock()
        nonces = iter(["runid000", "nonce000", "nonce111"])
        # Sequence of git.head calls:
        # base_head, round0 after builder, round0 before review, round0 after review,
        # round1 after builder, round1 before review, round1 after review
        git = FakeGitOps([BASE, C1, C1, C1, C2, C2, C2])
        f1 = {
            "id": "F1", "severity": "major", "location": "a.py:5",
            "claim": "off by one", "evidence": "test failed", "recommendation": "fix index", "requirement": 1,
        }
        runner = FakeRunner([
            ExecResult(0, False, 12.0, _codex_stdout("built v1"), b""),
            ExecResult(0, False, 8.0, _claude_stdout(_review_payload(C1, "nonce000", verdict="CHANGES", findings=[f1], req_status="not_met")), b""),
            ExecResult(0, False, 9.0, _codex_stdout("fixed F1"), b""),
            ExecResult(0, False, 7.0, _claude_stdout(_review_payload(C2, "nonce111", verdict="ACCEPT", prior=[{"id": "F1", "resolved": True, "reason": "fixed"}])), b""),
        ], clock=clock)
        buf = io.StringIO()
        report = loop.run_loop(
            self._config(),
            runner=runner,
            git_ops=git,
            admission=LocalAdmission(stream=buf),
            clock=clock,
            utc_now=lambda: datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc),
            nonce_fn=lambda: next(nonces),
        )
        self.assertTrue(report["accepted"])
        self.assertEqual(report["stop_reason"], "accepted_round_1")
        self.assertEqual(report["final_commit"], C2)
        self.assertEqual(report["repair_rounds"], 1)
        self.assertTrue(all(t.removed for t in git.temps))
        self.assertTrue((self.out_dir / "report.json").is_file())
        self.assertTrue((self.out_dir / "report.md").is_file())
        self.assertIn("local unsigned admission", buf.getvalue())

    def test_no_new_commit_on_repair_stops_immediately(self) -> None:
        clock = FakeClock()
        nonces = iter(["runid001", "nonce000"])
        git = FakeGitOps([BASE, C1, C1, C1, C1])
        f1 = {
            "id": "F1", "severity": "major", "location": "a.py:5",
            "claim": "broken", "evidence": "fail", "recommendation": "fix", "requirement": 1,
        }
        runner = FakeRunner([
            ExecResult(0, False, 10.0, _codex_stdout("built"), b""),
            ExecResult(0, False, 5.0, _claude_stdout(_review_payload(C1, "nonce000", verdict="CHANGES", findings=[f1], req_status="not_met")), b""),
            ExecResult(0, False, 5.0, _codex_stdout("forgot to commit"), b""),
        ], clock=clock)
        report = loop.run_loop(
            self._config(),
            runner=runner,
            git_ops=git,
            admission=LocalAdmission(stream=io.StringIO()),
            clock=clock,
            nonce_fn=lambda: next(nonces),
        )
        self.assertFalse(report["accepted"])
        self.assertEqual(report["stop_reason"], "no_new_commit")
        self.assertEqual(len(runner.calls), 3)

    def test_live_repo_mutation_fails_closed_and_removes_scratch(self) -> None:
        clock = FakeClock()
        nonces = iter(["runid002", "nonce000"])
        # status calls: preflight ([]), after builder ([]), before review ([]), after review ([" M a.py"])
        git = FakeGitOps([BASE, C1, C1, C1], statuses=[[], [], [], [" M a.py"]])
        runner = FakeRunner([
            ExecResult(0, False, 10.0, _codex_stdout("built"), b""),
            ExecResult(0, False, 5.0, _claude_stdout(_review_payload(C1, "nonce000", verdict="ACCEPT")), b""),
        ], clock=clock)
        report = loop.run_loop(
            self._config(),
            runner=runner,
            git_ops=git,
            admission=LocalAdmission(stream=io.StringIO()),
            clock=clock,
            nonce_fn=lambda: next(nonces),
        )
        self.assertFalse(report["accepted"])
        self.assertEqual(report["stop_reason"], "repo_mutated")
        self.assertTrue(git.temps[0].removed)

    def test_max_repairs_exhausted_preserves_commit_and_findings(self) -> None:
        clock = FakeClock()
        nonces = iter(["runid003", "nonce000"])
        git = FakeGitOps([BASE, C1, C1, C1])
        f1 = {
            "id": "F1", "severity": "major", "location": "a.py:5",
            "claim": "bug", "evidence": "fail", "recommendation": "fix", "requirement": 1,
        }
        runner = FakeRunner([
            ExecResult(0, False, 5.0, _codex_stdout("built"), b""),
            ExecResult(0, False, 5.0, _claude_stdout(_review_payload(C1, "nonce000", verdict="CHANGES", findings=[f1], req_status="not_met")), b""),
        ], clock=clock)
        report = loop.run_loop(
            self._config(max_repairs=0),
            runner=runner,
            git_ops=git,
            admission=LocalAdmission(stream=io.StringIO()),
            clock=clock,
            nonce_fn=lambda: next(nonces),
        )
        self.assertFalse(report["accepted"])
        self.assertEqual(report["stop_reason"], "max_repairs_exhausted")
        self.assertEqual(report["final_commit"], C1)
        self.assertEqual(len(report["rounds"][0]["review"]["findings"]), 1)

    def test_cli_dry_run_and_doctor_and_report(self) -> None:
        which = lambda exe: f"/usr/bin/{exe}" if exe in ("codex", "claude") else None
        git = FakeGitOps([BASE])
        admit_buf = io.StringIO()
        rc = cli.main(
            ["run", str(self.repo), str(self.direction), "--builder", "codex:gpt-6.1-sol", "--dry-run"],
            which=which,
            git_ops=git,
            admission=LocalAdmission(stream=admit_buf),
        )
        self.assertEqual(rc, 0)
        self.assertIn("codex", admit_buf.getvalue())
        self.assertIn("claude", admit_buf.getvalue())
        self.assertIn("15m 0s/review", admit_buf.getvalue())
        self.assertEqual(RunConfig(self.repo, self.direction, self._config().builder, self._config().reviewer).review_limit_seconds, 900)
        self.assertEqual(cli.build_parser().parse_args(["run", "r", "d", "--builder", "codex"]).review_limit, "15m")

        doc_rc = cli.main(["doctor", "--no-probe"], which=which)
        self.assertEqual(doc_rc, 0)

        # Invalid max-repairs returns exit 2
        bad_rc = cli.main(
            ["run", str(self.repo), str(self.direction), "--builder", "codex:gpt-6.1-sol", "--max-repairs", "99"],
            which=which,
            git_ops=git,
        )
        self.assertEqual(bad_rc, 2)

    def test_failed_cleanup_blocks_accept_and_stage_failure_still_writes_report(self) -> None:
        clock = FakeClock()
        nonces = iter(["runid004", "nonce000"])
        git = FakeGitOps([BASE, C1, C1, C1])
        runner = FakeRunner([
            ExecResult(0, False, 10.0, _codex_stdout("built"), b""),
            ExecResult(0, False, 5.0, _claude_stdout(_review_payload(C1, "nonce000", verdict="ACCEPT")), b"", cleanup_confirmed=False),
        ], clock=clock)
        report = loop.run_loop(
            self._config(),
            runner=runner,
            git_ops=git,
            admission=LocalAdmission(stream=io.StringIO()),
            clock=clock,
            nonce_fn=lambda: next(nonces),
        )
        self.assertFalse(report["accepted"])
        self.assertEqual(report["stop_reason"], "review_cleanup_failed")
        self.assertFalse(report["rounds"][0]["review"]["scratch_removed"])

        # Budget exhausted right after builder must NOT grant extra review time.
        clock2 = FakeClock()
        nonces2 = iter(["runid005", "nonce000"])
        git2 = FakeGitOps([BASE, C1])
        runner2 = FakeRunner([ExecResult(0, False, 59.0, _codex_stdout("built"), b"")], clock=clock2)
        rep2 = loop.run_loop(
            self._config(duration_seconds=60, out_dir=self.root / "out2"),
            runner=runner2,
            git_ops=git2,
            admission=LocalAdmission(stream=io.StringIO()),
            clock=clock2,
            nonce_fn=lambda: next(nonces2),
        )
        self.assertFalse(rep2["accepted"])
        self.assertEqual(rep2["stop_reason"], "budget_exhausted")
        self.assertTrue((self.root / "out2" / "report.json").is_file())

        # Post-build staging refusal still finalizes report.json & report.md.
        from sortie_kit.models import Refused

        class FailingStageGit(FakeGitOps):
            def stage_review(self, handle, **kwargs):
                raise Refused("export refused for test")

        clock3 = FakeClock()
        rep3 = loop.run_loop(
            self._config(out_dir=self.root / "out3"),
            runner=FakeRunner([ExecResult(0, False, 5.0, _codex_stdout("built"), b"")], clock=clock3),
            git_ops=FailingStageGit([BASE, C1]),
            admission=LocalAdmission(stream=io.StringIO()),
            clock=clock3,
            nonce_fn=lambda: "runid006",
        )
        self.assertFalse(rep3["accepted"])
        self.assertEqual(rep3["stop_reason"], "stage_or_setup_failed")
        self.assertTrue((self.root / "out3" / "report.json").is_file())

    def test_report_masking_cleanup_and_budget_guards(self) -> None:
        # 1. Disclosed/not_checked ACCEPT prints visibly in report.md and sets counts in report.json.
        clock = FakeClock()
        nonces = iter(["runid100", "nonce100"])
        git = FakeGitOps([BASE, C1, C1, C1])
        begin, end = review.make_markers("nonce100")
        rev_obj = {
            "schema": REVIEW_SCHEMA, "verdict": "ACCEPT",
            "target": {"kind": "commit", "commit": C1},
            "requirements": [
                {"asked": "core logic", "status": "met", "where": "a.py:1"},
                {"asked": "socket test", "status": "disclosed", "where": "sandbox blocked bind"},
            ],
            "findings": [], "prior": [],
            "runs": [{"command": "pytest", "ran": True, "exit_code": 0, "summary": "ok", "why": ""}],
            "examined": ["change.patch"], "not_examined": [],
        }
        admit_buf = io.StringIO()
        prog_buf = io.StringIO()
        secret_seat = Seat(
            "builder", "codex", "gpt-6.1-sol", "gpt", "builder", "/bin/codex",
            ("exec", "--password", "hunter2secret", "--api-key", "plainsecret99", "{model}", "{prompt}"), "codex-jsonl",
        )
        # Build a claim where a secret spans the -12000 boundary.
        boundary_claim = ("x" * 50 + "\n") * 10 + "password=BOUNDARYSECRET99\n" + ("y" * 11990)
        rep = loop.run_loop(
            self._config(builder=secret_seat, setup_cmd="echo hi --token plainsecret99", out_dir=self.root / "out_disc"),
            runner=FakeRunner([
                ExecResult(0, False, 5.0, _codex_stdout(boundary_claim), b""),
                ExecResult(0, False, 1.0, b"setup ok", b""),
                ExecResult(0, False, 4.0, _claude_stdout(f"{begin}\n{json.dumps(rev_obj)}\n{end}\n"), b""),
            ], clock=clock),
            git_ops=git,
            admission=LocalAdmission(stream=admit_buf),
            clock=clock,
            nonce_fn=lambda: next(nonces),
            progress=prog_buf,
        )
        self.assertTrue(rep["accepted"])
        self.assertEqual(rep["accepted_disclosed"], 1)
        md = (self.root / "out_disc" / "report.md").read_text(encoding="utf-8")
        self.assertIn("ACCEPTED (1 disclosed)", md)
        self.assertIn("socket test", md)
        # LocalAdmission printed masked setup_cmd; report.json masked split-flag argv_template; boundary-cut claim masked.
        self.assertIn("setup_cmd:", admit_buf.getvalue())
        self.assertNotIn("plainsecret99", admit_buf.getvalue())
        rep_json_text = (self.root / "out_disc" / "report.json").read_text(encoding="utf-8")
        self.assertNotIn("hunter2secret", rep_json_text)
        self.assertNotIn("plainsecret99", rep_json_text)
        self.assertNotIn("BOUNDARYSECRET99", git.staged_calls[0]["builder_claim_text"])
        self.assertIn("[sortie] round 0: builder", prog_buf.getvalue())
        # Reusing occupied --out containing report.json is refused.
        from sortie_kit.models import Refused
        with self.assertRaises(Refused):
            loop.run_loop(
                self._config(out_dir=self.root / "out_disc"),
                runner=FakeRunner([]),
                git_ops=FakeGitOps([BASE]),
                admission=LocalAdmission(stream=io.StringIO()),
                progress=io.StringIO(),
            )

        # 2. Repair-builder timeout labels stop_reason as builder_timeout (not no_new_commit).
        clock2 = FakeClock()
        nonces2 = iter(["runid101", "nonce101"])
        f1 = {"id": "F1", "severity": "major", "location": "a.py:1", "claim": "bug", "evidence": "fail", "recommendation": "fix", "requirement": 1}
        rep2 = loop.run_loop(
            self._config(out_dir=self.root / "out_bto"),
            runner=FakeRunner([
                ExecResult(0, False, 5.0, _codex_stdout("v1"), b""),
                ExecResult(0, False, 4.0, _claude_stdout(_review_payload(C1, "nonce101", verdict="CHANGES", findings=[f1], req_status="not_met")), b""),
                ExecResult(-15, True, 100.0, b'{"type":"tool_progress"}\n', b""),
            ], clock=clock2),
            git_ops=FakeGitOps([BASE, C1, C1, C1, C1]),
            admission=LocalAdmission(stream=io.StringIO()),
            clock=clock2,
            nonce_fn=lambda: next(nonces2),
            progress=io.StringIO(),
        )
        self.assertEqual(rep2["stop_reason"], "builder_timeout")
        # Raw JSONL stream heartbeat should NOT be dumped as builder_error_tail.
        self.assertEqual(rep2["rounds"][1]["builder_error_tail"], [])

        # 3. Unconfirmed scratch removal refuses ACCEPT.
        clock3 = FakeClock()
        nonces3 = iter(["runid102", "nonce102"])
        rep3 = loop.run_loop(
            self._config(out_dir=self.root / "out_sfail"),
            runner=FakeRunner([
                ExecResult(0, False, 5.0, _codex_stdout("v1"), b""),
                ExecResult(0, False, 4.0, _claude_stdout(_review_payload(C1, "nonce102", verdict="ACCEPT")), b""),
            ], clock=clock3),
            git_ops=FakeGitOps([BASE, C1, C1, C1], remove_ok=False),
            admission=LocalAdmission(stream=io.StringIO()),
            clock=clock3,
            nonce_fn=lambda: next(nonces3),
            progress=io.StringIO(),
        )
        self.assertFalse(rep3["accepted"])
        self.assertEqual(rep3["stop_reason"], "scratch_cleanup_failed")
        self.assertIn("replaced", rep3["rounds"][0]["review"]["scratch_remove_error"])

        # 4. Malformed report.json (syntax or nested AttributeError) returns exit 2 cleanly in `sortie report`.
        bad_dir = self.root / "bad_rep"
        bad_dir.mkdir()
        (bad_dir / "report.json").write_text("{not json", encoding="utf-8")
        self.assertEqual(cli.main(["report", str(bad_dir)]), 2)
        bad_dir2 = self.root / "bad_rep2"
        bad_dir2.mkdir()
        (bad_dir2 / "report.json").write_text(json.dumps({"accepted": True, "rounds": [{"round": 0, "review": "bad"}]}), encoding="utf-8")
        self.assertEqual(cli.main(["report", str(bad_dir2)]), 2)

        # 5. KeyboardInterrupt during review still records round + final_commit + scratch_removed=False.
        class InterruptRunner:
            def __init__(self) -> None:
                self.n = 0
            def run(self, argv, *, cwd, timeout_seconds, env=None):
                self.n += 1
                if self.n == 1:
                    return ExecResult(0, False, 5.0, _codex_stdout("v1"), b"")
                raise KeyboardInterrupt()

        with self.assertRaises(KeyboardInterrupt):
            loop.run_loop(
                self._config(out_dir=self.root / "out_kb"),
                runner=InterruptRunner(),
                git_ops=FakeGitOps([BASE, C1, C1]),
                admission=LocalAdmission(stream=io.StringIO()),
                clock=FakeClock(),
                nonce_fn=lambda: "kb000001",
                progress=io.StringIO(),
            )
        kb_rep = json.loads((self.root / "out_kb" / "report.json").read_text(encoding="utf-8"))
        self.assertEqual(kb_rep["stop_reason"], "interrupted")
        self.assertEqual(kb_rep["final_commit"], C1)
        self.assertEqual(kb_rep["rounds_completed"], 1)
        self.assertFalse(kb_rep["rounds"][0]["review"]["scratch_removed"])

    def test_preflight_export_bounds_and_cleanup_budget_and_caveat_warnings(self) -> None:
        from contextlib import redirect_stderr, redirect_stdout

        which = lambda exe: f"/usr/bin/{exe}" if exe in ("codex", "claude") else None
        msg = "baseline commit 000000000000 has 32,100 files (275.7 MiB), exceeding export limit (20,000 files / 256 MiB)"

        # 1. Oversized baseline refuses before admission, runner, or --out creation (normal AND --dry-run).
        for extra_flag in ([], ["--dry-run"]):
            out_dir = self.root / ("out_pre_dry" if extra_flag else "out_pre")
            git = FakeGitOps([BASE], bounds_error=msg)
            runner = FakeRunner([])
            admit_buf = io.StringIO()
            err_buf = io.StringIO()
            with redirect_stderr(err_buf):
                rc = cli.main(
                    ["run", str(self.repo), str(self.direction), "--builder", "codex:gpt-6.1-sol", "--out", str(out_dir), *extra_flag],
                    which=which, runner=runner, git_ops=git, admission=LocalAdmission(stream=admit_buf),
                )
            self.assertEqual(rc, 2)
            self.assertEqual(admit_buf.getvalue(), "")
            self.assertEqual(runner.calls, [])
            self.assertFalse(out_dir.exists())
            self.assertIn("32,100 files (275.7 MiB)", err_buf.getvalue())

        # 2. Cleanup budget tracks remaining run deadline without overrunning (0.5s left -> 0.5s cleanup budget).
        clock_tight = FakeClock()
        nonces_tight = iter(["runid200", "nonce200"])
        git_tight = FakeGitOps([BASE, C1, C1, C1])
        runner_tight = FakeRunner([
            ExecResult(0, False, 40.0, _codex_stdout("built"), b""),
            ExecResult(0, False, 19.5, _claude_stdout(_review_payload(C1, "nonce200", verdict="ACCEPT")), b""),
        ], clock=clock_tight)
        rep_tight = loop.run_loop(
            self._config(duration_seconds=60, out_dir=self.root / "out_tight"),
            runner=runner_tight, git_ops=git_tight, admission=LocalAdmission(stream=io.StringIO()),
            clock=clock_tight, nonce_fn=lambda: next(nonces_tight), progress=io.StringIO(),
        )
        self.assertTrue(rep_tight["accepted"])
        self.assertAlmostEqual(git_tight.temps[0].last_remove_seconds, 0.5)

        # 2b. When < 0.05s remains (0.04s left), skip remove(), close handle once, and fail closed without overrunning.
        clock_over = FakeClock()
        nonces_over = iter(["runid200b", "nonce200b"])
        git_over = FakeGitOps([BASE, C1, C1, C1])
        runner_over = FakeRunner([
            ExecResult(0, False, 40.0, _codex_stdout("built"), b""),
            ExecResult(0, False, 19.96, _claude_stdout(_review_payload(C1, "nonce200b", verdict="ACCEPT")), b""),
        ], clock=clock_over)
        rep_over = loop.run_loop(
            self._config(duration_seconds=60, out_dir=self.root / "out_over"),
            runner=runner_over, git_ops=git_over, admission=LocalAdmission(stream=io.StringIO()),
            clock=clock_over, nonce_fn=lambda: next(nonces_over), progress=io.StringIO(),
        )
        self.assertFalse(rep_over["accepted"])
        self.assertEqual(rep_over["stop_reason"], "scratch_cleanup_failed")
        self.assertIsNone(git_over.temps[0].last_remove_seconds)
        self.assertEqual(git_over.temps[0].closed, 1)
        self.assertIn("budget exhausted", rep_over["rounds"][0]["review"]["scratch_remove_error"])

        # 3. Repair-round ACCEPT warning lists ONLY accepting round caveats before '## Round 0',
        #    and CLI warns on stderr ONLY for accepted runs with caveats (exit still 0).
        begin0, end0 = review.make_markers("n201a")
        begin1, end1 = review.make_markers("n201b")
        r0_obj = {
            "schema": REVIEW_SCHEMA, "verdict": "CHANGES", "target": {"kind": "commit", "commit": C1},
            "requirements": [
                {"asked": "core logic", "status": "not_met", "where": "a.py:1"},
                {"asked": "round0 only caveat", "status": "not_checked", "where": "old check"},
            ],
            "findings": [{"id": "F1", "severity": "major", "location": "a.py:1", "claim": "bug", "evidence": "fail", "recommendation": "fix", "requirement": 1}],
            "prior": [], "runs": [{"command": "pytest", "ran": True, "exit_code": 1, "summary": "fail", "why": ""}],
            "examined": ["change.patch"], "not_examined": [],
        }
        r1_obj = {
            "schema": REVIEW_SCHEMA, "verdict": "ACCEPT", "target": {"kind": "commit", "commit": C2},
            "requirements": [
                {"asked": "core logic", "status": "met", "where": "a.py:1"},
                {"asked": "contract suite pass", "status": "not_checked", "where": "sandbox denied bind"},
            ],
            "findings": [], "prior": [{"id": "F1", "resolved": True, "reason": "fixed"}],
            "runs": [{"command": "pytest", "ran": True, "exit_code": 0, "summary": "ok", "why": ""}],
            "examined": ["change.patch"], "not_examined": ["generic no-push reminder"],
        }
        clock_cav = FakeClock()
        nonces_cav = iter(["runid201", "n201a", "n201b"])
        git_cav = FakeGitOps([BASE, C1, C1, C1, C2, C2, C2])
        runner_cav = FakeRunner([
            ExecResult(0, False, 5.0, _codex_stdout("v1"), b""),
            ExecResult(0, False, 4.0, _claude_stdout(f"{begin0}\n{json.dumps(r0_obj)}\n{end0}\n"), b""),
            ExecResult(0, False, 5.0, _codex_stdout("v2"), b""),
            ExecResult(0, False, 4.0, _claude_stdout(f"{begin1}\n{json.dumps(r1_obj)}\n{end1}\n"), b""),
        ], clock=clock_cav)
        out_cav = self.root / "out_cav"
        rep_cav = loop.run_loop(
            self._config(out_dir=out_cav), runner=runner_cav, git_ops=git_cav,
            admission=LocalAdmission(stream=io.StringIO()), clock=clock_cav,
            nonce_fn=lambda: next(nonces_cav), progress=io.StringIO(),
        )
        self.assertTrue(rep_cav["accepted"])
        self.assertEqual(git_cav.temps[0].last_remove_seconds, 30.0)
        md_cav = (out_cav / "report.md").read_text(encoding="utf-8")
        before_r0 = md_cav.split("## Round 0", 1)[0]
        self.assertIn("WARNING: Accepted with unchecked or disclosed requirements", before_r0)
        self.assertIn("contract suite pass", before_r0)
        self.assertNotIn("round0 only caveat", before_r0)
        self.assertIn("- Not examined: generic no-push reminder", md_cav)

        # Saved report without top-level caveat counts still falls back to accepting round.
        legacy = dict(rep_cav)
        legacy.pop("accepted_not_checked", None)
        legacy.pop("accepted_disclosed", None)
        legacy_md = loop.render_report_md(legacy)
        self.assertIn("ACCEPTED (1 not_checked)", legacy_md)
        self.assertIn("contract suite pass", legacy_md.split("## Round 0", 1)[0])

        # CLI stderr warns ONLY on accepted run with caveats (exit 0), not on an end-to-end clean ACCEPT.
        orig_run = loop.run_loop
        try:
            loop.run_loop = lambda cfg, **kw: rep_cav  # type: ignore[assignment]
            out_s, err_s = io.StringIO(), io.StringIO()
            with redirect_stdout(out_s), redirect_stderr(err_s):
                rc1 = cli.main(
                    ["run", str(self.repo), str(self.direction), "--builder", "codex:gpt-6.1-sol"],
                    which=which, sandbox_check=lambda s, **kw: s,
                )
            self.assertEqual(rc1, 0)
            self.assertIn("sortie: warning: accepted with 1 not_checked, 0 disclosed", err_s.getvalue())

            clean_rounds = [dict(rep_cav["rounds"][-1], review=dict(rep_cav["rounds"][-1]["review"], requirements=[{"asked": "core logic", "status": "met", "where": "a.py:1"}]))]
            clean_rep = dict(rep_cav, accepted_not_checked=0, accepted_disclosed=0, rounds=clean_rounds)
            loop.run_loop = lambda cfg, **kw: clean_rep  # type: ignore[assignment]
            out_s2, err_s2 = io.StringIO(), io.StringIO()
            with redirect_stdout(out_s2), redirect_stderr(err_s2):
                rc2 = cli.main(
                    ["run", str(self.repo), str(self.direction), "--builder", "codex:gpt-6.1-sol"],
                    which=which, sandbox_check=lambda s, **kw: s,
                )
            self.assertEqual(rc2, 0)
            self.assertNotIn("WARNING:", out_s2.getvalue())
            self.assertNotIn("sortie: warning:", err_s2.getvalue())
        finally:
            loop.run_loop = orig_run  # type: ignore[assignment]

    def test_non_accept_final_review_summary_in_json_and_md_masked(self) -> None:
        # Reproduce max_repairs_exhausted where final round has findings=[], F1 resolved, F2 unresolved, req #2 not_met.
        clock = FakeClock()
        nonces = iter(["runid300", "n300a", "n300b"])
        git = FakeGitOps([BASE, C1, C1, C1, C2, C2, C2])
        b0, e0 = review.make_markers("n300a")
        b1, e1 = review.make_markers("n300b")
        f1 = {"id": "F1", "severity": "major", "location": "a.py:1", "claim": "bug1", "evidence": "e1", "recommendation": "r1", "requirement": 1}
        f2 = {"id": "F2", "severity": "major", "location": "b.py:2", "claim": "bug2", "evidence": "e2", "recommendation": "r2", "requirement": 2}
        r0_obj = {
            "schema": REVIEW_SCHEMA, "verdict": "CHANGES",
            "target": {"kind": "commit", "commit": C1},
            "requirements": [
                {"asked": "req one", "status": "not_met", "where": "a.py:1"},
                {"asked": "req two", "status": "not_met", "where": "b.py:2"},
            ],
            "findings": [f1, f2], "prior": [],
            "runs": [{"command": "pytest", "ran": True, "exit_code": 1, "summary": "2 fail", "why": ""}],
            "examined": ["change.patch"], "not_examined": [],
        }
        r1_obj = {
            "schema": REVIEW_SCHEMA, "verdict": "CHANGES",
            "target": {"kind": "commit", "commit": C2},
            "requirements": [
                {"asked": "req one", "status": "met", "where": "a.py:1"},
                {"asked": "req two", "status": "not_met", "where": "b.py:22 Authorization: Bearer A1b2C3d4E5f6G7h8J9k0"},
            ],
            "findings": [],
            "prior": [
                {"id": "F1", "resolved": True, "reason": "fixed in a.py"},
                {"id": "F2", "resolved": False, "reason": "still fails with Authorization: Bearer Z9y8X7w6V5u4T3s2R1q0"},
            ],
            "runs": [{"command": "pytest", "ran": True, "exit_code": 1, "summary": "1 fail", "why": ""}],
            "examined": ["change.patch"], "not_examined": [],
        }
        out_dir = self.root / "out_non_accept"
        rep = loop.run_loop(
            self._config(max_repairs=1, out_dir=out_dir),
            runner=FakeRunner([
                ExecResult(0, False, 5.0, _codex_stdout("v1"), b""),
                ExecResult(0, False, 4.0, _claude_stdout(f"{b0}\n{json.dumps(r0_obj)}\n{e0}\n"), b""),
                ExecResult(0, False, 5.0, _codex_stdout("v2"), b""),
                ExecResult(0, False, 4.0, _claude_stdout(f"{b1}\n{json.dumps(r1_obj)}\n{e1}\n"), b""),
            ], clock=clock),
            git_ops=git,
            admission=LocalAdmission(stream=io.StringIO()),
            clock=clock,
            nonce_fn=lambda: next(nonces),
            progress=io.StringIO(),
        )
        self.assertFalse(rep["accepted"])
        self.assertEqual(rep["stop_reason"], "max_repairs_exhausted")
        summary = rep["final_review_summary"]
        self.assertIsNotNone(summary)
        disk_rep = json.loads((out_dir / "report.json").read_text(encoding="utf-8"))
        self.assertEqual(disk_rep["final_review_summary"], summary)
        self.assertEqual(summary["round"], 1)
        self.assertEqual(summary["verdict"], "CHANGES")
        self.assertEqual(summary["resolved_prior"], ["F1"])
        self.assertEqual(len(summary["unresolved_prior"]), 1)
        self.assertEqual(summary["unresolved_prior"][0]["id"], "F2")
        self.assertIn("still fails with", summary["unresolved_prior"][0]["reason"])
        self.assertIn(mask.LEFT_OUT, summary["unresolved_prior"][0]["reason"])
        self.assertNotIn("Z9y8X7w6V5u4T3s2R1q0", summary["unresolved_prior"][0]["reason"])
        self.assertEqual(len(summary["unmet_requirements"]), 1)
        self.assertEqual(summary["unmet_requirements"][0]["index"], 2)
        self.assertEqual(summary["unmet_requirements"][0]["asked"], "req two")
        self.assertIn("b.py:22", summary["unmet_requirements"][0]["where"])
        self.assertIn(mask.LEFT_OUT, summary["unmet_requirements"][0]["where"])
        self.assertNotIn("A1b2C3d4E5f6G7h8J9k0", summary["unmet_requirements"][0]["where"])

        md = (out_dir / "report.md").read_text(encoding="utf-8")
        before_r0 = md.split("## Round 0", 1)[0]
        self.assertIn("NOT ACCEPTED (1 unresolved prior, 1 not_met)", before_r0)
        self.assertIn("Final Review Summary (Round 1: CHANGES)", before_r0)
        self.assertIn("`F2`: still fails with", before_r0)
        self.assertIn("#2 req two (b.py:22", before_r0)
        self.assertIn("Resolved prior findings in final round: `F1`", before_r0)
        self.assertNotIn("A1b2C3d4E5f6G7h8J9k0", md)
        self.assertNotIn("Z9y8X7w6V5u4T3s2R1q0", md)

        # Direct render_report_md also masks raw unmasked secrets in prior/requirements.
        from sortie_kit import report as report_mod
        raw_rep = dict(rep, rounds=[{
            "round": 1, "commit": C2, "builder_exit": 0, "builder_timed_out": False, "builder_seconds": 1.0,
            "review": {
                "valid": True, "verdict": "CHANGES", "elapsed_seconds": 1.0, "runs": [],
                "prior": [{"id": "F2", "resolved": False, "reason": "Authorization: Bearer Q1w2E3r4T5y6U7i8O9p0"}],
                "requirements": [{"asked": "req", "status": "not_met", "where": "Authorization: Bearer M1n2B3v4C5x6Z7a8S9d0"}],
                "findings": [],
            },
        }])
        raw_md = report_mod.render_report_md(raw_rep)
        self.assertIn("Final Review Summary (Round 1: CHANGES)", raw_md)
        self.assertIn(mask.LEFT_OUT, raw_md)
        self.assertNotIn("Q1w2E3r4T5y6U7i8O9p0", raw_md)
        self.assertNotIn("M1n2B3v4C5x6Z7a8S9d0", raw_md)

        # Accepted runs, invalid final reviews, and ACCEPT verdicts (e.g. scratch_cleanup_failed) return None.
        self.assertIsNone(report_mod.final_review_summary(rep["rounds"], accepted=True, final_commit=C2))
        invalid_rounds = list(rep["rounds"]) + [{"round": 2, "commit": C2, "review": {"valid": False, "verdict": None, "error": "review timed out"}}]
        self.assertIsNone(report_mod.final_review_summary(invalid_rounds, accepted=False, final_commit=C2))
        accept_failed_cleanup = [{
            "round": 1, "commit": C2,
            "review": {
                "valid": True, "verdict": "ACCEPT",
                "prior": [{"id": "F1", "resolved": True, "reason": "fixed"}],
                "requirements": [{"asked": "req one", "status": "met", "where": "a.py:1"}],
            },
        }]
        self.assertIsNone(report_mod.final_review_summary(accept_failed_cleanup, accepted=False, final_commit=C2))

    def test_final_review_summary_requires_matching_final_commit(self) -> None:
        # Repair round commits C2 then times out without a review -> summary must be None and plain NOT ACCEPTED.
        clock = FakeClock()
        nonces = iter(["runid301", "n301a"])
        git = FakeGitOps([BASE, C1, C1, C1, C2])
        b0, e0 = review.make_markers("n301a")
        f1 = {"id": "F1", "severity": "major", "location": "a.py:1", "claim": "bug1", "evidence": "e1", "recommendation": "r1", "requirement": 1}
        r0_obj = {
            "schema": REVIEW_SCHEMA, "verdict": "CHANGES",
            "target": {"kind": "commit", "commit": C1},
            "requirements": [{"asked": "req one", "status": "not_met", "where": "a.py:1"}],
            "findings": [f1], "prior": [],
            "runs": [{"command": "pytest", "ran": True, "exit_code": 1, "summary": "1 fail", "why": ""}],
            "examined": ["change.patch"], "not_examined": [],
        }
        out_to = self.root / "out_c2_timeout"
        rep_to = loop.run_loop(
            self._config(max_repairs=1, out_dir=out_to),
            runner=FakeRunner([
                ExecResult(0, False, 5.0, _codex_stdout("v1"), b""),
                ExecResult(0, False, 4.0, _claude_stdout(f"{b0}\n{json.dumps(r0_obj)}\n{e0}\n"), b""),
                ExecResult(-15, True, 100.0, b"", b""),
            ], clock=clock),
            git_ops=git,
            admission=LocalAdmission(stream=io.StringIO()),
            clock=clock,
            nonce_fn=lambda: next(nonces),
            progress=io.StringIO(),
        )
        self.assertEqual(rep_to["stop_reason"], "builder_timeout")
        self.assertEqual(rep_to["final_commit"], C1)
        self.assertEqual(rep_to["unaccepted_commit"], C2)
        self.assertTrue(rep_to["preserved_initial_commit"])
        self.assertIsNone(rep_to["final_review_summary"])
        disk_to = json.loads((out_to / "report.json").read_text(encoding="utf-8"))
        self.assertIsNone(disk_to["final_review_summary"])
        md_to = (out_to / "report.md").read_text(encoding="utf-8")
        self.assertIn("# sortie-kit Report: NOT ACCEPTED\n", md_to)
        self.assertNotIn("Final Review Summary", md_to)

        # Repair round makes no new commit (still C1) -> retains round 0's summary of C1.
        clock2 = FakeClock()
        nonces2 = iter(["runid302", "n302a"])
        git2 = FakeGitOps([BASE, C1, C1, C1, C1])
        b2, e2 = review.make_markers("n302a")
        out_same = self.root / "out_c1_no_new"
        rep_same = loop.run_loop(
            self._config(max_repairs=1, out_dir=out_same),
            runner=FakeRunner([
                ExecResult(0, False, 5.0, _codex_stdout("v1"), b""),
                ExecResult(0, False, 4.0, _claude_stdout(f"{b2}\n{json.dumps(r0_obj)}\n{e2}\n"), b""),
                ExecResult(0, False, 5.0, _codex_stdout("no change"), b""),
            ], clock=clock2),
            git_ops=git2,
            admission=LocalAdmission(stream=io.StringIO()),
            clock=clock2,
            nonce_fn=lambda: next(nonces2),
            progress=io.StringIO(),
        )
        self.assertEqual(rep_same["stop_reason"], "no_new_commit")
        self.assertEqual(rep_same["final_commit"], C1)
        self.assertIsNotNone(rep_same["final_review_summary"])
        self.assertEqual(rep_same["final_review_summary"]["round"], 0)
        self.assertEqual(rep_same["final_review_summary"]["unmet_requirements"][0]["index"], 1)
        md_same = (out_same / "report.md").read_text(encoding="utf-8")
        self.assertIn("NOT ACCEPTED (1 not_met)", md_same)
        self.assertIn("Final Review Summary (Round 0: CHANGES)", md_same)

        # Direct call where final_commit advanced before round append or branch reset -> returns None.
        from sortie_kit import report as report_mod
        from sortie_kit.models import Refused
        self.assertIsNone(report_mod.final_review_summary(rep_same["rounds"][:1], accepted=False, final_commit=C2))
        reset_rounds = list(rep_same["rounds"][:1]) + [{"round": 1, "commit": BASE}]
        self.assertIsNone(report_mod.final_review_summary(reset_rounds, accepted=False, final_commit=C1))

        # Pre-append host_error after Round 1 commits C2: rounds still ends at C1, so both loop.py and
        # render_report_md must pass final_commit=C2 to avoid attributing C1's review to C2.
        class FailOnC2Status(FakeGitOps):
            def __init__(self, heads: list[str]) -> None:
                super().__init__(heads)
                self.last_head = ""

            def head(self, repo: Path, *, timeout: float = 30.0) -> str:
                self.last_head = super().head(repo, timeout=timeout)
                return self.last_head

            def status(self, repo: Path) -> list[str]:
                if self.last_head == C2:
                    raise Refused("status failed after C2 commit")
                return super().status(repo)

        clock3 = FakeClock()
        nonces3 = iter(["runid303", "n303a"])
        b3, e3 = review.make_markers("n303a")
        out_pre = self.root / "out_c2_pre_append"
        rep_pre = loop.run_loop(
            self._config(max_repairs=1, out_dir=out_pre),
            runner=FakeRunner([
                ExecResult(0, False, 5.0, _codex_stdout("v1"), b""),
                ExecResult(0, False, 4.0, _claude_stdout(f"{b3}\n{json.dumps(r0_obj)}\n{e3}\n"), b""),
                ExecResult(0, False, 5.0, _codex_stdout("v2"), b""),
            ], clock=clock3),
            git_ops=FailOnC2Status([BASE, C1, C1, C1, C2]),
            admission=LocalAdmission(stream=io.StringIO()),
            clock=clock3,
            nonce_fn=lambda: next(nonces3),
            progress=io.StringIO(),
        )
        self.assertEqual(rep_pre["stop_reason"], "host_error")
        self.assertEqual(rep_pre["final_commit"], C2)
        self.assertEqual(len(rep_pre["rounds"]), 1)
        self.assertEqual(rep_pre["rounds"][-1]["commit"], C1)
        disk_pre = json.loads((out_pre / "report.json").read_text(encoding="utf-8"))
        self.assertIsNone(disk_pre["final_review_summary"])
        md_pre = (out_pre / "report.md").read_text(encoding="utf-8")
        self.assertIn("# sortie-kit Report: NOT ACCEPTED\n", md_pre)
        self.assertNotIn("Final Review Summary", md_pre)
        rendered_pre = report_mod.render_report_md(disk_pre)
        self.assertIn("# sortie-kit Report: NOT ACCEPTED\n", rendered_pre)
        self.assertNotIn("Final Review Summary", rendered_pre)

    def test_blocked_review_stops_without_repair_and_renders_headline_and_reasons(self) -> None:
        clock = FakeClock()
        nonces = iter(["runid400", "n400a"])
        git = FakeGitOps([BASE, C1, C1, C1])
        b0, e0 = review.make_markers("n400a")
        blk_obj = {
            "schema": REVIEW_SCHEMA, "verdict": "BLOCKED",
            "target": {"kind": "commit", "commit": C1},
            "requirements": [{"asked": "suite passes", "status": "not_checked", "where": ""}],
            "findings": [], "prior": [],
            "runs": [
                {"command": "swift test", "ran": False, "exit_code": None, "summary": "", "why": "sandbox blocked swiftpm cache"},
                {"command": "swift build", "ran": False, "exit_code": None, "summary": "", "why": "sandbox blocked swiftpm cache"},
                {"command": "swiftc", "ran": False, "exit_code": None, "summary": "", "why": "missing SDK Authorization: Bearer A1b2C3d4E5f6G7h8J9k0"},
            ],
            "examined": ["change.patch"], "not_examined": ["runtime test execution"],
        }
        runner = FakeRunner([
            ExecResult(0, False, 5.0, _codex_stdout("v1"), b""),
            ExecResult(0, False, 4.0, _claude_stdout(f"{b0}\n{json.dumps(blk_obj)}\n{e0}\n"), b""),
        ], clock=clock)
        out_blk = self.root / "out_blocked"
        rep = loop.run_loop(
            self._config(max_repairs=2, out_dir=out_blk),
            runner=runner, git_ops=git,
            admission=LocalAdmission(stream=io.StringIO()),
            clock=clock, nonce_fn=lambda: next(nonces), progress=io.StringIO(),
        )
        self.assertFalse(rep["accepted"])
        self.assertEqual(rep["stop_reason"], "review_blocked")
        self.assertEqual(rep["rounds_completed"], 1)
        self.assertEqual(rep["repair_rounds"], 0)
        self.assertEqual(len(runner.calls), 2)
        self.assertFalse((out_blk / "round-1-builder-prompt.md").exists())

        summary = rep["final_review_summary"]
        self.assertIsNotNone(summary)
        self.assertEqual(summary["verdict"], "BLOCKED")
        self.assertEqual(len(summary["unrun_reasons"]), 2)
        self.assertEqual(summary["unrun_reasons"][0], "sandbox blocked swiftpm cache")
        self.assertIn("missing SDK", summary["unrun_reasons"][1])
        self.assertNotIn("A1b2C3d4E5f6G7h8J9k0", summary["unrun_reasons"][1])

        md = (out_blk / "report.md").read_text(encoding="utf-8")
        self.assertIn("# sortie-kit Report: NOT ACCEPTED (blocked: verification environment could not execute)\n", md)
        summary_sec, round_sec = md.split("## Round 0", 1)
        self.assertEqual(summary_sec.count("sandbox blocked swiftpm cache"), 1)
        self.assertEqual(summary_sec.count("missing SDK"), 1)
        self.assertIn("runs=3 (3 not run)", round_sec)
        self.assertEqual(round_sec.count("sandbox blocked swiftpm cache"), 1)
        self.assertEqual(round_sec.count("missing SDK"), 1)
        self.assertIn("- Not run: `swift test`: sandbox blocked swiftpm cache", round_sec)
        self.assertNotIn("A1b2C3d4E5f6G7h8J9k0", md)

        # Valid BLOCKED followed by cleanup failure keeps plain NOT ACCEPTED headline while still listing unrun reasons.
        from sortie_kit import report as report_mod
        cleanup_fail_md = report_mod.render_report_md(dict(rep, stop_reason="scratch_cleanup_failed"))
        self.assertIn("# sortie-kit Report: NOT ACCEPTED\n", cleanup_fail_md)
        self.assertNotIn("blocked: verification environment could not execute", cleanup_fail_md)
        self.assertIn("Final Review Summary (Round 0: BLOCKED)", cleanup_fail_md)
        self.assertEqual(cleanup_fail_md.split("## Round 0", 1)[0].count("sandbox blocked swiftpm cache"), 1)

        # Repair-round BLOCKED (prior F1 resolved, nothing run) stops with review_blocked and no next builder prompt.
        clock2 = FakeClock()
        nonces2 = iter(["runid401", "n401a", "n401b"])
        b_r0, e_r0 = review.make_markers("n401a")
        b_r1, e_r1 = review.make_markers("n401b")
        r0_chg = {
            "schema": REVIEW_SCHEMA, "verdict": "CHANGES", "target": {"kind": "commit", "commit": C1},
            "requirements": [{"asked": "fix bug", "status": "not_met", "where": "a.py:1"}],
            "findings": [{"id": "F1", "severity": "major", "location": "a.py:1", "claim": "bug", "evidence": "e", "recommendation": "fix", "requirement": 1}],
            "prior": [],
            "runs": [{"command": "pytest", "ran": True, "exit_code": 1, "summary": "fail", "why": ""}],
            "examined": ["change.patch"], "not_examined": [],
        }
        r1_blk = {
            "schema": REVIEW_SCHEMA, "verdict": "BLOCKED", "target": {"kind": "commit", "commit": C2},
            "requirements": [{"asked": "fix bug", "status": "not_checked", "where": ""}],
            "findings": [],
            "prior": [{"id": "F1", "resolved": True, "reason": "fixed in code"}],
            "runs": [{"command": "pytest", "ran": False, "exit_code": None, "summary": "", "why": "sandbox blocked runner"}],
            "examined": ["change.patch"], "not_examined": [],
        }
        out_r1 = self.root / "out_blocked_r1"
        rep2 = loop.run_loop(
            self._config(max_repairs=2, out_dir=out_r1),
            runner=FakeRunner([
                ExecResult(0, False, 5.0, _codex_stdout("v1"), b""),
                ExecResult(0, False, 4.0, _claude_stdout(f"{b_r0}\n{json.dumps(r0_chg)}\n{e_r0}\n"), b""),
                ExecResult(0, False, 5.0, _codex_stdout("v2"), b""),
                ExecResult(0, False, 4.0, _claude_stdout(f"{b_r1}\n{json.dumps(r1_blk)}\n{e_r1}\n"), b""),
            ], clock=clock2),
            git_ops=FakeGitOps([BASE, C1, C1, C1, C2, C2, C2]),
            admission=LocalAdmission(stream=io.StringIO()),
            clock=clock2, nonce_fn=lambda: next(nonces2), progress=io.StringIO(),
        )
        self.assertFalse(rep2["accepted"])
        self.assertEqual(rep2["stop_reason"], "review_blocked")
        self.assertEqual(rep2["rounds_completed"], 2)
        self.assertEqual(rep2["repair_rounds"], 1)
        self.assertTrue((out_r1 / "round-1-builder-prompt.md").is_file())
        self.assertFalse((out_r1 / "round-2-builder-prompt.md").exists())
        self.assertEqual(rep2["final_review_summary"]["resolved_prior"], ["F1"])
        self.assertEqual(rep2["final_review_summary"]["unrun_reasons"], ["sandbox blocked runner"])
        md2 = (out_r1 / "report.md").read_text(encoding="utf-8")
        self.assertIn("# sortie-kit Report: NOT ACCEPTED (blocked: verification environment could not execute)\n", md2)
        self.assertIn("Resolved prior findings in final round: `F1`", md2)
        self.assertIn("sandbox blocked runner", md2)

    def test_report_renders_unrun_counts_and_lines_for_accept_and_changes(self) -> None:
        from sortie_kit import report as report_mod

        def _make_rep(verdict: str, runs: list[dict[str, object]], *, accepted: bool) -> dict[str, object]:
            return {
                "run_id": "run-unrun", "repo": "/repo", "base_head": BASE, "final_commit": C1,
                "accepted": accepted, "stop_reason": "accepted_round_0" if accepted else "max_repairs_exhausted",
                "rounds_completed": 1, "repair_rounds": 0,
                "total_elapsed_seconds": 12.0, "total_builder_seconds": 5.0, "total_review_seconds": 7.0,
                "builder": {"agent": "codex", "model": "gpt-6.1-sol", "family": "gpt"},
                "reviewer": {"agent": "agy", "provider": "agy", "model": "gemini-4-neon-high", "family": "gemini", "mode": "review-run"},
                "rounds": [{
                    "round": 0, "commit": C1, "builder_exit": 0, "builder_timed_out": False,
                    "builder_seconds": 5.0, "dirty_paths": [],
                    "review": {
                        "valid": True, "verdict": verdict, "elapsed_seconds": 7.0,
                        "runs": runs, "requirements": [], "findings": [], "prior": [],
                    },
                }],
            }

        # No unrun runs -> plain runs=1 and no Not run line.
        plain_md = report_mod.render_report_md(_make_rep(
            "ACCEPT", [{"command": "pytest", "ran": True, "exit_code": 0, "summary": "ok", "why": ""}], accepted=True,
        ))
        self.assertIn("runs=1\n", plain_md)
        self.assertNotIn("not run", plain_md)
        self.assertNotIn("- Not run:", plain_md)

        # ACCEPT with 5 runs (3 not run, 2 distinct reasons), long command + secret masked and shortened.
        long_cmd = "mvn test -Dtoken=A1b2C3d4E5f6G7h8J9k0 " + ("-Darg=val " * 15)
        accept_md = report_mod.render_report_md(_make_rep("ACCEPT", [
            {"command": "mvn test", "ran": False, "exit_code": None, "summary": "", "why": "JDK home outside sandbox"},
            {"command": "mvn verify", "ran": False, "exit_code": None, "summary": "", "why": "JDK home outside sandbox"},
            {"command": long_cmd, "ran": False, "exit_code": None, "summary": "", "why": "loopback socket denied Authorization: Bearer A1b2C3d4E5f6G7h8J9k0"},
            {"command": "JAVA_HOME=tmp/jdk mvn test", "ran": True, "exit_code": 0, "summary": "ok", "why": ""},
            {"command": "python3 -m py_compile a.py", "ran": True, "exit_code": 0, "summary": "ok", "why": ""},
        ], accepted=True))
        self.assertIn("runs=5 (3 not run)", accept_md)
        self.assertEqual(accept_md.count("- Not run:"), 2)
        self.assertIn("- Not run: `mvn test`: JDK home outside sandbox", accept_md)
        self.assertIn("[cut]`: loopback socket denied", accept_md)
        self.assertNotIn("A1b2C3d4E5f6G7h8J9k0", accept_md)

        # CHANGES with 2 runs (1 not run) also renders count and Not run line.
        changes_md = report_mod.render_report_md(_make_rep("CHANGES", [
            {"command": "pytest tests/unit", "ran": True, "exit_code": 1, "summary": "1 failed", "why": ""},
            {"command": "pytest tests/net.py", "ran": False, "exit_code": None, "summary": "", "why": "sandbox blocked loopback"},
        ], accepted=False))
        self.assertIn("runs=2 (1 not run)", changes_md)
        self.assertIn("- Not run: `pytest tests/net.py`: sandbox blocked loopback", changes_md)

    def test_report_renders_stated_tokens_none_stated_missing_and_malformed(self) -> None:
        from sortie_kit import report as report_mod

        base_rep: dict[str, object] = {
            "run_id": "run-tok", "repo": "/repo", "base_head": BASE, "final_commit": C1,
            "accepted": True, "stop_reason": "accepted_round_0", "rounds_completed": 1, "repair_rounds": 0,
            "total_elapsed_seconds": 12.0, "total_builder_seconds": 5.0, "total_review_seconds": 7.0,
            "builder": {"agent": "codex", "model": "gpt-6.1-sol", "family": "gpt"},
            "reviewer": {"agent": "agy", "provider": "agy", "model": "gemini-4-neon-high", "family": "gemini", "mode": "review-run"},
            "rounds": [],
        }

        # Missing summaries -> renders as today with no Tokens line.
        plain_md = report_mod.render_report_md(base_rep)
        self.assertNotIn("Tokens stated by", plain_md)

        # Both seats populated: exact CLI kind names in fixed order under Elapsed.
        full_md = report_mod.render_report_md({
            **base_rep,
            "builder_usage_summary": {
                "runs": 1, "counted": 1,
                "kinds": {"reasoning": 61, "output": 2890, "cached_input": 406144, "input": 449945},
            },
            "reviewer_usage_summary": {
                "runs": 1, "counted": 1,
                "kinds": {"total": 84108, "thinking": 8113, "output": 14933, "cache_read": 538068, "input": 69175},
            },
        })
        self.assertIn("- Elapsed: 12s (builder=5.0s, review=7.0s)\n", full_md)
        self.assertIn(
            "- Tokens stated by builder CLI: input=449,945 cached_input=406,144 output=2,890 reasoning=61 (1 of 1 CLI runs)\n"
            "- Tokens stated by reviewer CLI: input=69,175 cache_read=538,068 output=14,933 thinking=8,113 total=84,108 (1 of 1 CLI runs)\n",
            full_md,
        )

        # counted == 0 -> none stated (0 of M CLI runs).
        zero_md = report_mod.render_report_md({
            **base_rep,
            "builder_usage_summary": {"runs": 2, "counted": 0, "kinds": {}},
            "reviewer_usage_summary": {"runs": 0, "counted": 0, "kinds": {}},
        })
        self.assertIn("- Tokens stated by builder CLI: none stated (0 of 2 CLI runs)\n", zero_md)
        self.assertIn("- Tokens stated by reviewer CLI: none stated (0 of 0 CLI runs)\n", zero_md)

        # Non-integer / invalid / unknown kind entries are skipped without crashing; malformed summaries are omitted.
        sec_key = "x" + "gh" + "p_" + "A1b2C3d4E5f6G7h8J9k0"
        mixed_md = report_mod.render_report_md({
            **base_rep,
            "builder_usage_summary": {
                "runs": 2, "counted": 1,
                "kinds": {
                    "input": 1000, "output": "bad", "reasoning": True, "thinking": 1.5, "total": -1,
                    "__input__": 9, "cost": 42, sec_key: 7,
                },
            },
            "reviewer_usage_summary": "not-a-dict",
        })
        self.assertIn("- Tokens stated by builder CLI: input=1,000 (1 of 2 CLI runs)\n", mixed_md)
        for dropped in ("output=", "__input__", "cost=", sec_key):
            self.assertNotIn(dropped, mixed_md)
        self.assertNotIn("Tokens stated by reviewer CLI", mixed_md)

        for bad_summary in (
            {"runs": 1, "counted": 2, "kinds": {"input": 10}},
            {"runs": -1, "counted": 0, "kinds": {}},
            {"runs": 1, "counted": -1, "kinds": {}},
            {"runs": True, "counted": 1, "kinds": {"input": 10}},
            {"runs": 1, "counted": True, "kinds": {"input": 10}},
            {"runs": 1, "counted": 1, "kinds": ["input", 10]},
            {"runs": 2, "counted": 1, "kinds": {}},
            {"runs": 2, "counted": 1, "kinds": {"output": "bad", "cost": 42}},
        ):
            with self.subTest(bad_summary=bad_summary):
                bad_md = report_mod.render_report_md({**base_rep, "builder_usage_summary": bad_summary})
                self.assertNotIn("Tokens stated by builder CLI", bad_md)

    def test_readable_builder_tail_masks_before_split_and_bounds_lines(self) -> None:
        from sortie_kit import usage

        res = ExecResult(1, False, 1.0, b"", b"")
        for label, sep in (
            ("U+2028", "\u2028"),
            ("VT", "\x0b"),
            ("FF", "\x0c"),
            ("OSC_CRLF", "\x1b]0;\r\n\x07"),
            ("CRLF", "\r\n"),
        ):
            with self.subTest(sep=label):
                got = loop._readable_builder_tail("codex-jsonl", res, usage.Unwrapped(f"api_key={sep}hunter2secret", {}, None, None))
                joined = "\n".join(got)
                self.assertNotIn("hunter2secret", joined)
                self.assertIn(mask.LEFT_OUT, joined)

        # Last-4 lines and 200-char bounds still hold (masking before cut).
        six_lines = "\n".join([f"line {i} " + ("word " * 60) for i in range(6)])
        bounded = loop._readable_builder_tail("codex-jsonl", res, usage.Unwrapped(six_lines, {}, None, None))
        self.assertEqual(len(bounded), 4)
        self.assertTrue(bounded[0].startswith("line 2 "))
        self.assertTrue(bounded[-1].startswith("line 5 "))
        for ln in bounded:
            self.assertLessEqual(len(ln), 200)
            self.assertTrue(ln.endswith(mask.CUT))

    def test_readable_builder_tail_left_out_only_stderr_fallback_and_differential_subset(self) -> None:
        import itertools as it_mod
        from sortie_kit import usage

        empty_unw = usage.Unwrapped(None, {}, None, None)

        # Shape 1 (no output form): >= TAIL stderr with one tail line masks to ["[left out]"], so fall back to stdout.
        cut_err = b"x" * 9000 + b"\nError: disk full\n"
        with self.subTest(case="no_form_stdout_fallback"):
            self.assertEqual(
                loop._readable_builder_tail(None, ExecResult(1, False, 1.0, b"build failed: missing dep\n", cut_err), empty_unw),
                ["build failed: missing dep"],
            )
        # Gate 118 m1: secret in stdout on the fallback path is still masked across line breaks.
        with self.subTest(case="no_form_stdout_fallback_masks_secret"):
            got_sec = loop._readable_builder_tail(None, ExecResult(1, False, 1.0, b"api_key=\nhunter2secret\n", cut_err), empty_unw)
            self.assertNotIn("hunter2secret", "\n".join(got_sec))
            self.assertEqual(got_sec, ["api_key=", mask.LEFT_OUT])
        # When fallback stdout is empty (via real unwrap) or itself only [left out], keep single [left out]; both empty stays [].
        with self.subTest(case="no_form_empty_or_left_out_fallback"):
            self.assertEqual(
                loop._readable_builder_tail(None, ExecResult(1, False, 1.0, b"", cut_err), usage.unwrap(None, b"")),
                [mask.LEFT_OUT],
            )
            self.assertEqual(
                loop._readable_builder_tail(None, ExecResult(1, False, 1.0, b"y" * 9000 + b"\nhidden\n", cut_err), empty_unw),
                [mask.LEFT_OUT],
            )
            self.assertEqual(
                loop._readable_builder_tail(None, ExecResult(1, False, 1.0, b"", b""), usage.unwrap(None, b"")),
                [],
            )

        # Shape 2 (with output form, real unwrap): >= TAIL JSON error line masks to ["[left out]"]; behave as empty tail ([]).
        cut_json_err = b"x" * 9000 + b'\n{"type":"error"}\n'
        with self.subTest(case="output_form_json_stderr_empty"):
            self.assertEqual(
                loop._readable_builder_tail(
                    "codex-jsonl",
                    ExecResult(1, False, 1.0, b"unused stdout\n", cut_json_err),
                    usage.unwrap("codex-jsonl", b"unused stdout\n"),
                ),
                [],
            )

        # Mixed stderr (at least one visible non-[left out] line) keeps stderr without falling back.
        mixed_err = b"x" * 9000 + b"\nError: disk full\nreal detail\n"
        for form in (None, "codex-jsonl"):
            self.assertEqual(
                loop._readable_builder_tail(form, ExecResult(1, False, 1.0, b"fallback stdout\n", mixed_err), empty_unw),
                [mask.LEFT_OUT, "real detail"],
            )

        # Differential check across 384 stderr inputs: shown stderr lines are always a subsequence/subset of v2.
        prefixes = (b"", b"p" * (mask.TAIL - 10), b"p" * mask.TAIL, b"p" * (mask.TAIL + 100))
        bodies = (
            b"",
            b"\n",
            b"Error: disk full\n",
            b'{"type":"error"}\n',
            b"api_key=\nhunter2secret\n",
            b"api_key=\npassword=\nhunter2secret\n",
            b"Error: disk full\nsecond line\n",
            b'{"type":"error"}\nreal error\n',
            b"\x1b[31ms" + b"k-ab1234567890\n",
            b"ok1\n\x1b[31ms" + b"k-ab1234567890\n",
            b"token=abc123\n",
            b"line1\nline2\nline3\n",
        )
        suffixes = (b"", b"\n", b"\n\n", b'{"msg":"tail"}\n')
        cases = [p + b + s for p, b, s in it_mod.product(prefixes, bodies, suffixes)]
        self.assertGreaterEqual(len(cases), 192)
        for form in (None, "codex-jsonl"):
            for raw_err in cases:
                v2_err = mask.mask_tail(raw_err)
                if form is not None:
                    v2_err = [line for line in v2_err if not line.startswith("{")]
                got_err_only = loop._readable_builder_tail(form, ExecResult(1, False, 1.0, b"", raw_err), empty_unw)
                # Every shown line must appear in v2_err in order (subsequence => subset, zero hidden stderr revealed).
                it = iter(v2_err)
                self.assertTrue(
                    all(line in it for line in got_err_only),
                    f"form={form!r} showed stderr not in v2: got={got_err_only!r}, v2={v2_err!r}",
                )
                self.assertLessEqual(len(got_err_only), len(v2_err))
                if form is None:
                    got_fb = loop._readable_builder_tail(None, ExecResult(1, False, 1.0, b"fallback ok\n", raw_err), empty_unw)
                    if any(line != mask.LEFT_OUT for line in v2_err):
                        self.assertEqual(got_fb, v2_err)
                    else:
                        self.assertEqual(got_fb, ["fallback ok"])

    def test_mask_multiline_masks_before_split_and_preserves_ordinary_text(self) -> None:
        from sortie_kit import review_phase

        for label, sep in (
            ("U+2028", "\u2028"),
            ("U+2029", "\u2029"),
            ("NEL", "\x85"),
            ("VT", "\x0b"),
            ("FF", "\x0c"),
            ("OSC_CRLF", "\x1b]0;\r\n\x07"),
        ):
            with self.subTest(sep=label):
                got = review_phase._mask_multiline(f"api_key={sep}hunter2secret")
                self.assertNotIn("hunter2secret", got)
                self.assertIn(mask.LEFT_OUT, got)

        expected_head = [f"line {i} " + ("word " * 12).rstrip() for i in range(7)]
        ordinary = "\n".join(expected_head) + "\r\n  \nlast " + ("word " * 120)
        got_ord = review_phase._mask_multiline(ordinary)
        lines = got_ord.splitlines()
        self.assertEqual(len(lines), 8)
        self.assertEqual(lines[:7], expected_head)
        self.assertEqual(len(lines[7]), 500)
        self.assertTrue(lines[7].endswith(mask.CUT))
        self.assertGreater(sum(len(ln) for ln in lines), mask.DEFAULT_TOTAL_LEN)
        self.assertEqual(review_phase._mask_multiline("drop_me\nfirst_shown\nkeep_me", limit=24), f"{mask.LEFT_OUT}\nkeep_me")

        # Cutoff landing inside an OSC sequence with embedded CR/LF must not leak after the split.
        osc_across_cut = "a" * 30 + "api_key=\x1b]0;" + "x" * 20 + "\r\nhunter2secret\x07\nsafe tail"
        got_cut = review_phase._mask_multiline(osc_across_cut, limit=40)
        self.assertNotIn("hunter2secret", got_cut)
        self.assertEqual(got_cut, mask.LEFT_OUT)
        osc_valued = "a" * 30 + "api_key=ok\x1b]0;" + "x" * 20 + "\r\nhunter2secret\x07\nsafe tail\nsecond line"
        self.assertEqual(review_phase._mask_multiline(osc_valued, limit=52), f"{mask.LEFT_OUT}\nsecond line")
        self.assertEqual(review_phase._mask_multiline("api_key=\nabc", limit=10), mask.LEFT_OUT)

    def test_host_md_branch_commits_masking_cap_and_unavailable(self) -> None:
        from sortie_kit import git_ops, review_phase
        from sortie_kit.models import Refused

        stats = {"files_touched": 1, "lines_added": 5, "lines_deleted": 1}

        # Zero commits + detached HEAD.
        md0 = review_phase._host_md(BASE, C1, [], stats, "review-run", branch="detached", commits=[])
        self.assertIn("- Live branch: `detached`", md0)
        self.assertIn("## Commits from base to candidate (oldest first; subjects are builder-written)", md0)
        self.assertIn("Total commits: 0", md0)

        # Two commits oldest-first + named branch + secret masking on subject and branch.
        two = [
            (C1, "first task: add parser"),
            (C2, "second task Authorization: Bearer A1b2C3d4E5f6G7h8J9k0"),
        ]
        md2 = review_phase._host_md(
            BASE, C2, [], stats, "review-run",
            branch="feat/Authorization: Bearer Z9y8X7w6V5u4T3s2R1q0",
            commits=two,
        )
        self.assertIn("Total commits: 2", md2)
        self.assertLess(md2.index(f"- `{C1[:12]}` first task: add parser"), md2.index(f"- `{C2[:12]}` second task"))
        self.assertNotIn("A1b2C3d4E5f6G7h8J9k0", md2)
        self.assertNotIn("Z9y8X7w6V5u4T3s2R1q0", md2)
        self.assertIn(mask.LEFT_OUT, md2)

        # 40 commits -> true total 40, first 32 listed, remainder note for 8.
        forty = [(f"{i:040x}", f"commit {i}") for i in range(40)]
        md40 = review_phase._host_md(BASE, forty[-1][0], [], stats, "review-run", branch="main", commits=forty)
        self.assertIn("- Live branch: `main`", md40)
        self.assertIn("Total commits: 40", md40)
        self.assertIn(f"- `{forty[0][0][:12]}` commit 0", md40)
        self.assertIn(f"- `{forty[31][0][:12]}` commit 31", md40)
        self.assertNotIn("commit 32", md40)
        self.assertIn("- ... (8 more commit(s) not listed)", md40)

        # Helper failure returns None and renders unavailable lines without raising.
        orig_git_run = git_ops.git_run
        orig_run_cmd = git_ops.run_command
        orig_mono = git_ops.time.monotonic
        try:
            def _fail_all(repo, args, **kw):
                raise Refused("git failed")
            git_ops.git_run = _fail_all  # type: ignore[assignment]
            b_fail, c_fail = git_ops.git_branch_and_commits(self.repo, BASE, C2)
            self.assertEqual((b_fail, c_fail), (None, None))
            md_unav = review_phase._host_md(BASE, C2, [], stats, "review-run", branch=b_fail, commits=c_fail)
            self.assertIn("- Live branch: unavailable", md_unav)
            self.assertIn("Commit list unavailable.", md_unav)

            # Partial failure: branch fails while commit list succeeds.
            def _fail_branch(repo, args, **kw):
                if args[0] == "branch":
                    raise Refused("branch failed")
                return f"{C1}\x1ffirst\x00{C2}\x1fsecond\x00".encode("utf-8"), False
            git_ops.git_run = _fail_branch  # type: ignore[assignment]
            b_part, c_part = git_ops.git_branch_and_commits(self.repo, BASE, C2)
            self.assertIsNone(b_part)
            self.assertEqual(c_part, [(C1, "first"), (C2, "second")])

            # Partial failure: commit list fails while branch succeeds.
            def _fail_log(repo, args, **kw):
                if args[0] == "branch":
                    return b"feat/ok\n", False
                raise Refused("log failed")
            git_ops.git_run = _fail_log  # type: ignore[assignment]
            self.assertEqual(git_ops.git_branch_and_commits(self.repo, BASE, C2), ("feat/ok", None))

            # Malformed or unterminated commit output fails closed to None (never partial list); empty output is [].
            for bad_raw in (
                f"{C1}\x1fok\x00missing-sep\x00".encode("utf-8"),
                f"{C1}\x1fok\x00notasha\x1fbad\x00".encode("utf-8"),
                f"{C1}\x1fok".encode("utf-8"),
                b"\x00",
                f"{C1}\x1fok\x00\x00".encode("utf-8"),
            ):
                def _bad_log(repo, args, _raw=bad_raw, **kw):
                    return (b"main\n", False) if args[0] == "branch" else (_raw, False)
                git_ops.git_run = _bad_log  # type: ignore[assignment]
                self.assertEqual(git_ops.git_branch_and_commits(self.repo, BASE, C2), ("main", None))

            git_ops.git_run = lambda repo, args, **kw: (b"main\n", False) if args[0] == "branch" else (b"", False)  # type: ignore[assignment]
            self.assertEqual(git_ops.git_branch_and_commits(self.repo, BASE, C2), ("main", []))

            # Invalid input SHAs skip git log while still returning branch.
            seen_cmds: list[str] = []
            def _track_cmds(repo, args, **kw):
                seen_cmds.append(args[0])
                return b"main\n", False
            git_ops.git_run = _track_cmds  # type: ignore[assignment]
            self.assertEqual(git_ops.git_branch_and_commits(self.repo, "HEAD", C2), ("main", None))
            self.assertEqual(seen_cmds, ["branch"])

            # Shared deadline forwards remaining timeout to second call and skips second call when exhausted.
            now = [100.0]
            git_ops.time.monotonic = lambda: now[0]  # type: ignore[assignment]
            timeouts: list[tuple[str, float]] = []
            def _slow_branch(repo, args, **kw):
                timeouts.append((args[0], kw["timeout"]))
                if args[0] == "branch":
                    now[0] += 1.5
                    return b"main\n", False
                return f"{C1}\x1fok\x00".encode("utf-8"), False
            git_ops.git_run = _slow_branch  # type: ignore[assignment]
            b_ok, c_ok = git_ops.git_branch_and_commits(self.repo, BASE, C1, timeout=4.0)
            self.assertEqual((b_ok, c_ok), ("main", [(C1, "ok")]))
            self.assertEqual(timeouts, [("branch", 4.0), ("log", 2.5)])

            timeouts.clear()
            def _exhaust_branch(repo, args, **kw):
                timeouts.append((args[0], kw["timeout"]))
                now[0] += 4.5
                return b"main\n", False
            git_ops.git_run = _exhaust_branch  # type: ignore[assignment]
            self.assertEqual(git_ops.git_branch_and_commits(self.repo, BASE, C1, timeout=4.0), ("main", None))
            self.assertEqual(timeouts, [("branch", 4.0)])

            timeouts.clear()
            self.assertEqual(git_ops.git_branch_and_commits(self.repo, BASE, C1, timeout=0.0), (None, None))
            self.assertEqual(timeouts, [])

            # Truncated git log output fails closed via real git_run -> commits is None.
            git_ops.git_run = orig_git_run  # type: ignore[assignment]
            git_ops.time.monotonic = orig_mono  # type: ignore[assignment]
            def _trunc_run_cmd(argv, **kw):
                if "branch" in argv:
                    return ExecResult(0, False, 0.01, b"main\n", b"")
                return ExecResult(0, False, 0.01, f"{C1}\x1fok\x00".encode("utf-8"), b"", stdout_truncated=True)
            git_ops.run_command = _trunc_run_cmd  # type: ignore[assignment]
            self.assertEqual(git_ops.git_branch_and_commits(self.repo, BASE, C1), ("main", None))
        finally:
            git_ops.git_run = orig_git_run  # type: ignore[assignment]
            git_ops.run_command = orig_run_cmd  # type: ignore[assignment]
            git_ops.time.monotonic = orig_mono  # type: ignore[assignment]

    def test_review_phase_preserves_budget_around_host_metadata(self) -> None:
        # Tight budget (6.0s left before review, MIN_PHASE_BUDGET_SECONDS=5.0): metadata gets at most 1.0s,
        # stage_review gets refreshed remaining budget (5.0s), and review still succeeds instead of budget_exhausted.
        class _BudgetGit(FakeGitOps):
            def __init__(self, heads: list[str], clock: FakeClock, spend: float) -> None:
                super().__init__(heads)
                self._clock = clock
                self._spend = spend
                self.meta_timeouts: list[float] = []

            def branch_and_commits(self, repo: Path, base: str, candidate: str, *, timeout: float = 5.0):
                self.meta_timeouts.append(timeout)
                self._clock.advance(min(self._spend, timeout))
                return None, None

        clock = FakeClock()
        nonces = iter(["runidb1", "n-budget-1"])
        git = _BudgetGit([BASE, C1, C1], clock=clock, spend=1.0)
        # duration_seconds=60, CLEANUP_RESERVE=2 -> 58s usable; builder takes 52s -> 6.0s left before review.
        cfg = self._config(out_dir=self.root / "out-budget-1", duration_seconds=60, review_limit_seconds=60)
        runner = FakeRunner([
            ExecResult(0, False, 52.0, _codex_stdout("built"), b""),
            ExecResult(0, False, 1.0, _claude_stdout(_review_payload(C1, "n-budget-1", verdict="ACCEPT")), b""),
        ], clock=clock)
        res = loop.run_loop(cfg, runner=runner, git_ops=git, admission=LocalAdmission(stream=io.StringIO()), clock=clock, nonce_fn=lambda: next(nonces))
        self.assertTrue(res["accepted"])
        self.assertEqual(git.meta_timeouts, [1.0])
        self.assertAlmostEqual(git.staged_calls[0]["seconds"], 5.0, places=3)
        self.assertIn("- Live branch: unavailable", git.staged_calls[0]["host_md_text"])

        # Zero surplus above MIN_PHASE_BUDGET_SECONDS (5.0s left): metadata query is skipped completely.
        clock2 = FakeClock()
        nonces2 = iter(["runidb2", "n-budget-2"])
        git2 = _BudgetGit([BASE, C1, C1], clock=clock2, spend=1.0)
        cfg2 = self._config(out_dir=self.root / "out-budget-2", duration_seconds=60, review_limit_seconds=60)
        runner2 = FakeRunner([
            ExecResult(0, False, 53.0, _codex_stdout("built"), b""),
            ExecResult(0, False, 1.0, _claude_stdout(_review_payload(C1, "n-budget-2", verdict="ACCEPT")), b""),
        ], clock=clock2)
        res2 = loop.run_loop(cfg2, runner=runner2, git_ops=git2, admission=LocalAdmission(stream=io.StringIO()), clock=clock2, nonce_fn=lambda: next(nonces2))
        self.assertTrue(res2["accepted"])
        self.assertEqual(git2.meta_timeouts, [])
        self.assertAlmostEqual(git2.staged_calls[0]["seconds"], 5.0, places=3)

    def test_throwaway_repos_executable_readonly_failure_and_helper(self) -> None:
        from sortie_kit import git_ops
        from sortie_kit.models import Refused

        # 1. Executable staging calls init_throwaway_repos; on success HOST.md has no unavailable line.
        clock = FakeClock()
        nonces = iter(["run-tr-1", "n-tr-1"])
        git_exec = FakeGitOps([BASE, C1, C1])
        runner = FakeRunner([
            ExecResult(0, False, 5.0, _codex_stdout("built"), b""),
            ExecResult(0, False, 2.0, _claude_stdout(_review_payload(C1, "n-tr-1", verdict="ACCEPT")), b""),
        ], clock=clock)
        res = loop.run_loop(
            self._config(out_dir=self.root / "out-tr-1"), runner=runner, git_ops=git_exec,
            admission=LocalAdmission(stream=io.StringIO()), clock=clock, nonce_fn=lambda: next(nonces),
        )
        self.assertTrue(res["accepted"])
        self.assertEqual(len(git_exec.throwaway_calls), 1)
        self.assertNotIn("Throwaway Git repositories: unavailable", git_exec.staged_calls[0]["host_md_text"])
        self.assertIn("repos/r1", git_exec.staged_calls[0]["review_md_text"])

        # 2. Failure to create throwaway repos records unavailable line in HOST.md and omits repos/r1 from REVIEW.md.
        clock2 = FakeClock()
        nonces2 = iter(["run-tr-2", "n-tr-2"])
        git_fail = FakeGitOps([BASE, C1, C1])
        git_fail.throwaway_ok = False
        runner2 = FakeRunner([
            ExecResult(0, False, 5.0, _codex_stdout("built"), b""),
            ExecResult(0, False, 2.0, _claude_stdout(_review_payload(C1, "n-tr-2", verdict="ACCEPT")), b""),
        ], clock=clock2)
        res2 = loop.run_loop(
            self._config(out_dir=self.root / "out-tr-2"), runner=runner2, git_ops=git_fail,
            admission=LocalAdmission(stream=io.StringIO()), clock=clock2, nonce_fn=lambda: next(nonces2),
        )
        self.assertTrue(res2["accepted"])
        self.assertEqual(len(git_fail.throwaway_calls), 1)
        self.assertIn("- Throwaway Git repositories: unavailable", git_fail.staged_calls[0]["host_md_text"])
        self.assertNotIn("repos/r1", git_fail.staged_calls[0]["review_md_text"])
        self.assertIn("No throwaway Git repository is available", git_fail.staged_calls[0]["review_md_text"])

        # 3. Read-only staging does NOT call init_throwaway_repos and emits no unavailable line.
        clock3 = FakeClock()
        nonces3 = iter(["run-tr-3", "n-tr-3"])
        git_ro = FakeGitOps([BASE, C1, C1])
        ro_reviewer = Seat("reviewer", "claude", "claude-sonnet-5-5", "claude", "review-read", "/bin/claude", ("--print", "{model}", "{prompt}"), "claude-stream")
        ro_payload = _review_payload(C1, "n-tr-3", verdict="ACCEPT")
        ro_obj = json.loads(ro_payload.split("\n")[2])
        ro_obj["runs"] = []
        b_m, e_m = review.make_markers("n-tr-3")
        ro_text = f"Reviewed.\n{b_m}\n{json.dumps(ro_obj)}\n{e_m}\n"
        runner3 = FakeRunner([
            ExecResult(0, False, 5.0, _codex_stdout("built"), b""),
            ExecResult(0, False, 2.0, _claude_stdout(ro_text), b""),
        ], clock=clock3)
        res3 = loop.run_loop(
            self._config(out_dir=self.root / "out-tr-3", reviewer=ro_reviewer), runner=runner3, git_ops=git_ro,
            admission=LocalAdmission(stream=io.StringIO()), clock=clock3, nonce_fn=lambda: next(nonces3),
        )
        self.assertTrue(res3["accepted"])
        self.assertEqual(git_ro.throwaway_calls, [])
        self.assertNotIn("Throwaway Git repositories", git_ro.staged_calls[0]["host_md_text"])

        # 4. git_ops.init_throwaway_repos cleans up partial repos on failure and respects 0 timeout.
        orig_git_run = git_ops.git_run
        try:
            scratch_a = self.root / "tr-zero"
            scratch_a.mkdir()
            calls: list[list[str]] = []
            git_ops.git_run = lambda repo, args, **kw: (calls.append(args), (b"", False))[1]  # type: ignore[assignment]
            self.assertFalse(git_ops.init_throwaway_repos(scratch_a, timeout=0.0))
            self.assertEqual(calls, [])
            self.assertFalse((scratch_a / "repos").exists())

            scratch_b = self.root / "tr-partial"
            scratch_b.mkdir()
            def _fail_r2(repo, args, **kw):
                if repo.name == "r2":
                    raise Refused("r2 failed")
                (repo / ".git").mkdir()
                (repo / ".git" / "config").write_text("[core]\n", encoding="utf-8")
                return b"", False
            git_ops.git_run = _fail_r2  # type: ignore[assignment]
            self.assertFalse(git_ops.init_throwaway_repos(scratch_b, timeout=5.0))
            self.assertFalse((scratch_b / "repos").exists())
        finally:
            git_ops.git_run = orig_git_run  # type: ignore[assignment]

    def test_cli_test_cmd_reaches_prompt_admission_report_refresh_and_refuses_bad_input(self) -> None:
        from contextlib import redirect_stderr, redirect_stdout
        import os

        which = lambda exe: f"/usr/bin/{exe}" if exe in ("codex", "claude") else None

        # 1. Refusal at CLI parsing for non-printable/UNSEEN/NO_TEXT chars, backticks, and >500 chars.
        for bad, expected_reason in (
            ("pytest\nnext", "printable characters and plain spaces"),
            ("\npytest", "printable characters and plain spaces"),
            ("pytest\n", "printable characters and plain spaces"),
            ("pytest\rnext", "printable characters and plain spaces"),
            ("pytest\u2028next", "printable characters and plain spaces"),
            ("pytest `id`", "backticks"),
            ("pytest\x1b[2K", "printable characters and plain spaces"),
            ("pytest\t-q", "printable characters and plain spaces"),
            ("\tpytest", "printable characters and plain spaces"),
            ("pytest\t", "printable characters and plain spaces"),
            ("pytest\u200b-q", "printable characters and plain spaces"),
            ("pytest\u00a0-q", "printable characters and plain spaces"),
            ("pytest\u034f-q", "printable characters and plain spaces"),
            ("pytest a\ufffdb", "printable characters and plain spaces"),
            ("a" * 501, "500 characters"),
        ):
            git_bad = FakeGitOps([BASE])
            err_buf = io.StringIO()
            with redirect_stderr(err_buf):
                rc = cli.main(
                    ["run", str(self.repo), str(self.direction), "--builder", "codex:gpt-6.1-sol", "--test-cmd", bad],
                    which=which, git_ops=git_bad,
                )
            self.assertEqual(rc, 2, repr(bad))
            self.assertIn("sortie: refused:", err_buf.getvalue())
            self.assertIn("--test-cmd", err_buf.getvalue())
            self.assertIn(expected_reason, err_buf.getvalue(), repr(bad))
            self.assertEqual(git_bad.staged_calls, [])

        # 2. End-to-end CLI -> RunConfig -> LocalAdmission (masked) -> REVIEW.md (initial + post-setup refresh) -> report.json.
        class _FdTemp(FakeTemp):
            def __init__(self, path: str) -> None:
                super().__init__(path)
                self.fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)

            def remove(self, seconds: float = 10.0) -> bool:
                if self.fd is not None:
                    os.close(self.fd)
                    self.fd = None
                return super().remove(seconds=seconds)

        class _FdGit(FakeGitOps):
            def __init__(self, heads: list[str], stage_root: Path) -> None:
                super().__init__(heads)
                self.stage_root = stage_root

            def make_temp(self, repo: Path) -> _FdTemp:
                d = self.stage_root / f"stage-{len(self.temps)}"
                d.mkdir()
                t = _FdTemp(str(d))
                self.temps.append(t)
                return t

        stage_root = self.root / "stages"
        stage_root.mkdir()
        out_dir = self.root / "out-test-cmd"
        cmd_with_secret = ".venv/bin/pytest -q --token plainsecret99"
        expected_line = f"- The project's tests run from candidate/ with: {cmd_with_secret}"

        class _AcceptRunner(FakeRunner):
            def __init__(self, git_ref: _FdGit) -> None:
                super().__init__([])
                self.git_ref = git_ref
                self.refreshed_review_md: str | None = None

            def run(self, argv: list[str], *, cwd: Path, timeout_seconds: float, env=None) -> ExecResult:
                self.calls.append({"argv": argv, "cwd": cwd, "timeout": timeout_seconds, "env": env})
                if argv[0] == "/usr/bin/codex":
                    return ExecResult(0, False, 5.0, _codex_stdout("built"), b"")
                if argv[:2] == ["/bin/sh", "-c"]:
                    return ExecResult(0, False, 1.0, b"setup ok", b"")
                # Reviewer invocation: read refreshed REVIEW.md from scratch dir and extract nonce.
                review_md_path = cwd / "REVIEW.md"
                self.refreshed_review_md = review_md_path.read_text(encoding="utf-8")
                nonce = self.refreshed_review_md.split("===BEGIN-SORTIE-REVIEW-", 1)[1].split("===", 1)[0]
                return ExecResult(0, False, 2.0, _claude_stdout(_review_payload(C1, nonce, verdict="ACCEPT")), b"")

        git_ok = _FdGit([BASE, C1, C1], stage_root)
        runner_ok = _AcceptRunner(git_ok)
        admit_buf = io.StringIO()
        out_buf = io.StringIO()
        with redirect_stdout(out_buf):
            rc = cli.main(
                [
                    "run", str(self.repo), str(self.direction),
                    "--builder", "codex:gpt-6.1-sol",
                    "--setup-cmd", "ln -s /prepared/.venv .venv",
                    "--test-cmd", cmd_with_secret,
                    "--out", str(out_dir),
                ],
                which=which, runner=runner_ok, git_ops=git_ok, admission=LocalAdmission(stream=admit_buf),
            )
        self.assertEqual(rc, 0)
        # Host ran builder, setup_cmd, and reviewer (3 calls) - never ran test_cmd itself.
        self.assertEqual(len(runner_ok.calls), 3)
        self.assertEqual(runner_ok.calls[1]["argv"], ["/bin/sh", "-c", "ln -s /prepared/.venv .venv"])
        self.assertIn("--effort", runner_ok.calls[2]["argv"])
        self.assertEqual(runner_ok.calls[2]["argv"][runner_ok.calls[2]["argv"].index("--effort") + 1], "high")
        # Both initial staged REVIEW.md and post-setup refreshed REVIEW.md carry the verbatim test-cmd line.
        self.assertIn(expected_line, git_ok.staged_calls[0]["review_md_text"])
        self.assertIsNotNone(runner_ok.refreshed_review_md)
        self.assertIn(expected_line, runner_ok.refreshed_review_md or "")
        # Admission output and report.json record masked setup_cmd/test_cmd and state accurately what runs.
        admit_text = admit_buf.getvalue()
        setup_lines_exec = [ln for ln in admit_text.splitlines() if ln.strip().startswith("setup_cmd:")]
        test_lines_exec = [ln for ln in admit_text.splitlines() if ln.strip().startswith("test_cmd:")]
        self.assertEqual(len(setup_lines_exec), 1)
        self.assertIn("(runs on host in candidate/)", setup_lines_exec[0])
        self.assertNotIn("would run", setup_lines_exec[0])
        self.assertNotIn("ignored in read-only review", setup_lines_exec[0])
        self.assertEqual(len(test_lines_exec), 1)
        self.assertIn("(stated in REVIEW.md; not run by host)", test_lines_exec[0])
        self.assertNotIn("would be stated", test_lines_exec[0])
        self.assertNotIn("plainsecret99", admit_text)
        self.assertIn("--effort high", admit_text)
        rep = json.loads((out_dir / "report.json").read_text(encoding="utf-8"))
        self.assertEqual(rep["admission"].get("setup_cmd"), "ln -s /prepared/.venv .venv")
        self.assertIn("test_cmd", rep["admission"])
        self.assertNotIn("plainsecret99", rep["admission"]["test_cmd"])
        self.assertIn(mask.LEFT_OUT, rep["admission"]["test_cmd"])
        self.assertEqual(rep["reviewer"]["model"], "opus")
        self.assertEqual(rep["reviewer"]["model_resolution"], "alias")
        self.assertEqual(rep["reviewer"]["effort"], "high")
        self.assertNotIn("outcome", rep["reviewer"])
        self.assertNotIn("override_hint", rep["reviewer"])
        self.assertEqual(rep["reviewer"]["model_id_status"], "alias opus, id not observed")
        self.assertNotIn("observed_model", rep["reviewer"])
        self.assertIn("--effort", rep["reviewer"]["argv_template"])
        self.assertEqual(
            rep["reviewer"]["argv_template"][rep["reviewer"]["argv_template"].index("--effort") + 1],
            "high",
        )

        # 3. Read-only mode: --setup-cmd and --test-cmd are ignored in admission/report and omitted from REVIEW.md.
        admit_ro = io.StringIO()
        git_ro = FakeGitOps([BASE])
        rc_ro = cli.main(
            [
                "run", str(self.repo), str(self.direction),
                "--builder", "codex:gpt-6.1-sol", "--reviewer-reads",
                "--setup-cmd", "ln -s /prepared/.venv .venv",
                "--test-cmd", ".venv/bin/pytest -q", "--dry-run",
            ],
            which=which, git_ops=git_ro, admission=LocalAdmission(stream=admit_ro),
        )
        self.assertEqual(rc_ro, 0)
        admit_ro_text = admit_ro.getvalue()
        setup_lines_ro = [ln for ln in admit_ro_text.splitlines() if ln.strip().startswith("setup_cmd:")]
        test_lines_ro = [ln for ln in admit_ro_text.splitlines() if ln.strip().startswith("test_cmd:")]
        self.assertEqual(len(setup_lines_ro), 1)
        self.assertIn("(ignored in read-only review)", setup_lines_ro[0])
        self.assertNotIn("runs on host", setup_lines_ro[0])
        self.assertNotIn("would", setup_lines_ro[0])
        self.assertEqual(len(test_lines_ro), 1)
        self.assertIn("(ignored in read-only review)", test_lines_ro[0])
        self.assertNotIn("stated in REVIEW.md", test_lines_ro[0])
        self.assertNotIn("would", test_lines_ro[0])
        self.assertIn("--effort high", admit_ro_text)
        ro_seat = Seat("reviewer", "claude", "claude-sonnet-5-5", "claude", "review-read", "/usr/bin/claude", ("--effort", "xhigh", "{prompt}"), "claude-stream")
        admit_rec_ro = LocalAdmission(stream=io.StringIO()).authorize(
            self._config(reviewer=ro_seat, setup_cmd="ln -s /prepared/.venv .venv", test_cmd=".venv/bin/pytest -q")
        )
        self.assertNotIn("setup_cmd", admit_rec_ro)
        self.assertNotIn("test_cmd", admit_rec_ro)

        # 4. Executable --dry-run: summary lines use prospective wording ("would ...").
        admit_dry = io.StringIO()
        rc_dry = cli.main(
            [
                "run", str(self.repo), str(self.direction),
                "--builder", "codex:gpt-6.1-sol",
                "--setup-cmd", "ln -s /prepared/.venv .venv",
                "--test-cmd", ".venv/bin/pytest -q", "--dry-run",
            ],
            which=which, git_ops=FakeGitOps([BASE]), admission=LocalAdmission(stream=admit_dry),
        )
        self.assertEqual(rc_dry, 0)
        dry_text = admit_dry.getvalue()
        setup_lines_dry = [ln for ln in dry_text.splitlines() if ln.strip().startswith("setup_cmd:")]
        test_lines_dry = [ln for ln in dry_text.splitlines() if ln.strip().startswith("test_cmd:")]
        self.assertEqual(len(setup_lines_dry), 1)
        self.assertIn("(would run on host in candidate/)", setup_lines_dry[0])
        self.assertNotIn("(runs on host in candidate/)", setup_lines_dry[0])
        self.assertEqual(len(test_lines_dry), 1)
        self.assertIn("(would be stated in REVIEW.md; not run by host)", test_lines_dry[0])
        self.assertNotIn("(stated in REVIEW.md; not run by host)", test_lines_dry[0])

        # 5. Programmatic RunConfig with invalid test_cmd: refused in preflight before Git, admission, or builder.
        from sortie_kit.models import Refused

        class _SpyGit(FakeGitOps):
            def __init__(self, heads: list[str]) -> None:
                super().__init__(heads)
                self.git_calls: list[str] = []

            def head(self, repo: Path, *, timeout: float = 30.0) -> str:
                self.git_calls.append("head")
                return super().head(repo, timeout=timeout)

            def check_export_bounds(self, repo: Path, commit: str, *, timeout: float = 15.0, label: str = "baseline commit") -> tuple[int, int]:
                self.git_calls.append("check_export_bounds")
                return super().check_export_bounds(repo, commit, timeout=timeout, label=label)

        prog_runner = FakeRunner([])
        prog_git = _SpyGit([BASE])
        prog_admit_buf = io.StringIO()
        with self.assertRaises(Refused) as ctx_prog:
            loop.run_loop(
                self._config(test_cmd="x\ny"),
                runner=prog_runner, git_ops=prog_git, admission=LocalAdmission(stream=prog_admit_buf),
            )
        self.assertIn("printable characters and plain spaces", str(ctx_prog.exception))
        self.assertEqual(prog_runner.calls, [])
        self.assertEqual(prog_admit_buf.getvalue(), "")
        self.assertEqual(prog_git.git_calls, [])
        self.assertEqual(prog_git.staged_calls, [])

        class _CustomAdmit:
            def __init__(self) -> None:
                self.called = False

            def authorize(self, cfg: RunConfig) -> dict:
                self.called = True
                return {"kind": "custom"}

        custom_admit = _CustomAdmit()
        custom_runner = FakeRunner([])
        with self.assertRaises(Refused) as ctx_custom:
            loop.run_loop(
                self._config(test_cmd="pytest\x1b[31m"),
                runner=custom_runner, git_ops=FakeGitOps([BASE]), admission=custom_admit,
            )
        self.assertIn("printable characters and plain spaces", str(ctx_custom.exception))
        self.assertEqual(custom_runner.calls, [])
        self.assertFalse(custom_admit.called)

    def test_reviewer_resolution_dry_run_ran_and_observed_model_persistence(self) -> None:
        which = lambda exe: f"/usr/bin/{exe}" if exe in {"claude", "codex", "agy"} else None

        def _cl_stream(text: str, *, init_m: str | None = None, asst_m: str | None = None, mu: dict | None = None) -> bytes:
            rows = []
            if init_m is not None:
                rows.append({"type": "system", "subtype": "init", "model": init_m})
            if asst_m is not None:
                rows.append({"type": "assistant", "message": {"model": asst_m, "usage": {"input_tokens": 10, "output_tokens": 5}}})
            res: dict = {"type": "result", "subtype": "success", "is_error": False, "result": text, "usage": {"input_tokens": 10, "output_tokens": 5}}
            if mu is not None:
                res["modelUsage"] = mu
            rows.append(res)
            return ("\n".join(json.dumps(r) for r in rows) + "\n").encode()

        # 1. Dry-run prints effective provider, model, effort, resolution with zero API calls.
        for label, extra_args, exp in (
            ("alias", ["--builder", "codex:gpt-6.1-sol"], ("claude", "opus", "high", "alias")),
            ("alias-from-agy", ["--builder", "agy:gemini-4-neon-xhigh"], ("claude", "opus", "high", "alias")),
            ("pin-agy-auto", ["--builder", "claude"], ("agy", "gemini-4-neon-medium", "medium", "pin")),
            ("pin-codex-explicit", ["--builder", "claude", "--reviewer", "codex"], ("codex", "gpt-6.3-astra", "medium", "pin")),
            ("pin-agy", ["--builder", "claude", "--reviewer", "agy"], ("agy", "gemini-4-neon-medium", "medium", "pin")),
            ("pin-agy-ro", ["--builder", "claude", "--reviewer", "agy", "--reviewer-reads"], ("agy", "gemini-4-neon-medium", "medium", "pin")),
            ("explicit", ["--builder", "codex:gpt-6.1-sol", "--reviewer", "claude:claude-sonnet-5-5"], ("claude", "claude-sonnet-5-5", "high", "explicit")),
            ("explicit-codex", ["--builder", "claude", "--reviewer", "codex:gpt-6.1-sol"], ("codex", "gpt-6.1-sol", "medium", "explicit")),
        ):
            buf = io.StringIO()
            rc = cli.main(
                ["run", str(self.repo), str(self.direction), *extra_args, "--dry-run"],
                which=which, git_ops=FakeGitOps([BASE]), admission=LocalAdmission(stream=buf),
            )
            self.assertEqual(rc, 0, label)
            txt = buf.getvalue()
            self.assertIn(f"provider={exp[0]}", txt, label)
            self.assertIn(f"model={exp[1]}", txt, label)
            self.assertIn(f"effort={exp[2]}", txt, label)
            self.assertIn(f"resolution={exp[3]}", txt, label)
        # Without agy installed, --builder claude falls back to codex.
        which_no_agy = lambda exe: f"/usr/bin/{exe}" if exe in {"claude", "codex"} else None
        buf_fb = io.StringIO()
        self.assertEqual(
            cli.main(["run", str(self.repo), str(self.direction), "--builder", "claude", "--dry-run"], which=which_no_agy, git_ops=FakeGitOps([BASE]), admission=LocalAdmission(stream=buf_fb)),
            0,
        )
        self.assertIn("provider=codex", buf_fb.getvalue())
        self.assertIn("model=gpt-6.3-astra", buf_fb.getvalue())

        class _NonceRunner:
            def __init__(self, git_obj: FakeGitOps, handlers: list) -> None:
                self.git_obj = git_obj
                self.handlers = list(handlers)
                self.calls: list[dict] = []

            def run(self, argv: list[str], *, cwd: Path, timeout_seconds: float, env=None) -> ExecResult:
                self.calls.append({"argv": argv, "cwd": cwd, "timeout": timeout_seconds, "env": env})
                fn = self.handlers.pop(0)
                if callable(fn):
                    md = self.git_obj.staged_calls[-1]["review_md_text"]
                    nonce = md.split("===BEGIN-SORTIE-REVIEW-", 1)[1].split("===", 1)[0]
                    return fn(nonce)
                return fn

        # 2. Live run (no --reviewer): alias opus with concrete observed id in assistant (echoed "opus" in init skipped).
        out_obs = self.root / "out-obs"
        g_obs = FakeGitOps([BASE, C1, C1, C1])
        r_obs = _NonceRunner(g_obs, [
            ExecResult(0, False, 3.0, _codex_stdout("done"), b""),
            lambda n: ExecResult(0, False, 2.0, _cl_stream(_review_payload(C1, n), init_m="opus", asst_m="claude-opus-5-5"), b""),
        ])
        rc_obs = cli.main(
            ["run", str(self.repo), str(self.direction), "--builder", "codex:gpt-6.1-sol", "--out", str(out_obs)],
            which=which, runner=r_obs, git_ops=g_obs, admission=LocalAdmission(stream=io.StringIO()),
        )
        self.assertEqual(rc_obs, 0)
        rep_obs = json.loads((out_obs / "report.json").read_text(encoding="utf-8"))
        md_obs = (out_obs / "report.md").read_text(encoding="utf-8")
        self.assertEqual(rep_obs["reviewer"]["provider"], "claude")
        self.assertEqual(rep_obs["reviewer"]["model"], "opus")
        self.assertEqual(rep_obs["reviewer"].get("observed_model"), "claude-opus-5-5")
        self.assertEqual(rep_obs["reviewer"].get("observed_models"), ["claude-opus-5-5"])
        self.assertEqual(rep_obs["reviewer"].get("observed_models_by_round"), [{"round": 0, "models": ["claude-opus-5-5"]}])
        self.assertEqual(rep_obs["reviewer"]["effort"], "high")
        self.assertEqual(rep_obs["reviewer"]["model_resolution"], "alias")
        self.assertNotIn("outcome", rep_obs["reviewer"])
        self.assertNotIn("override_hint", rep_obs["reviewer"])
        self.assertIn("observed=`claude-opus-5-5`", md_obs)
        self.assertIn("effort=`high`", md_obs)
        self.assertIn("resolution=`alias`", md_obs)
        self.assertNotIn("Reviewer outcome:", md_obs)

        # 3. Explicit --reviewer claude:sonnet echoing "sonnet" only -> reports "alias sonnet, id not observed"; builder alias filtering too (R3-m4).
        out_son = self.root / "out-son"
        g_son = FakeGitOps([BASE, C1, C1, C1])
        r_son = _NonceRunner(g_son, [
            ExecResult(0, False, 2.0, _cl_stream("done", init_m="opus", asst_m="opus"), b""),
            lambda n: ExecResult(0, False, 2.0, _cl_stream(_review_payload(C1, n), init_m="sonnet", asst_m="sonnet"), b""),
        ])
        rc_son = cli.main(
            ["run", str(self.repo), str(self.direction), "--builder", "claude:opus", "--reviewer", "claude:sonnet", "--allow-same-family", "--out", str(out_son)],
            which=which, runner=r_son, git_ops=g_son, admission=LocalAdmission(stream=io.StringIO()),
        )
        self.assertEqual(rc_son, 0)
        rep_son = json.loads((out_son / "report.json").read_text(encoding="utf-8"))
        md_son = (out_son / "report.md").read_text(encoding="utf-8")
        self.assertNotIn("observed_model", rep_son["reviewer"])
        self.assertNotIn("observed_model", rep_son["rounds"][0]["builder_usage"])
        self.assertEqual(rep_son["reviewer"]["model_id_status"], "alias sonnet, id not observed")
        self.assertIn("alias sonnet, id not observed", md_son)

        # 4. Multi-round persistence: R0 observes claude-opus-5-5 (CHANGES), R1 exits 1 with no id -> R0 id preserved, fixed host error, override_hint + round-1 log paths!
        out_mr1 = self.root / "out-mr1"
        f1 = {"id": "F1", "severity": "major", "location": "a.py:1", "claim": "bug", "evidence": "fail", "recommendation": "fix", "requirement": 1}
        g_mr1 = FakeGitOps([BASE, C1, C1, C1, C2, C2, C2])
        r_mr1 = _NonceRunner(g_mr1, [
            ExecResult(0, False, 2.0, _codex_stdout("v1"), b""),
            lambda n: ExecResult(0, False, 2.0, _cl_stream(_review_payload(C1, n, verdict="CHANGES", findings=[f1], req_status="not_met"), asst_m="claude-opus-5-5"), b""),
            ExecResult(0, False, 2.0, _codex_stdout("v2"), b""),
            ExecResult(1, False, 1.0, b"", b"[claude-code:unrecognized_model] unknown model opus\n"),
        ])
        rc_mr1 = cli.main(
            ["run", str(self.repo), str(self.direction), "--builder", "codex:gpt-6.1-sol", "--out", str(out_mr1)],
            which=which, runner=r_mr1, git_ops=g_mr1, admission=LocalAdmission(stream=io.StringIO()),
        )
        self.assertEqual(rc_mr1, 1)
        rep_mr1 = json.loads((out_mr1 / "report.json").read_text(encoding="utf-8"))
        md_mr1 = (out_mr1 / "report.md").read_text(encoding="utf-8")
        self.assertEqual(rep_mr1["stop_reason"], "review_invalid")
        self.assertNotIn("outcome", rep_mr1["reviewer"])
        self.assertEqual(rep_mr1["reviewer"].get("observed_model"), "claude-opus-5-5")
        self.assertEqual(rep_mr1["reviewer"].get("observed_models_by_round"), [{"round": 0, "models": ["claude-opus-5-5"]}])
        self.assertEqual(rep_mr1["reviewer"].get("model_id_status"), "round 0: claude-opus-5-5; round 1: id not observed")
        self.assertEqual(rep_mr1["reviewer"].get("override_hint"), "pass --reviewer AGENT:MODEL to override")
        exp_mr1_logs = [str(out_mr1.resolve() / "round-1-review.stdout.log"), str(out_mr1.resolve() / "round-1-review.stderr.log")]
        self.assertEqual(rep_mr1["reviewer"].get("override_hint_logs"), exp_mr1_logs)
        self.assertEqual(rep_mr1["rounds"][1]["review"]["error"], "reviewer exited 1")
        self.assertNotIn("CLI output:", md_mr1)
        self.assertIn("(round 0: claude-opus-5-5; round 1: id not observed)", md_mr1)
        self.assertIn(f"- Reviewer override: pass --reviewer AGENT:MODEL to override (logs: `{exp_mr1_logs[0]}`, `{exp_mr1_logs[1]}`)", md_mr1)

        # 5a. Multi-round persistence: R0 observes claude-opus-5-5 (CHANGES), R1 emits assistant model claude-opus-5-6 then times out -> both ids preserved, no override_hint!
        out_mr2 = self.root / "out-mr2"
        g_mr2 = FakeGitOps([BASE, C1, C1, C1, C2, C2, C2])
        partial_asst = (json.dumps({"type": "assistant", "message": {"model": "claude-opus-5-6", "content": "checking"}}) + "\n").encode()
        r_mr2 = _NonceRunner(g_mr2, [
            ExecResult(0, False, 2.0, _codex_stdout("v1"), b""),
            lambda n: ExecResult(0, False, 2.0, _cl_stream(_review_payload(C1, n, verdict="CHANGES", findings=[f1], req_status="not_met"), asst_m="claude-opus-5-5"), b""),
            ExecResult(0, False, 2.0, _codex_stdout("v2"), b""),
            ExecResult(None, True, 600.0, partial_asst, b""),
        ])
        rc_mr2 = cli.main(
            ["run", str(self.repo), str(self.direction), "--builder", "codex:gpt-6.1-sol", "--out", str(out_mr2)],
            which=which, runner=r_mr2, git_ops=g_mr2, admission=LocalAdmission(stream=io.StringIO()),
        )
        self.assertEqual(rc_mr2, 1)
        rep_mr2 = json.loads((out_mr2 / "report.json").read_text(encoding="utf-8"))
        md_mr2 = (out_mr2 / "report.md").read_text(encoding="utf-8")
        self.assertEqual(rep_mr2["stop_reason"], "review_timeout")
        self.assertEqual(rep_mr2["reviewer"].get("observed_models_by_round"), [{"round": 0, "models": ["claude-opus-5-5"]}, {"round": 1, "models": ["claude-opus-5-6"]}])
        self.assertNotIn("override_hint", rep_mr2["reviewer"])
        self.assertIn("(round 0: claude-opus-5-5; round 1: claude-opus-5-6)", md_mr2)

        # 5b. Multi-round: R0 observes claude-opus-5-5, R1 times out with NO observed id -> review_timeout + fixed host error + override_hint & logs.
        out_mr2b = self.root / "out-mr2b"
        g_mr2b = FakeGitOps([BASE, C1, C1, C1, C2, C2, C2])
        r_mr2b = _NonceRunner(g_mr2b, [
            ExecResult(0, False, 2.0, _codex_stdout("v1"), b""),
            lambda n: ExecResult(0, False, 2.0, _cl_stream(_review_payload(C1, n, verdict="CHANGES", findings=[f1], req_status="not_met"), asst_m="claude-opus-5-5"), b""),
            ExecResult(0, False, 2.0, _codex_stdout("v2"), b""),
            ExecResult(None, True, 600.0, b"", b""),
        ])
        rc_mr2b = cli.main(
            ["run", str(self.repo), str(self.direction), "--builder", "codex:gpt-6.1-sol", "--out", str(out_mr2b)],
            which=which, runner=r_mr2b, git_ops=g_mr2b, admission=LocalAdmission(stream=io.StringIO()),
        )
        self.assertEqual(rc_mr2b, 1)
        rep_mr2b = json.loads((out_mr2b / "report.json").read_text(encoding="utf-8"))
        self.assertEqual(rep_mr2b["stop_reason"], "review_timeout")
        self.assertEqual(rep_mr2b["reviewer"]["model_id_status"], "round 0: claude-opus-5-5; round 1: id not observed")
        self.assertEqual(rep_mr2b["reviewer"].get("override_hint"), "pass --reviewer AGENT:MODEL to override")
        self.assertEqual(rep_mr2b["rounds"][1]["review"]["error"], "review timed out")

        # 5c. R2-m4: R0 observes claude-opus-5-5 (CHANGES), R1 completes (ACCEPT) with NO observed id -> report.md keeps round attribution & no override_hint!
        out_mr2c = self.root / "out-mr2c"
        g_mr2c = FakeGitOps([BASE, C1, C1, C1, C2, C2, C2])
        r_mr2c = _NonceRunner(g_mr2c, [
            ExecResult(0, False, 2.0, _codex_stdout("v1"), b""),
            lambda n: ExecResult(0, False, 2.0, _cl_stream(_review_payload(C1, n, verdict="CHANGES", findings=[f1], req_status="not_met"), asst_m="claude-opus-5-5"), b""),
            ExecResult(0, False, 2.0, _codex_stdout("v2"), b""),
            lambda n: ExecResult(0, False, 2.0, _cl_stream(_review_payload(C2, n, verdict="ACCEPT", prior=[{"id": "F1", "resolved": True, "reason": "fixed"}])), b""),
        ])
        rc_mr2c = cli.main(
            ["run", str(self.repo), str(self.direction), "--builder", "codex:gpt-6.1-sol", "--out", str(out_mr2c)],
            which=which, runner=r_mr2c, git_ops=g_mr2c, admission=LocalAdmission(stream=io.StringIO()),
        )
        self.assertEqual(rc_mr2c, 0)
        rep_mr2c = json.loads((out_mr2c / "report.json").read_text(encoding="utf-8"))
        md_mr2c = (out_mr2c / "report.md").read_text(encoding="utf-8")
        self.assertEqual(rep_mr2c["reviewer"].get("observed_models_by_round"), [{"round": 0, "models": ["claude-opus-5-5"]}])
        self.assertEqual(rep_mr2c["reviewer"]["model_id_status"], "round 0: claude-opus-5-5; round 1: id not observed")
        self.assertNotIn("override_hint", rep_mr2c["reviewer"])
        self.assertIn("(round 0: claude-opus-5-5; round 1: id not observed)", md_mr2c)

        # 5d. Multi-round distinct observed ids + multiple ids within one round (R3-m2): Markdown renders all!
        out_mr3 = self.root / "out-mr3"
        g_mr3 = FakeGitOps([BASE, C1, C1, C1, C2, C2, C2])
        r_mr3 = _NonceRunner(g_mr3, [
            ExecResult(0, False, 2.0, _codex_stdout("v1"), b""),
            lambda n: ExecResult(0, False, 2.0, _cl_stream(_review_payload(C1, n, verdict="CHANGES", findings=[f1], req_status="not_met"), asst_m="claude-opus-5-5"), b""),
            ExecResult(0, False, 2.0, _codex_stdout("v2"), b""),
            lambda n: ExecResult(0, False, 2.0, _cl_stream(_review_payload(C2, n, verdict="ACCEPT", prior=[{"id": "F1", "resolved": True, "reason": "fixed"}]), asst_m="claude-opus-5-6"), b""),
        ])
        rc_mr3 = cli.main(
            ["run", str(self.repo), str(self.direction), "--builder", "codex:gpt-6.1-sol", "--out", str(out_mr3)],
            which=which, runner=r_mr3, git_ops=g_mr3, admission=LocalAdmission(stream=io.StringIO()),
        )
        self.assertEqual(rc_mr3, 0)
        rep_mr3 = json.loads((out_mr3 / "report.json").read_text(encoding="utf-8"))
        md_mr3 = (out_mr3 / "report.md").read_text(encoding="utf-8")
        self.assertEqual(rep_mr3["reviewer"].get("observed_models_by_round"), [{"round": 0, "models": ["claude-opus-5-5"]}, {"round": 1, "models": ["claude-opus-5-6"]}])
        self.assertEqual(rep_mr3["reviewer"]["model_id_status"], "round 0: claude-opus-5-5; round 1: claude-opus-5-6")
        self.assertIn("(round 0: claude-opus-5-5; round 1: claude-opus-5-6)", md_mr3)
        self.assertIn("observed_model=`claude-opus-5-5`", md_mr3)
        self.assertIn("observed_model=`claude-opus-5-6`", md_mr3)

        # 6. Credential-shaped observed_model is masked across builder usage, reviewer usage, report.json, and report.md.
        fake_pat = "gh" + "p_" + "Xy1Za2Bc3De4Fg5Hi6Jk7Lm8No9Pq0Rs1Tu2"
        out_sec = self.root / "out-sec"
        nonces_sec = iter(["runsec00", "nonsec00"])
        r_sec = FakeRunner([
            ExecResult(0, False, 2.0, _cl_stream("built", asst_m=fake_pat), b""),
            ExecResult(0, False, 2.0, _cl_stream(_review_payload(C1, "nonsec00"), asst_m=fake_pat), b""),
        ])
        cfg_sec = self._config(
            out_dir=out_sec,
            builder=Seat("builder", "claude", "claude-sonnet-5-5", "claude", "builder", "/bin/claude", ("--print", "{model}", "{prompt}"), "claude-stream"),
            reviewer=Seat("reviewer", "claude", "opus", "claude", "review-run", "/bin/claude", ("--print", "{model}", "--effort", "xhigh", "{prompt}"), "claude-stream", model_resolution="alias", model_is_alias=True, known_aliases=("opus", "sonnet", "haiku")),
            same_family_review=True,
        )
        loop.run_loop(cfg_sec, runner=r_sec, git_ops=FakeGitOps([BASE, C1, C1, C1]), admission=LocalAdmission(stream=io.StringIO()), nonce_fn=lambda: next(nonces_sec))
        raw_json = (out_sec / "report.json").read_text(encoding="utf-8")
        raw_md = (out_sec / "report.md").read_text(encoding="utf-8")
        self.assertNotIn(fake_pat, raw_json)
        self.assertNotIn(fake_pat, raw_md)
        self.assertIn(mask.LEFT_OUT, raw_json)

        # 6b. R4 m1: builder observed model rendered in report.md alongside reviewer observed model.
        out_bmd = self.root / "out-bmd"
        nonces_bmd = iter(["runbmd00", "nonbmd00"])
        r_bmd = FakeRunner([
            ExecResult(0, False, 2.0, _cl_stream("built", asst_m="claude-sonnet-5-5"), b""),
            ExecResult(0, False, 2.0, _cl_stream(_review_payload(C1, "nonbmd00"), asst_m="claude-opus-5-5"), b""),
        ])
        cfg_bmd = self._config(
            out_dir=out_bmd,
            builder=Seat("builder", "claude", "claude-sonnet-5-5", "claude", "builder", "/bin/claude", ("--print", "{model}", "{prompt}"), "claude-stream"),
            reviewer=Seat("reviewer", "claude", "opus", "claude", "review-run", "/bin/claude", ("--print", "{model}", "--effort", "xhigh", "{prompt}"), "claude-stream", model_resolution="alias", model_is_alias=True, known_aliases=("opus", "sonnet", "haiku", "opusplan")),
            same_family_review=True,
        )
        loop.run_loop(cfg_bmd, runner=r_bmd, git_ops=FakeGitOps([BASE, C1, C1, C1]), admission=LocalAdmission(stream=io.StringIO()), nonce_fn=lambda: next(nonces_bmd))
        md_bmd = (out_bmd / "report.md").read_text(encoding="utf-8")
        self.assertIn("observed_model=`claude-sonnet-5-5`", md_bmd)
        self.assertIn("observed_model=`claude-opus-5-5`", md_bmd)

        # 7. Defense-in-depth alias filter in _reviewer_report_dict skips echoed aliases (including case/[1m] variants) even if injected directly.
        d = loop._reviewer_report_dict(
            cfg_sec,
            rounds=[{"round": 0, "review": {"valid": True, "launched": True, "usage": {"observed_model": "Opus[1m]"}}}],
        )
        self.assertNotIn("observed_model", d)
        self.assertEqual(d["model_id_status"], "alias opus, id not observed")

    def test_failed_review_facts_fixed_errors_override_hint_and_host_errors(self) -> None:
        which = lambda exe: f"/usr/bin/{exe}" if exe in {"claude", "codex", "agy"} else None

        # 1. Failed Claude alias (rc=1 + is_error: true): fixed host error, no CLI output embedded, override_hint + round-0 log paths.
        out_cl = self.root / "out-fail-cl"
        err_stream = (
            json.dumps({"type": "system", "subtype": "init", "model": "opus"}) + "\n"
            + json.dumps({"type": "result", "subtype": "success", "is_error": True, "result": "There's an issue with the selected model (opus)."}) + "\n"
        ).encode()
        r_cl = FakeRunner([
            ExecResult(0, False, 2.0, _codex_stdout("built"), b""),
            ExecResult(1, False, 1.0, err_stream, b"[claude-code:unrecognized_model] unrecognized model opus\n"),
        ])
        rc_cl = cli.main(
            ["run", str(self.repo), str(self.direction), "--builder", "codex:gpt-6.1-sol", "--out", str(out_cl)],
            which=which, runner=r_cl, git_ops=FakeGitOps([BASE, C1, C1, C1]), admission=LocalAdmission(stream=io.StringIO()),
        )
        self.assertEqual(rc_cl, 1)
        rep_cl = json.loads((out_cl / "report.json").read_text(encoding="utf-8"))
        md_cl = (out_cl / "report.md").read_text(encoding="utf-8")
        self.assertEqual(rep_cl["stop_reason"], "review_invalid")
        self.assertNotIn("outcome", rep_cl["reviewer"])
        self.assertNotIn("observed_model", rep_cl["reviewer"])
        self.assertEqual(rep_cl["reviewer"]["model_id_status"], "alias opus, id not observed")
        self.assertEqual(rep_cl["reviewer"].get("override_hint"), "pass --reviewer AGENT:MODEL to override")
        exp_cl_logs = [str(out_cl.resolve() / "round-0-review.stdout.log"), str(out_cl.resolve() / "round-0-review.stderr.log")]
        self.assertEqual(rep_cl["reviewer"].get("override_hint_logs"), exp_cl_logs)
        self.assertEqual(rep_cl["rounds"][0]["review"]["error"], "reviewer exited 1")
        self.assertNotIn("CLI output:", md_cl)
        self.assertIn(f"- Reviewer override: pass --reviewer AGENT:MODEL to override (logs: `{exp_cl_logs[0]}`, `{exp_cl_logs[1]}`)", md_cl)
        self.assertNotIn("did not respond", md_cl)

        # 2. Failed agy/codex pins (auto-picked and explicit) record fixed host error + override_hint + log paths.
        for label, exp_agent, extra_args, err_b in (
            ("agy-auto", "agy", ["--builder", "claude"], b"Error: Model 'gemini-4-neon-medium' was not found\n"),
            ("agy-ro", "agy", ["--builder", "claude", "--reviewer", "agy", "--reviewer-reads"], b"Error: Model 'gemini-4-neon-medium' was not found\n"),
            ("codex", "codex", ["--builder", "claude", "--reviewer", "codex"], b"Error: model not found\n"),
        ):
            out_pin = self.root / f"out-pin-{label}"
            r_pin = FakeRunner([ExecResult(0, False, 2.0, _claude_stdout("built"), b""), ExecResult(1, False, 1.0, b"", err_b)])
            rc_pin = cli.main(
                ["run", str(self.repo), str(self.direction), *extra_args, "--out", str(out_pin)],
                which=which, runner=r_pin, git_ops=FakeGitOps([BASE, C1, C1, C1]), admission=LocalAdmission(stream=io.StringIO()),
            )
            self.assertEqual(rc_pin, 1, label)
            rep_pin = json.loads((out_pin / "report.json").read_text(encoding="utf-8"))
            self.assertEqual(rep_pin["reviewer"]["agent"], exp_agent, label)
            self.assertEqual(rep_pin["stop_reason"], "review_invalid", label)
            self.assertEqual(rep_pin["reviewer"]["model_id_status"], "id not observed", label)
            self.assertEqual(rep_pin["reviewer"].get("override_hint"), "pass --reviewer AGENT:MODEL to override", label)
            self.assertEqual(rep_pin["rounds"][0]["review"]["error"], "reviewer exited 1", label)

        # 3. Host spawn error, exit-0 not_success, cleanup failure, and timeout use fixed host error strings with no CLI output.
        out_spawn = self.root / "out-spawn"
        rep_spawn = loop.run_loop(
            self._config(out_dir=out_spawn),
            runner=FakeRunner([ExecResult(0, False, 2.0, _codex_stdout("built"), b""), ExecResult(None, False, 0.1, b"", b"", error="No such file or directory")]),
            git_ops=FakeGitOps([BASE, C1, C1, C1]),
            admission=LocalAdmission(stream=io.StringIO()),
        )
        self.assertEqual(rep_spawn["stop_reason"], "review_invalid")
        self.assertEqual(rep_spawn["rounds"][0]["review"]["error"], "reviewer failed to start: No such file or directory")
        self.assertEqual(rep_spawn["reviewer"].get("override_hint"), "pass --reviewer AGENT:MODEL to override")

        out_ex0 = self.root / "out-exit0"
        rep_ex0 = loop.run_loop(
            self._config(out_dir=out_ex0),
            runner=FakeRunner([ExecResult(0, False, 2.0, _codex_stdout("built"), b""), ExecResult(0, False, 1.0, err_stream, b"")]),
            git_ops=FakeGitOps([BASE, C1, C1, C1]),
            admission=LocalAdmission(stream=io.StringIO()),
        )
        self.assertEqual(rep_ex0["stop_reason"], "review_invalid")
        self.assertEqual(rep_ex0["rounds"][0]["review"]["error"], "could not unwrap reviewer output (not_success)")
        self.assertEqual(rep_ex0["reviewer"].get("override_hint"), "pass --reviewer AGENT:MODEL to override")

        tok, out_den, prog_den = "gh" + "p_" + "A1b2C3d4E5f6G7h8J9k0", self.root / "out-den", io.StringIO()
        agy_rev = Seat("reviewer", "agy", "gemini-4-neon-high", "gemini", "review-run", "/bin/agy", ("--print", "{model}", "{prompt}"), "agy-json")
        den_raw = json.dumps({"status": "SUCCESS", "response": "", "denied_actions": [{"action": tok}]}).encode()
        rep_den = loop.run_loop(self._config(reviewer=agy_rev, out_dir=out_den), runner=FakeRunner([ExecResult(0, False, 2.0, _codex_stdout("built"), b""), ExecResult(0, False, 1.0, den_raw, b"")]), git_ops=FakeGitOps([BASE, C1, C1, C1]), admission=LocalAdmission(stream=io.StringIO()), progress=prog_den)
        self.assertEqual(rep_den["rounds"][0]["review"]["error"], "could not unwrap reviewer output (denied_action)")
        for text in ((out_den / "report.json").read_text(encoding="utf-8"), (out_den / "report.md").read_text(encoding="utf-8"), prog_den.getvalue()):
            self.assertNotIn(tok, text)

        out_cf = self.root / "out-cf"
        rep_cf = loop.run_loop(
            self._config(out_dir=out_cf),
            runner=FakeRunner([ExecResult(0, False, 2.0, _codex_stdout("built"), b""), ExecResult(1, False, 1.0, b"", b"FATAL: secret leak\n", cleanup_confirmed=False)]),
            git_ops=FakeGitOps([BASE, C1, C1, C1]),
            admission=LocalAdmission(stream=io.StringIO()),
        )
        self.assertEqual(rep_cf["stop_reason"], "review_cleanup_failed")
        self.assertEqual(rep_cf["rounds"][0]["review"]["error"], "reviewer process cleanup not confirmed")

        # 4. Genuine assistant id preserved on error_max_turns result -> observed_model present, NO override_hint!
        r3m2_stream = (
            json.dumps({"type": "assistant", "message": {"model": "claude-opus-5-5", "content": "checking"}}) + "\n"
            + json.dumps({"type": "result", "subtype": "error_max_turns", "is_error": True, "result": "Reached max turns", "usage": {"input_tokens": 10, "output_tokens": 5}}) + "\n"
        ).encode()
        out_r3m2 = self.root / "out-r3m2"
        rep_r3m2 = loop.run_loop(
            self._config(out_dir=out_r3m2),
            runner=FakeRunner([ExecResult(0, False, 2.0, _codex_stdout("built"), b""), ExecResult(0, False, 1.0, r3m2_stream, b"")]),
            git_ops=FakeGitOps([BASE, C1, C1, C1]),
            admission=LocalAdmission(stream=io.StringIO()),
        )
        self.assertEqual(rep_r3m2["stop_reason"], "review_invalid")
        self.assertEqual(rep_r3m2["reviewer"].get("observed_models"), ["claude-opus-5-5"])
        self.assertNotIn("override_hint", rep_r3m2["reviewer"])
        self.assertNotIn("override_hint_logs", rep_r3m2["reviewer"])

        # 5. Scratch cleanup failure with no observed id adds override_hint and log paths.
        out_sc = self.root / "out-scratch-accept"
        sc_nonces = iter(["runsc000", "nonsc000"])
        rep_sc = loop.run_loop(
            self._config(out_dir=out_sc),
            runner=FakeRunner([ExecResult(0, False, 2.0, _codex_stdout("built"), b""), ExecResult(0, False, 1.0, _claude_stdout(_review_payload(C1, "nonsc000", verdict="ACCEPT")), b"")]),
            git_ops=FakeGitOps([BASE, C1, C1, C1], remove_ok=False),
            admission=LocalAdmission(stream=io.StringIO()),
            nonce_fn=lambda: next(sc_nonces),
        )
        self.assertEqual(rep_sc["stop_reason"], "scratch_cleanup_failed")
        self.assertEqual(rep_sc["reviewer"].get("override_hint"), "pass --reviewer AGENT:MODEL to override")
        self.assertEqual(
            rep_sc["reviewer"].get("override_hint_logs"),
            [str(out_sc.resolve() / "round-0-review.stdout.log"), str(out_sc.resolve() / "round-0-review.stderr.log")],
        )

        # 6. Post-launch Git Refused preserves raw logs and observed_model; host OSError records exception; no_commit has no override_hint.
        from sortie_kit.models import Refused

        class _PostLaunchRefusedGit(FakeGitOps):
            def __init__(self) -> None:
                super().__init__([BASE, C1, C1])
                self._count = 0

            def head(self, repo: Path, *, timeout: float = 30.0) -> str:
                self._count += 1
                if self._count == 4:
                    raise Refused("git head failed after review")
                return super().head(repo, timeout=timeout)

        obs_stream = (
            json.dumps({"type": "assistant", "message": {"model": "claude-opus-5-5", "usage": {"input_tokens": 10, "output_tokens": 5}}}) + "\n"
            + json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "ok", "usage": {"input_tokens": 10, "output_tokens": 5}}) + "\n"
        ).encode()
        out_pl = self.root / "out-postlaunch"
        rep_pl = loop.run_loop(
            self._config(out_dir=out_pl),
            runner=FakeRunner([ExecResult(0, False, 2.0, _codex_stdout("built"), b""), ExecResult(0, False, 1.0, obs_stream, b"")]),
            git_ops=_PostLaunchRefusedGit(),
            admission=LocalAdmission(stream=io.StringIO()),
        )
        self.assertEqual(rep_pl["stop_reason"], "stage_or_setup_failed")
        self.assertEqual(rep_pl["reviewer"].get("observed_model"), "claude-opus-5-5")
        self.assertEqual(rep_pl["rounds"][0]["review"]["usage"].get("observed_model"), "claude-opus-5-5")
        self.assertTrue((out_pl / "round-0-review.stdout.log").exists())
        self.assertTrue((out_pl / "round-0-review.stderr.log").exists())
        self.assertNotIn("override_hint", rep_pl["reviewer"])

        class _HostErrRunner:
            def __init__(self) -> None:
                self.n = 0

            def run(self, argv: list[str], *, cwd: Path, timeout_seconds: float, env=None) -> ExecResult:
                self.n += 1
                if self.n == 1:
                    return ExecResult(0, False, 2.0, _codex_stdout("v1"), b"")
                raise OSError("disk full during review")

        out_he = self.root / "out-hosterr"
        with self.assertRaises(OSError):
            loop.run_loop(
                self._config(out_dir=out_he),
                runner=_HostErrRunner(),
                git_ops=FakeGitOps([BASE, C1, C1, C1]),
                admission=LocalAdmission(stream=io.StringIO()),
            )
        rep_he = json.loads((out_he / "report.json").read_text(encoding="utf-8"))
        self.assertEqual(rep_he["stop_reason"], "host_error")
        self.assertIn("disk full", rep_he["host_error"])
        self.assertEqual(rep_he["rounds"][0]["review"]["error"], "OSError: disk full during review")
        self.assertTrue(rep_he["rounds"][0]["review"]["launched"])
        self.assertEqual(rep_he["reviewer"].get("override_hint"), "pass --reviewer AGENT:MODEL to override")

        out_nc = self.root / "out-nocommit"
        rep_nc = loop.run_loop(
            self._config(out_dir=out_nc),
            runner=FakeRunner([ExecResult(0, False, 2.0, _codex_stdout("nothing"), b"")]),
            git_ops=FakeGitOps([BASE, BASE]),
            admission=LocalAdmission(stream=io.StringIO()),
        )
        self.assertEqual(rep_nc["stop_reason"], "no_commit")
        self.assertNotIn("override_hint", rep_nc["reviewer"])

        # 7. Unit ordering check: post-review git status check runs BEFORE writing round-0-review.{stdout,stderr}.log.
        out_ord = self.root / "out-m1-order"
        log_existed_at_check: list[bool] = []

        class _OrderCheckGit(FakeGitOps):
            def __init__(self) -> None:
                super().__init__([BASE, C1, C1, C1])
                self._status_calls = 0

            def status(self, repo: Path) -> list[str]:
                self._status_calls += 1
                if self._status_calls == 3:
                    log_existed_at_check.append((out_ord / "round-0-review.stdout.log").exists())
                return super().status(repo)

        ord_nonces = iter(["runord00", "nonord00"])
        rep_ord = loop.run_loop(
            self._config(out_dir=out_ord),
            runner=FakeRunner([ExecResult(0, False, 2.0, _codex_stdout("v1"), b""), ExecResult(0, False, 1.0, _claude_stdout(_review_payload(C1, "nonord00")), b"")]),
            git_ops=_OrderCheckGit(),
            admission=LocalAdmission(stream=io.StringIO()),
            nonce_fn=lambda: next(ord_nonces),
        )
        self.assertTrue(rep_ord["accepted"])
        self.assertEqual(log_existed_at_check, [False])
        self.assertTrue((out_ord / "round-0-review.stdout.log").exists())
        self.assertTrue((out_ord / "round-0-review.stderr.log").exists())

        # 8. Zero secret leak on multi-line credentials (reviewer & builder) and raw JSON timeout stdout (matches 07f61c8 masking).
        for label, secret_msg in (
            ("cookie_cont", "Cookie: sid=aaa1;\n sess=hunterpw9"),
            ("password_nl", "password:\nhunterpw9"),
            ("auth_nl", "Authorization:\n Digest hunterpw9"),
            ("quoted_nl", 'password="abc\nhunterpw9"'),
        ):
            ml_stream = (json.dumps({"type": "result", "subtype": "success", "is_error": True, "result": secret_msg}) + "\n").encode()
            out_rsec = self.root / f"out-rsec-{label}"
            rep_rsec = loop.run_loop(
                self._config(out_dir=out_rsec),
                runner=FakeRunner([ExecResult(0, False, 2.0, _codex_stdout("v1"), b""), ExecResult(1, False, 1.0, ml_stream, b"")]),
                git_ops=FakeGitOps([BASE, C1, C1, C1]),
                admission=LocalAdmission(stream=io.StringIO()),
            )
            self.assertEqual(rep_rsec["rounds"][0]["review"]["error"], "reviewer exited 1", label)
            for raw_txt in ((out_rsec / "report.json").read_text(encoding="utf-8"), (out_rsec / "report.md").read_text(encoding="utf-8")):
                self.assertNotIn("hunterpw9", raw_txt, label)

            out_bsec = self.root / f"out-bsec-{label}"
            cfg_bsec = self._config(
                out_dir=out_bsec,
                builder=Seat("builder", "claude", "claude-sonnet-5-5", "claude", "builder", "/bin/claude", ("--print", "{model}", "{prompt}"), "claude-stream"),
                same_family_review=True,
            )
            loop.run_loop(
                cfg_bsec,
                runner=FakeRunner([ExecResult(1, False, 2.0, ml_stream, b"")]),
                git_ops=FakeGitOps([BASE, BASE]),
                admission=LocalAdmission(stream=io.StringIO()),
            )
            for raw_txt in ((out_bsec / "report.json").read_text(encoding="utf-8"), (out_bsec / "report.md").read_text(encoding="utf-8")):
                self.assertNotIn("hunterpw9", raw_txt, label)

        raw_json_to = (json.dumps({"type": "user", "content": "GET /\r\nCookie: a=1; sess=hunterpw9"}) + "\n").encode()
        out_to_sec = self.root / "out-to-sec"
        rep_to_sec = loop.run_loop(
            self._config(out_dir=out_to_sec),
            runner=FakeRunner([ExecResult(0, False, 2.0, _codex_stdout("v1"), b""), ExecResult(None, True, 600.0, raw_json_to, b"")]),
            git_ops=FakeGitOps([BASE, C1, C1, C1]),
            admission=LocalAdmission(stream=io.StringIO()),
        )
        self.assertEqual(rep_to_sec["stop_reason"], "review_timeout")
        self.assertEqual(rep_to_sec["rounds"][0]["review"]["error"], "review timed out")
        for raw_txt in ((out_to_sec / "report.json").read_text(encoding="utf-8"), (out_to_sec / "report.md").read_text(encoding="utf-8")):
            self.assertNotIn("hunterpw9", raw_txt)

        # 9. Pre-launch stage_or_setup_failed, budget_exhausted, and pre-launch OSError emit NO override_hint and record real exception.
        out_setup = self.root / "out-setup-fail"
        rep_setup = loop.run_loop(
            self._config(out_dir=out_setup, setup_cmd=("false",)),
            runner=FakeRunner([ExecResult(0, False, 2.0, _codex_stdout("v1"), b""), ExecResult(1, False, 0.2, b"", b"setup broke\n")]),
            git_ops=FakeGitOps([BASE, C1, C1]),
            admission=LocalAdmission(stream=io.StringIO()),
        )
        self.assertEqual(rep_setup["stop_reason"], "stage_or_setup_failed")
        self.assertFalse(rep_setup["rounds"][0]["review"]["launched"])
        self.assertNotIn("override_hint", rep_setup["reviewer"])

        out_bex = self.root / "out-budget-pre"
        bex_clock = FakeClock()
        rep_bex = loop.run_loop(
            self._config(out_dir=out_bex, duration_seconds=1),
            runner=FakeRunner([ExecResult(0, False, 2.0, _codex_stdout("v1"), b"")], clock=bex_clock),
            git_ops=FakeGitOps([BASE, C1]),
            admission=LocalAdmission(stream=io.StringIO()),
            clock=bex_clock,
        )
        self.assertEqual(rep_bex["stop_reason"], "budget_exhausted")
        self.assertNotIn("override_hint", rep_bex["reviewer"])

        class _PreLaunchOSErrGit(FakeGitOps):
            def stage_review(self, handle, **kwargs) -> dict:
                raise OSError("disk full before launch")

        out_preos = self.root / "out-preos"
        with self.assertRaises(OSError):
            loop.run_loop(
                self._config(out_dir=out_preos),
                runner=FakeRunner([ExecResult(0, False, 2.0, _codex_stdout("v1"), b"")]),
                git_ops=_PreLaunchOSErrGit([BASE, C1]),
                admission=LocalAdmission(stream=io.StringIO()),
            )
        rep_preos = json.loads((out_preos / "report.json").read_text(encoding="utf-8"))
        self.assertEqual(rep_preos["stop_reason"], "host_error")
        self.assertFalse(rep_preos["rounds"][0]["review"]["launched"])
        self.assertEqual(rep_preos["rounds"][0]["review"]["error"], "OSError: disk full before launch")
        self.assertNotIn("override_hint", rep_preos["reviewer"])

        # 10. Markdown escaping for override_hint_logs containing backticks or newlines preserves exact JSON paths and valid code spans.
        out_bt = self.root / "out`x\nline"
        rep_bt = loop.run_loop(
            self._config(out_dir=out_bt),
            runner=FakeRunner([ExecResult(0, False, 2.0, _codex_stdout("v1"), b""), ExecResult(1, False, 1.0, b"", b"err\n")]),
            git_ops=FakeGitOps([BASE, C1, C1, C1]),
            admission=LocalAdmission(stream=io.StringIO()),
        )
        exp_bt_stdout = str(out_bt.resolve() / "round-0-review.stdout.log")
        self.assertEqual(rep_bt["reviewer"].get("override_hint_logs")[0], exp_bt_stdout)
        md_bt = (out_bt / "report.md").read_text(encoding="utf-8")
        esc_bt_stdout = exp_bt_stdout.replace("\n", "\\n")
        self.assertIn(f"``{esc_bt_stdout}``", md_bt)

    def test_every_packaged_profile_runs_identical_executable_review_path(self) -> None:
        from sortie_kit import agents
        which = lambda exe: f"/usr/bin/{exe}" if exe in {"claude", "codex", "agy"} else None

        # Doctor reports all 3 installed profiles as executable-review capable.
        doc_buf = io.StringIO()
        self.assertEqual(cli._cmd_doctor(probe=False, which=which, stream=doc_buf), 0)
        self.assertIn("3 CLI(s) installed, 3 executable-review capable", doc_buf.getvalue())

        def _wrap_for_form(form: str, text: str) -> bytes:
            if form == "claude-stream":
                return _claude_stdout(text)
            if form == "codex-jsonl":
                return _codex_stdout(text)
            if form == "agy-json":
                return json.dumps({
                    "status": "SUCCESS", "response": text,
                    "usage": {"input_tokens": 100, "output_tokens": 40, "total_tokens": 140},
                }).encode()
            raise AssertionError(f"unexpected output_form: {form!r}")

        def _norm(text: str, nonce: str, stage_path: str) -> str:
            return text.replace(nonce, "<NONCE>").replace(stage_path, "<STAGE>")

        long_cmd = "python3 -m unittest discover -s candidate " + ("--verbose " * 60)
        self.assertGreater(len(long_cmd), review.MAX_SHORT)

        builtins = agents.list_builtin_names()
        self.assertEqual(set(builtins), {"claude", "codex", "agy"})
        snapshots: dict[str, tuple[str, str, str, dict]] = {}
        for name in builtins:
            prof = agents.load_profile(name)
            self.assertIsNotNone(prof["review_run_argv"], f"{name} missing review_run_argv")
            self.assertIsNotNone(prof["review_run_output"], f"{name} missing review_run_output")
            builder_spec = "codex:gpt-6.1-sol" if name != "codex" else "claude:claude-sonnet-5-5"
            out_p = self.root / f"out-parity-{name}"
            g_p = FakeGitOps([BASE, C1, C1, C1])

            class _ParityRunner:
                def __init__(self, git_obj: FakeGitOps, b_form: str, r_form: str) -> None:
                    self.git_obj = git_obj
                    self.b_form = b_form
                    self.r_form = r_form
                    self.calls: list[dict] = []

                def run(self, argv: list[str], *, cwd: Path, timeout_seconds: float, env=None) -> ExecResult:
                    self.calls.append({"argv": argv, "cwd": cwd})
                    if len(self.calls) == 1:
                        return ExecResult(0, False, 2.0, _wrap_for_form(self.b_form, "built"), b"")
                    md = self.git_obj.staged_calls[-1]["review_md_text"]
                    nonce = md.split("===BEGIN-SORTIE-REVIEW-", 1)[1].split("===", 1)[0]
                    payload = {
                        "schema": REVIEW_SCHEMA, "verdict": "ACCEPT",
                        "target": {"kind": "commit", "commit": C1},
                        "requirements": [{"asked": "implement X", "status": "met", "where": "a.py:1"}],
                        "findings": [], "prior": [],
                        "runs": [{"command": long_cmd, "ran": True, "exit_code": 0, "summary": "ok", "why": ""}],
                        "examined": ["change.patch"], "not_examined": [],
                    }
                    b_m, e_m = review.make_markers(nonce)
                    ans = f"Reviewed.\n{b_m}\n{json.dumps(payload)}\n{e_m}\n"
                    return ExecResult(0, False, 2.0, _wrap_for_form(self.r_form, ans), b"")

            b_form = "codex-jsonl" if name != "codex" else "claude-stream"
            r_p = _ParityRunner(g_p, b_form, prof["review_run_output"])
            admit_stream = io.StringIO()
            rc = cli.main(
                ["run", str(self.repo), str(self.direction), "--builder", builder_spec, "--reviewer", name, "--test-cmd", "python3 -m unittest", "--out", str(out_p)],
                which=which, runner=r_p, git_ops=g_p, admission=LocalAdmission(stream=admit_stream),
            )
            self.assertEqual(rc, 0, name)
            admit_text = admit_stream.getvalue()
            if name == "agy":
                self.assertIn("agy built-in web search runs outside the sandbox", admit_text)
            else:
                self.assertNotIn("agy built-in web search", admit_text, name)
            rep = json.loads((out_p / "report.json").read_text(encoding="utf-8"))
            md_rep = (out_p / "report.md").read_text(encoding="utf-8")
            self.assertTrue(rep["accepted"], name)
            self.assertEqual(rep["reviewer"]["mode"], "review-run", name)
            exp_eff = "high" if name == "claude" else "medium"
            self.assertEqual(rep["reviewer"]["effort"], exp_eff, name)
            self.assertIn(f"effort=`{exp_eff}`", md_rep, name)
            staged = g_p.staged_calls[-1]
            nonce = staged["review_md_text"].split("===BEGIN-SORTIE-REVIEW-", 1)[1].split("===", 1)[0]
            stage_path = g_p.temps[-1].path
            cli_prompt = next(a for a in r_p.calls[1]["argv"] if "Conduct an independent code review" in a)
            rev_out = rep["rounds"][0]["review"]
            self.assertTrue(rev_out["runs"][0]["command"].endswith(" [cut]"), name)
            self.assertLessEqual(len(rev_out["runs"][0]["command"]), review.MAX_SHORT, name)
            norm_review = {k: rev_out[k] for k in ("valid", "verdict", "requirements", "findings", "prior", "runs", "examined", "not_examined")}
            snapshots[name] = (
                _norm(staged["review_md_text"], nonce, stage_path),
                staged["host_md_text"],
                _norm(cli_prompt, nonce, stage_path),
                norm_review,
            )

        base_snap = snapshots["claude"]
        for other in ("codex", "agy"):
            self.assertEqual(snapshots[other], base_snap, f"{other} diverged from claude review path")

    def test_truncated_review_fields_surface_log_path_in_report_only_not_prompts(self) -> None:
        rel_out = Path(".scratch") / "unit-loop" / self.root.name / "out-trunc-flow"
        abs_out = Path.cwd() / rel_out
        g = FakeGitOps([BASE, C1, C1, C1, C2, C2, C2])
        long_evidence = "trace line " * 300
        seen_builder_prompts: list[str] = []

        class _TruncFlowRunner:
            def __init__(self) -> None:
                self.n = 0

            def run(self, argv, *, cwd, timeout_seconds, env=None):
                self.n += 1
                if self.n == 1:
                    seen_builder_prompts.append(argv[-1])
                    return ExecResult(0, False, 1.0, _codex_stdout("r0"), b"")
                if self.n == 2:
                    nonce = g.staged_calls[0]["review_md_text"].split("===BEGIN-SORTIE-REVIEW-", 1)[1].split("===", 1)[0]
                    b_m, e_m = review.make_markers(nonce)
                    payload = {
                        "schema": REVIEW_SCHEMA, "verdict": "CHANGES",
                        "target": {"kind": "commit", "commit": C1},
                        "requirements": [{"asked": "fix add", "status": "not_met", "where": "a.py:1"}],
                        "findings": [{
                            "id": "F1", "severity": "major", "location": "a.py:1",
                            "claim": "wrong sum", "evidence": long_evidence,
                            "recommendation": "return a + b", "requirement": 1,
                        }],
                        "prior": [],
                        "runs": [{"command": "python3 -m unittest", "ran": True, "exit_code": 1, "summary": "FAIL", "why": ""}],
                        "examined": ["change.patch"], "not_examined": [],
                    }
                    return ExecResult(0, False, 1.0, _claude_stdout(f"{b_m}\n{json.dumps(payload)}\n{e_m}"), b"")
                if self.n == 3:
                    seen_builder_prompts.append(argv[-1])
                    return ExecResult(0, False, 1.0, _codex_stdout("r1"), b"")
                nonce = g.staged_calls[1]["review_md_text"].split("===BEGIN-SORTIE-REVIEW-", 1)[1].split("===", 1)[0]
                b_m, e_m = review.make_markers(nonce)
                payload = {
                    "schema": REVIEW_SCHEMA, "verdict": "ACCEPT",
                    "target": {"kind": "commit", "commit": C2},
                    "requirements": [{"asked": "fix add", "status": "met", "where": "a.py:1"}],
                    "findings": [],
                    "prior": [{"id": "F1", "resolved": True, "reason": "passes"}],
                    "runs": [{"command": "python3 -m unittest", "ran": True, "exit_code": 0, "summary": "OK", "why": ""}],
                    "examined": ["change.patch"], "not_examined": [],
                }
                return ExecResult(0, False, 1.0, _claude_stdout(f"{b_m}\n{json.dumps(payload)}\n{e_m}"), b"")

        rep = loop.run_loop(
            self._config(max_repairs=1, out_dir=rel_out),
            runner=_TruncFlowRunner(), git_ops=g,
            admission=LocalAdmission(stream=io.StringIO()), progress=io.StringIO(),
        )
        self.assertTrue(rep["accepted"])
        expected_log = str(abs_out / "round-0-review.stdout.log")
        self.assertTrue(Path(expected_log).is_absolute())
        self.assertEqual(rep["rounds"][0]["review"]["truncated_fields"], ["findings[0].evidence"])
        self.assertEqual(rep["rounds"][1]["review"]["truncated_fields"], [])
        md = (abs_out / "report.md").read_text(encoding="utf-8")
        self.assertIn(f"- Review fields cut (1: findings[0].evidence); verbatim log: `{expected_log}`", md)
        self.assertNotIn("review.stdout.log", seen_builder_prompts[1])
        self.assertNotIn("review.stdout.log", g.staged_calls[1]["review_md_text"])

    def test_review_existing_supplied_round_zero_dry_run_and_stop_rules(self) -> None:
        from contextlib import redirect_stdout
        which = lambda exe: f"/usr/bin/{exe}" if exe in ("codex", "claude") else None

        # 1. --dry-run shows review-existing mode and validates bounds on both base and candidate.
        admit_dry = io.StringIO()
        g_dry = FakeGitOps([C1], resolved_refs={"v1": BASE})
        rc_dry = cli.main(
            ["run", str(self.repo), str(self.direction), "--builder", "codex:gpt-6.1-sol", "--review-existing", "v1", "--dry-run"],
            which=which, git_ops=g_dry, admission=LocalAdmission(stream=admit_dry),
        )
        self.assertEqual(rc_dry, 0)
        self.assertIn(f"mode:      review-existing (base={BASE[:12]}", admit_dry.getvalue())
        self.assertEqual([c for c, _ in g_dry.bounds_calls], [BASE, C1])

        # 2. Supplied round 0 ACCEPT: ZERO builder calls, ZERO builder tokens, plain supplied/unknown-author reporting.
        out_ok = self.root / "out-supplied-ok"
        g_ok = FakeGitOps([C1, C1, C1])
        seen_argv: list[list[str]] = []

        class _SuppliedAcceptRunner:
            def run(self, argv, *, cwd, timeout_seconds, env=None):
                seen_argv.append(list(argv))
                md = g_ok.staged_calls[-1]["review_md_text"]
                nonce = md.split("===BEGIN-SORTIE-REVIEW-", 1)[1].split("===", 1)[0]
                b_m, e_m = review.make_markers(nonce)
                payload = {
                    "schema": REVIEW_SCHEMA, "verdict": "ACCEPT",
                    "target": {"kind": "commit", "commit": C1},
                    "requirements": [{"asked": "req one", "status": "met", "where": "a.py:1"}],
                    "findings": [], "prior": [],
                    "runs": [{"command": "pytest", "ran": True, "exit_code": 0, "summary": "ok", "why": ""}],
                    "examined": ["change.patch"], "not_examined": [],
                }
                return ExecResult(0, False, 2.0, _claude_stdout(f"{b_m}\n{json.dumps(payload)}\n{e_m}"), b"")

        out_stdout = io.StringIO()
        with redirect_stdout(out_stdout):
            rc_ok = cli.main(
                ["run", str(self.repo), str(self.direction), "--builder", "codex:gpt-6.1-sol", "--reviewer", "claude:claude-sonnet-5-5", "--review-existing", BASE, "--out", str(out_ok)],
                which=which, runner=_SuppliedAcceptRunner(), git_ops=g_ok, admission=LocalAdmission(stream=io.StringIO()),
            )
        self.assertEqual(rc_ok, 0)
        self.assertEqual(len(seen_argv), 1)
        self.assertIn("claude", seen_argv[0][0])
        self.assertFalse((out_ok / "round-0-builder-prompt.md").exists())
        self.assertFalse((out_ok / "round-0-builder.stdout.log").exists())
        rep = json.loads((out_ok / "report.json").read_text(encoding="utf-8"))
        self.assertTrue(rep["accepted"])
        self.assertEqual(rep["stop_reason"], "accepted_round_0")
        self.assertEqual(rep["base_head"], BASE)
        self.assertEqual(rep["final_commit"], C1)
        self.assertEqual(rep["initial_commit_source"], "supplied")
        self.assertIn("unknown", rep["initial_commit_note"].lower())
        self.assertTrue(rep["rounds"][0]["supplied"])
        self.assertIsNone(rep["rounds"][0]["builder_usage"])
        self.assertEqual(rep["total_builder_seconds"], 0.0)
        self.assertEqual(rep["builder_usage_summary"], {"runs": 0, "counted": 0, "kinds": {}})
        self.assertEqual(rep["reviewer_usage_summary"]["runs"], 1)
        md = (out_ok / "report.md").read_text(encoding="utf-8")
        self.assertIn("Initial commit: supplied", md)
        self.assertIn("author unknown", md)
        self.assertIn("Builder: not run (first commit supplied", md)
        self.assertIn("0 of 0 CLI runs", md)
        self.assertEqual(g_ok.staged_calls[0]["builder_claim_text"], "")
        self.assertIn("supplied commit", g_ok.staged_calls[0]["host_md_text"])

        # 3. Repair that makes no commit compares against supplied C1 -> stops with no_new_commit!
        out_nnc = self.root / "out-supplied-nnc"
        g_nnc = FakeGitOps([C1, C1, C1, C1])

        class _ChangesThenNoCommit:
            def __init__(self): self.n = 0
            def run(self, argv, *, cwd, timeout_seconds, env=None):
                self.n += 1
                if self.n == 1:
                    md = g_nnc.staged_calls[-1]["review_md_text"]
                    nonce = md.split("===BEGIN-SORTIE-REVIEW-", 1)[1].split("===", 1)[0]
                    b_m, e_m = review.make_markers(nonce)
                    payload = {
                        "schema": REVIEW_SCHEMA, "verdict": "CHANGES",
                        "target": {"kind": "commit", "commit": C1},
                        "requirements": [{"asked": "req one", "status": "not_met", "where": "a.py:1"}],
                        "findings": [{"id": "F1", "severity": "major", "location": "a.py:1", "claim": "bug", "evidence": "fail", "recommendation": "fix", "requirement": 1}],
                        "prior": [], "runs": [{"command": "pytest", "ran": True, "exit_code": 1, "summary": "fail", "why": ""}],
                        "examined": ["change.patch"], "not_examined": [],
                    }
                    return ExecResult(0, False, 2.0, _claude_stdout(f"{b_m}\n{json.dumps(payload)}\n{e_m}"), b"")
                return ExecResult(0, False, 1.0, _codex_stdout("no commit"), b"")

        rep_nnc = loop.run_loop(
            self._config(max_repairs=1, out_dir=out_nnc, review_existing_base=BASE),
            runner=_ChangesThenNoCommit(), git_ops=g_nnc, admission=LocalAdmission(stream=io.StringIO()), progress=io.StringIO(),
        )
        self.assertEqual(rep_nnc["stop_reason"], "no_new_commit")
        self.assertEqual(rep_nnc["final_commit"], C1)

        # 4. Budget exhausted before round 0 review keeps final_commit == supplied C1 (not BASE).
        out_bex = self.root / "out-supplied-bex"
        rep_bex = loop.run_loop(
            self._config(duration_seconds=3, out_dir=out_bex, review_existing_base=BASE),
            runner=FakeRunner([]), git_ops=FakeGitOps([C1]), admission=LocalAdmission(stream=io.StringIO()), progress=io.StringIO(),
        )
        self.assertEqual(rep_bex["stop_reason"], "budget_exhausted")
        self.assertEqual(rep_bex["final_commit"], C1)

    def test_review_existing_refusals(self) -> None:
        from contextlib import redirect_stderr
        from sortie_kit import git_ops as git_ops_mod
        from sortie_kit.models import Refused
        which = lambda exe: f"/usr/bin/{exe}" if exe in ("codex", "claude") else None

        for label, git_obj, base_arg, expect_sub in (
            ("head_equals_base", FakeGitOps([BASE]), BASE, "nothing to review"),
            ("not_ancestor", FakeGitOps([C1], ancestor_ok=False), BASE, "not an ancestor"),
            ("dirty_tree", FakeGitOps([C1], statuses=[[" M a.py"]]), BASE, "uncommitted or untracked"),
            ("unknown_ref", FakeGitOps([C1]), "missing-ref", "could not resolve"),
        ):
            err = io.StringIO()
            with redirect_stderr(err):
                rc = cli.main(
                    ["run", str(self.repo), str(self.direction), "--builder", "codex:gpt-6.1-sol", "--review-existing", base_arg, "--dry-run"],
                    which=which, git_ops=git_obj, admission=LocalAdmission(stream=io.StringIO()),
                )
            self.assertEqual(rc, 2, label)
            self.assertIn(expect_sub, err.getvalue(), label)

        for bad_ref in ("", "--all", "-n", "a b", "bad\nref"):
            with self.assertRaises(Refused):
                git_ops_mod.git_resolve_commit(self.repo, bad_ref)

    def test_prelaunch_repo_mutated_supplied_and_ordinary_zero_reviewer_calls(self) -> None:
        # Minor 2: supplied round 0 mutation before reviewer launch (new commit, dirty tree, HEAD back at base)
        # stops with repo_mutated, ZERO reviewer calls, ZERO reviewer tokens, and pre-start error wording.
        for label, heads, statuses in (
            ("new_commit", [C1, C2], [[], []]),
            ("dirty_tree", [C1, C1], [[], [" M a.py"]]),
            ("head_back_at_base", [C1, BASE], [[], []]),
        ):
            out_dir = self.root / f"out-premut-{label}"
            runner = FakeRunner([])
            rep = loop.run_loop(
                self._config(max_repairs=1, out_dir=out_dir, review_existing_base=BASE),
                runner=runner, git_ops=FakeGitOps(heads, statuses),
                admission=LocalAdmission(stream=io.StringIO()), progress=io.StringIO(),
            )
            self.assertEqual(rep["stop_reason"], "repo_mutated", label)
            self.assertEqual(len(runner.calls), 0, label)
            self.assertEqual(rep["reviewer_usage_summary"], {"runs": 0, "counted": 0, "kinds": {}}, label)
            rev = rep["rounds"][0]["review"]
            self.assertTrue(rev["mutated_live_repo"], label)
            self.assertFalse(rev["launched"], label)
            self.assertIn("before review started", rev["error"] or "", label)
            self.assertNotIn("override_hint", rep["reviewer"], label)

        # Minor 1: ordinary run where HEAD moves between builder exit and reviewer start stops with repo_mutated and ZERO reviewer calls.
        out_ord = self.root / "out-premut-ordinary"
        r_ord = FakeRunner([ExecResult(0, False, 2.0, _codex_stdout("built"), b"")])
        rep_ord = loop.run_loop(
            self._config(max_repairs=1, out_dir=out_ord),
            runner=r_ord, git_ops=FakeGitOps([BASE, C1, C2]),
            admission=LocalAdmission(stream=io.StringIO()), progress=io.StringIO(),
        )
        self.assertEqual(rep_ord["stop_reason"], "repo_mutated")
        self.assertEqual(len(r_ord.calls), 1)  # builder only; ZERO reviewer calls
        self.assertEqual(rep_ord["reviewer_usage_summary"], {"runs": 0, "counted": 0, "kinds": {}})
        self.assertIn("before review started", rep_ord["rounds"][0]["review"]["error"] or "")
        self.assertNotIn("override_hint", rep_ord["reviewer"])

    def test_supplied_review_prompt_provenance_and_candidate_bounds_label(self) -> None:
        from unittest.mock import patch
        from sortie_kit import export as export_mod
        from sortie_kit.models import Refused

        # Minor 3: supplied round 0 REVIEW.md does not say builder-written or builder's commits/tree; ordinary rounds keep their words.
        g_prompt = FakeGitOps([C1, C2])
        loop.run_loop(
            self._config(max_repairs=0, out_dir=self.root / "out-prompt-supplied", review_existing_base=BASE),
            runner=FakeRunner([]), git_ops=g_prompt, admission=LocalAdmission(stream=io.StringIO()), progress=io.StringIO(),
        )
        sup_md = g_prompt.staged_calls[0]["review_md_text"]
        self.assertNotIn("builder-written subjects", sup_md)
        self.assertNotIn("builder's commits", sup_md)
        self.assertIn("supplied commit subjects (author unknown)", sup_md)
        self.assertIn("the supplied commits and tree", sup_md)

        ord_md = review.render_review_prompt(commit=C1, nonce="ord1", executable=True, throwaway_repos=True)
        self.assertIn("builder-written subjects", ord_md)
        self.assertIn("the builder's commits and tree", ord_md)

        # Minor 4: candidate commit export-bounds check passes label="candidate commit" (not "baseline commit").
        g_lbl = FakeGitOps([C1])
        loop.run_loop(
            self._config(dry_run=True, review_existing_base=BASE),
            runner=FakeRunner([]), git_ops=g_lbl, admission=LocalAdmission(stream=io.StringIO()), progress=io.StringIO(),
        )
        self.assertEqual(g_lbl.bounds_labels, [(BASE, "baseline commit"), (C1, "candidate commit")])
        with patch.object(export_mod, "_parse_tree", side_effect=lambda r, c, t, *, collect, label: (_ for _ in ()).throw(Refused(f"{label} {c[:12]} too big"))):
            with self.assertRaises(Refused) as ctx:
                export_mod.check_export_bounds(self.repo, C1, label="candidate commit")
            self.assertIn(f"candidate commit {C1[:12]}", str(ctx.exception))

    def test_repair_round_after_supplied_round_zero_prompt_and_host_md_agree(self) -> None:
        g = FakeGitOps([C1, C1, C1, C2, C2, C2])

        class _SuppliedRepairRunner:
            def __init__(self) -> None:
                self.n = 0

            def run(self, argv, *, cwd, timeout_seconds, env=None):
                self.n += 1
                if self.n == 1:
                    md = g.staged_calls[0]["review_md_text"]
                    nonce = md.split("===BEGIN-SORTIE-REVIEW-", 1)[1].split("===", 1)[0]
                    b_m, e_m = review.make_markers(nonce)
                    payload = {
                        "schema": REVIEW_SCHEMA, "verdict": "CHANGES",
                        "target": {"kind": "commit", "commit": C1},
                        "requirements": [{"asked": "req one", "status": "not_met", "where": "a.py:1"}],
                        "findings": [{"id": "F1", "severity": "major", "location": "a.py:1", "claim": "bug", "evidence": "fail", "recommendation": "fix", "requirement": 1}],
                        "prior": [], "runs": [{"command": "pytest", "ran": True, "exit_code": 1, "summary": "fail", "why": ""}],
                        "examined": ["change.patch"], "not_examined": [],
                    }
                    return ExecResult(0, False, 1.0, _claude_stdout(f"{b_m}\n{json.dumps(payload)}\n{e_m}"), b"")
                if self.n == 2:
                    return ExecResult(0, False, 1.0, _codex_stdout("repaired"), b"")
                md = g.staged_calls[1]["review_md_text"]
                nonce = md.split("===BEGIN-SORTIE-REVIEW-", 1)[1].split("===", 1)[0]
                b_m, e_m = review.make_markers(nonce)
                payload = {
                    "schema": REVIEW_SCHEMA, "verdict": "ACCEPT",
                    "target": {"kind": "commit", "commit": C2},
                    "requirements": [{"asked": "req one", "status": "met", "where": "a.py:1"}],
                    "findings": [], "prior": [{"id": "F1", "resolved": True, "reason": "fixed"}],
                    "runs": [{"command": "pytest", "ran": True, "exit_code": 0, "summary": "ok", "why": ""}],
                    "examined": ["change.patch"], "not_examined": [],
                }
                return ExecResult(0, False, 1.0, _claude_stdout(f"{b_m}\n{json.dumps(payload)}\n{e_m}"), b"")

        rep = loop.run_loop(
            self._config(max_repairs=1, out_dir=self.root / "out-supplied-r1-words", review_existing_base=BASE),
            runner=_SuppliedRepairRunner(), git_ops=g,
            admission=LocalAdmission(stream=io.StringIO()), progress=io.StringIO(),
        )
        self.assertTrue(rep["accepted"])
        r1_review_md = g.staged_calls[1]["review_md_text"]
        r1_host_md = g.staged_calls[1]["host_md_text"]
        self.assertIn("with supplied or builder-written subjects", r1_review_md)
        self.assertIn("the supplied and repair commits and tree", r1_review_md)
        self.assertNotIn("with builder-written subjects", r1_review_md)
        self.assertNotIn("the builder's commits and tree", r1_review_md)
        self.assertIn("subjects are supplied or builder-written", r1_host_md)
        self.assertIn("Live working tree after builder turn", r1_host_md)

    def test_wave1_blocked_host_promotion_stops_without_repair_and_keeps_legacy_report(self) -> None:
        from sortie_kit import report as report_mod
        clock = FakeClock()
        nonces = iter(["runid901", "n901a"])
        git = FakeGitOps([BASE, C1, C1, C1])
        b0, e0 = review.make_markers("n901a")
        # Reviewer emits CHANGES despite jest exiting 127 (Permission denied) and 0 ordinary runs.
        chg_127 = {
            "schema": REVIEW_SCHEMA, "verdict": "CHANGES", "target": {"kind": "commit", "commit": C1},
            "requirements": [{"asked": "tests pass", "status": "not_met", "where": "a.ts:1"}],
            "findings": [{"id": "F1", "severity": "major", "location": "a.ts:1", "claim": "bug by reading", "evidence": "read code", "recommendation": "fix", "requirement": 1}],
            "prior": [],
            "runs": [{"command": "npx jest", "ran": True, "exit_code": 127, "summary": "jest: Permission denied", "why": ""}],
            "examined": ["change.patch"], "not_examined": ["jest runtime"],
        }
        runner = FakeRunner([
            ExecResult(0, False, 5.0, _codex_stdout("v1"), b""),
            ExecResult(0, False, 4.0, _claude_stdout(f"{b0}\n{json.dumps(chg_127)}\n{e0}\n"), b""),
        ], clock=clock)
        out_blk = self.root / "out_wave1_blocked"
        rep = loop.run_loop(
            self._config(max_repairs=2, out_dir=out_blk),
            runner=runner, git_ops=git, admission=LocalAdmission(stream=io.StringIO()),
            clock=clock, nonce_fn=lambda: next(nonces), progress=io.StringIO(),
        )
        self.assertFalse(rep["accepted"])
        self.assertEqual(rep["stop_reason"], "review_blocked")
        self.assertEqual(rep["rounds_completed"], 1)
        self.assertEqual(rep["repair_rounds"], 0)
        self.assertEqual(len(runner.calls), 2)
        self.assertTrue(rep["rounds"][0]["review"].get("blocked_by_host"))
        self.assertTrue(rep["rounds"][0]["review"].get("blocked_reason"))
        self.assertTrue(rep["final_review_summary"].get("blocked_by_host"))
        self.assertTrue(rep["final_review_summary"].get("blocked_reason"))
        md = (out_blk / "report.md").read_text(encoding="utf-8")
        self.assertIn("NOT ACCEPTED (blocked: verification environment could not execute; promoted from CHANGES by host)", md)
        self.assertIn("jest: Permission denied", md)

        # Partial exit-126 failure alongside an ordinary exit-1 run in a final CHANGES summary still surfaces unrun_reasons.
        mixed_chg_rep = {
            **rep,
            "stop_reason": "max_repairs_exhausted",
            "rounds": [{
                **rep["rounds"][0],
                "review": {
                    **rep["rounds"][0]["review"],
                    "verdict": "CHANGES",
                    "blocked_by_host": False,
                    "runs": [
                        {"command": "pytest", "ran": True, "exit_code": 1, "summary": "1 failed", "why": ""},
                        {"command": "./helper.sh", "ran": True, "exit_code": 126, "summary": "helper permission denied", "why": ""},
                    ],
                },
            }],
        }
        mixed_summary = report_mod.final_review_summary(mixed_chg_rep["rounds"], accepted=False, final_commit=C1)
        self.assertIsNotNone(mixed_summary)
        self.assertEqual(mixed_summary["unrun_reasons"], ["helper permission denied"])
        self.assertIn("helper permission denied", report_mod.render_report_md(mixed_chg_rep))

        # Historical report.json with UNVERIFIED / review_unverified still renders cleanly via render_report_md.
        legacy = {
            **rep,
            "stop_reason": "review_unverified",
            "rounds": [{
                **rep["rounds"][0],
                "review": {
                    **rep["rounds"][0]["review"],
                    "verdict": "UNVERIFIED",
                    "runs": [{"command": "swift test", "ran": False, "exit_code": None, "summary": "", "why": "legacy sandbox"}],
                },
            }],
        }
        legacy_md = report_mod.render_report_md(legacy)
        self.assertIn("NOT ACCEPTED (blocked:", legacy_md)
        self.assertIn("legacy sandbox", legacy_md)

    def test_wave1_repair_patch_and_review_existing_preserves_original_commit(self) -> None:
        # 1. --review-existing with CHANGES on R0 -> repair C2 -> CHANGES on R1 (max_repairs_exhausted)
        #    stages prior_commit=C1 on R1, restores live repo back to C1, and reports leftover untracked paths.
        g = FakeGitOps(
            [C1, C1, C1, C2, C2, C2],
            statuses=[[], [], [], ["?? repair_note.txt"], ["?? repair_note.txt"], ["?? repair_note.txt"], ["?? repair_note.txt"]],
            branch="feature/x",
        )

        class _RejectRepairRunner:
            def __init__(self) -> None:
                self.n = 0

            def run(self, argv, *, cwd, timeout_seconds, env=None):
                self.n += 1
                if self.n == 1:
                    md = g.staged_calls[0]["review_md_text"]
                    nonce = md.split("===BEGIN-SORTIE-REVIEW-", 1)[1].split("===", 1)[0]
                    b_m, e_m = review.make_markers(nonce)
                    payload = {
                        "schema": REVIEW_SCHEMA, "verdict": "CHANGES", "target": {"kind": "commit", "commit": C1},
                        "requirements": [{"asked": "req one", "status": "not_met", "where": "a.py:1"}],
                        "findings": [{"id": "F1", "severity": "major", "location": "a.py:1", "claim": "bug", "evidence": "fail", "recommendation": "fix", "requirement": 1}],
                        "prior": [], "runs": [{"command": "pytest", "ran": True, "exit_code": 1, "summary": "fail", "why": ""}],
                        "examined": ["change.patch"], "not_examined": [],
                    }
                    return ExecResult(0, False, 1.0, _claude_stdout(f"{b_m}\n{json.dumps(payload)}\n{e_m}"), b"")
                if self.n == 2:
                    return ExecResult(0, False, 1.0, _codex_stdout("repaired"), b"")
                md = g.staged_calls[1]["review_md_text"]
                nonce = md.split("===BEGIN-SORTIE-REVIEW-", 1)[1].split("===", 1)[0]
                b_m, e_m = review.make_markers(nonce)
                payload = {
                    "schema": REVIEW_SCHEMA, "verdict": "CHANGES", "target": {"kind": "commit", "commit": C2},
                    "requirements": [{"asked": "req one", "status": "not_met", "where": "a.py:1"}],
                    "findings": [], "prior": [{"id": "F1", "resolved": False, "reason": "still fails"}],
                    "runs": [{"command": "pytest", "ran": True, "exit_code": 1, "summary": "still fails", "why": ""}],
                    "examined": ["change.patch", "evidence/repair.patch"], "not_examined": [],
                }
                return ExecResult(0, False, 1.0, _claude_stdout(f"{b_m}\n{json.dumps(payload)}\n{e_m}"), b"")

        out_p = self.root / "out-preserve-ok"
        rep = loop.run_loop(
            self._config(max_repairs=1, out_dir=out_p, review_existing_base=BASE),
            runner=_RejectRepairRunner(), git_ops=g,
            admission=LocalAdmission(stream=io.StringIO()), progress=io.StringIO(),
        )
        self.assertFalse(rep["accepted"])
        self.assertEqual(rep["stop_reason"], "max_repairs_exhausted")
        self.assertIsNone(g.staged_calls[0].get("prior_commit"))
        self.assertEqual(g.staged_calls[1].get("prior_commit"), C1)
        self.assertEqual(g.restore_calls, [(C1, "feature/x")])
        self.assertEqual(rep["final_commit"], C1)
        self.assertEqual(rep["initial_commit"], C1)
        self.assertEqual(rep["unaccepted_commit"], C2)
        self.assertTrue(rep["preserved_initial_commit"])
        self.assertEqual(rep.get("leftover_untracked_paths"), ["?? repair_note.txt"])
        self.assertIsNotNone(rep["final_review_summary"])
        self.assertEqual(rep["final_review_summary"]["round"], 1)
        md = (out_p / "report.md").read_text(encoding="utf-8")
        self.assertIn("original commit preserved", md)
        self.assertIn("repair_note.txt", md)
        self.assertIn(C2[:12], md)

        # 2. Affirmative cleanup gate: review_timeout with cleanup_confirmed=False MUST NOT restore!
        g_no_clean = FakeGitOps([C1, C1, C1, C2, C2, C2], branch="main")

        class _BadCleanupRunner:
            def __init__(self) -> None:
                self.n = 0

            def run(self, argv, *, cwd, timeout_seconds, env=None):
                self.n += 1
                if self.n == 1:
                    md = g_no_clean.staged_calls[0]["review_md_text"]
                    nonce = md.split("===BEGIN-SORTIE-REVIEW-", 1)[1].split("===", 1)[0]
                    b_m, e_m = review.make_markers(nonce)
                    payload = {
                        "schema": REVIEW_SCHEMA, "verdict": "CHANGES", "target": {"kind": "commit", "commit": C1},
                        "requirements": [{"asked": "r", "status": "not_met", "where": "a.py:1"}],
                        "findings": [{"id": "F1", "severity": "major", "location": "a.py:1", "claim": "c", "evidence": "e", "recommendation": "r", "requirement": 1}],
                        "prior": [], "runs": [{"command": "pytest", "ran": True, "exit_code": 1, "summary": "f", "why": ""}],
                        "examined": ["change.patch"], "not_examined": [],
                    }
                    return ExecResult(0, False, 1.0, _claude_stdout(f"{b_m}\n{json.dumps(payload)}\n{e_m}"), b"")
                if self.n == 2:
                    return ExecResult(0, False, 1.0, _codex_stdout("repaired"), b"")
                return ExecResult(None, True, 10.0, b"", b"", cleanup_confirmed=False)

        rep_nc = loop.run_loop(
            self._config(max_repairs=1, out_dir=self.root / "out-preserve-noclean", review_existing_base=BASE),
            runner=_BadCleanupRunner(), git_ops=g_no_clean,
            admission=LocalAdmission(stream=io.StringIO()), progress=io.StringIO(),
        )
        self.assertEqual(rep_nc["stop_reason"], "review_timeout")
        self.assertEqual(g_no_clean.restore_calls, [])
        self.assertFalse(rep_nc.get("preserved_initial_commit"))
        self.assertEqual(rep_nc["final_commit"], C2)

        # 3. Restore failure (e.g. branch switched) reports preserved_initial_commit=False and keeps actual HEAD.
        g_fail = FakeGitOps([C1, C1, C1, C2, C2, C2], branch="main", restore_error="branch changed")
        g_fail_runner = _RejectRepairRunner()
        # bind g_fail to runner
        g = g_fail
        rep_rf = loop.run_loop(
            self._config(max_repairs=1, out_dir=self.root / "out-preserve-fail", review_existing_base=BASE),
            runner=g_fail_runner, git_ops=g_fail,
            admission=LocalAdmission(stream=io.StringIO()), progress=io.StringIO(),
        )
        self.assertEqual(g_fail.restore_calls, [(C1, "main")])
        self.assertFalse(rep_rf["preserved_initial_commit"])
        self.assertIn("branch changed", rep_rf.get("preserve_error") or "")
        self.assertEqual(rep_rf["final_commit"], C2)

        # 4. Normal build mode (not --review-existing) does NOT call restore_commit on max_repairs_exhausted.
        g_norm = FakeGitOps([BASE, C1, C1, C1])
        b_n, e_n = review.make_markers("nnorm1")
        chg_norm = {
            "schema": REVIEW_SCHEMA, "verdict": "CHANGES", "target": {"kind": "commit", "commit": C1},
            "requirements": [{"asked": "r", "status": "not_met", "where": "a.py:1"}],
            "findings": [{"id": "F1", "severity": "major", "location": "a.py:1", "claim": "c", "evidence": "e", "recommendation": "r", "requirement": 1}],
            "prior": [], "runs": [{"command": "pytest", "ran": True, "exit_code": 1, "summary": "f", "why": ""}],
            "examined": ["change.patch"], "not_examined": [],
        }
        rep_norm = loop.run_loop(
            self._config(max_repairs=0, out_dir=self.root / "out-norm-norestore"),
            runner=FakeRunner([
                ExecResult(0, False, 1.0, _codex_stdout("v1"), b""),
                ExecResult(0, False, 1.0, _claude_stdout(f"{b_n}\n{json.dumps(chg_norm)}\n{e_n}"), b""),
            ]),
            git_ops=g_norm, admission=LocalAdmission(stream=io.StringIO()),
            nonce_fn=lambda: next(iter(["runnorm0", "nnorm1"])) if False else "nnorm1",
            progress=io.StringIO(),
        )
        self.assertEqual(g_norm.restore_calls, [])
        self.assertEqual(rep_norm["final_commit"], C1)

        # 5. builder_cleanup_failed, setup_cmd cleanup failure, and repo_mutated (moving HEAD -> C3) MUST NOT restore; repo_mutated refreshes final_commit to C3.
        C3 = "3" * 40
        g_bcf = FakeGitOps([C1, C1, C1, C2, C2], branch="main")
        g = g_bcf
        class _BuilderCleanupFailRunner:
            def __init__(self) -> None:
                self.n = 0
            def run(self, argv, *, cwd, timeout_seconds, env=None):
                self.n += 1
                if self.n == 1:
                    md = g_bcf.staged_calls[0]["review_md_text"]
                    nonce = md.split("===BEGIN-SORTIE-REVIEW-", 1)[1].split("===", 1)[0]
                    b_m, e_m = review.make_markers(nonce)
                    payload = {
                        "schema": REVIEW_SCHEMA, "verdict": "CHANGES", "target": {"kind": "commit", "commit": C1},
                        "requirements": [{"asked": "r", "status": "not_met", "where": "a.py:1"}],
                        "findings": [{"id": "F1", "severity": "major", "location": "a.py:1", "claim": "c", "evidence": "e", "recommendation": "r", "requirement": 1}],
                        "prior": [], "runs": [{"command": "pytest", "ran": True, "exit_code": 1, "summary": "f", "why": ""}],
                        "examined": ["change.patch"], "not_examined": [],
                    }
                    return ExecResult(0, False, 1.0, _claude_stdout(f"{b_m}\n{json.dumps(payload)}\n{e_m}"), b"")
                return ExecResult(0, False, 1.0, _codex_stdout("repaired"), b"", cleanup_confirmed=False)
        rep_bcf = loop.run_loop(
            self._config(max_repairs=1, out_dir=self.root / "out-preserve-bcf", review_existing_base=BASE),
            runner=_BuilderCleanupFailRunner(), git_ops=g_bcf,
            admission=LocalAdmission(stream=io.StringIO()), progress=io.StringIO(),
        )
        self.assertEqual(rep_bcf["stop_reason"], "builder_cleanup_failed")
        self.assertEqual(g_bcf.restore_calls, [])
        self.assertFalse(rep_bcf["preserved_initial_commit"])

        g_setup = FakeGitOps([C1, C1, C1, C2, C2], branch="main")
        class _SetupCleanupFailRunner:
            def __init__(self) -> None:
                self.n = 0
            def run(self, argv, *, cwd, timeout_seconds, env=None):
                self.n += 1
                if self.n == 1:
                    return ExecResult(0, False, 0.1, b"", b"")  # r0 setup ok
                if self.n == 2:
                    md = g_setup.staged_calls[0]["review_md_text"]
                    nonce = md.split("===BEGIN-SORTIE-REVIEW-", 1)[1].split("===", 1)[0]
                    b_m, e_m = review.make_markers(nonce)
                    payload = {
                        "schema": REVIEW_SCHEMA, "verdict": "CHANGES", "target": {"kind": "commit", "commit": C1},
                        "requirements": [{"asked": "r", "status": "not_met", "where": "a.py:1"}],
                        "findings": [{"id": "F1", "severity": "major", "location": "a.py:1", "claim": "c", "evidence": "e", "recommendation": "r", "requirement": 1}],
                        "prior": [], "runs": [{"command": "pytest", "ran": True, "exit_code": 1, "summary": "f", "why": ""}],
                        "examined": ["change.patch"], "not_examined": [],
                    }
                    return ExecResult(0, False, 1.0, _claude_stdout(f"{b_m}\n{json.dumps(payload)}\n{e_m}"), b"")
                if self.n == 3:
                    return ExecResult(0, False, 1.0, _codex_stdout("repaired"), b"")
                return ExecResult(1, True, 5.0, b"", b"", cleanup_confirmed=False)  # r1 setup cleanup failed
        rep_setup = loop.run_loop(
            self._config(max_repairs=1, setup_cmd="true", out_dir=self.root / "out-preserve-setup", review_existing_base=BASE),
            runner=_SetupCleanupFailRunner(), git_ops=g_setup,
            admission=LocalAdmission(stream=io.StringIO()), progress=io.StringIO(),
        )
        self.assertEqual(rep_setup["stop_reason"], "stage_or_setup_failed")
        self.assertEqual(g_setup.restore_calls, [])
        self.assertFalse(rep_setup["preserved_initial_commit"])

        # repo_mutated on Round 1 moves HEAD externally from C2 -> C3: skipped restore refreshes final_commit to C3!
        g_mut = FakeGitOps([C1, C1, C1, C2, C2, C3, C3], branch="main")
        g = g_mut
        rep_mut = loop.run_loop(
            self._config(max_repairs=1, out_dir=self.root / "out-preserve-mut", review_existing_base=BASE),
            runner=_RejectRepairRunner(), git_ops=g_mut,
            admission=LocalAdmission(stream=io.StringIO()), progress=io.StringIO(),
        )
        self.assertEqual(rep_mut["stop_reason"], "repo_mutated")
        self.assertEqual(g_mut.restore_calls, [])
        self.assertFalse(rep_mut["preserved_initial_commit"])
        self.assertEqual(rep_mut["final_commit"], C3)

    def test_review_existing_defaults_max_repairs_to_zero_and_preserves_explicit_and_ordinary(self) -> None:
        from contextlib import redirect_stdout
        which = lambda exe: f"/usr/bin/{exe}" if exe in ("codex", "claude") else None

        def _make_changes_runner(git_obj: FakeGitOps, *, accept_round1: bool = False):
            calls: list[str] = []

            class _R:
                def run(self, argv, *, cwd, timeout_seconds, env=None):
                    exe = Path(argv[0]).name
                    calls.append(exe)
                    if exe == "codex":
                        return ExecResult(0, False, 1.0, _codex_stdout("repaired"), b"")
                    idx = len(git_obj.staged_calls) - 1
                    md = git_obj.staged_calls[idx]["review_md_text"]
                    nonce = md.split("===BEGIN-SORTIE-REVIEW-", 1)[1].split("===", 1)[0]
                    b_m, e_m = review.make_markers(nonce)
                    if idx == 0 or not accept_round1:
                        payload = {
                            "schema": REVIEW_SCHEMA, "verdict": "CHANGES", "target": {"kind": "commit", "commit": C1 if idx == 0 else C2},
                            "requirements": [{"asked": "r", "status": "not_met", "where": "a.py:1"}],
                            "findings": [{"id": "F1", "severity": "major", "location": "a.py:1", "claim": "bug", "evidence": "fail", "recommendation": "fix", "requirement": 1}] if idx == 0 else [],
                            "prior": [{"id": "F1", "resolved": False, "reason": "still fails"}] if idx > 0 else [],
                            "runs": [{"command": "pytest", "ran": True, "exit_code": 1, "summary": "fail", "why": ""}],
                            "examined": ["change.patch"], "not_examined": [],
                        }
                    else:
                        payload = {
                            "schema": REVIEW_SCHEMA, "verdict": "ACCEPT", "target": {"kind": "commit", "commit": C2},
                            "requirements": [{"asked": "r", "status": "met", "where": "a.py:1"}],
                            "findings": [], "prior": [{"id": "F1", "resolved": True, "reason": "ok"}],
                            "runs": [{"command": "pytest", "ran": True, "exit_code": 0, "summary": "ok", "why": ""}],
                            "examined": ["change.patch"], "not_examined": [],
                        }
                    return ExecResult(0, False, 1.0, _claude_stdout(f"{b_m}\n{json.dumps(payload)}\n{e_m}"), b"")
            return _R(), calls

        # 1. --review-existing without --max-repairs defaults to 0: zero builder turns on CHANGES.
        g_def = FakeGitOps([C1, C1, C1])
        r_def, calls_def = _make_changes_runner(g_def)
        admit_def = io.StringIO()
        out_def = self.root / "out-re-default0"
        with redirect_stdout(io.StringIO()):
            rc_def = cli.main(
                ["run", str(self.repo), str(self.direction), "--builder", "codex:gpt-6.1-sol", "--reviewer", "claude:claude-sonnet-5-5", "--review-existing", BASE, "--out", str(out_def)],
                which=which, runner=r_def, git_ops=g_def, admission=LocalAdmission(stream=admit_def),
            )
        self.assertEqual(rc_def, 1)
        self.assertIn("max_repairs=0", admit_def.getvalue())
        self.assertEqual(calls_def, ["claude"])  # zero builder calls!
        self.assertEqual(json.loads((out_def / "report.json").read_text(encoding="utf-8"))["stop_reason"], "max_repairs_exhausted")

        # 2. --review-existing --max-repairs 0 explicitly: zero builder turns.
        g_z = FakeGitOps([C1, C1, C1])
        r_z, calls_z = _make_changes_runner(g_z)
        out_z = self.root / "out-re-explicit0"
        with redirect_stdout(io.StringIO()):
            rc_z = cli.main(
                ["run", str(self.repo), str(self.direction), "--builder", "codex:gpt-6.1-sol", "--reviewer", "claude:claude-sonnet-5-5", "--review-existing", BASE, "--max-repairs", "0", "--out", str(out_z)],
                which=which, runner=r_z, git_ops=g_z, admission=LocalAdmission(stream=io.StringIO()),
            )
        self.assertEqual(rc_z, 1)
        self.assertEqual(calls_z, ["claude"])

        # 3. --review-existing --max-repairs 1 explicitly: 1 builder repair turn runs and accepts.
        g_one = FakeGitOps([C1, C1, C1, C2, C2, C2])
        r_one, calls_one = _make_changes_runner(g_one, accept_round1=True)
        out_one = self.root / "out-re-explicit1"
        with redirect_stdout(io.StringIO()):
            rc_one = cli.main(
                ["run", str(self.repo), str(self.direction), "--builder", "codex:gpt-6.1-sol", "--reviewer", "claude:claude-sonnet-5-5", "--review-existing", BASE, "--max-repairs", "1", "--out", str(out_one)],
                which=which, runner=r_one, git_ops=g_one, admission=LocalAdmission(stream=io.StringIO()),
            )
        self.assertEqual(rc_one, 0)
        self.assertEqual(calls_one, ["claude", "codex", "claude"])

        # 4. Ordinary sortie run without --review-existing still defaults to max_repairs=2.
        admit_ord = io.StringIO()
        rc_ord = cli.main(
            ["run", str(self.repo), str(self.direction), "--builder", "codex:gpt-6.1-sol", "--reviewer", "claude:claude-sonnet-5-5", "--dry-run"],
            which=which, git_ops=FakeGitOps([BASE]), admission=LocalAdmission(stream=admit_ord),
        )
        self.assertEqual(rc_ord, 0)
        self.assertIn("max_repairs=2", admit_ord.getvalue())

    def test_ordinary_run_guarded_round0_restore_and_vetoes(self) -> None:
        from sortie_kit import repair_auth, report as report_mod
        from sortie_kit.models import Refused

        def _changes_payload(commit: str, *, prior: list[dict] | None = None, fid: str = "F1") -> dict:
            return {
                "schema": REVIEW_SCHEMA, "verdict": "CHANGES", "target": {"kind": "commit", "commit": commit},
                "requirements": [{"asked": "fix bug", "status": "not_met", "where": "a.py:1"}],
                "findings": [] if prior else [{"id": fid, "severity": "major", "location": "a.py:1", "claim": "still broken", "evidence": "pytest failed", "recommendation": "fix", "requirement": 1}],
                "prior": prior or [], "runs": [{"command": "pytest", "ran": True, "exit_code": 1, "summary": "1 fail", "why": ""}],
                "examined": ["change.patch"], "not_examined": [],
            }

        def _make_runner(git_obj: FakeGitOps, *, r0_cleanup: bool = True, r1_cleanup: bool = True, r1_elapsed: float = 2.0, r1_reviews: bool = True):
            class _R:
                def __init__(self) -> None:
                    self.n = 0

                def run(self, argv, *, cwd, timeout_seconds, env=None):
                    self.n += 1
                    if self.n == 1:
                        return ExecResult(0, False, 2.0, _codex_stdout("built r0"), b"", cleanup_confirmed=r0_cleanup)
                    if self.n == 2:
                        md = git_obj.staged_calls[0]["review_md_text"]
                        nonce = md.split("===BEGIN-SORTIE-REVIEW-", 1)[1].split("===", 1)[0]
                        b_m, e_m = review.make_markers(nonce)
                        return ExecResult(0, False, 2.0, _claude_stdout(f"{b_m}\n{json.dumps(_changes_payload(C1))}\n{e_m}"), b"")
                    if self.n == 3:
                        return ExecResult(0, False, r1_elapsed, _codex_stdout("repaired r1"), b"", cleanup_confirmed=r1_cleanup)
                    if not r1_reviews:
                        raise AssertionError("unexpected round 1 review call")
                    md = git_obj.staged_calls[1]["review_md_text"]
                    nonce = md.split("===BEGIN-SORTIE-REVIEW-", 1)[1].split("===", 1)[0]
                    b_m, e_m = review.make_markers(nonce)
                    p = _changes_payload(C2, prior=[{"id": "F1", "resolved": False, "reason": "still broken"}])
                    return ExecResult(0, False, 2.0, _claude_stdout(f"{b_m}\n{json.dumps(p)}\n{e_m}"), b"")
            return _R()

        # 1. Ordinary multi-round max_repairs_exhausted restores C1 and summarizes round 1 review of C2.
        g1 = FakeGitOps([BASE, C1, C1, C1, C2, C2, C2], branch="feature/ord")
        out1 = self.root / "out-ord-restore"
        rep1 = loop.run_loop(
            self._config(max_repairs=1, out_dir=out1),
            runner=_make_runner(g1), git_ops=g1,
            admission=LocalAdmission(stream=io.StringIO()), progress=io.StringIO(),
        )
        self.assertEqual(rep1["stop_reason"], "max_repairs_exhausted")
        self.assertEqual(g1.restore_calls, [(C1, "feature/ord")])
        self.assertEqual(rep1["final_commit"], C1)
        self.assertEqual(rep1["initial_commit"], C1)
        self.assertEqual(rep1["unaccepted_commit"], C2)
        self.assertTrue(rep1["preserved_initial_commit"])
        self.assertNotIn("initial_commit_source", rep1)
        self.assertEqual(rep1["final_review_summary"]["round"], 1)
        md1 = (out1 / "report.md").read_text(encoding="utf-8")
        self.assertIn(f"round 0 commit preserved; unaccepted repair `{C2[:12]}` not kept on HEAD", md1)

        # 2. Ordinary round 1 resetting HEAD back to BASE restores C1 with base-specific wording.
        g_base = FakeGitOps([BASE, C1, C1, C1, BASE, BASE], branch="main")
        out_base = self.root / "out-ord-base"
        rep_base = loop.run_loop(
            self._config(max_repairs=1, out_dir=out_base),
            runner=_make_runner(g_base, r1_reviews=False), git_ops=g_base,
            admission=LocalAdmission(stream=io.StringIO()), progress=io.StringIO(),
        )
        self.assertEqual(rep_base["stop_reason"], "no_commit")
        self.assertEqual(g_base.restore_calls, [(C1, "main")])
        self.assertEqual(rep_base["final_commit"], C1)
        self.assertEqual(rep_base["unaccepted_commit"], BASE)
        self.assertTrue(rep_base["preserved_initial_commit"])
        md_base = (out_base / "report.md").read_text(encoding="utf-8")
        self.assertIn(f"round 0 commit preserved; HEAD had moved back to base `{BASE[:12]}`", md_base)
        self.assertNotIn("unaccepted repair", md_base)

        # 3. Round-0 branch switch (scope=None) leaves round0_commit unset: no restore even if round 1 switches back.
        g_sw = FakeGitOps([BASE, C1, C1, C1, C2, C2, C2], branch="main")
        br_seq = iter(["main", "other-branch"])
        g_sw.branch_name = lambda repo, *, timeout=10.0: next(br_seq, "main")  # type: ignore[method-assign]
        rep_sw = loop.run_loop(
            self._config(max_repairs=1, out_dir=self.root / "out-ord-r0-switch"),
            runner=_make_runner(g_sw), git_ops=g_sw,
            admission=LocalAdmission(stream=io.StringIO()), progress=io.StringIO(),
        )
        self.assertEqual(rep_sw["stop_reason"], "max_repairs_exhausted")
        self.assertEqual(g_sw.restore_calls, [])
        self.assertEqual(rep_sw["final_commit"], C2)
        self.assertNotIn("preserved_initial_commit", rep_sw)
        self.assertNotIn("observed_final_head", rep_sw)

        # 4. Round-0 branch_name Refused is caught (no host_error) and simply skips restoration.
        g_br_err = FakeGitOps([BASE, C1, C1, C1, C2, C2, C2], branch="main")
        br_calls = {"n": 0}
        def _flaky_branch(repo, *, timeout=10.0):
            br_calls["n"] += 1
            if br_calls["n"] == 2:
                raise Refused("branch query failed")
            return "main"
        g_br_err.branch_name = _flaky_branch  # type: ignore[method-assign]
        rep_be = loop.run_loop(
            self._config(max_repairs=1, out_dir=self.root / "out-ord-r0-brerr"),
            runner=_make_runner(g_br_err), git_ops=g_br_err,
            admission=LocalAdmission(stream=io.StringIO()), progress=io.StringIO(),
        )
        self.assertEqual(rep_be["stop_reason"], "max_repairs_exhausted")
        self.assertIsNone(rep_be["host_error"])
        self.assertEqual(g_br_err.restore_calls, [])

        # 5. Vetoes: round-1 builder_cleanup_confirmed=False, deadline exhausted, plus direct round-0 cleanup veto.
        for label, r1c, dur_s, r1_el, exp_reason in (
            ("r1-cleanup", False, 1800, 2.0, "process cleanup"),
            ("deadline", True, 120, 120.0, "deadline exhausted"),
        ):
            clk = FakeClock()
            gv = FakeGitOps([BASE, C1, C1, C1, C2, C2, C2], branch="main")
            rv = _make_runner(gv, r1_cleanup=r1c, r1_elapsed=r1_el, r1_reviews=(dur_s > 120))
            if dur_s == 120:
                orig_run = rv.run
                def _adv_run(argv, *, cwd, timeout_seconds, env=None, _o=orig_run, _c=clk):
                    res = _o(argv, cwd=cwd, timeout_seconds=timeout_seconds, env=env)
                    _c.advance(res.elapsed_seconds)
                    return res
                rv.run = _adv_run  # type: ignore[method-assign]
            rep_v = loop.run_loop(
                self._config(max_repairs=1, duration_seconds=dur_s, out_dir=self.root / f"out-ord-veto-{label}"),
                runner=rv, git_ops=gv, clock=clk,
                admission=LocalAdmission(stream=io.StringIO()), progress=io.StringIO(),
            )
            self.assertEqual(gv.restore_calls, [], label)
            self.assertFalse(rep_v["preserved_initial_commit"], label)
            self.assertIn(exp_reason, rep_v.get("preserve_skipped_reason") or "", label)
            self.assertEqual(rep_v["final_commit"], C2, label)
        # Round-0 builder_cleanup_confirmed=False stops at round 0 (no restore); direct restore_guard call also vetoes.
        g_r0v = FakeGitOps([C2], branch="main")
        _, pf_r0v = repair_auth.restore_initial_commit_if_safe(
            repo=self.repo, git=g_r0v, candidate_head=C1, final_commit=C2, initial_branch="main",
            rounds=[
                {"round": 0, "builder_cleanup_confirmed": False, "review": {"cleanup_confirmed": True, "mutated_live_repo": False, "launched": True, "mutation_checked": True, "scratch_removed": True}},
                {"round": 1, "builder_cleanup_confirmed": True},
            ],
            interrupted=False, host_error=None, stop_reason="max_repairs_exhausted",
            run_deadline=100.0, clock=lambda: 0.0,
        )
        self.assertEqual(g_r0v.restore_calls, [])
        self.assertFalse(pf_r0v["preserved_initial_commit"])

        # 6. Single-round ordinary non-accepted (max_repairs=0) does not restore or emit restore keys.
        g0 = FakeGitOps([BASE, C1, C1, C1], branch="main")
        rep0 = loop.run_loop(
            self._config(max_repairs=0, out_dir=self.root / "out-ord-single"),
            runner=_make_runner(g0), git_ops=g0,
            admission=LocalAdmission(stream=io.StringIO()), progress=io.StringIO(),
        )
        self.assertEqual(rep0["stop_reason"], "max_repairs_exhausted")
        self.assertEqual(g0.restore_calls, [])
        self.assertEqual(rep0["final_commit"], C1)
        self.assertNotIn("preserved_initial_commit", rep0)
        self.assertNotIn("initial_commit", rep0)

        # 7. Ordinary review_timeout with cleanup_confirmed=False vetoes restore.
        g_rt = FakeGitOps([BASE, C1, C1, C1, C2, C2, C2], branch="main")
        r_rt_base = _make_runner(g_rt)
        class _RtRunner:
            def run(self, argv, *, cwd, timeout_seconds, env=None):
                if r_rt_base.n == 3:
                    return ExecResult(None, True, 10.0, b"", b"", cleanup_confirmed=False)
                return r_rt_base.run(argv, cwd=cwd, timeout_seconds=timeout_seconds, env=env)
        rep_rt = loop.run_loop(
            self._config(max_repairs=1, out_dir=self.root / "out-ord-rev-timeout"),
            runner=_RtRunner(), git_ops=g_rt,
            admission=LocalAdmission(stream=io.StringIO()), progress=io.StringIO(),
        )
        self.assertEqual(rep_rt["stop_reason"], "review_timeout")
        self.assertEqual(g_rt.restore_calls, [])
        self.assertFalse(rep_rt["preserved_initial_commit"])
        self.assertEqual(rep_rt["final_commit"], C2)

        # 8. Ordinary HEAD == C1 with untracked-only file on no_new_commit -> preserved_initial_commit=True + leftover_untracked_paths.
        g_untr = FakeGitOps([BASE, C1, C1, C1, C1, C1], statuses=[[], [], [], [], ["?? scratch_note.txt"], ["?? scratch_note.txt"]], branch="main")
        rep_untr = loop.run_loop(
            self._config(max_repairs=1, out_dir=self.root / "out-ord-untr"),
            runner=_make_runner(g_untr, r1_reviews=False), git_ops=g_untr,
            admission=LocalAdmission(stream=io.StringIO()), progress=io.StringIO(),
        )
        self.assertEqual(rep_untr["stop_reason"], "no_new_commit")
        self.assertEqual(g_untr.restore_calls, [])
        self.assertTrue(rep_untr["preserved_initial_commit"])
        self.assertEqual(rep_untr.get("leftover_untracked_paths"), ["?? scratch_note.txt"])

        # 9. Ordinary repair_test_boundary_violation restores C1; pre_restore dirty protected path vetoes restore.
        import hashlib
        scope_f = self.root / "ord_scope.json"
        (self.repo / "tests").mkdir(exist_ok=True)
        prot_f = self.repo / "tests" / "prot.py"
        prot_f.write_bytes(b"ok\n")
        scope_f.write_text(json.dumps({
            "schema": "sortie.repair_scope.v1",
            "direction_sha256": hashlib.sha256(self.direction.read_bytes()).hexdigest(),
            "base_commit": BASE,
            "protected_paths": ["tests/prot.py"],
            "protected_behaviors": [],
        }), encoding="utf-8")
        oid1 = "a" * 40
        row_ok = ("100644", oid1, 3, ("tests", "prot.py"))

        def _scope_runner(git_obj: FakeGitOps, *, dirty_prot_on_r1: bool = False):
            class _SR:
                def __init__(self) -> None:
                    self.n = 0

                def run(self, argv, *, cwd, timeout_seconds, env=None):
                    self.n += 1
                    if self.n == 1:
                        git_obj.heads = [C1]
                        return ExecResult(0, False, 2.0, _codex_stdout("r0"), b"")
                    if self.n == 2:
                        md = git_obj.staged_calls[0]["review_md_text"]
                        nonce = md.split("===BEGIN-SORTIE-REVIEW-", 1)[1].split("===", 1)[0]
                        b_m, e_m = review.make_markers(nonce)
                        return ExecResult(0, False, 2.0, _claude_stdout(f"{b_m}\n{json.dumps(_changes_payload(C1))}\n{e_m}"), b"")
                    git_obj.heads = [C2]
                    if dirty_prot_on_r1:
                        prot_f.write_bytes(b"uncommitted-prot-edit\n")
                    return ExecResult(0, False, 2.0, _codex_stdout("r1"), b"")
            return _SR()

        g_bnd = FakeGitOps([BASE], branch="main")
        g_bnd.trees_by_commit = {BASE: [row_ok], C1: [row_ok], C2: [row_ok]}
        g_bnd.index_entries = [("H", "100644", oid1, 0, "tests/prot.py")]
        g_bnd.blobs_by_oid = {oid1: b"ok\n"}
        g_bnd.name_status_by_pair = {(C1, C2): [("M", "tests/prot.py")]}
        rep_bnd = loop.run_loop(
            self._config(max_repairs=1, out_dir=self.root / "out-ord-bnd", repair_scope_path=scope_f),
            runner=_scope_runner(g_bnd), git_ops=g_bnd,
            admission=LocalAdmission(stream=io.StringIO()), progress=io.StringIO(),
        )
        self.assertEqual(rep_bnd["stop_reason"], "repair_test_boundary_violation")
        self.assertEqual(g_bnd.restore_calls, [(C1, "main")])
        self.assertTrue(rep_bnd["preserved_initial_commit"])
        self.assertEqual(rep_bnd["final_commit"], C1)

        g_pdir = FakeGitOps([BASE], branch="main")
        g_pdir.trees_by_commit = {BASE: [row_ok], C1: [row_ok], C2: [row_ok]}
        g_pdir.index_entries = [("H", "100644", oid1, 0, "tests/prot.py")]
        g_pdir.blobs_by_oid = {oid1: b"ok\n"}
        g_pdir.name_status_by_pair = {(C1, C2): [("M", "tests/prot.py")]}
        rep_pdir = loop.run_loop(
            self._config(max_repairs=1, out_dir=self.root / "out-ord-pdir", repair_scope_path=scope_f),
            runner=_scope_runner(g_pdir, dirty_prot_on_r1=True), git_ops=g_pdir,
            admission=LocalAdmission(stream=io.StringIO()), progress=io.StringIO(),
        )
        self.assertEqual(rep_pdir["stop_reason"], "repair_test_boundary_violation")
        self.assertEqual(g_pdir.restore_calls, [])
        self.assertFalse(rep_pdir["preserved_initial_commit"])
        self.assertIn("pre-restore protected path check failed", rep_pdir.get("preserve_skipped_reason") or "")
        self.assertEqual(prot_f.read_bytes(), b"uncommitted-prot-edit\n")

        # 10. M1: Ordinary run starting on dirty tree (or preflight status error) vetoes restore cleanly.
        g_sd = FakeGitOps([BASE, C1, C1, C1, C2, C2, C2], statuses=[["?? operator_notes.txt"], []], branch="main")
        rep_sd = loop.run_loop(
            self._config(max_repairs=1, out_dir=self.root / "out-ord-started-dirty"),
            runner=_make_runner(g_sd), git_ops=g_sd,
            admission=LocalAdmission(stream=io.StringIO()), progress=io.StringIO(),
        )
        self.assertEqual(rep_sd["stop_reason"], "max_repairs_exhausted")
        self.assertEqual(g_sd.restore_calls, [])
        self.assertFalse(rep_sd["preserved_initial_commit"])
        self.assertIn("uncommitted or untracked changes before run started", rep_sd.get("preserve_skipped_reason") or "")
        self.assertEqual(rep_sd["final_commit"], C2)

        g_se = FakeGitOps([BASE, C1, C1, C1, C2, C2, C2], branch="main")
        st_calls = {"n": 0}
        def _flaky_status(repo_p):
            st_calls["n"] += 1
            if st_calls["n"] == 1:
                raise Refused("preflight status failed")
            return []
        g_se.status = _flaky_status  # type: ignore[method-assign]
        rep_se = loop.run_loop(
            self._config(max_repairs=1, out_dir=self.root / "out-ord-status-err"),
            runner=_make_runner(g_se), git_ops=g_se,
            admission=LocalAdmission(stream=io.StringIO()), progress=io.StringIO(),
        )
        self.assertEqual(g_se.restore_calls, [])
        self.assertFalse(rep_se["preserved_initial_commit"])
        self.assertIn("before run started", rep_se.get("preserve_skipped_reason") or "")

        # 11. M1: --out inside repo working tree vetoes restore; default out_dir=None (<git-common-dir>/sortie/runs/...) still restores.
        g_in = FakeGitOps([BASE, C1, C1, C1, C2, C2, C2], branch="main")
        rep_in = loop.run_loop(
            self._config(max_repairs=1, out_dir=self.repo / "in-repo-out"),
            runner=_make_runner(g_in), git_ops=g_in,
            admission=LocalAdmission(stream=io.StringIO()), progress=io.StringIO(),
        )
        self.assertEqual(g_in.restore_calls, [])
        self.assertFalse(rep_in["preserved_initial_commit"])
        self.assertIn("output directory is inside the repository working tree", rep_in.get("preserve_skipped_reason") or "")
        self.assertEqual(rep_in["final_commit"], C2)

        g_def_out = FakeGitOps([BASE, C1, C1, C1, C2, C2, C2], branch="main")
        rep_def_out = loop.run_loop(
            self._config(max_repairs=1, out_dir=None),
            runner=_make_runner(g_def_out), git_ops=g_def_out,
            admission=LocalAdmission(stream=io.StringIO()), progress=io.StringIO(),
        )
        self.assertEqual(g_def_out.restore_calls, [(C1, "main")])
        self.assertTrue(rep_def_out["preserved_initial_commit"])
        self.assertEqual(rep_def_out["final_commit"], C1)

    def test_sortie_review_command_standalone_fix_and_single_cli_onboarding(self) -> None:
        only_claude = lambda name: "/usr/bin/claude" if name == "claude" else None
        claude_and_agy = lambda name: f"/usr/bin/{name}" if name in ("claude", "agy") else None
        claude_and_codex = lambda name: f"/usr/bin/{name}" if name in ("claude", "codex") else None

        # 1. RunConfig.__post_init__ enforces builder=None strictly for supplied review-only runs.
        rev_seat = agents.resolve_standalone_reviewer(None, which=only_claude)
        self.assertEqual(rev_seat.agent, "claude")
        with self.assertRaises(Refused):
            RunConfig(repo=self.repo, direction_path=self.direction, builder=None, reviewer=rev_seat, max_repairs=0)
        with self.assertRaises(Refused):
            RunConfig(
                repo=self.repo, direction_path=self.direction, builder=None, reviewer=rev_seat,
                review_existing_base="HEAD~1", max_repairs=1,
            )
        ok_cfg = RunConfig(
            repo=self.repo, direction_path=self.direction, builder=None, reviewer=rev_seat,
            review_existing_base="HEAD~1", max_repairs=0,
        )
        self.assertIsNone(ok_cfg.builder)

        # 2. Single-CLI `sortie review --brief ...` works without --builder or --allow-same-family,
        #    validates --pass-env against reviewer, writes builder=None, and renders via `sortie report`.
        g_rev = FakeGitOps([C1, C1, C1], branch="main", resolved_refs={"HEAD~1": BASE})
        r_rev = FakeRunner([
            ExecResult(0, False, 1.0, _claude_stdout(_review_payload(C1, "nonce000", verdict="ACCEPT")), b""),
        ])
        out_rev = self.root / "out-review-only"
        admit_buf = io.StringIO()
        stdout_buf = io.StringIO()
        stderr_buf = io.StringIO()
        with mock.patch("sortie_kit.loop.secrets.token_hex", return_value="nonce000"), \
             redirect_stdout(stdout_buf), redirect_stderr(stderr_buf):
            rc = cli.main(
                ["review", str(self.repo), "--brief", str(self.direction), "--out", str(out_rev)],
                which=only_claude, runner=r_rev, git_ops=g_rev,
                admission=LocalAdmission(stream=admit_buf), sandbox_check=lambda seat, **_kw: seat,
            )
        self.assertEqual(rc, 0)
        rep = json.loads((out_rev / "report.json").read_text(encoding="utf-8"))
        self.assertTrue(rep["accepted"])
        self.assertIsNone(rep["builder"])
        self.assertEqual(rep["reviewer"]["provider"], "claude")
        self.assertEqual(rep["initial_commit_source"], "supplied")
        self.assertIn("builder:   none (review-only", admit_buf.getvalue())
        self.assertIn("Builder: none (review-only; commit author unknown, same-family check not applicable)", (out_rev / "report.md").read_text(encoding="utf-8"))
        rep_out = io.StringIO()
        with redirect_stdout(rep_out):
            self.assertEqual(cli.main(["report", str(out_rev)]), 0)
        self.assertIn("Builder: none (review-only", rep_out.getvalue())

        # --pass-env validation still covers reviewer seat when builder is None (reserved & unknown collision refused).
        with redirect_stderr(io.StringIO()):
            rc_bad_env = cli.main(
                ["review", str(self.repo), "--brief", str(self.direction), "--pass-env", "PATH", "--dry-run"],
                which=only_claude, sandbox_check=lambda seat, **_kw: seat,
            )
        self.assertEqual(rc_bad_env, 2)

        # 3. Single-CLI `sortie review --fix` refuses without --allow-same-family with actionable hint,
        #    and succeeds when --allow-same-family is passed.
        err_fix = io.StringIO()
        with redirect_stderr(err_fix):
            rc_fix_ref = cli.main(
                ["review", str(self.repo), "--brief", str(self.direction), "--fix", "--dry-run"],
                which=only_claude, git_ops=FakeGitOps([C1], resolved_refs={"HEAD~1": BASE}),
                sandbox_check=lambda seat, **_kw: seat,
            )
        self.assertEqual(rc_fix_ref, 2)
        self.assertIn("--allow-same-family", err_fix.getvalue())

        admit_sf = io.StringIO()
        rc_fix_sf = cli.main(
            ["review", str(self.repo), "--brief", str(self.direction), "--fix", "--allow-same-family", "--dry-run"],
            which=only_claude, git_ops=FakeGitOps([C1], resolved_refs={"HEAD~1": BASE}),
            admission=LocalAdmission(stream=admit_sf), sandbox_check=lambda seat, **_kw: seat,
        )
        self.assertEqual(rc_fix_sf, 0)
        self.assertIn("builder:   claude:", admit_sf.getvalue())
        self.assertIn("max_repairs=2", admit_sf.getvalue())

        # 4. Two-CLI `sortie review --fix` auto-picks cross-family builder + reviewer cleanly.
        admit_2 = io.StringIO()
        rc_2 = cli.main(
            ["review", str(self.repo), "--brief", str(self.direction), "--fix", "--dry-run"],
            which=claude_and_agy, git_ops=FakeGitOps([C1], resolved_refs={"HEAD~1": BASE}),
            admission=LocalAdmission(stream=admit_2), sandbox_check=lambda seat, **_kw: seat,
        )
        self.assertEqual(rc_2, 0)
        self.assertIn("builder:   claude:", admit_2.getvalue())
        self.assertIn("provider=agy", admit_2.getvalue())

        admit_exp_rev = io.StringIO()
        rc_exp_rev = cli.main(
            ["review", str(self.repo), "--brief", str(self.direction), "--fix", "--reviewer", "claude:opus", "--dry-run"],
            which=claude_and_codex, git_ops=FakeGitOps([C1], resolved_refs={"HEAD~1": BASE}),
            admission=LocalAdmission(stream=admit_exp_rev), sandbox_check=lambda seat, **_kw: seat,
        )
        self.assertEqual(rc_exp_rev, 0)
        self.assertIn("builder:   codex:", admit_exp_rev.getvalue())
        self.assertIn("provider=claude", admit_exp_rev.getvalue())

        # 5. Contradictory flags on `sortie review` are refused cleanly.
        for bad_args in (
            ["review", str(self.repo), "--brief", str(self.direction), "--fix", "--max-repairs", "0"],
            ["review", str(self.repo), "--brief", str(self.direction), "--builder", "codex"],
            ["review", str(self.repo), "--brief", str(self.direction), "--builder-network"],
            ["review", str(self.repo), "--brief", str(self.direction), "--family", "builder=gpt"],
        ):
            with redirect_stderr(io.StringIO()):
                self.assertEqual(
                    cli.main(bad_args, which=claude_and_codex, sandbox_check=lambda seat, **_kw: seat),
                    2, bad_args,
                )

        # 6. `sortie doctor --no-probe` prints single-CLI onboarding hint when 1 CLI is installed.
        doc_buf = io.StringIO()
        rc_doc = cli._cmd_doctor(probe=False, which=only_claude, stream=doc_buf)
        self.assertEqual(rc_doc, 0)
        self.assertIn("sortie review --brief task.md", doc_buf.getvalue())

    def test_terminal_summary_compact_admission_and_findings_first_report(self) -> None:
        from sortie_kit import report as report_mod, terminal

        # 1. Compact vs verbose LocalAdmission: compact hides raw argv & v2 label, preserves security lines and masking.
        fake_tok_a = "sk-" + "projA1b2C3d4E5f6G7h8"
        fake_tok_b = "sk-" + "projZ9y8X7w6V5u4T3s2"
        cfg_sec = self._config(
            setup_cmd="export API_KEY=" + fake_tok_a + " && true",
            test_cmd="pytest --token " + fake_tok_b,
            verify_repair_cmd="pytest -q",
        )
        compact_buf = io.StringIO()
        verbose_buf = io.StringIO()
        rec_c = LocalAdmission(stream=compact_buf, verbose=False).authorize(cfg_sec)
        rec_v = LocalAdmission(stream=verbose_buf, verbose=True).authorize(cfg_sec)
        self.assertEqual(rec_c, rec_v)
        c_txt, v_txt = compact_buf.getvalue(), verbose_buf.getvalue()
        self.assertTrue(c_txt.startswith("sortie-kit\n"))
        self.assertNotIn("sortie-kit v2", c_txt)
        self.assertNotIn("sortie-kit v2", v_txt)
        self.assertIn("local unsigned admission", v_txt)
        self.assertNotIn("local unsigned admission", c_txt)
        self.assertNotIn("codex exec", c_txt)
        self.assertIn("codex exec", v_txt)
        self.assertIn("setup_cmd:", c_txt)
        self.assertIn("test_cmd:", c_txt)
        self.assertIn("verify_cmd:", c_txt)
        self.assertNotIn(fake_tok_a, c_txt)
        self.assertNotIn(fake_tok_b, c_txt)

        # Compact admission still discloses local_sockets=on/off even when local_sockets_note is None.
        from dataclasses import replace
        b_on = replace(cfg_sec.builder, local_sockets_enabled=True, local_sockets_note=None)
        r_off = replace(cfg_sec.reviewer, local_sockets_enabled=False, local_sockets_note=None)
        ls_buf = io.StringIO()
        LocalAdmission(stream=ls_buf, verbose=False).authorize(replace(cfg_sec, builder=b_on, reviewer=r_off))
        ls_lines = {ln.strip().split(":", 1)[0]: ln for ln in ls_buf.getvalue().splitlines() if ":" in ln}
        self.assertIn("local_sockets=on", ls_lines["builder"])
        self.assertIn("local_sockets=off", ls_lines["reviewer"])
        ls_rev_only = io.StringIO()
        LocalAdmission(stream=ls_rev_only, verbose=False).authorize(
            replace(
                cfg_sec,
                builder=None,
                review_existing_base=BASE,
                max_repairs=0,
                reviewer=replace(cfg_sec.reviewer, local_sockets_enabled=True, local_sockets_note=None),
            )
        )
        self.assertIn("local_sockets=on", ls_rev_only.getvalue())

        # 2. Findings-first report.md places ## Findings before ## Run Details and ## Round 0.
        sample_rep = {
            "run_id": "r-ux", "repo": "/repo", "out_dir": "/var/runs/run-ux",
            "stop_reason": "max_repairs_exhausted", "rounds_completed": 1, "repair_rounds": 0,
            "accepted": False, "base_head": BASE, "final_commit": C1,
            "preserved_initial_commit": True, "unaccepted_commit": C2,
            "total_elapsed_seconds": 95.0, "total_builder_seconds": 20.0, "total_review_seconds": 75.0,
            "builder": None,
            "reviewer": {"agent": "agy", "provider": "agy", "model": "gemini-4-neon-medium", "family": "gemini", "mode": "review-run"},
            "rounds": [{
                "round": 0, "commit": C1, "supplied": True,
                "review": {
                    "valid": True, "verdict": "CHANGES", "elapsed_seconds": 75.0,
                    "runs": [{"command": "pytest", "ran": True, "exit_code": 0, "summary": "28 passed", "why": ""}],
                    "findings": [{
                        "id": "F1", "severity": "major", "location": "load_book.py:189",
                        "claim": "\x1b[31msurname field missing\x1b[0m token=" + fake_tok_a + "\r\nnext",
                        "evidence": "e", "recommendation": "r", "requirement": 1,
                    }],
                    "requirements": [{"asked": "match surname", "status": "not_met", "where": "load_book.py:189"}],
                    "prior": [],
                },
            }],
        }
        md = report_mod.render_report_md(sample_rep)
        self.assertLess(md.index("## Findings"), md.index("## Run Details"))
        self.assertLess(md.index("## Run Details"), md.index("## Round 0"))
        findings_sec = md[md.index("## Findings") : md.index("## Run Details")]
        self.assertNotIn("\x1b", findings_sec)
        self.assertNotIn("\r", findings_sec)
        self.assertNotIn(fake_tok_a, findings_sec)

        # 3. Terminal summary strips ANSI/control chars, masks secrets, and shows preserved commit + findings.
        term = terminal.render_terminal_summary(sample_rep)
        self.assertIn("Not accepted (max_repairs_exhausted, 1m 35s)", term)
        self.assertIn("Blocking issues (1):", term)
        self.assertIn("[major] F1 (load_book.py:189):", term)
        self.assertIn("surname field missing", term)
        self.assertNotIn("\x1b", term)
        self.assertNotIn("\r", term)
        self.assertNotIn(fake_tok_a, term)
        self.assertIn(f"Commit:   {C1[:12]} (preserved; unaccepted repair {C2[:12]} discarded)", term)
        self.assertIn("Report:   /var/runs/run-ux/report.md", term)

        # Prior-round blocking findings include round label when a later round stops without a valid review.
        prior_rep = {
            **sample_rep,
            "stop_reason": "review_timeout",
            "rounds_completed": 2,
            "rounds": [
                sample_rep["rounds"][0],
                {"round": 1, "commit": C2, "review": {"valid": False, "timed_out": True}},
            ],
        }
        self.assertIn("Blocking issues (1, Round 0):", terminal.render_terminal_summary(prior_rep))

        # 4. CLI default prints concise terminal summary; --verbose prints full Markdown report.
        only_claude = lambda name: "/usr/bin/claude" if name == "claude" else None
        for is_v in (False, True):
            g_v = FakeGitOps([C1, C1, C1], branch="main", resolved_refs={"HEAD~1": BASE})
            r_v = FakeRunner([ExecResult(0, False, 1.0, _claude_stdout(_review_payload(C1, "nonce000", verdict="ACCEPT")), b"")])
            out_v = self.root / f"out-v-{int(is_v)}"
            s_out, s_err = io.StringIO(), io.StringIO()
            argv_v = ["review", str(self.repo), "--brief", str(self.direction), "--out", str(out_v)] + (["--verbose"] if is_v else [])
            with mock.patch("sortie_kit.loop.secrets.token_hex", return_value="nonce000"), \
                 redirect_stdout(s_out), redirect_stderr(s_err):
                rc_v = cli.main(argv_v, which=only_claude, runner=r_v, git_ops=g_v, sandbox_check=lambda seat, **_kw: seat)
            self.assertEqual(rc_v, 0)
            if is_v:
                self.assertIn("# sortie-kit Report: ACCEPTED", s_out.getvalue())
                self.assertIn("local unsigned admission", s_err.getvalue())
            else:
                self.assertIn("Accepted (", s_out.getvalue())
                self.assertNotIn("# sortie-kit Report:", s_out.getvalue())
                self.assertNotIn("local unsigned admission", s_err.getvalue())

        # 5. Review-only (builder=None) handles CHANGES and BLOCKED stops cleanly across report.json, report.md, and terminal summary.
        f_blk = {
            "id": "F1", "severity": "major", "location": "app.py:4",
            "claim": "missing guard", "evidence": "probe failed", "recommendation": "add guard", "requirement": 1,
        }
        for label_nr, rev_payload, exp_stop, exp_term in (
            (
                "changes",
                _review_payload(C1, "nonce000", verdict="CHANGES", findings=[f_blk], req_status="not_met"),
                "max_repairs_exhausted",
                "Blocking issues (1):",
            ),
            (
                "blocked",
                "===BEGIN-SORTIE-REVIEW-nonce000===\n" + json.dumps({
                    "schema": REVIEW_SCHEMA, "target": {"kind": "commit", "commit": C1},
                    "verdict": "BLOCKED",
                    "requirements": [{"asked": "tests pass", "status": "not_checked", "where": ""}],
                    "runs": [{"command": "pytest", "ran": False, "exit_code": None, "summary": "", "why": "sandbox denied"}],
                    "findings": [], "prior": [], "examined": ["app.py"], "not_examined": ["tests"],
                }) + "\n===END-SORTIE-REVIEW-nonce000===\n",
                "review_blocked",
                "Not accepted: blocked",
            ),
        ):
            g_nr = FakeGitOps([C1, C1, C1], branch="main", resolved_refs={"HEAD~1": BASE})
            r_nr = FakeRunner([ExecResult(0, False, 1.0, _claude_stdout(rev_payload), b"")])
            out_nr = self.root / f"out-nr-{label_nr}"
            s_out_nr, s_err_nr = io.StringIO(), io.StringIO()
            with mock.patch("sortie_kit.loop.secrets.token_hex", return_value="nonce000"), \
                 redirect_stdout(s_out_nr), redirect_stderr(s_err_nr):
                rc_nr = cli.main(
                    ["review", str(self.repo), "--brief", str(self.direction), "--out", str(out_nr)],
                    which=only_claude, runner=r_nr, git_ops=g_nr, sandbox_check=lambda seat, **_kw: seat,
                )
            self.assertEqual(rc_nr, 1, label_nr)
            rep_nr = json.loads((out_nr / "report.json").read_text(encoding="utf-8"))
            self.assertIsNone(rep_nr["builder"], label_nr)
            self.assertEqual(rep_nr["stop_reason"], exp_stop, label_nr)
            self.assertIn("Builder: none (review-only", (out_nr / "report.md").read_text(encoding="utf-8"), label_nr)
            self.assertIn(exp_term, s_out_nr.getvalue(), label_nr)
