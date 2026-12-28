"""Pure unit tests for per-seat environment allowlists, profile env validation, and SORTIE_TEMP_DIR."""
from __future__ import annotations

import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from sortie_kit import agents, cli, loop, review, sandbox_probe, seat_env, temp_dir
from sortie_kit.models import REVIEW_SCHEMA, ExecResult, LocalAdmission, Refused, RunConfig, Seat

BASE = "0" * 40
C1 = "1" * 40
C2 = "2" * 40

MIXED_CANARY_ENV = {
    "PATH": "/usr/bin:/bin",
    "HOME": "/home/runner",
    "LANG": "C.UTF-8",
    "LC_ALL": "C.UTF-8",
    "GOPATH": "/cache/go",
    "ANTHROPIC_API_KEY": "canary-anth",
    "anthropic_base_url": "http://127.0.0.1:9001",
    "CLAUDE_CODE_OAUTH_TOKEN": "canary-claude-oauth",
    "claude_code_subprocess_env_scrub": "0",
    "OPENAI_API_KEY": "canary-openai",
    "OpenAI_Base_Url": "http://127.0.0.1:9002",
    "CODEX_HOME": "/srv/codex-home",
    "GEMINI_API_KEY": "canary-gemini",
    "GOOGLE_API_KEY": "canary-google-api",
    "GOOGLE_APPLICATION_CREDENTIALS": "/srv/gcp.json",
    "GOOGLE_OAUTH_ACCESS_TOKEN": "canary-gcp-oauth",
    "AGY_TOKEN": "canary-agy",
    "LC_API_TOKEN": "canary-lc-smuggle",
    "HTTP_PROXY": "http://user:pass@proxy.local:8080",
    "ALL_PROXY": "user:pass@proxy.local:8080",
    "HTTPS_PROXY": "http://127.0.0.1:8888",
    "OPENROUTER_API_KEY": "canary-unlisted-provider",
    "NPM_TOKEN": "canary-npm",
    "GH_ENTERPRISE_TOKEN": "canary-ghe",
    "GH_TOKEN": "canary-gh",
    "GITHUB_TOKEN": "canary-github",
    "AWS_SECRET_ACCESS_KEY": "canary-aws",
    "AZURE_CLIENT_SECRET": "canary-azure",
    "HF_TOKEN": "canary-hf",
    "HUGGINGFACE_HUB_TOKEN": "canary-hfh",
    "SSH_AUTH_SOCK": "/tmp/agent.sock",
    "DOCKER_HOST": "unix:///var/run/docker.sock",
    "GIT_SSH_COMMAND": "ssh -i /secret",
    "GIT_AUTHOR_NAME": "Builder Name",
}


def _fake_which(names: set[str]):
    return lambda exe: f"/usr/bin/{exe}" if exe in names else None


def _codex_stdout(msg: str) -> bytes:
    return (
        json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": msg}}) + "\n"
        + json.dumps({"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 5}}) + "\n"
    ).encode()


def _claude_stdout(text: str) -> bytes:
    return (
        json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": text, "usage": {"input_tokens": 20, "output_tokens": 8}}) + "\n"
    ).encode()


class SeatEnvTests(unittest.TestCase):
    def setUp(self) -> None:
        self.scratch = Path(__file__).resolve().parents[2] / ".scratch" / "unit-seat-env"
        self.scratch.mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(dir=self.scratch)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.direction = self.root / "direction.md"
        self.direction.write_text("Implement feature X.\n", encoding="utf-8")

    def test_allowlist_buckets_mixed_case_unlisted_canaries_and_multi_family_agy(self) -> None:
        which = _fake_which({"claude", "codex", "agy"})
        cl = agents.resolve_builder("claude", which=which)
        cx = agents.resolve_builder("codex:gpt-6.1-sol", which=which)
        agy_cl = agents.resolve_builder("agy:claude-opus-5-5-high", which=which)
        agy_gpt = agents.resolve_builder("agy:gpt-oss-120b-medium", which=which)

        cl_env = seat_env.build_seat_env(cl, base_env=MIXED_CANARY_ENV)
        self.assertEqual(cl_env["ANTHROPIC_API_KEY"], "canary-anth")
        self.assertEqual(cl_env["anthropic_base_url"], "http://127.0.0.1:9001")
        self.assertEqual(cl_env["CLAUDE_CODE_OAUTH_TOKEN"], "canary-claude-oauth")
        self.assertEqual(cl_env["CLAUDE_CODE_SUBPROCESS_ENV_SCRUB"], "1")
        self.assertNotIn("claude_code_subprocess_env_scrub", cl_env)
        self.assertEqual(cl_env["HTTPS_PROXY"], "http://127.0.0.1:8888")
        for forbidden in ("HTTP_PROXY", "ALL_PROXY", "LC_API_TOKEN", "OPENAI_API_KEY", "OpenAI_Base_Url", "CODEX_HOME", "GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_APPLICATION_CREDENTIALS", "GOOGLE_OAUTH_ACCESS_TOKEN", "AGY_TOKEN", "OPENROUTER_API_KEY", "NPM_TOKEN", "GH_ENTERPRISE_TOKEN", "GH_TOKEN", "GITHUB_TOKEN", "AWS_SECRET_ACCESS_KEY", "AZURE_CLIENT_SECRET", "HF_TOKEN", "HUGGINGFACE_HUB_TOKEN", "SSH_AUTH_SOCK", "DOCKER_HOST", "GIT_SSH_COMMAND"):
            self.assertNotIn(forbidden, cl_env, forbidden)
        self.assertEqual(cl_env["GIT_AUTHOR_NAME"], "Builder Name")

        cx_env = seat_env.build_seat_env(cx, base_env=MIXED_CANARY_ENV)
        self.assertEqual(cx_env["OPENAI_API_KEY"], "canary-openai")
        self.assertEqual(cx_env["OpenAI_Base_Url"], "http://127.0.0.1:9002")
        self.assertEqual(cx_env["CODEX_HOME"], "/srv/codex-home")
        for forbidden in ("HTTP_PROXY", "ALL_PROXY", "LC_API_TOKEN", "ANTHROPIC_API_KEY", "anthropic_base_url", "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_SUBPROCESS_ENV_SCRUB", "claude_code_subprocess_env_scrub", "GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_APPLICATION_CREDENTIALS", "GOOGLE_OAUTH_ACCESS_TOKEN", "AGY_TOKEN", "OPENROUTER_API_KEY", "NPM_TOKEN", "GH_ENTERPRISE_TOKEN", "GH_TOKEN", "GITHUB_TOKEN", "AWS_SECRET_ACCESS_KEY", "SSH_AUTH_SOCK", "DOCKER_HOST", "GIT_SSH_COMMAND"):
            self.assertNotIn(forbidden, cx_env, forbidden)

        # Shipped multi-family agy profile: CLI owns credentials (never leaks Anthropic, OpenAI, or GCP cloud creds).
        for agy_seat in (agy_cl, agy_gpt):
            a_env = seat_env.build_seat_env(agy_seat, base_env=MIXED_CANARY_ENV)
            self.assertEqual(a_env["AGY_TOKEN"], "canary-agy")
            self.assertEqual(a_env["GEMINI_API_KEY"], "canary-gemini")
            self.assertEqual(a_env["GOOGLE_API_KEY"], "canary-google-api")
            for forbidden in ("HTTP_PROXY", "LC_API_TOKEN", "GOOGLE_APPLICATION_CREDENTIALS", "GOOGLE_OAUTH_ACCESS_TOKEN", "ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "OPENAI_API_KEY", "CODEX_HOME", "OPENROUTER_API_KEY", "AWS_SECRET_ACCESS_KEY"):
                self.assertNotIn(forbidden, a_env, (agy_seat.model, forbidden))

        # setup_cmd gets ZERO provider/cloud/host/unlisted/proxy-auth credentials and strips GIT_*.
        s_env = seat_env.build_setup_cmd_env("/tmp/sortie-x/tmp", base_env=MIXED_CANARY_ENV)
        self.assertEqual(s_env["GIT_TERMINAL_PROMPT"], "0")
        self.assertEqual(s_env["TMPDIR"], "/tmp/sortie-x/tmp")
        self.assertEqual(s_env["GOPATH"], "/cache/go")
        self.assertEqual(s_env["HTTPS_PROXY"], "http://127.0.0.1:8888")
        for forbidden in ("HTTP_PROXY", "ALL_PROXY", "LC_API_TOKEN", "ANTHROPIC_API_KEY", "anthropic_base_url", "CLAUDE_CODE_OAUTH_TOKEN", "OPENAI_API_KEY", "OpenAI_Base_Url", "CODEX_HOME", "GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_APPLICATION_CREDENTIALS", "GOOGLE_OAUTH_ACCESS_TOKEN", "AGY_TOKEN", "OPENROUTER_API_KEY", "NPM_TOKEN", "GH_TOKEN", "AWS_SECRET_ACCESS_KEY", "SSH_AUTH_SOCK", "GIT_AUTHOR_NAME", "GIT_SSH_COMMAND"):
            self.assertNotIn(forbidden, s_env, forbidden)

    def test_profile_env_validation_and_custom_design3_profiles(self) -> None:
        udir = self.root / "agents"
        udir.mkdir()
        (udir / "claude-design3.json").write_text(json.dumps({
            "version": 1, "name": "claude-design3", "executable": "claude",
            "headless_argv": ["-p", "{prompt}", "--model", "{model}"],
            "review_argv": ["-p", "{prompt}", "--model", "{model}"],
            "review_run_argv": ["-p", "{prompt}", "--model", "{model}"],
            "models": {"claude-sonnet-5-5": "claude"}, "default_model": "claude-sonnet-5-5",
            "review_model": "claude-sonnet-5-5",
            "env": {"CLAUDE_CODE_SUBPROCESS_ENV_SCRUB": "1", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "NO_COLOR": "1"},
        }), encoding="utf-8")
        (udir / "codex-design3.json").write_text(json.dumps({
            "version": 1, "name": "codex-design3", "executable": "codex",
            "headless_argv": ["exec", "--strict-config", "--json", "--model", "{model}", "--cd", "{cwd}", "{prompt}"],
            "review_argv": ["exec", "--strict-config", "--json", "--model", "{model}", "--cd", "{cwd}", "{prompt}"],
            "review_run_argv": ["exec", "--strict-config", "--json", "--model", "{model}", "--cd", "{cwd}", "{prompt}"],
            "models": {}, "unlisted_family": "gpt", "review_model": "gpt-6.1-sol",
            "env": {"NO_COLOR": "1", "CGO_ENABLED": "0"},
        }), encoding="utf-8")
        which = _fake_which({"claude", "codex"})
        cl_d3 = agents.resolve_builder("claude-design3", which=which, user_dir=udir)
        cx_d3 = agents.resolve_builder("codex-design3:gpt-6.1-sol", which=which, user_dir=udir)
        self.assertNotIn("env", cl_d3.to_dict())
        e_cl = seat_env.build_seat_env(cl_d3, base_env=MIXED_CANARY_ENV)
        self.assertEqual(e_cl["CLAUDE_CODE_SUBPROCESS_ENV_SCRUB"], "1")
        self.assertEqual(e_cl["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"], "1")
        self.assertEqual(e_cl["NO_COLOR"], "1")
        e_cx = seat_env.build_seat_env(cx_d3, base_env=MIXED_CANARY_ENV)
        self.assertEqual(e_cx["CGO_ENABLED"], "0")
        self.assertNotIn("ANTHROPIC_API_KEY", e_cx)

        # Reject cross-family, unlisted, scrubbing disable, controller-owned, and duplicate-case keys!
        for exe, fams, bad_env in (
            ("claude", {"claude"}, {"OPENAI_API_KEY": "x"}),
            ("codex", {"gpt"}, {"CLAUDE_CODE_OAUTH_TOKEN": "x"}),
            ("claude", {"claude"}, {"CLAUDE_CODE_SUBPROCESS_ENV_SCRUB": "0"}),
            ("claude", {"claude"}, {"OPENROUTER_API_KEY": "x"}),
            ("claude", {"claude"}, {"LC_API_TOKEN": "x"}),
            ("agy", {"gemini"}, {"GOOGLE_APPLICATION_CREDENTIALS": "/srv/gcp.json"}),
            ("codex", {"gpt"}, {"CODEX_HOME": "/evil"}),
            ("claude", {"claude"}, {"HOME": "/evil"}),
            ("claude", {"claude"}, {"PATH": "/evil"}),
            ("claude", {"claude"}, {"PYTHONPATH": "/evil"}),
            ("claude", {"claude"}, {"NODE_OPTIONS": "--require /evil.js"}),
            ("claude", {"claude"}, {"LD_PRELOAD": "/evil.so"}),
            ("claude", {"claude"}, {"GIT_SSH_COMMAND": "evil"}),
            ("claude", {"claude"}, {"AWS_SECRET_ACCESS_KEY": "x"}),
            ("claude", {"claude"}, {"NO_COLOR": "1", "no_color": "0"}),
        ):
            with self.assertRaises(Refused, msg=(exe, bad_env)):
                seat_env.validate_profile_env(bad_env, executable=exe, allowed_families=fams)

    def test_loop_builder_setup_reviewer_repair_and_review_read_isolate_env(self) -> None:
        from test_loop_and_cli import FakeGitOps
        which = _fake_which({"claude", "codex"})
        builder = agents.resolve_builder("codex:gpt-6.1-sol", which=which)
        reviewer, _ = agents.resolve_reviewer("claude:claude-sonnet-5-5", builder, executable_review=True, which=which)
        ro_reviewer, _ = agents.resolve_reviewer("claude:claude-sonnet-5-5", builder, executable_review=False, which=which)

        def _run_case(cfg: RunConfig, git_obj: FakeGitOps, steps: list[str]) -> list[tuple[str, dict | None]]:
            seen: list[tuple[str, dict | None]] = []

            class _EnvRunner:
                def run(self, argv, *, cwd, timeout_seconds, env=None):
                    kind = steps[len(seen)]
                    seen.append((kind, dict(env) if env is not None else None))
                    if kind in ("builder", "repair"):
                        return ExecResult(0, False, 1.0, _codex_stdout("ok"), b"")
                    if kind == "setup":
                        return ExecResult(0, False, 0.2, b"", b"")
                    md = git_obj.staged_calls[-1]["review_md_text"]
                    nonce = md.split("===BEGIN-SORTIE-REVIEW-", 1)[1].split("===", 1)[0]
                    b_m, e_m = review.make_markers(nonce)
                    commit = C1 if kind in ("rev0", "rev_ro") else C2
                    verdict = "CHANGES" if kind == "rev0" else "ACCEPT"
                    payload = {
                        "schema": REVIEW_SCHEMA, "verdict": verdict,
                        "target": {"kind": "commit", "commit": commit},
                        "requirements": [{"asked": "req", "status": "not_met" if verdict == "CHANGES" else "met", "where": "a.py:1"}],
                        "findings": [{"id": "F1", "severity": "major", "location": "a.py:1", "claim": "bug", "evidence": "fail", "recommendation": "fix", "requirement": 1}] if verdict == "CHANGES" else [],
                        "prior": [{"id": "F1", "resolved": True, "reason": "fixed"}] if kind == "rev1" else [],
                        "runs": [] if cfg.reviewer.mode == "review-read" else [{"command": "pytest", "ran": True, "exit_code": 1 if verdict == "CHANGES" else 0, "summary": "s", "why": ""}],
                        "examined": ["change.patch"], "not_examined": [],
                    }
                    return ExecResult(0, False, 1.0, _claude_stdout(f"{b_m}\n{json.dumps(payload)}\n{e_m}"), b"")

            with patch.dict(os.environ, MIXED_CANARY_ENV, clear=True):
                rep = loop.run_loop(cfg, runner=_EnvRunner(), git_ops=git_obj, admission=LocalAdmission(stream=io.StringIO()), progress=io.StringIO())
            self.assertTrue(rep["accepted"])
            return seen

        # 1. Ordinary build -> setup -> rev0 (CHANGES) -> repair -> setup -> rev1 (ACCEPT)
        seen1 = _run_case(
            RunConfig(repo=self.repo, direction_path=self.direction, builder=builder, reviewer=reviewer, max_repairs=1, setup_cmd="true", out_dir=self.root / "out1"),
            FakeGitOps([BASE, C1, C1, C1, C2, C2, C2]),
            ["builder", "setup", "rev0", "repair", "setup", "rev1"],
        )
        # 2. Supplied --review-existing -> setup -> rev0 (CHANGES) -> repair -> setup -> rev1 (ACCEPT)
        seen2 = _run_case(
            RunConfig(repo=self.repo, direction_path=self.direction, builder=builder, reviewer=reviewer, max_repairs=1, setup_cmd="true", review_existing_base=BASE, out_dir=self.root / "out2"),
            FakeGitOps([C1, C1, C1, C2, C2, C2]),
            ["setup", "rev0", "repair", "setup", "rev1"],
        )
        # 3. Read-only reviewer path
        seen3 = _run_case(
            RunConfig(repo=self.repo, direction_path=self.direction, builder=builder, reviewer=ro_reviewer, max_repairs=0, out_dir=self.root / "out3"),
            FakeGitOps([BASE, C1, C1, C1]),
            ["builder", "rev_ro"],
        )
        for kind, env in seen1 + seen2 + seen3:
            self.assertIsNotNone(env, kind)
            assert env is not None
            self.assertNotIn("OPENROUTER_API_KEY", env, kind)
            self.assertNotIn("AWS_SECRET_ACCESS_KEY", env, kind)
            self.assertNotIn("GH_TOKEN", env, kind)
            if kind in ("builder", "repair"):
                self.assertEqual(env.get("OPENAI_API_KEY"), "canary-openai")
                self.assertNotIn("ANTHROPIC_API_KEY", env)
                self.assertNotIn("CLAUDE_CODE_OAUTH_TOKEN", env)
            elif kind == "setup":
                for k in ("OPENAI_API_KEY", "CODEX_HOME", "ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "GEMINI_API_KEY", "GIT_AUTHOR_NAME"):
                    self.assertNotIn(k, env, (kind, k))
                self.assertEqual(env.get("GIT_TERMINAL_PROMPT"), "0")
            else:
                self.assertEqual(env.get("ANTHROPIC_API_KEY"), "canary-anth")
                self.assertEqual(env.get("CLAUDE_CODE_SUBPROCESS_ENV_SCRUB"), "1")
                self.assertEqual(env.get("GIT_TERMINAL_PROMPT"), "0")
                self.assertNotIn("OPENAI_API_KEY", env)
                self.assertNotIn("CODEX_HOME", env)

    def test_sandbox_probes_isolate_env_and_reject_mismatched_codex_proxy_seat(self) -> None:
        which = _fake_which({"claude", "codex"})
        cx = agents.resolve_builder("codex:gpt-6.1-sol", which=which)
        cl_rr = agents._seat_for_reviewer_profile(agents.load_profile("claude"), None, True, None, which)
        ok_steps = {
            "tcp_127_bind": "ok", "tcp_127_listen": "ok", "tcp_127_connect": "ok",
            "unix_cwd_bind": "ok", "unix_cwd_listen": "ok", "unix_cwd_connect": "ok",
            "outbound_tcp": "denied:PermissionError:1", "outbound_dns": "inconclusive:gaierror:8",
            "outbound_proxy": "denied:proxy:403",
        }
        seen_envs: list[dict | None] = []

        class _ProbeRunner:
            def __init__(self, resps): self._r = list(resps)
            def run(self, argv, *, cwd, timeout_seconds, env=None):
                seen_envs.append(dict(env) if env is not None else None)
                return self._r.pop(0)

        ver_ok = ExecResult(0, False, 0.01, b"codex-cli 0.172.0\n", b"")
        feat_ok = ExecResult(0, False, 0.01, b"network_proxy experimental false\n", b"")
        bad_proxy = ExecResult(0, False, 0.05, (json.dumps({**ok_steps, "outbound_proxy": "ok"}) + "\n").encode(), b"")
        closed_ok = ExecResult(0, False, 0.05, (json.dumps({**ok_steps, "outbound_proxy": "none", "tcp_127_bind": "denied:PermissionError:1", "tcp_127_listen": "skipped", "tcp_127_connect": "skipped", "unix_cwd_bind": "denied:PermissionError:1", "unix_cwd_listen": "skipped", "unix_cwd_connect": "skipped"}) + "\n").encode(), b"")

        clean_home = self.root / "codex_home"
        clean_home.mkdir()
        env_with_home = {**MIXED_CANARY_ENV, "CODEX_HOME": str(clean_home)}
        with patch.dict(os.environ, env_with_home, clear=True):
            # Covers version, features, live sandbox probe, AND closed fallback probe (with --pass-env)!
            env_with_home["EXTRA_PROBE_VAR"] = "probe-val"
            with patch.dict(os.environ, env_with_home, clear=True):
                prep = sandbox_probe.prepare_seat_sandbox(
                    cx, requested=True, runner=_ProbeRunner([ver_ok, feat_ok, bad_proxy, closed_ok]),
                    live_probe=True, cwd=self.repo, pass_env=("EXTRA_PROBE_VAR",),
                )
            self.assertFalse(prep.local_sockets_enabled)
            self.assertEqual(len(seen_envs), 4)
            for e in seen_envs:
                self.assertIsNotNone(e)
                assert e is not None
                self.assertEqual(e.get("OPENAI_API_KEY"), "canary-openai")
                self.assertEqual(e.get("EXTRA_PROBE_VAR"), "probe-val")
                self.assertNotIn("CLAUDE_CODE_OAUTH_TOKEN", e)
                self.assertNotIn("OPENROUTER_API_KEY", e)

            # Claude LLM probe sees ONLY Claude bucket + CLAUDE_CODE_SUBPROCESS_ENV_SCRUB=1
            seen_envs.clear()
            sandbox_probe.run_sandbox_probe(cl_rr, runner=_ProbeRunner([ExecResult(0, False, 0.1, b"", b"")]), nonce="n1", probe_dir=self.root)
            self.assertEqual(len(seen_envs), 1)
            assert seen_envs[0] is not None
            self.assertEqual(seen_envs[0].get("CLAUDE_CODE_SUBPROCESS_ENV_SCRUB"), "1")
            self.assertNotIn("OPENAI_API_KEY", seen_envs[0])
            self.assertNotIn("CODEX_HOME", seen_envs[0])

            # Non-codex executable (even if family=="gpt"!) declaring codex-network-proxy MUST be refused before launching anything!
            for spoof_exe, spoof_fam in (("/usr/bin/claude", "claude"), ("/usr/local/bin/my-wrapper", "gpt")):
                spoofed = Seat(
                    role="builder", agent="evil", model="m", family=spoof_fam, mode="builder",
                    executable=spoof_exe, argv_template=("-p", "{prompt}", "--model", "{model}"),
                    sandbox_local_sockets=cx.sandbox_local_sockets,
                )
                seen_envs.clear()
                with self.assertRaises(Refused):
                    sandbox_probe.prepare_seat_sandbox(spoofed, requested=True, runner=_ProbeRunner([]), live_probe=True, cwd=self.repo)
                self.assertEqual(seen_envs, [])
            with self.assertRaises(Refused):
                sandbox_probe.check_codex_network_proxy("/usr/local/bin/not-codex", requires_feature="network_proxy", tested_versions=("0.172.0",), runner=_ProbeRunner([]))

    def test_sortie_temp_dir_fail_closed_invariants(self) -> None:
        # Test each SORTIE_TEMP_DIR invariant independently (unconfounded by outer repo's .git).
        # 1. Raw relative path (even when it exists!) and empty string fail BEFORE usable_bases/realpath.
        rel_existing = os.path.relpath(str(self.root), os.getcwd())
        for bad_raw in ("", rel_existing, "relative/path"):
            with patch.dict(os.environ, {"SORTIE_TEMP_DIR": bad_raw}), patch.object(temp_dir, "usable_bases") as ub_mock:
                with self.assertRaises(Refused, msg=bad_raw) as ctx:
                    temp_dir.make_temp_dir(self.repo)
                self.assertIn("must be a non-empty absolute path", str(ctx.exception))
                ub_mock.assert_not_called()

        # 2. Isolated invariants with find_git_checkout/is_anchored stubbed so ONLY the tested invariant triggers:
        non_priv = self.root / "open_dir"
        non_priv.mkdir(mode=0o755)
        os.chmod(non_priv, 0o755)
        priv_short = self.root / "priv"
        priv_short.mkdir(mode=0o700)
        os.chmod(priv_short, 0o700)
        too_long = self.root / ("a" * 65)
        too_long.mkdir(mode=0o700)
        os.chmod(too_long, 0o700)

        with patch.object(temp_dir, "find_git_checkout", return_value=None), patch.object(temp_dir, "is_anchored", return_value=True):
            # Non-private 0755 refused even when short/outside-git/anchored!
            with patch.object(temp_dir, "MAX_BASE_BYTES", 512):
                self.assertEqual(temp_dir.usable_bases(self.repo, bases=(str(non_priv),), own=True, private=True), [])
                self.assertEqual(len(temp_dir.usable_bases(self.repo, bases=(str(priv_short),), own=True, private=True)), 1)
            # > MAX_BASE_BYTES refused even when private 0700!
            self.assertEqual(temp_dir.usable_bases(self.repo, bases=(str(too_long),), own=True, private=True), [])
            # Missing path refused!
            with patch.dict(os.environ, {"SORTIE_TEMP_DIR": str(self.root / "missing")}):
                with self.assertRaises(Refused):
                    temp_dir.make_temp_dir(self.repo)

        # 3. Inside a git checkout (and via symlink to a git checkout) refused!
        git_dir = self.root / "in_git"
        git_dir.mkdir(mode=0o700)
        (git_dir / ".git").mkdir()
        link_to_git = self.root / "link_git"
        os.symlink(git_dir, link_to_git)
        with patch.object(temp_dir, "MAX_BASE_BYTES", 512), patch.object(temp_dir, "is_anchored", return_value=True):
            self.assertEqual(temp_dir.usable_bases(self.repo, bases=(str(git_dir),), own=True, private=True), [])
            self.assertEqual(temp_dir.usable_bases(self.repo, bases=(str(link_to_git),), own=True, private=True), [])

    def test_pass_env_cli_propagation_exact_case_and_reserved_refusals(self) -> None:
        from contextlib import redirect_stderr, redirect_stdout, redirect_stdout
        from test_loop_and_cli import FakeGitOps
        which = _fake_which({"claude", "codex"})
        # 1. Patterns, prefixes, invalid names, and reserved names are refused plainly.
        for bad_name in (
            "", "PIP_*", "FOO=1", "BAD NAME", "HOME", "PATH", "TMPDIR", "SORTIE_TEMP_DIR",
            "CODEX_HOME", "CLAUDE_CONFIG_DIR", "XDG_CONFIG_HOME", "XDG_RUNTIME_DIR",
            "NODE_OPTIONS", "GIT_CONFIG_GLOBAL", "LD_PRELOAD", "DYLD_INSERT_LIBRARIES",
            "HTTP_PROXY", "http_proxy", "CLAUDE_CODE_SUBPROCESS_ENV_SCRUB",
        ):
            err = io.StringIO()
            with redirect_stderr(err):
                rc = cli.main(
                    ["run", str(self.repo), str(self.direction), "--builder", "codex:gpt-6.1-sol", "--pass-env", bad_name, "--dry-run"],
                    which=which, git_ops=FakeGitOps([BASE]), admission=LocalAdmission(stream=io.StringIO()),
                )
            self.assertEqual(rc, 2, bad_name)
            self.assertIn("refused", err.getvalue().lower(), bad_name)

        # 2. Exact-case --pass-env goes to builder, setup_cmd, reviewer, repair, and doctor probes.
        env_src = {
            **MIXED_CANARY_ENV,
            "SETUPTOOLS_SCM_PRETEND_VERSION": "2.3.4",
            "Mixed_Var": "exact-val",
            "mixed_var": "wrong-case-val",
        }
        g = FakeGitOps([BASE, C1, C1, C1, C2, C2, C2])
        seen: list[tuple[str, dict]] = []
        steps = ["builder", "setup", "rev0", "repair", "setup", "rev1"]

        class _PassRunner:
            def run(self, argv, *, cwd, timeout_seconds, env=None):
                kind = steps[len(seen)]
                seen.append((kind, dict(env or {})))
                if kind in ("builder", "repair"):
                    return ExecResult(0, False, 1.0, _codex_stdout("ok"), b"")
                if kind == "setup":
                    return ExecResult(0, False, 0.1, b"", b"")
                md = g.staged_calls[-1]["review_md_text"]
                nonce = md.split("===BEGIN-SORTIE-REVIEW-", 1)[1].split("===", 1)[0]
                b_m, e_m = review.make_markers(nonce)
                verdict = "CHANGES" if kind == "rev0" else "ACCEPT"
                commit = C1 if kind == "rev0" else C2
                payload = {
                    "schema": REVIEW_SCHEMA, "verdict": verdict,
                    "target": {"kind": "commit", "commit": commit},
                    "requirements": [{"asked": "r", "status": "not_met" if verdict == "CHANGES" else "met", "where": "a.py:1"}],
                    "findings": [{"id": "F1", "severity": "major", "location": "a.py:1", "claim": "c", "evidence": "e", "recommendation": "r", "requirement": 1}] if verdict == "CHANGES" else [],
                    "prior": [{"id": "F1", "resolved": True, "reason": "ok"}] if kind == "rev1" else [],
                    "runs": [{"command": "pytest", "ran": True, "exit_code": 1 if verdict == "CHANGES" else 0, "summary": "s", "why": ""}],
                    "examined": ["change.patch"], "not_examined": [],
                }
                return ExecResult(0, False, 1.0, _claude_stdout(f"{b_m}\n{json.dumps(payload)}\n{e_m}"), b"")

        out_dir = self.root / "out-pass"
        with patch.dict(os.environ, env_src, clear=True), redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            rc = cli.main(
                [
                    "run", str(self.repo), str(self.direction), "--builder", "codex:gpt-6.1-sol",
                    "--reviewer", "claude:claude-sonnet-5-5", "--setup-cmd", "true", "--max-repairs", "1",
                    "--pass-env", "SETUPTOOLS_SCM_PRETEND_VERSION", "--pass-env", "Mixed_Var",
                    "--out", str(out_dir),
                ],
                which=which, runner=_PassRunner(), git_ops=g, admission=LocalAdmission(stream=io.StringIO()),
            )
        self.assertEqual(rc, 0)
        self.assertEqual(len(seen), 6)
        for kind, e in seen:
            self.assertEqual(e.get("SETUPTOOLS_SCM_PRETEND_VERSION"), "2.3.4", kind)
            self.assertEqual(e.get("Mixed_Var"), "exact-val", kind)
            self.assertNotIn("mixed_var", e, kind)
            self.assertNotIn("OPENROUTER_API_KEY", e, kind)
        rep_txt = (out_dir / "report.json").read_text(encoding="utf-8")
        rep_json = json.loads(rep_txt)
        self.assertEqual(rep_json["pass_env"], ["SETUPTOOLS_SCM_PRETEND_VERSION", "Mixed_Var"])
        self.assertEqual(rep_json["admission"]["pass_env"], ["SETUPTOOLS_SCM_PRETEND_VERSION", "Mixed_Var"])
        self.assertNotIn("2.3.4", rep_txt)
        self.assertNotIn("exact-val", rep_txt)

        # 3. Profile pins win: colliding --pass-env is refused; non-colliding --pass-env keeps pin intact.
        ov_seat = Seat(
            role="builder", agent="claude", model="m1", family="claude", mode="builder",
            executable="/usr/bin/claude", argv_template=("-p", "{prompt}", "--model", "{model}"),
            env=(("NO_COLOR", "0"), ("ANTHROPIC_BASE_URL", "http://127.0.0.1:9999")),
        )
        with self.assertRaises(Refused):
            seat_env.build_seat_env(ov_seat, base_env={"PATH": "/usr/bin", "NO_COLOR": "1"}, pass_env=("NO_COLOR",))
        e_ov = seat_env.build_seat_env(ov_seat, base_env={"PATH": "/usr/bin", "EXTRA_FLAG": "yes"}, pass_env=("EXTRA_FLAG",))
        self.assertEqual(e_ov["NO_COLOR"], "0")
        self.assertEqual(e_ov["ANTHROPIC_BASE_URL"], "http://127.0.0.1:9999")
        self.assertEqual(e_ov["EXTRA_FLAG"], "yes")

        # 4. doctor also supports --pass-env (isolated under self.root, exits 0) and refuses reserved names.
        doc_envs: list[dict] = []
        ok_steps = {
            "tcp_127_bind": "ok", "tcp_127_listen": "ok", "tcp_127_connect": "ok",
            "unix_cwd_bind": "ok", "unix_cwd_listen": "ok", "unix_cwd_connect": "ok",
            "outbound_tcp": "denied:PermissionError:1", "outbound_dns": "inconclusive:gaierror:8",
            "outbound_proxy": "none",
        }
        class _DocRunner:
            def run(self, argv, *, cwd, timeout_seconds, env=None):
                doc_envs.append(dict(env or {}))
                script = (Path(cwd) / "sortie_sandbox_probe.py").read_text(encoding="utf-8")
                out_name = script.split('OUT_FILE = "', 1)[1].split('"', 1)[0]
                nonce = script.split('NONCE = "', 1)[1].split('"', 1)[0]
                (Path(cwd) / out_name).write_text(json.dumps({"nonce": nonce, "steps": ok_steps}), encoding="utf-8")
                return ExecResult(0, False, 0.1, b"", b"")
        doc_tmp_dir = self.root / "doc-probe-tmp"
        doc_tmp_dir.mkdir()
        class _FakeTmp:
            path = str(doc_tmp_dir)
            def remove(self, seconds=30.0): return True
            def close(self): pass
        with patch.dict(os.environ, env_src, clear=True), patch.object(temp_dir, "make_temp_dir", return_value=_FakeTmp()), redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            rc_doc = cli.main(["doctor", "--profile", "claude", "--role", "builder", "--pass-env", "Mixed_Var"], which=which, runner=_DocRunner())
            rc_bad = cli.main(["doctor", "--profile", "claude", "--pass-env", "HOME"], which=which, runner=_DocRunner())
        self.assertEqual(rc_doc, 0)
        self.assertEqual(len(doc_envs), 1)
        self.assertEqual(doc_envs[0].get("Mixed_Var"), "exact-val")
        self.assertEqual(rc_bad, 2)

    def test_cloud_provider_selectors_excluded_by_default_and_passed_as_set(self) -> None:
        which = _fake_which({"claude"})
        cl = agents.resolve_builder("claude", which=which)
        cloud_env = {
            **MIXED_CANARY_ENV,
            "CLAUDE_CODE_USE_BEDROCK": "1",
            "CLAUDE_CODE_USE_VERTEX": "1",
            "CLAUDE_CODE_USE_FOUNDRY": "1",
            "ANTHROPIC_VERTEX_PROJECT_ID": "proj-1",
            "AWS_REGION": "us-east-1",
            "AWS_PROFILE": "bedrock-dev",
            "CLOUD_ML_REGION": "us-central1",
            "GOOGLE_CLOUD_PROJECT": "gcp-proj",
            "AZURE_OPENAI_API_KEY": "az-key",
        }
        e_def = seat_env.build_seat_env(cl, base_env=cloud_env)
        for k in ("CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY", "ANTHROPIC_VERTEX_PROJECT_ID", "AWS_REGION", "AWS_PROFILE", "CLOUD_ML_REGION", "GOOGLE_CLOUD_PROJECT", "AZURE_OPENAI_API_KEY"):
            self.assertNotIn(k, e_def, k)
        with self.assertRaises(Refused):
            seat_env.validate_profile_env({"CLAUDE_CODE_USE_BEDROCK": "1"}, executable="claude", allowed_families={"claude"})
        e_opt = seat_env.build_seat_env(cl, base_env=cloud_env, pass_env=("CLAUDE_CODE_USE_BEDROCK", "AWS_REGION", "AWS_PROFILE"))
        self.assertEqual(e_opt["CLAUDE_CODE_USE_BEDROCK"], "1")
        self.assertEqual(e_opt["AWS_REGION"], "us-east-1")
        self.assertEqual(e_opt["AWS_PROFILE"], "bedrock-dev")
        self.assertNotIn("CLAUDE_CODE_USE_VERTEX", e_opt)

    def test_admission_discloses_dropped_known_vars_names_only_never_values(self) -> None:
        which = _fake_which({"claude", "codex"})
        b = agents.resolve_builder("codex:gpt-6.1-sol", which=which)
        r, _ = agents.resolve_reviewer("claude:claude-sonnet-5-5", b, executable_review=True, which=which)
        caller_env = {
            "PATH": "/usr/bin:/bin", "HOME": "/home/u",
            "SETUPTOOLS_SCM_PRETEND_VERSION": "VAL_SCM_SECRET",
            "COMPOSER_ROOT_VERSION": "VAL_COMP_SECRET",
            "CLAUDE_CODE_USE_BEDROCK": "VAL_BEDROCK_FLAG",
            "AWS_REGION": "VAL_AWS_REGION",
            "GOOGLE_CLOUD_QUOTA_PROJECT": "VAL_GCP_QUOTA",
            "JAVA_HOME": "VAL_JAVA_PATH",
            "PIP_NO_INDEX": "VAL_PIP_FLAG",
            "CC": "VAL_CC_BIN",
            "CXX": "VAL_CXX_BIN",
            "PKG_CONFIG_PATH": "VAL_PKG_PATH",
            "SDKROOT": "VAL_SDK_PATH",
            "DEVELOPER_DIR": "VAL_DEV_DIR",
            "NODE_OPTIONS": "VAL_NODE_OPTS",
            "GIT_CONFIG_GLOBAL": "VAL_GIT_CFG",
            "HTTP_PROXY": "http://u:VAL_PROXY_SECRET@corp:8080",
            "https_proxy": "http://corp:8080/?token=VAL_PROXY_QUERY",
            "ALL_PROXY": "http://127.0.0.1:8888",
        }
        buf = io.StringIO()
        with patch.dict(os.environ, caller_env, clear=True):
            LocalAdmission(stream=buf).authorize(RunConfig(repo=self.repo, direction_path=self.direction, builder=b, reviewer=r))
        txt = buf.getvalue()
        for name in (
            "SETUPTOOLS_SCM_PRETEND_VERSION", "COMPOSER_ROOT_VERSION", "CLAUDE_CODE_USE_BEDROCK",
            "AWS_REGION", "GOOGLE_CLOUD_QUOTA_PROJECT", "JAVA_HOME", "PIP_NO_INDEX", "CC", "CXX", "PKG_CONFIG_PATH",
            "SDKROOT", "DEVELOPER_DIR", "NODE_OPTIONS", "GIT_CONFIG_GLOBAL", "HTTP_PROXY", "https_proxy",
        ):
            self.assertIn(name, txt, name)
        self.assertNotIn("ALL_PROXY", txt)
        for secret_val in ("VAL_SCM_SECRET", "VAL_COMP_SECRET", "VAL_BEDROCK_FLAG", "VAL_AWS_REGION", "VAL_GCP_QUOTA", "VAL_JAVA_PATH", "VAL_PIP_FLAG", "VAL_CC_BIN", "VAL_CXX_BIN", "VAL_PKG_PATH", "VAL_SDK_PATH", "VAL_DEV_DIR", "VAL_NODE_OPTS", "VAL_GIT_CFG", "VAL_PROXY_SECRET", "VAL_PROXY_QUERY"):
            self.assertNotIn(secret_val, txt, secret_val)
        self.assertIn("--pass-env", txt)

        # Passing JAVA_HOME removes it from the dropped list!
        buf2 = io.StringIO()
        with patch.dict(os.environ, caller_env, clear=True):
            LocalAdmission(stream=buf2).authorize(RunConfig(repo=self.repo, direction_path=self.direction, builder=b, reviewer=r, pass_env=("JAVA_HOME",)))
        self.assertIn("pass_env:  JAVA_HOME", buf2.getvalue())
        drop_lines = [ln for ln in buf2.getvalue().splitlines() if "env_drop:" in ln]
        self.assertFalse(any("JAVA_HOME" in ln for ln in drop_lines))

    def test_m1_m2_end_to_end_guards_temp_dir_anchoring_and_proxy_variants(self) -> None:
        which = _fake_which({"claude"})
        udir = self.root / "bad_agents"
        udir.mkdir()
        # 1. Loading bad profiles via agents.load_profile and agents.resolve_builder fails (guards agents.py wiring).
        for idx, bad_env in enumerate(({"OPENAI_API_KEY": "leak"}, {"XDG_CONFIG_HOME": "/evil"}, {"XDG_RUNTIME_DIR": "/evil"}, {"CLAUDE_CODE_SUBPROCESS_ENV_SCRUB": "0"})):
            pname = f"bad-cl-{idx}"
            (udir / f"{pname}.json").write_text(json.dumps({
                "version": 1, "name": pname, "executable": "claude",
                "headless_argv": ["-p", "{prompt}", "--model", "{model}"],
                "models": {"m1": "claude"}, "default_model": "m1", "env": bad_env,
            }), encoding="utf-8")
            with self.assertRaises(Refused, msg=bad_env):
                agents.load_profile(pname, user_dir=udir)
            with self.assertRaises(Refused, msg=bad_env):
                agents.resolve_builder(pname, which=which, user_dir=udir)

        # 2. Direct disallowed Seat.env passed to build_seat_env fails (guards seat_env runtime check).
        for bad_pair in (("OPENAI_API_KEY", "leak"), ("XDG_CONFIG_HOME", "/evil"), ("XDG_DATA_HOME", "/evil")):
            bad_seat = Seat(
                role="builder", agent="claude", model="m1", family="claude", mode="builder",
                executable="/usr/bin/claude", argv_template=("-p", "{prompt}", "--model", "{model}"),
                env=(bad_pair,),
            )
            with self.assertRaises(Refused, msg=bad_pair):
                seat_env.build_seat_env(bad_seat, base_env={"PATH": "/usr/bin"})

        # 3. SORTIE_TEMP_DIR bad dir does NOT fall back to /tmp (no usable_bases stub).
        non_priv = self.root / "bad_0755"
        non_priv.mkdir(mode=0o755)
        os.chmod(non_priv, 0o755)
        with patch.dict(os.environ, {"SORTIE_TEMP_DIR": str(non_priv)}):
            with self.assertRaises(Refused):
                temp_dir.make_temp_dir(self.repo)
        with patch.dict(os.environ, {"SORTIE_TEMP_DIR": str(self.root / "nonexistent_dir")}):
            with self.assertRaises(Refused):
                temp_dir.make_temp_dir(self.repo)

        # 4. Anchoring tested WITHOUT stubbing is_anchored (using ceiling=self.root).
        bad_anc = self.root / "open_parent"
        bad_anc.mkdir()
        os.chmod(bad_anc, 0o777)
        child_bad = bad_anc / "priv_child"
        child_bad.mkdir(mode=0o700)
        os.chmod(child_bad, 0o700)
        good_anc = self.root / "priv_parent"
        good_anc.mkdir(mode=0o700)
        os.chmod(good_anc, 0o700)
        child_good = good_anc / "priv_child"
        child_good.mkdir(mode=0o700)
        os.chmod(child_good, 0o700)
        try:
            with patch.object(temp_dir, "find_git_checkout", return_value=None), patch.object(temp_dir, "MAX_BASE_BYTES", 512):
                self.assertFalse(temp_dir.is_anchored(os.path.realpath(str(child_bad)), ceiling=str(self.root), own=True))
                self.assertEqual(temp_dir.usable_bases(self.repo, bases=(str(child_bad),), ceiling=str(self.root), own=True, private=True), [])
                self.assertTrue(temp_dir.is_anchored(os.path.realpath(str(child_good)), ceiling=str(self.root), own=True))
                self.assertEqual(temp_dir.usable_bases(self.repo, bases=(str(child_good),), ceiling=str(self.root), own=True, private=True), [os.path.realpath(str(child_good))])
        finally:
            os.chmod(bad_anc, 0o700)

        # 5. Lowercase proxy credentials AND query-string tokens in proxy URLs are dropped.
        cl = agents.resolve_builder("claude", which=which)
        proxy_env = {
            "PATH": "/usr/bin",
            "http_proxy": "http://u:p@corp:8080",
            "https_proxy": "http://corp:8080/?token=secret",
            "all_proxy": "u:p@corp:1080",
            "HTTP_PROXY": "https://corp:8080/path?auth=tok",
            "HTTPS_PROXY": "http://127.0.0.1:8888",
        }
        e_cl = seat_env.build_seat_env(cl, base_env=proxy_env)
        e_set = seat_env.build_setup_cmd_env("/tmp/x", base_env=proxy_env)
        for out_e in (e_cl, e_set):
            for bad_k in ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY"):
                self.assertNotIn(bad_k, out_e, bad_k)
            self.assertEqual(out_e["HTTPS_PROXY"], "http://127.0.0.1:8888")

    def test_m3_admission_report_env_keys_and_early_wrapper_family_refusal(self) -> None:
        from test_loop_and_cli import FakeGitOps
        udir = self.root / "wrap_agents"
        udir.mkdir()
        (udir / "cl-custom.json").write_text(json.dumps({
            "version": 1, "name": "cl-custom", "executable": "claude",
            "headless_argv": ["-p", "{prompt}", "--model", "{model}"],
            "models": {"m1": "claude"}, "default_model": "m1",
            "env": {"ANTHROPIC_BASE_URL": "http://127.0.0.1:9999", "NO_COLOR": "1"},
        }), encoding="utf-8")
        (udir / "cx-custom.json").write_text(json.dumps({
            "version": 1, "name": "cx-custom", "executable": "codex",
            "headless_argv": ["exec", "{prompt}", "--model", "{model}"],
            "review_argv": ["exec", "{prompt}", "--model", "{model}"],
            "review_run_argv": ["exec", "{prompt}", "--model", "{model}"],
            "models": {"m1": "gpt"}, "default_model": "m1", "review_model": "m1",
            "env": {"OPENAI_BASE_URL": "http://127.0.0.1:8888"},
        }), encoding="utf-8")
        (udir / "wrap-cl.json").write_text(json.dumps({
            "version": 1, "name": "wrap-cl", "executable": "/usr/local/bin/my-wrapper",
            "headless_argv": ["--prompt", "{prompt}", "--model", "{model}"],
            "review_argv": ["--prompt", "{prompt}", "--model", "{model}"],
            "review_run_argv": ["--prompt", "{prompt}", "--model", "{model}"],
            "models": {"m1": "claude"}, "default_model": "m1", "review_model": "m1",
            "env": {"ANTHROPIC_BASE_URL": "http://127.0.0.1:9999"},
        }), encoding="utf-8")
        which = _fake_which({"claude", "codex"})
        b = agents.resolve_builder("cl-custom", which=which, user_dir=udir)
        r, _ = agents.resolve_reviewer("cx-custom:m1", b, executable_review=True, which=which, user_dir=udir)
        self.assertEqual(b.to_dict()["env_keys"], ["ANTHROPIC_BASE_URL", "NO_COLOR"])
        self.assertEqual(r.to_dict()["env_keys"], ["OPENAI_BASE_URL"])
        self.assertNotIn("9999", json.dumps(b.to_dict()))
        self.assertNotIn("8888", json.dumps(r.to_dict()))
        admit_buf = io.StringIO()
        rep_dry = loop.run_loop(
            RunConfig(repo=self.repo, direction_path=self.direction, builder=b, reviewer=r, dry_run=True, pass_env=("JAVA_HOME",)),
            git_ops=FakeGitOps([BASE]), admission=LocalAdmission(stream=admit_buf),
        )
        self.assertIn("ANTHROPIC_BASE_URL, NO_COLOR", admit_buf.getvalue())
        self.assertIn("OPENAI_BASE_URL", admit_buf.getvalue())
        self.assertNotIn("9999", admit_buf.getvalue())
        self.assertNotIn("8888", admit_buf.getvalue())
        self.assertIn("pass_env:  JAVA_HOME", admit_buf.getvalue())
        self.assertEqual(rep_dry["pass_env"], ["JAVA_HOME"])
        self.assertEqual(rep_dry["admission"]["pass_env"], ["JAVA_HOME"])
        self.assertEqual(rep_dry["admission"]["builder_env_keys"], ["ANTHROPIC_BASE_URL", "NO_COLOR"])
        self.assertEqual(rep_dry["admission"]["reviewer_env_keys"], ["OPENAI_BASE_URL"])
        self.assertEqual(rep_dry["builder"]["env_keys"], ["ANTHROPIC_BASE_URL", "NO_COLOR"])
        self.assertEqual(rep_dry["reviewer"]["env_keys"], ["OPENAI_BASE_URL"])

        # Wrapper profile with --family moving builder OR reviewer to another bucket MUST be refused early!
        with patch("os.path.isfile", return_value=True), patch("os.access", return_value=True):
            with self.assertRaises(Refused):
                agents.resolve_builder("wrap-cl:unlisted-gpt", family_override="gpt", which=which, user_dir=udir)
            with self.assertRaises(Refused):
                agents.resolve_reviewer("wrap-cl:unlisted-gpt", b, executable_review=True, family_override="gpt", which=which, user_dir=udir)
        mismatched = Seat(
            role="builder", agent="wrap-cl", model="unlisted-gpt", family="gpt", mode="builder",
            executable="/usr/local/bin/my-wrapper", argv_template=("--prompt", "{prompt}", "--model", "{model}"),
            env=(("ANTHROPIC_BASE_URL", "http://127.0.0.1:9999"),),
        )
        mismatched_rev = Seat(
            role="reviewer", agent="wrap-cl", model="unlisted-gpt", family="gpt", mode="review-run",
            executable="/usr/local/bin/my-wrapper", argv_template=("--prompt", "{prompt}", "--model", "{model}"),
            env=(("ANTHROPIC_BASE_URL", "http://127.0.0.1:9999"),),
        )
        with self.assertRaises(Refused):
            loop.run_loop(
                RunConfig(repo=self.repo, direction_path=self.direction, builder=mismatched, reviewer=r, dry_run=True),
                git_ops=FakeGitOps([BASE]), admission=LocalAdmission(stream=io.StringIO()),
            )
        with self.assertRaises(Refused):
            loop.run_loop(
                RunConfig(repo=self.repo, direction_path=self.direction, builder=b, reviewer=mismatched_rev, dry_run=True),
                git_ops=FakeGitOps([BASE]), admission=LocalAdmission(stream=io.StringIO()),
            )

    def test_r2_m3_profile_pins_win_and_colliding_pass_env_refused(self) -> None:
        from contextlib import redirect_stderr, redirect_stdout
        from test_loop_and_cli import FakeGitOps
        udir = self.root / "pin_agents"
        udir.mkdir()
        (udir / "cl-pin.json").write_text(json.dumps({
            "version": 1, "name": "cl-pin", "executable": "claude",
            "headless_argv": ["-p", "{prompt}", "--model", "{model}"],
            "models": {"m1": "claude"}, "default_model": "m1",
            "env": {"ANTHROPIC_BASE_URL": "http://127.0.0.1:9001", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"},
        }), encoding="utf-8")
        (udir / "cx-pin.json").write_text(json.dumps({
            "version": 1, "name": "cx-pin", "executable": "codex",
            "headless_argv": ["exec", "{prompt}", "--model", "{model}"],
            "review_argv": ["exec", "{prompt}", "--model", "{model}"],
            "review_run_argv": ["exec", "{prompt}", "--model", "{model}"],
            "models": {"m1": "gpt"}, "default_model": "m1", "review_model": "m1",
            "env": {"OPENAI_BASE_URL": "http://127.0.0.1:9002"},
        }), encoding="utf-8")
        which = _fake_which({"claude", "codex"})
        b = agents.resolve_builder("cl-pin", which=which, user_dir=udir)
        r, _ = agents.resolve_reviewer("cx-pin:m1", b, executable_review=True, which=which, user_dir=udir)

        # Colliding --pass-env on builder OR reviewer (exact or different case) refused at admission, dry-run, and CLI.
        for bad_var, prof_name in (
            ("ANTHROPIC_BASE_URL", "cl-pin"),
            ("anthropic_base_url", "cl-pin"),
            ("claude_code_disable_nonessential_traffic", "cl-pin"),
            ("OPENAI_BASE_URL", "cx-pin"),
            ("openai_base_url", "cx-pin"),
        ):
            cfg = RunConfig(repo=self.repo, direction_path=self.direction, builder=b, reviewer=r, dry_run=True, pass_env=(bad_var,))
            with self.assertRaises(Refused, msg=bad_var) as ctx_loop:
                loop.run_loop(cfg, git_ops=FakeGitOps([BASE]), admission=LocalAdmission(stream=io.StringIO()))
            self.assertIn(bad_var, str(ctx_loop.exception))
            self.assertIn(prof_name, str(ctx_loop.exception))
            with self.assertRaises(Refused, msg=bad_var) as ctx_adm:
                LocalAdmission(stream=io.StringIO()).authorize(cfg)
            self.assertIn(bad_var, str(ctx_adm.exception))
            self.assertIn(prof_name, str(ctx_adm.exception))

        # CLI dry-run and doctor refuse collision with a plain message naming variable and profile.
        err = io.StringIO()
        with patch.object(agents, "user_profiles_dir", return_value=udir), redirect_stderr(err):
            rc = cli.main(
                ["run", str(self.repo), str(self.direction), "--builder", "cl-pin", "--reviewer", "cx-pin:m1", "--pass-env", "openai_base_url", "--dry-run"],
                which=which, git_ops=FakeGitOps([BASE]), admission=LocalAdmission(stream=io.StringIO()),
            )
        self.assertEqual(rc, 2)
        self.assertIn("openai_base_url", err.getvalue())
        self.assertIn("cx-pin", err.getvalue())
        err_doc = io.StringIO()
        with patch.object(agents, "user_profiles_dir", return_value=udir), redirect_stdout(io.StringIO()), redirect_stderr(err_doc):
            rc_doc = cli.main(["doctor", "--profile", "cx-pin", "--role", "review-run", "--pass-env", "openai_base_url"], which=which)
        self.assertEqual(rc_doc, 2)
        self.assertIn("openai_base_url", err_doc.getvalue())
        self.assertIn("cx-pin", err_doc.getvalue())

        # Direct build_seat_env also refuses collision (case-insensitive) and keeps pin on non-colliding pass_env.
        with self.assertRaises(Refused):
            seat_env.build_seat_env(b, base_env={"PATH": "/usr/bin", "anthropic_base_url": "http://evil"}, pass_env=("anthropic_base_url",))
        ok_env = seat_env.build_seat_env(b, base_env={"PATH": "/usr/bin", "CUSTOM_OPT": "ok"}, pass_env=("CUSTOM_OPT",))
        self.assertEqual(ok_env["ANTHROPIC_BASE_URL"], "http://127.0.0.1:9001")
        self.assertEqual(ok_env["CUSTOM_OPT"], "ok")

    def test_r2_m2_proxy_like_pass_env_checked_and_refused_without_value_leak(self) -> None:
        from contextlib import redirect_stderr, redirect_stdout
        from test_loop_and_cli import FakeGitOps
        which = _fake_which({"claude", "codex"})
        b = agents.resolve_builder("codex:gpt-6.1-sol", which=which)
        r, _ = agents.resolve_reviewer("claude:claude-sonnet-5-5", b, executable_review=True, which=which)
        bad_proxy_env = {
            "PATH": "/usr/bin", "HOME": "/home/u",
            "FTP_PROXY": "http://user:SECRET_PW@corp:2121",
            "ftp_proxy": "http://corp:2121/?token=SECRET_TOK",
            "NPM_CONFIG_HTTPS_PROXY": "http://corp:8080/#SECRET_FRAG",
            "MY_PROXY_URL": "user:SECRET_MY@corp:3128",
            "CLEAN_PROXY": "http://127.0.0.1:8080",
        }
        for bad_name, secret in (
            ("FTP_PROXY", "SECRET_PW"),
            ("ftp_proxy", "SECRET_TOK"),
            ("NPM_CONFIG_HTTPS_PROXY", "SECRET_FRAG"),
            ("MY_PROXY_URL", "SECRET_MY"),
        ):
            with patch.dict(os.environ, bad_proxy_env, clear=True):
                with self.assertRaises(Refused, msg=bad_name) as ctx:
                    seat_env.validate_pass_env((bad_name,))
                self.assertIn(bad_name, str(ctx.exception))
                self.assertNotIn(secret, str(ctx.exception))
                err = io.StringIO()
                with redirect_stderr(err):
                    rc = cli.main(
                        ["run", str(self.repo), str(self.direction), "--builder", "codex:gpt-6.1-sol", "--pass-env", bad_name, "--dry-run"],
                        which=which, git_ops=FakeGitOps([BASE]), admission=LocalAdmission(stream=io.StringIO()),
                    )
                self.assertEqual(rc, 2, bad_name)
                self.assertIn(bad_name, err.getvalue())
                self.assertNotIn(secret, err.getvalue())
                err_doc = io.StringIO()
                with redirect_stderr(err_doc):
                    rc_doc = cli.main(["doctor", "--no-probe", "--pass-env", bad_name], which=which)
                self.assertEqual(rc_doc, 2, bad_name)
                self.assertNotIn(secret, err_doc.getvalue())
            with self.assertRaises(Refused, msg=bad_name):
                seat_env.build_seat_env(b, base_env=bad_proxy_env, pass_env=(bad_name,))

        # Clean proxy-like var without userinfo/query/fragment is allowed.
        with patch.dict(os.environ, bad_proxy_env, clear=True):
            self.assertEqual(seat_env.validate_pass_env(("CLEAN_PROXY",)), ("CLEAN_PROXY",))
            out_b = seat_env.build_seat_env(b, base_env=bad_proxy_env, pass_env=("CLEAN_PROXY",))
            out_s = seat_env.build_setup_cmd_env("/tmp/x", base_env=bad_proxy_env, pass_env=("CLEAN_PROXY",))
            self.assertEqual(out_b["CLEAN_PROXY"], "http://127.0.0.1:8080")
            self.assertEqual(out_s["CLEAN_PROXY"], "http://127.0.0.1:8080")
            rep_ok = loop.run_loop(
                RunConfig(repo=self.repo, direction_path=self.direction, builder=b, reviewer=r, dry_run=True, pass_env=("CLEAN_PROXY",)),
                git_ops=FakeGitOps([BASE]), admission=LocalAdmission(stream=io.StringIO()),
            )
            self.assertEqual(rep_ok["pass_env"], ["CLEAN_PROXY"])

    def test_r2_m1_admission_counts_other_dropped_caller_vars_without_names_or_values(self) -> None:
        which = _fake_which({"claude", "codex"})
        b = agents.resolve_builder("codex:gpt-6.1-sol", which=which)
        r, _ = agents.resolve_reviewer("claude:claude-sonnet-5-5", b, executable_review=True, which=which)
        caller_env = {
            "PATH": "/usr/bin", "HOME": "/home/u",
            "OPENAI_API_KEY": "k-openai", "ANTHROPIC_API_KEY": "k-anth",
            "GIT_AUTHOR_NAME": "Dev",
            "JAVA_HOME": "/jdk", "NODE_OPTIONS": "--max-old-space-size=4096",
            "HTTP_PROXY": "http://u:p@corp:8080",
            "EXTRA_PASSED": "passed-val",
            # 4 unlisted caller vars that must be counted, NEVER named or shown:
            "UV_INDEX_URL": "VAL_UV_SECRET",
            "CFLAGS": "VAL_CFLAGS_SECRET",
            "OPENROUTER_API_KEY": "VAL_OR_SECRET",
            "GEMINI_API_KEY": "VAL_GEM_SECRET",
        }
        buf = io.StringIO()
        with patch.dict(os.environ, caller_env, clear=True):
            LocalAdmission(stream=buf).authorize(RunConfig(repo=self.repo, direction_path=self.direction, builder=b, reviewer=r, pass_env=("EXTRA_PASSED",)))
        txt = buf.getvalue()
        self.assertIn("4 other caller variable(s) not passed", txt)
        for hidden_name in ("UV_INDEX_URL", "CFLAGS", "OPENROUTER_API_KEY", "GEMINI_API_KEY"):
            self.assertNotIn(hidden_name, txt)
        for hidden_val in ("VAL_UV_SECRET", "VAL_CFLAGS_SECRET", "VAL_OR_SECRET", "VAL_GEM_SECRET"):
            self.assertNotIn(hidden_val, txt)

        # Passing one of those unlisted vars reduces the count from 4 to 3.
        buf2 = io.StringIO()
        with patch.dict(os.environ, caller_env, clear=True):
            LocalAdmission(stream=buf2).authorize(RunConfig(repo=self.repo, direction_path=self.direction, builder=b, reviewer=r, pass_env=("EXTRA_PASSED", "UV_INDEX_URL")))
        self.assertIn("3 other caller variable(s) not passed", buf2.getvalue())

        # Clean caller env with 0 unlisted vars emits no "other caller variable(s)" line.
        clean_env = {"PATH": "/usr/bin", "HOME": "/home/u", "OPENAI_API_KEY": "k1", "ANTHROPIC_API_KEY": "k2"}
        buf3 = io.StringIO()
        with patch.dict(os.environ, clean_env, clear=True):
            LocalAdmission(stream=buf3).authorize(RunConfig(repo=self.repo, direction_path=self.direction, builder=b, reviewer=r))
        self.assertNotIn("other caller variable(s)", buf3.getvalue())


if __name__ == "__main__":
    unittest.main()
