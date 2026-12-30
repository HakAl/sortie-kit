"""Pure unit tests for Wave 2b Part 3 compatibility controller integration."""
from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import hashlib
import io
import json
from pathlib import Path
import shutil
import tempfile
import unittest

from sortie_kit import cli, compat_phase, compat_spec, loop
from sortie_kit.compat_spec import (
    CompatibilityError,
    INERT_CONTROL_EXPECTED_STDOUT_SHA256,
    INERT_CONTROL_PROBE_SHA256,
)
from sortie_kit.models import (
    REPAIR_AUTH_STOP_REASONS,
    REPAIR_SCOPE_SCHEMA,
    REVIEW_SCHEMA,
    ExecResult,
    LocalAdmission,
    Refused,
    RunConfig,
    Seat,
)

ROOT = Path(__file__).resolve().parents[2]
SCRATCH = ROOT / ".scratch" / "unit-compat-controller"

BASE = "0" * 40
C1 = "1" * 40
C2 = "2" * 40
RUNTIME_PIN = "a" * 64
EXP_STDOUT_PASS = "b" * 64
OBS_STDOUT_MISMATCH = "c" * 64


def _codex_stdout(text: str) -> bytes:
    return (
        json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": text}}) + "\n"
        + json.dumps({"type": "turn.completed", "usage": {"input_tokens": 15, "output_tokens": 8}}) + "\n"
    ).encode("utf-8")


def _claude_stdout(text: str) -> bytes:
    return (
        json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": text, "usage": {"input_tokens": 20, "output_tokens": 10}}) + "\n"
    ).encode("utf-8")


def _review_payload(
    verdict: str,
    *,
    commit: str = C1,
    requirements: list[dict] | None = None,
    findings: list[dict] | None = None,
    prior: list[dict] | None = None,
) -> dict:
    return {
        "schema": REVIEW_SCHEMA,
        "verdict": verdict,
        "target": {"kind": "commit", "commit": commit},
        "requirements": requirements if requirements is not None else [{"asked": "requested fix", "status": "met", "where": "app.py:1"}],
        "findings": findings if findings is not None else [],
        "runs": [{"command": "pytest -q", "ran": True, "exit_code": 0, "summary": "ok", "why": ""}],
        "prior": prior if prior is not None else [],
        "examined": ["app.py"],
        "not_examined": [],
    }


def _compat_result(
    *,
    spec,
    run_id: str,
    round_num: int,
    commit: str | None,
    inert_control: bool,
    status: str = "pass",
    reason: str = "digest_match",
    observed_stdout: str | None = None,
    **overrides,
) -> dict:
    exp_probe = INERT_CONTROL_PROBE_SHA256 if inert_control else spec.probe_sha256
    exp_out = INERT_CONTROL_EXPECTED_STDOUT_SHA256 if inert_control else spec.expected_stdout_sha256
    obs = exp_out if (observed_stdout is None and status == "pass") else (OBS_STDOUT_MISMATCH if observed_stdout is None else observed_stdout)
    rec = {
        "started": True,
        "completed": True,
        "run_id": run_id,
        "round": round_num,
        "commit": commit,
        "inert_control": inert_control,
        "runtime_sha256": spec.runtime_sha256,
        "probe_sha256": exp_probe,
        "expected_stdout_sha256": exp_out,
        "status": status,
        "reason": reason,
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
        "stdout_bytes": 16,
        "stderr_bytes": 0,
        "observed_stdout_sha256": obs,
        "stderr_sha256": None,
        "elapsed_seconds": 0.25,
        "runtime_identity": {"runtime_sha256": spec.runtime_sha256, "st_dev": 1, "st_ino": 100, "mount_id": 80},
    }
    rec.update(overrides)
    return rec


class _FakeScratch:
    def __init__(self, path: Path) -> None:
        self.path = str(path)
        self.why: str | None = None
        path.mkdir(parents=True, exist_ok=True)
        (path / "candidate").mkdir(exist_ok=True)

    def unreplaced(self) -> None:
        return None

    def remove(self, seconds: float = 30.0) -> bool:
        shutil.rmtree(self.path, ignore_errors=True)
        return True


class _FakeGit:
    def __init__(self, *, head: str = C1, base: str = BASE, branch: str = "main", status_lines: list[str] | None = None, scratch_root: Path | None = None) -> None:
        self.cur_head = head
        self.base = base
        self.branch = branch
        self.status_lines = list(status_lines or [])
        self.scratch_root = scratch_root
        self._scratch_seq = 0
        self.restore_calls: list[tuple[str, str, str | None]] = []
        self.diff_entries: list[tuple[str, str]] = [("M", "app.py")]
        self.tree_rows: dict[str, list[tuple[str, str, int | None, tuple[str, ...]]]] = {}
        self.index_entries: list[tuple[str, str, str, int, str]] = []
        self.blobs: dict[str, bytes] = {}
        self.on_post_compat_branch: str | None = None

    def head(self, repo: Path, *, timeout: float = 30.0) -> str:
        return self.cur_head

    def resolve_commit(self, repo: Path, ref: str, *, timeout: float = 30.0) -> str:
        return self.base if ref == BASE else ref

    def is_ancestor(self, repo: Path, ancestor: str, descendant: str, *, timeout: float = 30.0) -> bool:
        return True

    def branch_name(self, repo: Path, *, timeout: float = 10.0) -> str:
        return self.branch

    def branch_and_commits(self, repo: Path, base: str, candidate: str, *, timeout: float = 5.0):
        return self.branch, [(candidate, "candidate commit")]

    def toplevel(self, repo: Path, *, timeout: float = 10.0) -> Path:
        return repo

    def common_dir(self, repo: Path) -> Path:
        return repo / ".git"

    def status(self, repo: Path) -> list[str]:
        return list(self.status_lines)

    def diff_numstat(self, repo: Path, base: str, candidate: str) -> dict[str, int]:
        return {"files_touched": 1, "lines_added": 4, "lines_deleted": 1}

    def diff_name_status(self, repo: Path, base: str, candidate: str, *, timeout: float = 30.0) -> list[tuple[str, str]]:
        return list(self.diff_entries)

    def list_tree(self, repo: Path, commit: str, *, timeout: float = 15.0, label: str = "commit"):
        return list(self.tree_rows.get(commit, []))

    def ls_files_index(self, repo: Path, *, timeout: float = 15.0):
        return list(self.index_entries)

    def read_blob(self, repo: Path, oid: str, *, timeout: float = 15.0) -> bytes:
        return self.blobs[oid]

    def check_export_bounds(self, repo: Path, commit: str, *, timeout: float = 15.0, label: str = "base commit") -> None:
        return None

    def init_throwaway_repos(self, scratch, *, timeout: float = 5.0) -> bool:
        return True

    def make_temp(self, repo: Path):
        self._scratch_seq += 1
        base = self.scratch_root if self.scratch_root is not None else repo.parent
        return _FakeScratch(base / f"_fake_scratch_{self._scratch_seq}")

    def stage_review(self, scratch, **kwargs):
        root = Path(scratch.path)
        (root / "REVIEW.md").write_text(str(kwargs.get("review_md_text") or ""), encoding="utf-8")
        (root / "tmp").mkdir(exist_ok=True)
        return {"path": str(root), "candidate_path": str(root / "candidate"), "tmp_path": str(root / "tmp"), "skipped": 0}

    def restore_commit(self, repo: Path, commit: str, *, expected_branch: str, expected_head: str | None = None, timeout: float = 30.0) -> str:
        self.restore_calls.append((commit, expected_branch, expected_head))
        self.cur_head = commit
        return commit


class _ScriptedSeatRunner:
    def __init__(self, *, git: _FakeGit, reviews: list[dict], builder_commits: list[str] | None = None) -> None:
        self.git = git
        self.reviews = list(reviews)
        self.builder_commits = list(builder_commits or [C2])
        self.calls: list[list[str]] = []

    def run(self, argv: list[str], *, cwd: Path, timeout_seconds: float, env=None) -> ExecResult:
        self.calls.append(list(argv))
        prompt = argv[-1]
        if "REVIEW.md" in prompt or "===BEGIN-SORTIE-REVIEW-" in prompt:
            marker_prefix = "===BEGIN-SORTIE-REVIEW-"
            nonce = ""
            for cand_md in (Path(cwd) / "REVIEW.md", Path(cwd).parent / "REVIEW.md"):
                if cand_md.is_file():
                    txt = cand_md.read_text(encoding="utf-8")
                    idx = txt.find(marker_prefix)
                    if idx >= 0:
                        nonce = txt[idx + len(marker_prefix):].split("===", 1)[0]
                        break
            payload = dict(self.reviews.pop(0))
            payload["target"] = {"kind": "commit", "commit": self.git.cur_head}
            body = f"===BEGIN-SORTIE-REVIEW-{nonce}===\n{json.dumps(payload)}\n===END-SORTIE-REVIEW-{nonce}===\n"
            return ExecResult(exit_code=0, timed_out=False, elapsed_seconds=0.2, stdout=_claude_stdout(body), stderr=b"")
        if self.builder_commits:
            self.git.cur_head = self.builder_commits.pop(0)
        return ExecResult(exit_code=0, timed_out=False, elapsed_seconds=0.2, stdout=_codex_stdout("committed"), stderr=b"")


class _ScriptedCompatRunner:
    def __init__(self, *, dry_fn=None, preflight_fn=None, check_fn=None) -> None:
        self.dry_fn = dry_fn
        self.preflight_fn = preflight_fn
        self.check_fn = check_fn
        self.dry_calls = 0
        self.preflight_calls: list[str] = []
        self.check_calls: list[tuple[str, str, int]] = []

    def dry_run(self, spec, *, deadline=None) -> dict:
        self.dry_calls += 1
        if self.dry_fn is not None:
            return self.dry_fn(spec, deadline=deadline)
        return {
            "mode": "dry_run", "valid": True, "live_isolation": "untested", "platform": "linux",
            "runtime_sha256": spec.runtime_sha256,
            "runtime_identity": {"runtime_sha256": spec.runtime_sha256, "st_dev": 1, "st_ino": 100, "mount_id": 80},
        }

    def preflight(self, spec, *, run_id: str, deadline=None) -> dict:
        self.preflight_calls.append(run_id)
        if self.preflight_fn is not None:
            return self.preflight_fn(spec, run_id=run_id, deadline=deadline)
        return _compat_result(spec=spec, run_id=run_id, round_num=-1, commit=None, inert_control=True, status="pass")

    def check_commit(self, spec, *, repo, commit, run_id, round_num, deadline, expected_runtime_identity=None) -> dict:
        self.check_calls.append((run_id, commit, round_num))
        if self.check_fn is not None:
            return self.check_fn(spec, repo=repo, commit=commit, run_id=run_id, round_num=round_num, deadline=deadline, expected_runtime_identity=expected_runtime_identity)
        return _compat_result(spec=spec, run_id=run_id, round_num=round_num, commit=commit, inert_control=False, status="pass")


class CompatControllerTests(unittest.TestCase):
    def setUp(self) -> None:
        SCRATCH.mkdir(parents=True, exist_ok=True)
        self.root = Path(tempfile.mkdtemp(dir=SCRATCH))
        self.repo = self.root / "repo"
        self.repo.mkdir()
        (self.repo / ".git").mkdir()
        self.direction = self.root / "direction.md"
        self.direction.write_bytes(b"Apply targeted fix while preserving compatibility.\n")
        self.dir_sha = hashlib.sha256(self.direction.read_bytes()).hexdigest()
        self.probe_path = self.root / "compat_probe.py"
        self.probe_bytes = b"print('compat-probe-ok')\n"
        self.probe_path.write_bytes(self.probe_bytes)
        self.probe_sha = hashlib.sha256(self.probe_bytes).hexdigest()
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

    def _write_scope(self, name: str = "scope.json", *, behaviors: list[str] | None = None, paths: list[str] | None = None, include_compat: bool = True) -> Path:
        obj = {
            "schema": REPAIR_SCOPE_SCHEMA,
            "direction_sha256": self.dir_sha,
            "base_commit": BASE,
            "protected_behaviors": behaviors if behaviors is not None else ["Preserve legacy contract"],
            "protected_paths": paths if paths is not None else [],
        }
        if include_compat:
            obj["compatibility"] = {
                "probe_path": str(self.probe_path),
                "probe_sha256": self.probe_sha,
                "expected_stdout_sha256": EXP_STDOUT_PASS,
                "runtime_sha256": RUNTIME_PIN,
            }
        p = self.root / name
        p.write_text(json.dumps(obj, indent=2), encoding="utf-8")
        return p

    def _run_cli(self, extra_args: list[str], *, git: _FakeGit, seat_runner: _ScriptedSeatRunner, compat_runner, sandbox_check=None):
        which = lambda name: f"/usr/bin/{name}" if name in ("codex", "claude") else None
        out_s, err_s = io.StringIO(), io.StringIO()
        sc = sandbox_check if sandbox_check is not None else (lambda seat, **_kw: seat)
        with redirect_stdout(out_s), redirect_stderr(err_s):
            rc = cli.main(
                ["run", str(self.repo), str(self.direction), "--builder", "codex:gpt-6.1-sol", "--reviewer", "claude:claude-sonnet-5-5", *extra_args],
                which=which, runner=seat_runner, git_ops=git, admission=LocalAdmission(stream=err_s),
                sandbox_check=sc, compat_runner=compat_runner,
            )
        return rc, out_s.getvalue(), err_s.getvalue()

    def test_mx_mb_suffix_and_clamping_scenarios(self) -> None:
        self.assertIn("repair_compatibility_mismatch", REPAIR_AUTH_STOP_REASONS)
        self.assertIn("repair_compatibility_unverified", REPAIR_AUTH_STOP_REASONS)

        # 1. M.X disclosed conflict stops before repair with repair_scope_unresolvable (compat check never reached).
        scope_mx = self._write_scope("mx.json", behaviors=["Preserve check_type_list(True) == ['True']"])
        git_mx = _FakeGit(head=C1)
        cr_mx = _ScriptedCompatRunner()
        sr_mx = _ScriptedSeatRunner(
            git=git_mx,
            reviews=[_review_payload(
                "CHANGES",
                requirements=[{"asked": "Reject booleans", "status": "disclosed", "where": "validation.py:1"}],
                findings=[{"id": "F1", "severity": "major", "location": "validation.py:1", "claim": "dedup bug", "evidence": "fail", "recommendation": "fix", "requirement": 1}],
            )],
        )
        out_mx = self.root / "out_mx"
        rc, _, _ = self._run_cli(["--review-existing", BASE, "--max-repairs", "1", "--repair-scope", str(scope_mx), "--out", str(out_mx)], git=git_mx, seat_runner=sr_mx, compat_runner=cr_mx)
        self.assertEqual(rc, 1)
        rep = json.loads((out_mx / "report.json").read_text(encoding="utf-8"))
        self.assertEqual(rep["stop_reason"], "repair_scope_unresolvable")
        self.assertEqual(len(cr_mx.preflight_calls), 1)
        self.assertEqual(cr_mx.check_calls, [])

        # 2. M.X undisclosed boolean regression: reviewer returns provisional ACCEPT, compat returns mismatch -> refused + C1 restored!
        git_mx2 = _FakeGit(head=C1)
        cr_mx2 = _ScriptedCompatRunner(
            check_fn=lambda spec, **kw: _compat_result(
                spec=spec, run_id=kw["run_id"], round_num=kw["round_num"], commit=kw["commit"],
                inert_control=False, status="mismatch", reason="digest_mismatch", observed_stdout=OBS_STDOUT_MISMATCH,
            )
        )
        sr_mx2 = _ScriptedSeatRunner(
            git=git_mx2,
            reviews=[
                _review_payload("CHANGES", findings=[{"id": "F1", "severity": "major", "location": "v.py:1", "claim": "bug", "evidence": "e", "recommendation": "r", "requirement": 1}]),
                _review_payload(
                    "ACCEPT",
                    requirements=[
                        {"asked": "dedup", "status": "met", "where": "v.py:1"},
                        {"asked": "extra edge", "status": "not_checked", "where": "v.py:2"},
                        {"asked": "legacy note", "status": "disclosed", "where": "v.py:3"},
                    ],
                    prior=[{"id": "F1", "resolved": True, "reason": "fixed"}],
                ),
            ],
            builder_commits=[C2],
        )
        out_mx2 = self.root / "out_mx2"
        rc, md_stdout, _ = self._run_cli(["--review-existing", BASE, "--max-repairs", "1", "--repair-scope", str(scope_mx), "--out", str(out_mx2)], git=git_mx2, seat_runner=sr_mx2, compat_runner=cr_mx2)
        self.assertEqual(rc, 1)
        rep2 = json.loads((out_mx2 / "report.json").read_text(encoding="utf-8"))
        self.assertFalse(rep2["accepted"])
        self.assertEqual(rep2["accepted_not_checked"], 0)
        self.assertEqual(rep2["accepted_disclosed"], 0)
        self.assertEqual(rep2["stop_reason"], "repair_compatibility_mismatch")
        self.assertEqual(rep2["rounds"][1]["review"]["verdict"], "ACCEPT")
        self.assertEqual(rep2["rounds"][1]["accept_refused_reason"], "repair_compatibility_mismatch")
        self.assertTrue(rep2["preserved_initial_commit"])
        self.assertEqual(rep2["final_commit"], C1)
        self.assertEqual(git_mx2.restore_calls, [(C1, "main", C2)])
        self.assertEqual(rep2["compatibility_preflight"]["run_id"], rep2["run_id"])
        rep2_md = (out_mx2 / "report.md").read_text(encoding="utf-8")
        self.assertIn("ACCEPT (controller refused)", rep2_md)
        self.assertIn("Compatibility check: `mismatch`", rep2_md)
        self.assertNotIn("compat-probe-ok", rep2_md)
        self.assertIn("Not accepted: repair_compatibility_mismatch", md_stdout)
        self.assertIn("preserved", md_stdout)

        # 3. M.B approved policy, Suffix clean preservation, and Clamping valid mean-only fix all ACCEPT when compat passes;
        #    Suffix strip regression and Clamping regression refuse with repair_compatibility_mismatch.
        for label, compat_status, exp_rc, exp_stop in (
            ("mb_approved", "pass", 0, "accepted_round_0"),
            ("suffix_preserved", "pass", 0, "accepted_round_0"),
            ("suffix_stripped_regression", "mismatch", 1, "repair_compatibility_mismatch"),
            ("clamping_valid_mean_only", "pass", 0, "accepted_round_0"),
            ("clamping_broken_regression", "mismatch", 1, "repair_compatibility_mismatch"),
        ):
            sc_p = self._write_scope(f"{label}.json", behaviors=[f"Case {label}"])
            g = _FakeGit(head=C1)
            cr = _ScriptedCompatRunner(
                check_fn=lambda spec, _st=compat_status, **kw: _compat_result(
                    spec=spec, run_id=kw["run_id"], round_num=kw["round_num"], commit=kw["commit"],
                    inert_control=False, status=_st, reason=("digest_match" if _st == "pass" else "digest_mismatch"),
                )
            )
            sr = _ScriptedSeatRunner(git=g, reviews=[_review_payload("ACCEPT")])
            od = self.root / f"out_{label}"
            rc_c, _, _ = self._run_cli(["--review-existing", BASE, "--repair-scope", str(sc_p), "--out", str(od)], git=g, seat_runner=sr, compat_runner=cr)
            self.assertEqual(rc_c, exp_rc, label)
            rep_c = json.loads((od / "report.json").read_text(encoding="utf-8"))
            self.assertEqual(rep_c["stop_reason"], exp_stop, label)
            self.assertEqual(rep_c["accepted"], exp_rc == 0, label)

    def test_dry_run_single_call_preflight_zero_probes_and_reviewer_reads_refusal(self) -> None:
        scope_p = self._write_scope("dry.json")
        # 1. --dry-run invokes dry_run() ONCE, prints live_isolation=untested, exits 0.
        g1 = _FakeGit(head=C1)
        cr1 = _ScriptedCompatRunner()
        sr1 = _ScriptedSeatRunner(git=g1, reviews=[])
        rc, _, err = self._run_cli(["--review-existing", BASE, "--repair-scope", str(scope_p), "--dry-run"], git=g1, seat_runner=sr1, compat_runner=cr1)
        self.assertEqual(rc, 0)
        self.assertEqual(cr1.dry_calls, 1)
        self.assertEqual(cr1.preflight_calls, [])
        self.assertIn("live_isolation=untested", err)

        # 2. Failing --dry-run exits 2 with repair_compatibility_unverified.
        cr_fail_dry = _ScriptedCompatRunner(dry_fn=lambda spec, **kw: (_ for _ in ()).throw(CompatibilityError("unsupported_platform", "Linux required")))
        rc2, _, err2 = self._run_cli(["--review-existing", BASE, "--repair-scope", str(scope_p), "--dry-run"], git=g1, seat_runner=sr1, compat_runner=cr_fail_dry)
        self.assertEqual(rc2, 2)
        self.assertIn("repair_compatibility_unverified", err2)
        self.assertEqual(cr_fail_dry.dry_calls, 1)

        # 3. Live preflight failure triggers ZERO seat sandbox probes and ZERO model calls, exits 1, matches run_id.
        probe_calls = []
        cr_fail_pf = _ScriptedCompatRunner(
            preflight_fn=lambda spec, **kw: _compat_result(
                spec=spec, run_id=kw["run_id"], round_num=-1, commit=None, inert_control=True,
                status="unverified", reason="cgroup_unavailable", launched=False, leaf_created=False,
                scratch_created=False, scratch_removed=False, isolation_confirmed=False, gate_approved=False,
                cleanup_confirmed=True, removal_confirmed=True, restore_vetoed=False,
            )
        )
        out_pf = self.root / "out_pf_fail"
        rc3, md3, _ = self._run_cli(
            ["--review-existing", BASE, "--repair-scope", str(scope_p), "--out", str(out_pf)],
            git=g1, seat_runner=sr1, compat_runner=cr_fail_pf,
            sandbox_check=lambda seat, **kw: (probe_calls.append(seat.role) or seat),
        )
        self.assertEqual(rc3, 1)
        self.assertEqual(probe_calls, [])
        self.assertEqual(sr1.calls, [])
        rep3 = json.loads((out_pf / "report.json").read_text(encoding="utf-8"))
        self.assertEqual(rep3["stop_reason"], "repair_compatibility_unverified")
        self.assertEqual(rep3["compatibility_preflight"]["run_id"], rep3["run_id"])
        rep3_md = (out_pf / "report.md").read_text(encoding="utf-8")
        self.assertIn("Compatibility preflight: `unverified` (`cgroup_unavailable`)", rep3_md)
        self.assertIn("Not accepted: repair_compatibility_unverified", md3)

        # 4. Live preflight interrupt (interrupted=True receipt with unconfirmed cleanup) warns on stderr and raises KeyboardInterrupt with 0 probes/0 calls.
        probe_calls2 = []
        cr_intr_pf = _ScriptedCompatRunner(
            preflight_fn=lambda spec, **kw: _compat_result(
                spec=spec, run_id=kw["run_id"], round_num=-1, commit=None, inert_control=True,
                status="unverified", reason="interrupted", interrupted=True, cleanup_confirmed=False, restore_vetoed=True,
            )
        )
        with self.assertRaises(KeyboardInterrupt):
            self._run_cli(
                ["--review-existing", BASE, "--repair-scope", str(scope_p), "--out", str(self.root / "out_pf_intr")],
                git=g1, seat_runner=sr1, compat_runner=cr_intr_pf,
                sandbox_check=lambda seat, **kw: (probe_calls2.append(seat.role) or seat),
            )
        self.assertEqual(probe_calls2, [])
        self.assertEqual(sr1.calls, [])

        # 5. --reviewer-reads refused with compatibility (dry-run exits 2, live exits 1 with 0 probes/0 calls, direct run_loop preloaded scope also refused).
        probe_calls3 = []
        rc_rr_dry, _, err_rr = self._run_cli(
            ["--review-existing", BASE, "--reviewer-reads", "--repair-scope", str(scope_p), "--dry-run"],
            git=g1, seat_runner=sr1, compat_runner=_ScriptedCompatRunner(),
        )
        self.assertEqual(rc_rr_dry, 2)
        self.assertIn("repair_auth_contradictory", err_rr)
        out_rr = self.root / "out_rr"
        rc_rr_live, _, _ = self._run_cli(
            ["--review-existing", BASE, "--reviewer-reads", "--repair-scope", str(scope_p), "--out", str(out_rr)],
            git=g1, seat_runner=sr1, compat_runner=_ScriptedCompatRunner(),
            sandbox_check=lambda seat, **kw: (probe_calls3.append(seat.role) or seat),
        )
        self.assertEqual(rc_rr_live, 1)
        self.assertEqual(probe_calls3, [])
        self.assertEqual(json.loads((out_rr / "report.json").read_text(encoding="utf-8"))["stop_reason"], "repair_auth_contradictory")

        # Direct run_loop with preloaded RepairScope + review-read seat refuses identically.
        from sortie_kit import repair_auth
        pre_scope = repair_auth.load_repair_scope(scope_p, repo=self.repo, direction_bytes=self.direction.read_bytes(), base_commit=BASE)
        rr_seat = Seat(role="reviewer", agent="claude", model="claude-sonnet-5-5", family="claude", mode="review-read", executable="/usr/bin/claude", argv_template=("{prompt}",), output_form="claude-stream")
        cfg_rr = RunConfig(repo=self.repo, direction_path=self.direction, builder=self.builder, reviewer=rr_seat, review_existing_base=BASE, max_repairs=0, repair_scope=pre_scope, out_dir=self.root / "out_rr_direct")
        rep_rr = loop.run_loop(cfg_rr, runner=sr1, git_ops=g1, admission=LocalAdmission(stream=io.StringIO()), compat_runner=_ScriptedCompatRunner())
        self.assertEqual(rep_rr["stop_reason"], "repair_auth_contradictory")
        self.assertFalse(rep_rr["accepted"])

    def test_unverified_restore_veto_vs_never_launched_and_exceptions_and_interrupts(self) -> None:
        scope_p = self._write_scope("veto.json")

        # 1. Unconfirmed cleanup vetoes restore (preserves C2, never calls restore_commit).
        g1 = _FakeGit(head=C1)
        sr1 = _ScriptedSeatRunner(
            git=g1,
            reviews=[
                _review_payload("CHANGES", findings=[{"id": "F1", "severity": "major", "location": "a.py:1", "claim": "c", "evidence": "e", "recommendation": "r", "requirement": 1}]),
                _review_payload("ACCEPT", prior=[{"id": "F1", "resolved": True, "reason": "fixed"}]),
            ],
            builder_commits=[C2],
        )
        cr_dirty_cleanup = _ScriptedCompatRunner(
            check_fn=lambda spec, **kw: _compat_result(
                spec=spec, run_id=kw["run_id"], round_num=kw["round_num"], commit=kw["commit"],
                inert_control=False, status="unverified", reason="cleanup_unconfirmed",
                cleanup_confirmed=False, removal_confirmed=False, restore_vetoed=True,
            )
        )
        out1 = self.root / "out_veto"
        rc1, _, _ = self._run_cli(["--review-existing", BASE, "--max-repairs", "1", "--repair-scope", str(scope_p), "--out", str(out1)], git=g1, seat_runner=sr1, compat_runner=cr_dirty_cleanup)
        self.assertEqual(rc1, 1)
        rep1 = json.loads((out1 / "report.json").read_text(encoding="utf-8"))
        self.assertEqual(rep1["stop_reason"], "repair_compatibility_unverified")
        self.assertFalse(rep1["preserved_initial_commit"])
        self.assertEqual(g1.restore_calls, [])

        # 2. Never-launched unverified (e.g. export_failed with scratch removed) allows clean restore of C1.
        g2 = _FakeGit(head=C1)
        sr2 = _ScriptedSeatRunner(
            git=g2,
            reviews=[
                _review_payload("CHANGES", findings=[{"id": "F1", "severity": "major", "location": "a.py:1", "claim": "c", "evidence": "e", "recommendation": "r", "requirement": 1}]),
                _review_payload("ACCEPT", prior=[{"id": "F1", "resolved": True, "reason": "fixed"}]),
            ],
            builder_commits=[C2],
        )
        cr_prelaunch = _ScriptedCompatRunner(
            check_fn=lambda spec, **kw: _compat_result(
                spec=spec, run_id=kw["run_id"], round_num=kw["round_num"], commit=kw["commit"],
                inert_control=False, status="unverified", reason="export_failed",
                launched=False, leaf_created=False, scratch_created=True, scratch_removed=True,
                isolation_confirmed=False, gate_approved=False, cleanup_confirmed=True, removal_confirmed=True, restore_vetoed=False,
            )
        )
        out2 = self.root / "out_prelaunch"
        rc2, _, _ = self._run_cli(["--review-existing", BASE, "--max-repairs", "1", "--repair-scope", str(scope_p), "--out", str(out2)], git=g2, seat_runner=sr2, compat_runner=cr_prelaunch)
        self.assertEqual(rc2, 1)
        rep2 = json.loads((out2 / "report.json").read_text(encoding="utf-8"))
        self.assertEqual(rep2["stop_reason"], "repair_compatibility_unverified")
        self.assertTrue(rep2["preserved_initial_commit"])
        self.assertEqual(g2.restore_calls, [(C1, "main", C2)])

        # 3. Runner raising OSError / Refused / malformed dict / missing stream_read_error all fail closed + veto restore.
        for label, bad_fn in (
            ("oserror", lambda spec, **kw: (_ for _ in ()).throw(OSError("disk full"))),
            ("refused", lambda spec, **kw: (_ for _ in ()).throw(Refused("boom"))),
            ("malformed", lambda spec, **kw: "not-a-dict"),
            ("missing_sre", lambda spec, **kw: {k: v for k, v in _compat_result(spec=spec, run_id=kw["run_id"], round_num=kw["round_num"], commit=kw["commit"], inert_control=False).items() if k != "stream_read_error"}),
        ):
            gx = _FakeGit(head=C1)
            srx = _ScriptedSeatRunner(
                git=gx,
                reviews=[
                    _review_payload("CHANGES", findings=[{"id": "F1", "severity": "major", "location": "a.py:1", "claim": "c", "evidence": "e", "recommendation": "r", "requirement": 1}]),
                    _review_payload("ACCEPT", prior=[{"id": "F1", "resolved": True, "reason": "fixed"}]),
                ],
                builder_commits=[C2],
            )
            odx = self.root / f"out_{label}"
            rcx, _, _ = self._run_cli(["--review-existing", BASE, "--max-repairs", "1", "--repair-scope", str(scope_p), "--out", str(odx)], git=gx, seat_runner=srx, compat_runner=_ScriptedCompatRunner(check_fn=bad_fn))
            self.assertEqual(rcx, 1, label)
            repx = json.loads((odx / "report.json").read_text(encoding="utf-8"))
            self.assertEqual(repx["stop_reason"], "repair_compatibility_unverified", label)
            self.assertFalse(repx["preserved_initial_commit"], label)
            self.assertEqual(gx.restore_calls, [], label)

        # 4. KeyboardInterrupt and interrupted=True during commit check record accept_refused_reason='interrupted', veto restore, and propagate!
        for label, intr_fn in (
            ("raise_ki", lambda spec, **kw: (_ for _ in ()).throw(KeyboardInterrupt())),
            ("receipt_intr", lambda spec, **kw: _compat_result(spec=spec, run_id=kw["run_id"], round_num=kw["round_num"], commit=kw["commit"], inert_control=False, status="unverified", reason="interrupted", interrupted=True, restore_vetoed=True)),
        ):
            gi = _FakeGit(head=C1)
            sri = _ScriptedSeatRunner(
                git=gi,
                reviews=[
                    _review_payload("CHANGES", findings=[{"id": "F1", "severity": "major", "location": "a.py:1", "claim": "c", "evidence": "e", "recommendation": "r", "requirement": 1}]),
                    _review_payload("ACCEPT", prior=[{"id": "F1", "resolved": True, "reason": "fixed"}]),
                ],
                builder_commits=[C2],
            )
            odi = self.root / f"out_{label}"
            with self.assertRaises(KeyboardInterrupt):
                self._run_cli(["--review-existing", BASE, "--max-repairs", "1", "--repair-scope", str(scope_p), "--out", str(odi)], git=gi, seat_runner=sri, compat_runner=_ScriptedCompatRunner(check_fn=intr_fn))
            repi = json.loads((odi / "report.json").read_text(encoding="utf-8"))
            self.assertEqual(repi["stop_reason"], "interrupted", label)
            self.assertEqual(repi["rounds"][1]["accept_refused_reason"], "interrupted", label)
            self.assertFalse(repi["preserved_initial_commit"], label)
            self.assertEqual(gi.restore_calls, [], label)

    def test_budget_expiry_post_compat_drift_and_ordinary_dirty_worktree(self) -> None:
        scope_p = self._write_scope("budget.json", paths=[])

        # 1. Budget exhaustion before compat check (leaving < POST_COMPAT_RESERVE_SECONDS) skips runner and stops unverified.
        now = [100.0]

        def _clock() -> float:
            return now[0]

        g1 = _FakeGit(head=C1)
        cr1 = _ScriptedCompatRunner()

        class _SlowReviewRunner(_ScriptedSeatRunner):
            def run(self, argv, *, cwd, timeout_seconds, env=None):
                res = super().run(argv, cwd=cwd, timeout_seconds=timeout_seconds, env=env)
                now[0] = 157.0  # duration=60 -> deadline=160 -> 3s left < POST_COMPAT_RESERVE_SECONDS (5s)
                return res

        sr1 = _SlowReviewRunner(git=g1, reviews=[_review_payload("ACCEPT")])
        cfg1 = RunConfig(
            repo=self.repo, direction_path=self.direction, builder=self.builder, reviewer=self.reviewer,
            duration_seconds=60, review_existing_base=BASE, max_repairs=0,
            repair_scope_path=scope_p, out_dir=self.root / "out_budget",
        )
        rep1 = loop.run_loop(cfg1, runner=sr1, git_ops=g1, admission=LocalAdmission(stream=io.StringIO()), clock=_clock, compat_runner=cr1)
        self.assertFalse(rep1["accepted"])
        self.assertEqual(rep1["stop_reason"], "repair_compatibility_unverified")
        self.assertEqual(rep1["rounds"][0]["compatibility_check"]["reason"], "budget_exhausted_before_compat")
        self.assertEqual(cr1.check_calls, [])

        # 2. Branch drift during compat check is caught by post_compat_accept -> repair_auth_stale, accept refused, restore vetoed.
        g2 = _FakeGit(head=C1)

        def _mutating_compat(spec, **kw):
            g2.branch = "other-branch"
            return _compat_result(spec=spec, run_id=kw["run_id"], round_num=kw["round_num"], commit=kw["commit"], inert_control=False, status="pass")

        sr2 = _ScriptedSeatRunner(
            git=g2,
            reviews=[
                _review_payload("CHANGES", findings=[{"id": "F1", "severity": "major", "location": "a.py:1", "claim": "c", "evidence": "e", "recommendation": "r", "requirement": 1}]),
                _review_payload("ACCEPT", prior=[{"id": "F1", "resolved": True, "reason": "fixed"}]),
            ],
            builder_commits=[C2],
        )
        out2 = self.root / "out_post_drift"
        rc2, _, _ = self._run_cli(["--review-existing", BASE, "--max-repairs", "1", "--repair-scope", str(scope_p), "--out", str(out2)], git=g2, seat_runner=sr2, compat_runner=_ScriptedCompatRunner(check_fn=_mutating_compat))
        self.assertEqual(rc2, 1)
        rep2 = json.loads((out2 / "report.json").read_text(encoding="utf-8"))
        self.assertFalse(rep2["accepted"])
        self.assertEqual(rep2["stop_reason"], "repair_auth_stale")
        self.assertEqual(rep2["rounds"][1]["accept_refused_reason"], "repair_auth_stale")
        self.assertFalse(rep2["preserved_initial_commit"])
        self.assertEqual(g2.restore_calls, [])

        # 3. Ordinary build mode (not --review-existing) with empty protected_paths and unrelated dirty file still accepts on compat pass.
        g3 = _FakeGit(head=BASE, base=BASE, status_lines=["?? notes.txt"])
        sr3 = _ScriptedSeatRunner(git=g3, reviews=[_review_payload("ACCEPT")], builder_commits=[C1])
        out3 = self.root / "out_ordinary_dirty"
        rc3, _, _ = self._run_cli(["--repair-scope", str(scope_p), "--out", str(out3)], git=g3, seat_runner=sr3, compat_runner=_ScriptedCompatRunner())
        self.assertEqual(rc3, 0)
        rep3 = json.loads((out3 / "report.json").read_text(encoding="utf-8"))
        self.assertTrue(rep3["accepted"])
        self.assertEqual(rep3["stop_reason"], "accepted_round_0")

    def test_r1_fixes_m2_escaping_errors_a2_warnings_and_post_compat_interrupt(self) -> None:
        scope_p = self._write_scope("r1_fixes.json", paths=[])

        # M2: runner raising RuntimeError or returning unhashable list status / huge elapsed_seconds
        #     never escapes as host_error and ALWAYS sets accept_refused_reason + vetoes restore!
        for label, bad_fn in (
            ("runtime_err", lambda spec, **kw: (_ for _ in ()).throw(RuntimeError("unexpected subproc boom"))),
            ("list_status", lambda spec, **kw: {**_compat_result(spec=spec, run_id=kw["run_id"], round_num=kw["round_num"], commit=kw["commit"], inert_control=False), "status": ["pass"]}),
        ):
            g = _FakeGit(head=C1)
            sr = _ScriptedSeatRunner(
                git=g,
                reviews=[
                    _review_payload("CHANGES", findings=[{"id": "F1", "severity": "major", "location": "a.py:1", "claim": "c", "evidence": "e", "recommendation": "r", "requirement": 1}]),
                    _review_payload("ACCEPT", prior=[{"id": "F1", "resolved": True, "reason": "fixed"}]),
                ],
                builder_commits=[C2],
            )
            od = self.root / f"out_m2_{label}"
            rc, md_out, _ = self._run_cli(["--review-existing", BASE, "--max-repairs", "1", "--repair-scope", str(scope_p), "--out", str(od)], git=g, seat_runner=sr, compat_runner=_ScriptedCompatRunner(check_fn=bad_fn))
            self.assertEqual(rc, 1, label)
            rep = json.loads((od / "report.json").read_text(encoding="utf-8"))
            self.assertEqual(rep["stop_reason"], "repair_compatibility_unverified", label)
            self.assertIsNone(rep["host_error"], label)
            self.assertEqual(rep["rounds"][1]["accept_refused_reason"], "repair_compatibility_unverified", label)
            self.assertFalse(rep["preserved_initial_commit"], label)
            rep_md = (od / "report.md").read_text(encoding="utf-8")
            self.assertIn("ACCEPT (controller refused)", rep_md)
            self.assertIn("Not accepted: repair_compatibility_unverified", md_out)

        # Minor 6 (A2): preflight interrupt with cleanup_confirmed=True emits NO unconfirmed-cleanup warning;
        # cleanup_confirmed=False emits unconfirmed warning; direct KeyboardInterrupt emits unknown-state warning!
        from sortie_kit import repair_auth
        sc_obj = repair_auth.load_repair_scope(scope_p, repo=self.repo, direction_bytes=self.direction.read_bytes(), base_commit=BASE)
        err_clean = io.StringIO()
        cr_intr_clean = _ScriptedCompatRunner(
            preflight_fn=lambda spec, **kw: _compat_result(
                spec=spec, run_id=kw["run_id"], round_num=-1, commit=None, inert_control=True,
                status="unverified", reason="interrupted", interrupted=True, cleanup_confirmed=True, restore_vetoed=True,
            )
        )
        with self.assertRaises(KeyboardInterrupt):
            compat_phase.run_cli_compat_preflight(scope=sc_obj, is_dry=False, duration_seconds=60, compat_runner=cr_intr_clean, stderr=err_clean)
        self.assertEqual(err_clean.getvalue(), "")

        err_unconf = io.StringIO()
        cr_intr_dirty = _ScriptedCompatRunner(
            preflight_fn=lambda spec, **kw: _compat_result(
                spec=spec, run_id=kw["run_id"], round_num=-1, commit=None, inert_control=True,
                status="unverified", reason="interrupted", interrupted=True, cleanup_confirmed=False, restore_vetoed=True,
                detail="leftover: leaf=/sys/fs/cgroup/jobs/leaf-9729-d607d4e7, scratch=/tmp/sortie-abc12345",
            )
        )
        with self.assertRaises(KeyboardInterrupt):
            compat_phase.run_cli_compat_preflight(scope=sc_obj, is_dry=False, duration_seconds=60, compat_runner=cr_intr_dirty, stderr=err_unconf)
        self.assertIn("cleanup unconfirmed", err_unconf.getvalue())
        self.assertIn("leaf=/sys/fs/cgroup/jobs/leaf-9729-d607d4e7", err_unconf.getvalue())
        self.assertIn("scratch=/tmp/sortie-abc12345", err_unconf.getvalue())

        err_ki = io.StringIO()
        cr_intr_ki = _ScriptedCompatRunner(preflight_fn=lambda spec, **kw: (_ for _ in ()).throw(KeyboardInterrupt()))
        with self.assertRaises(KeyboardInterrupt):
            compat_phase.run_cli_compat_preflight(scope=sc_obj, is_dry=False, duration_seconds=60, compat_runner=cr_intr_ki, stderr=err_ki)
        self.assertIn("cleanup state unknown", err_ki.getvalue())

        # Minor 8: KeyboardInterrupt during post_compat_accept sets accept_refused_reason='interrupted' and vetoes restore.
        class _KiOnPostCompatGit(_FakeGit):
            def __init__(self, **kw):
                super().__init__(**kw)
                self.compat_done = False

            def branch_name(self, repo: Path, *, timeout: float = 10.0) -> str:
                if self.compat_done:
                    raise KeyboardInterrupt()
                return super().branch_name(repo, timeout=timeout)

        g_ki = _KiOnPostCompatGit(head=C1)

        def _mark_done_compat(spec, **kw):
            g_ki.compat_done = True
            return _compat_result(spec=spec, run_id=kw["run_id"], round_num=kw["round_num"], commit=kw["commit"], inert_control=False, status="pass")

        sr_ki = _ScriptedSeatRunner(git=g_ki, reviews=[_review_payload("ACCEPT")])
        od_ki = self.root / "out_post_ki"
        with self.assertRaises(KeyboardInterrupt):
            self._run_cli(["--review-existing", BASE, "--repair-scope", str(scope_p), "--out", str(od_ki)], git=g_ki, seat_runner=sr_ki, compat_runner=_ScriptedCompatRunner(check_fn=_mark_done_compat))
        rep_ki = json.loads((od_ki / "report.json").read_text(encoding="utf-8"))
        self.assertEqual(rep_ki["stop_reason"], "interrupted")
        self.assertEqual(rep_ki["rounds"][0]["accept_refused_reason"], "interrupted")

        # Minor 8: CLI preflight elapsed_seconds is charged against run_deadline (so 25s preflight on 30s run leaves < 20s reserve!).
        pf_res_ch = _compat_result(spec=sc_obj.compatibility, run_id="pf-charge-1", round_num=-1, commit=None, inert_control=True, status="pass")
        pf_state = compat_spec.CompatibilityPreflightState(
            spec=sc_obj.compatibility, run_id="pf-charge-1", is_dry=False, ok=True,
            preflight_result=pf_res_ch,
            runtime_identity=pf_res_ch["runtime_identity"],
            elapsed_seconds=25.0,
        )
        g_ch = _FakeGit(head=C1)
        cr_ch = _ScriptedCompatRunner()
        sr_ch = _ScriptedSeatRunner(git=g_ch, reviews=[_review_payload("ACCEPT")])
        cfg_ch = RunConfig(
            repo=self.repo, direction_path=self.direction, builder=self.builder, reviewer=self.reviewer,
            duration_seconds=35, review_existing_base=BASE, max_repairs=0,
            repair_scope_path=scope_p, out_dir=self.root / "out_pf_charge",
        )
        # 35s duration - 25s preflight = 10s left < 20s POST_COMPAT_RESERVE_SECONDS -> budget_exhausted_before_compat!
        rep_ch = loop.run_loop(
            cfg_ch, runner=sr_ch, git_ops=g_ch, admission=LocalAdmission(stream=io.StringIO()),
            clock=lambda: 100.0, compat_runner=cr_ch, preloaded_compat_preflight=pf_state,
        )
        self.assertEqual(rep_ch["run_id"], "pf-charge-1")
        self.assertEqual(rep_ch["stop_reason"], "repair_compatibility_unverified")
        self.assertEqual(rep_ch["rounds"][0]["compatibility_check"]["reason"], "budget_exhausted_before_compat")
        self.assertEqual(cr_ch.check_calls, [])

        # Minor 3 (R2): budget expiry during post_compat_accept refuses acceptance and vetoes restore!
        now_post = [100.0]

        def _post_exp_compat(spec, **kw):
            now_post[0] = 205.0  # duration=100 -> deadline=200 -> expired before post_compat_accept!
            return _compat_result(spec=spec, run_id=kw["run_id"], round_num=kw["round_num"], commit=kw["commit"], inert_control=False, status="pass")

        g_pe = _FakeGit(head=C1)
        sr_pe = _ScriptedSeatRunner(
            git=g_pe,
            reviews=[
                _review_payload("CHANGES", findings=[{"id": "F1", "severity": "major", "location": "a.py:1", "claim": "c", "evidence": "e", "recommendation": "r", "requirement": 1}]),
                _review_payload("ACCEPT", prior=[{"id": "F1", "resolved": True, "reason": "fixed"}]),
            ],
            builder_commits=[C2],
        )
        cfg_pe = RunConfig(
            repo=self.repo, direction_path=self.direction, builder=self.builder, reviewer=self.reviewer,
            duration_seconds=100, review_existing_base=BASE, max_repairs=1,
            repair_scope_path=scope_p, out_dir=self.root / "out_post_exp",
        )
        rep_pe = loop.run_loop(
            cfg_pe, runner=sr_pe, git_ops=g_pe, admission=LocalAdmission(stream=io.StringIO()),
            clock=lambda: now_post[0], compat_runner=_ScriptedCompatRunner(check_fn=_post_exp_compat),
        )
        self.assertFalse(rep_pe["accepted"])
        self.assertEqual(rep_pe["stop_reason"], "repair_protected_path_unverified")
        self.assertEqual(rep_pe["rounds"][1]["accept_refused_reason"], "repair_protected_path_unverified")
        self.assertFalse(rep_pe["preserved_initial_commit"])
        self.assertEqual(g_pe.restore_calls, [])

    def test_sk_jhry_n13_cli_direct_and_preloaded_loop_and_accept_gate(self) -> None:
        from sortie_kit import repair_auth

        scope_p = self._write_scope("sk_jhry.json", paths=[])
        sc_obj = repair_auth.load_repair_scope(scope_p, repo=self.repo, direction_bytes=self.direction.read_bytes(), base_commit=BASE)
        spec = sc_obj.compatibility
        assert spec is not None
        full_id = {"runtime_sha256": RUNTIME_PIN, "st_dev": 2096, "st_ino": 7802893, "mount_id": 80}
        omitted = object()

        bad_identities: dict[str, object] = {
            "absent": omitted,
            "null": None,
            "empty": {},
            "omit_runtime_sha256": {k: v for k, v in full_id.items() if k != "runtime_sha256"},
            "omit_st_dev": {k: v for k, v in full_id.items() if k != "st_dev"},
            "omit_st_ino": {k: v for k, v in full_id.items() if k != "st_ino"},
            "omit_mount_id": {k: v for k, v in full_id.items() if k != "mount_id"},
            "nested_digest_differs": {**full_id, "runtime_sha256": "0" * 64},
            "bool_st_dev": {**full_id, "st_dev": True},
            "bool_st_ino": {**full_id, "st_ino": False},
            "bool_mount_id": {**full_id, "mount_id": True},
        }

        for label, bad_id in bad_identities.items():
            with self.subTest(n13_case=label):
                def _pf_bad(sp, *, run_id: str, deadline=None, _bid=bad_id):
                    rec = _compat_result(spec=sp, run_id=run_id, round_num=-1, commit=None, inert_control=True, status="pass")
                    if _bid is omitted:
                        del rec["runtime_identity"]
                    else:
                        rec["runtime_identity"] = _bid
                    return rec

                # 1. CLI path: stops before seat probes and model calls, 0 check_commit calls, exit 1.
                probes: list[str] = []
                g_cli = _FakeGit(head=C1)
                sr_cli = _ScriptedSeatRunner(git=g_cli, reviews=[_review_payload("ACCEPT")])
                cr_cli = _ScriptedCompatRunner(preflight_fn=_pf_bad)
                od_cli = self.root / f"out_n13_cli_{label}"
                rc, _, _ = self._run_cli(
                    ["--review-existing", BASE, "--repair-scope", str(scope_p), "--out", str(od_cli)],
                    git=g_cli, seat_runner=sr_cli, compat_runner=cr_cli,
                    sandbox_check=lambda seat, **kw: (probes.append(seat.role) or seat),
                )
                self.assertEqual(rc, 1)
                self.assertEqual(probes, [])
                self.assertEqual(sr_cli.calls, [])
                self.assertEqual(cr_cli.check_calls, [])
                rep_cli = json.loads((od_cli / "report.json").read_text(encoding="utf-8"))
                self.assertEqual(rep_cli["stop_reason"], "repair_compatibility_unverified")

                # 2. Direct run_loop path: stops with repair_compatibility_unverified and 0 check_commit calls.
                g_dir = _FakeGit(head=C1)
                sr_dir = _ScriptedSeatRunner(git=g_dir, reviews=[_review_payload("ACCEPT")])
                cr_dir = _ScriptedCompatRunner(preflight_fn=_pf_bad)
                cfg_dir = RunConfig(
                    repo=self.repo, direction_path=self.direction, builder=self.builder, reviewer=self.reviewer,
                    duration_seconds=90, review_existing_base=BASE, max_repairs=0,
                    repair_scope_path=scope_p, out_dir=self.root / f"out_n13_dir_{label}",
                )
                rep_dir = loop.run_loop(cfg_dir, runner=sr_dir, git_ops=g_dir, admission=LocalAdmission(stream=io.StringIO()), compat_runner=cr_dir)
                self.assertEqual(rep_dir["stop_reason"], "repair_compatibility_unverified")
                self.assertEqual(sr_dir.calls, [])
                self.assertEqual(cr_dir.check_calls, [])

                # 3. Preloaded run_loop path with tampered ok=True on bad receipt: revalidation rejects with 0 check_commit calls!
                tampered_pf = compat_spec.CompatibilityPreflightState(
                    spec=spec, run_id=f"pre-{label}", is_dry=False, ok=True,
                    preflight_result=_pf_bad(spec, run_id=f"pre-{label}"),
                    runtime_identity=(None if bad_id is omitted else bad_id),  # type: ignore[arg-type]
                )
                g_pre = _FakeGit(head=C1)
                sr_pre = _ScriptedSeatRunner(git=g_pre, reviews=[_review_payload("ACCEPT")])
                cr_pre = _ScriptedCompatRunner()
                cfg_pre = RunConfig(
                    repo=self.repo, direction_path=self.direction, builder=self.builder, reviewer=self.reviewer,
                    duration_seconds=90, review_existing_base=BASE, max_repairs=0,
                    repair_scope_path=scope_p, out_dir=self.root / f"out_n13_pre_{label}",
                )
                rep_pre = loop.run_loop(
                    cfg_pre, runner=sr_pre, git_ops=g_pre, admission=LocalAdmission(stream=io.StringIO()),
                    compat_runner=cr_pre, preloaded_compat_preflight=tampered_pf,
                )
                self.assertEqual(rep_pre["stop_reason"], "repair_compatibility_unverified")
                self.assertEqual(sr_pre.calls, [])
                self.assertEqual(cr_pre.check_calls, [])

        # 4. Preloaded state with valid passing receipt BUT mismatched/None/bool runtime_identity attribute is refused!
        good_pf_rec = _compat_result(spec=spec, run_id="pre-mis-id", round_num=-1, commit=None, inert_control=True, status="pass", runtime_identity={**full_id, "st_dev": 1})
        for bad_attr in (None, {**full_id, "st_dev": 1, "mount_id": 999}, {**full_id, "st_dev": True}, {**full_id, "st_dev": 1, "extra": "x"}):
            bad_state = compat_spec.CompatibilityPreflightState(
                spec=spec, run_id="pre-mis-id", is_dry=False, ok=True,
                preflight_result=good_pf_rec, runtime_identity=bad_attr,
            )
            compat_fields: dict = {}
            st_out, stop_out = compat_phase.run_loop_live_compat_preflight(
                scope=sc_obj, run_id="pre-mis-id", run_deadline=200.0,
                compat_runner=_ScriptedCompatRunner(), preloaded_compat_preflight=bad_state,
                compat_fields=compat_fields, clock=lambda: 10.0,
            )
            self.assertIsNone(st_out)
            self.assertEqual(stop_out, "repair_compatibility_unverified")
            self.assertEqual(compat_fields["compatibility_preflight"]["reason"], "preflight_state_mismatch")
            self.assertTrue(compat_fields["compatibility_preflight"]["launched"])

        # 4b. Preloaded ok=True with COMPLETE matching identity MUST still fail closed when receipt itself is not a valid pass,
        #     preserving unclean teardown/veto facts (R1 Minors 1 & 2) and propagating interrupted=True!
        for bad_label, bad_rec, exp_veto in (
            ("unverified_unclean", _compat_result(spec=spec, run_id="pre-reval", round_num=-1, commit=None, inert_control=True, status="unverified", reason="cleanup_unconfirmed", cleanup_confirmed=False, removal_confirmed=False, scratch_removed=False, restore_vetoed=True, runtime_identity=full_id), True),
            ("wrong_run_id", _compat_result(spec=spec, run_id="other-run", round_num=-1, commit=None, inert_control=True, status="pass", runtime_identity=full_id), False),
            ("wrong_round", _compat_result(spec=spec, run_id="pre-reval", round_num=0, commit=None, inert_control=True, status="pass", runtime_identity=full_id), False),
            ("no_scratch_created", _compat_result(spec=spec, run_id="pre-reval", round_num=-1, commit=None, inert_control=True, status="pass", scratch_created=False, scratch_removed=True, runtime_identity=full_id), False),
        ):
            with self.subTest(preloaded_reval=bad_label):
                st_forged = compat_spec.CompatibilityPreflightState(
                    spec=spec, run_id="pre-reval", is_dry=False, ok=True,
                    preflight_result=bad_rec, runtime_identity=full_id,
                )
                cf_reval: dict = {}
                st_r, stop_r = compat_phase.run_loop_live_compat_preflight(
                    scope=sc_obj, run_id="pre-reval", run_deadline=200.0,
                    compat_runner=_ScriptedCompatRunner(), preloaded_compat_preflight=st_forged,
                    compat_fields=cf_reval, clock=lambda: 10.0,
                )
                self.assertIsNone(st_r)
                self.assertEqual(stop_r, "repair_compatibility_unverified")
                self.assertEqual(cf_reval["compatibility_preflight"]["status"], "unverified")
                self.assertEqual(cf_reval["compatibility_preflight"]["restore_vetoed"], exp_veto)
                if exp_veto:
                    self.assertTrue(cf_reval["compatibility_preflight"]["launched"])
                    self.assertFalse(cf_reval["compatibility_preflight"]["cleanup_confirmed"])

        st_intr = compat_spec.CompatibilityPreflightState(
            spec=spec, run_id="pre-intr", is_dry=False, ok=True,
            preflight_result=_compat_result(spec=spec, run_id="pre-intr", round_num=-1, commit=None, inert_control=True, status="unverified", reason="interrupted", interrupted=True, restore_vetoed=True, runtime_identity=full_id),
            runtime_identity=full_id,
        )
        with self.assertRaises(KeyboardInterrupt):
            compat_phase.run_loop_live_compat_preflight(
                scope=sc_obj, run_id="pre-intr", run_deadline=200.0,
                compat_runner=_ScriptedCompatRunner(), preloaded_compat_preflight=st_intr,
                compat_fields={}, clock=lambda: 10.0,
            )

        # Contradictory ok=False over a passing receipt reports preflight_state_mismatch (not pass!).
        st_ok_false = compat_spec.CompatibilityPreflightState(
            spec=spec, run_id="pre-mis-id", is_dry=False, ok=False,
            preflight_result=good_pf_rec, runtime_identity=None,
        )
        cf_of: dict = {}
        _, stop_of = compat_phase.run_loop_live_compat_preflight(
            scope=sc_obj, run_id="pre-mis-id", run_deadline=200.0,
            compat_runner=_ScriptedCompatRunner(), preloaded_compat_preflight=st_ok_false,
            compat_fields=cf_of, clock=lambda: 10.0,
        )
        self.assertEqual(stop_of, "repair_compatibility_unverified")
        self.assertEqual(cf_of["compatibility_preflight"]["status"], "unverified")
        self.assertEqual(cf_of["compatibility_preflight"]["reason"], "preflight_state_mismatch")

        # 5. run_compat_accept_gate refuses missing/incomplete/ok=False/is_dry preflight state BEFORE calling check_commit!
        for bad_pf_state in (
            None,
            compat_spec.CompatibilityPreflightState(spec=spec, run_id="g1", is_dry=False, ok=True, preflight_result=good_pf_rec, runtime_identity=None),
            compat_spec.CompatibilityPreflightState(spec=spec, run_id="g1", is_dry=False, ok=True, preflight_result=good_pf_rec, runtime_identity={"st_dev": 1, "st_ino": 2}),
            compat_spec.CompatibilityPreflightState(spec=spec, run_id="g1", is_dry=False, ok=False, preflight_result=good_pf_rec, runtime_identity=full_id),
            compat_spec.CompatibilityPreflightState(spec=spec, run_id="g1", is_dry=True, ok=True, dry_run_result={"valid": True}, runtime_identity=full_id),
        ):
            cr_gate = _ScriptedCompatRunner()
            rnd_rec: dict = {"round": 0, "commit": C1}
            stop_g, _, _ = compat_phase.run_compat_accept_gate(
                scope=sc_obj, repo=self.repo, commit=C1, run_id="g1", rnd=0, rnd_record=rnd_rec,
                git=_FakeGit(head=C1), initial_branch="main", run_deadline=200.0,
                compat_runner=cr_gate, preflight_state=bad_pf_state, clock=lambda: 10.0,
            )
            self.assertEqual(stop_g, "repair_compatibility_unverified")
            self.assertEqual(rnd_rec["compatibility_check"]["reason"], "missing_preflight_runtime_identity")
            self.assertEqual(rnd_rec["accept_refused_reason"], "repair_compatibility_unverified")
            self.assertEqual(cr_gate.check_calls, [])

        # 6. M2 in controller: round=False (for round 0), round=True (for round 1), and scratch_created=False all refuse!
        g_m2 = _FakeGit(head=C1)
        sr_m2 = _ScriptedSeatRunner(git=g_m2, reviews=[_review_payload("ACCEPT")])
        cr_m2 = _ScriptedCompatRunner(
            check_fn=lambda sp, **kw: _compat_result(
                spec=sp, run_id=kw["run_id"], round_num=False, commit=kw["commit"], inert_control=False, status="pass",
            )
        )
        od_m2 = self.root / "out_m2_round_false"
        rc_m2, _, _ = self._run_cli(["--review-existing", BASE, "--repair-scope", str(scope_p), "--out", str(od_m2)], git=g_m2, seat_runner=sr_m2, compat_runner=cr_m2)
        self.assertEqual(rc_m2, 1)
        self.assertEqual(json.loads((od_m2 / "report.json").read_text(encoding="utf-8"))["stop_reason"], "repair_compatibility_unverified")

        g_m2b = _FakeGit(head=C1)
        sr_m2b = _ScriptedSeatRunner(
            git=g_m2b,
            reviews=[
                _review_payload("CHANGES", findings=[{"id": "F1", "severity": "major", "location": "a.py:1", "claim": "c", "evidence": "e", "recommendation": "r", "requirement": 1}]),
                _review_payload("ACCEPT", prior=[{"id": "F1", "resolved": True, "reason": "fixed"}]),
            ],
            builder_commits=[C2],
        )
        cr_m2b = _ScriptedCompatRunner(
            check_fn=lambda sp, **kw: _compat_result(
                spec=sp, run_id=kw["run_id"], round_num=True, commit=kw["commit"], inert_control=False, status="pass",
            )
        )
        od_m2b = self.root / "out_m2_round_true"
        rc_m2b, _, _ = self._run_cli(["--review-existing", BASE, "--max-repairs", "1", "--repair-scope", str(scope_p), "--out", str(od_m2b)], git=g_m2b, seat_runner=sr_m2b, compat_runner=cr_m2b)
        self.assertEqual(rc_m2b, 1)
        self.assertEqual(json.loads((od_m2b / "report.json").read_text(encoding="utf-8"))["stop_reason"], "repair_compatibility_unverified")

        g_m2c = _FakeGit(head=C1)
        sr_m2c = _ScriptedSeatRunner(git=g_m2c, reviews=[_review_payload("ACCEPT")])
        cr_m2c = _ScriptedCompatRunner(
            check_fn=lambda sp, **kw: _compat_result(
                spec=sp, run_id=kw["run_id"], round_num=kw["round_num"], commit=kw["commit"],
                inert_control=False, status="mismatch", reason="digest_mismatch", scratch_created=False, scratch_removed=True,
            )
        )
        od_m2c = self.root / "out_m2_no_scratch"
        rc_m2c, _, _ = self._run_cli(["--review-existing", BASE, "--repair-scope", str(scope_p), "--out", str(od_m2c)], git=g_m2c, seat_runner=sr_m2c, compat_runner=cr_m2c)
        self.assertEqual(rc_m2c, 1)
        self.assertEqual(json.loads((od_m2c / "report.json").read_text(encoding="utf-8"))["stop_reason"], "repair_compatibility_unverified")

    def test_ordinary_run_compat_mismatch_restores_round0_and_unverified_vetoes(self) -> None:
        scope_p = self._write_scope()
        for label, status, reason, rv, exp_stop, exp_preserved in (
            ("mismatch", "mismatch", "digest_mismatch", False, "repair_compatibility_mismatch", True),
            ("unverified-veto", "unverified", "cleanup_unconfirmed", True, "repair_compatibility_unverified", False),
        ):
            g = _FakeGit(head=BASE)
            sr = _ScriptedSeatRunner(
                git=g,
                reviews=[
                    _review_payload("CHANGES", findings=[{"id": "F1", "severity": "major", "location": "a.py:1", "claim": "c", "evidence": "e", "recommendation": "r", "requirement": 1}]),
                    _review_payload("ACCEPT", prior=[{"id": "F1", "resolved": True, "reason": "fixed"}]),
                ],
                builder_commits=[C1, C2],
            )
            cr = _ScriptedCompatRunner(
                check_fn=lambda sp, _st=status, _rs=reason, _rv=rv, **kw: _compat_result(
                    spec=sp, run_id=kw["run_id"], round_num=kw["round_num"], commit=kw["commit"],
                    inert_control=False, status=_st, reason=_rs,
                    cleanup_confirmed=(not _rv), restore_vetoed=_rv,
                )
            )
            od = self.root / f"out_ord_compat_{label}"
            rc, _, _ = self._run_cli(
                ["--max-repairs", "1", "--repair-scope", str(scope_p), "--out", str(od)],
                git=g, seat_runner=sr, compat_runner=cr,
            )
            self.assertEqual(rc, 1, label)
            rep = json.loads((od / "report.json").read_text(encoding="utf-8"))
            self.assertEqual(rep["stop_reason"], exp_stop, label)
            self.assertEqual(rep["preserved_initial_commit"], exp_preserved, label)
            self.assertEqual(rep["initial_commit"], C1, label)
            self.assertEqual(rep["unaccepted_commit"], C2, label)
            self.assertEqual(rep["final_commit"], C1 if exp_preserved else C2, label)
            self.assertEqual(g.restore_calls, [(C1, "main", C2)] if exp_preserved else [], label)
