"""Unit tests for agent profile resolution (agents.py) and review contract (review.py)."""
from __future__ import annotations

import json
from pathlib import Path
import unittest

from sortie_kit import agents, mask, review
from sortie_kit.models import REVIEW_SCHEMA, Refused, validate_test_cmd

COMMIT = "a" * 40


def _fake_which(available: set[str]):
    return lambda exe: f"/usr/local/bin/{exe}" if exe in available else None


class AgentTests(unittest.TestCase):
    def test_resolve_builder_and_auto_pick_cross_family_executable_reviewer(self) -> None:
        which = _fake_which({"codex", "claude", "agy"})
        builder = agents.resolve_builder("codex:gpt-6.1-sol", which=which)
        self.assertEqual((builder.agent, builder.family, builder.mode), ("codex", "gpt", "builder"))
        reviewer, same = agents.resolve_reviewer(None, builder, executable_review=True, which=which)
        self.assertFalse(same)
        self.assertEqual(
            (reviewer.agent, reviewer.model, reviewer.family, reviewer.mode, reviewer.model_resolution, reviewer.effort),
            ("claude", "opus", "claude", "review-run", "alias", "high"),
        )
        self.assertTrue(reviewer.model_is_alias)
        self.assertEqual(reviewer.known_aliases, ("opus", "sonnet", "haiku", "opusplan"))
        from sortie_kit.models import extract_effort
        self.assertEqual(extract_effort(("--effort=high", "{prompt}")), "high")
        # Explicit bare "claude" reviewer also uses Opus alias in both executable and read-only modes.
        rev_bare, same_bare = agents.resolve_reviewer("claude", builder, executable_review=True, which=which)
        self.assertFalse(same_bare)
        self.assertEqual((rev_bare.agent, rev_bare.model, rev_bare.mode, rev_bare.model_resolution), ("claude", "opus", "review-run", "alias"))
        rev_bare_ro, same_bare_ro = agents.resolve_reviewer("claude", builder, executable_review=False, which=which)
        self.assertFalse(same_bare_ro)
        self.assertEqual((rev_bare_ro.agent, rev_bare_ro.model, rev_bare_ro.mode, rev_bare_ro.model_resolution), ("claude", "opus", "review-read", "alias"))
        rev_ro, same_ro = agents.resolve_reviewer(None, builder, executable_review=False, which=which)
        self.assertFalse(same_ro)
        self.assertEqual((rev_ro.agent, rev_ro.model, rev_ro.mode, rev_ro.model_resolution), ("claude", "opus", "review-read", "alias"))
        # Explicit --reviewer claude:claude-sonnet-5-5 and explicit alias claude:sonnet remain selectable.
        rev_sonnet, same_sonnet = agents.resolve_reviewer(
            "claude:claude-sonnet-5-5", builder, executable_review=True, which=which
        )
        self.assertFalse(same_sonnet)
        self.assertEqual((rev_sonnet.agent, rev_sonnet.model, rev_sonnet.mode, rev_sonnet.model_resolution), ("claude", "claude-sonnet-5-5", "review-run", "explicit"))
        self.assertFalse(rev_sonnet.model_is_alias)
        rev_alias, _ = agents.resolve_reviewer("claude:sonnet", builder, executable_review=True, which=which)
        self.assertEqual((rev_alias.model, rev_alias.model_resolution, rev_alias.model_is_alias), ("sonnet", "explicit", True))
        # Builder default for bare "claude" stays Sonnet (not changed to Opus).
        cl_builder = agents.resolve_builder("claude", which=which)
        self.assertEqual((cl_builder.agent, cl_builder.model, cl_builder.mode, cl_builder.effort, cl_builder.model_resolution), ("claude", "claude-sonnet-5-5", "builder", "high", None))
        self.assertEqual(cl_builder.known_aliases, ("opus", "sonnet", "haiku", "opusplan"))

    def test_reviewer_model_resolution_pin_validation_and_family_conflicts(self) -> None:
        which = _fake_which({"codex", "claude", "agy"})
        cl_builder = agents.resolve_builder("claude", which=which)
        # Auto-pick prefers agy ahead of codex for a Claude builder, falling back to codex when agy is absent.
        auto_agy_rev, same = agents.resolve_reviewer(None, cl_builder, executable_review=True, which=which)
        self.assertFalse(same)
        self.assertEqual((auto_agy_rev.agent, auto_agy_rev.model, auto_agy_rev.model_resolution, auto_agy_rev.effort, auto_agy_rev.mode), ("agy", "gemini-4-neon-medium", "pin", "medium", "review-run"))
        which_no_agy = _fake_which({"codex", "claude"})
        codex_rev, same_fb = agents.resolve_reviewer(None, cl_builder, executable_review=True, which=which_no_agy)
        self.assertFalse(same_fb)
        self.assertEqual((codex_rev.agent, codex_rev.model, codex_rev.model_resolution, codex_rev.effort), ("codex", "gpt-6.3-astra", "pin", "medium"))
        codex_exp, _ = agents.resolve_reviewer("codex:gpt-6.1-sol", cl_builder, executable_review=True, which=which)
        self.assertEqual((codex_exp.agent, codex_exp.model, codex_exp.model_resolution, codex_exp.effort), ("codex", "gpt-6.1-sol", "explicit", "medium"))
        try:
            agy_rev, same_agy = agents.resolve_reviewer("agy", cl_builder, executable_review=True, which=which)
        except Refused as exc:
            self.fail(f"agy executable reviewer must resolve cleanly: {exc}")
        self.assertFalse(same_agy)
        self.assertEqual((agy_rev.agent, agy_rev.model, agy_rev.model_resolution, agy_rev.effort, agy_rev.mode), ("agy", "gemini-4-neon-medium", "pin", "medium", "review-run"))
        agy_ro, _ = agents.resolve_reviewer("agy", cl_builder, executable_review=False, which=which)
        self.assertEqual((agy_ro.agent, agy_ro.model, agy_ro.effort, agy_ro.mode), ("agy", "gemini-4-neon-medium", "medium", "review-read"))
        # Non-Claude builders (codex and agy) still auto-pick claude opus first.
        agy_builder = agents.resolve_builder("agy:gemini-4-neon-xhigh", which=which)
        cl_from_agy, same_cl = agents.resolve_reviewer(None, agy_builder, executable_review=True, which=which)
        self.assertFalse(same_cl)
        self.assertEqual((cl_from_agy.agent, cl_from_agy.model, cl_from_agy.model_resolution, cl_from_agy.effort), ("claude", "opus", "alias", "high"))

        # extract_effort handles --effort, Codex -c/--config model_reasoning_effort, trimming, quotes, last-wins, and -- termination.
        from sortie_kit.models import extract_effort
        self.assertEqual(extract_effort(("--effort", "high", "{prompt}")), "high")
        self.assertEqual(extract_effort(("--effort=xhigh", "{prompt}")), "xhigh")
        self.assertEqual(extract_effort(("exec", "-c", "model_reasoning_effort=xhigh", "{prompt}")), "xhigh")
        self.assertEqual(extract_effort(("exec", "-c", 'model_reasoning_effort = "high"', "{prompt}")), "high")
        self.assertEqual(extract_effort(("exec", "--config", "model_reasoning_effort='medium'", "{prompt}")), "medium")
        self.assertEqual(extract_effort(("exec", "--config=model_reasoning_effort=low", "{prompt}")), "low")
        self.assertEqual(extract_effort(("exec", "-c", "other=1", "-c", "model_reasoning_effort=low", "--config", "model_reasoning_effort=xhigh")), "xhigh")
        self.assertEqual(extract_effort(("--effort", "low", "--effort=xhigh")), "xhigh")
        self.assertEqual(extract_effort(("exec", "--", "--effort", "xhigh", "-c", "model_reasoning_effort=xhigh")), "not set")
        self.assertEqual(extract_effort(("exec", "-c", "other_key=xhigh")), "not set")

        # Omitting review_model_resolution defaults cleanly to pin.
        base_profile = {
            "version": 1, "name": "demo", "executable": "demo",
            "headless_argv": ["{model}", "{prompt}"],
            "review_argv": ["--model", "{model}", "{prompt}"],
            "models": {"demo-1": "demo"}, "default_model": "demo-1",
            "review_model": "demo-1", "unlisted_family": None,
        }
        validated = agents.validate_profile(dict(base_profile))
        self.assertEqual(validated["review_model_resolution"], {"method": "pin", "aliases": ()})

        # Reject list method, extra keys, bad alias/aliases/family, missing review_model, and family conflicts.
        bad_cases = [
            ({**base_profile, "review_model_resolution": {"method": "list"}}, "unsupported review_model_resolution method"),
            ({**base_profile, "review_model_resolution": {"method": "pin", "extra": 1}}, "takes no extra fields"),
            ({**base_profile, "review_model_resolution": {"method": "alias", "alias": "bad token"}}, "valid model token"),
            ({**base_profile, "review_model_resolution": {"method": "alias", "alias": "top", "extra": 1}}, "unsupported review_model_resolution fields"),
            ({**base_profile, "review_model_resolution": {"method": "alias", "alias": "top", "aliases": []}}, "1..32 valid model tokens"),
            ({**base_profile, "review_model_resolution": {"method": "alias", "alias": "top", "family": "BAD!"}}, "invalid family"),
            ({**base_profile, "review_argv": None, "review_model": None, "review_model_resolution": {"method": "pin"}}, "requires review_model"),
            ({**base_profile, "unlisted_family": "other", "review_model_resolution": {"method": "alias", "alias": "top", "family": "demo"}}, "conflicts with unlisted_family"),
            ({**base_profile, "models": {"demo-1": "demo", "top": "other"}, "review_model_resolution": {"method": "alias", "alias": "top", "family": "demo"}}, "conflicts with models entry"),
            ({**base_profile, "models": {"demo-1": "demo", "fast": "other"}, "review_model_resolution": {"method": "alias", "alias": "top", "aliases": ["top", "fast"], "family": "demo"}}, "conflicts with models entry"),
        ]
        for prof, needle in bad_cases:
            with self.assertRaises(Refused) as ctx:
                agents.validate_profile(prof)
            self.assertIn(needle, str(ctx.exception))

        # _resolve_family refuses unmapped models (never guesses).
        with self.assertRaises(Refused) as ctx_unmapped:
            agents._resolve_family(validated, "unmapped-model", None)
        self.assertIn("unknown model family", str(ctx_unmapped.exception))

        # Same-family refusal still fires on alias-resolved models, and --family cannot spoof a known family.
        with self.assertRaises(Refused):
            agents.resolve_reviewer("claude", cl_builder, executable_review=True, which=which)
        with self.assertRaises(Refused) as ctx_spoof:
            agents.resolve_reviewer("claude", cl_builder, executable_review=True, family_override="gpt", which=which)
        self.assertIn("conflicts with known family", str(ctx_spoof.exception))
        same_ok, is_same = agents.resolve_reviewer(
            "claude", cl_builder, executable_review=True, allow_same_family=True, family_override="claude", which=which
        )
        self.assertTrue(is_same)
        self.assertEqual(same_ok.family, "claude")
        unlisted_ok, _ = agents.resolve_reviewer(
            "agy:gemini-5-new", cl_builder, executable_review=False, family_override="gemini", which=which
        )
        self.assertEqual(unlisted_ok.family, "gemini")

        # R3-m3: --family reviewer=... on auto-pick is refused (never silently ignored).
        with self.assertRaises(Refused) as ctx_auto:
            agents.resolve_reviewer(None, cl_builder, executable_review=True, family_override="gpt", which=which)
        self.assertIn("requires an explicit --reviewer", str(ctx_auto.exception))

        # R3-M3 / R4-M3: explicit custom:ALIAS (primary AND secondary spellings in aliases) keeps review_model_resolution.family when unlisted_family is None.
        import tempfile
        scratch_dir = Path(__file__).resolve().parents[2] / ".scratch" / "tests"
        scratch_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=scratch_dir) as td:
            udir = Path(td)
            custom_prof = {
                **base_profile,
                "name": "custom", "executable": "custom",
                "review_model_resolution": {"method": "alias", "alias": "top", "aliases": ["top", "fast"], "family": "demo"},
            }
            (udir / "custom.json").write_text(json.dumps(custom_prof), encoding="utf-8")
            w_custom = _fake_which({"custom"})
            c_builder = agents.resolve_builder("custom", which=w_custom, user_dir=udir)
            for alias_tok in ("top", "fast"):
                with self.assertRaises(Refused) as ctx_r3m3_rev:
                    agents.resolve_reviewer(f"custom:{alias_tok}", c_builder, executable_review=False, family_override="gpt", which=w_custom, user_dir=udir)
                self.assertIn("conflicts with known family", str(ctx_r3m3_rev.exception), alias_tok)
                with self.assertRaises(Refused) as ctx_r3m3_same:
                    agents.resolve_reviewer(f"custom:{alias_tok}", c_builder, executable_review=False, which=w_custom, user_dir=udir)
                self.assertIn("shares family", str(ctx_r3m3_same.exception), alias_tok)
                with self.assertRaises(Refused) as ctx_r3m3_bld:
                    agents.resolve_builder(f"custom:{alias_tok}", family_override="gpt", which=w_custom, user_dir=udir)
                self.assertIn("conflicts with known family", str(ctx_r3m3_bld.exception), alias_tok)

    def test_executable_reviewer_supports_agy_and_fails_closed_without_review_run_argv(self) -> None:
        which = _fake_which({"codex", "agy"})
        builder = agents.resolve_builder("codex:gpt-6.1-sol", which=which)
        # Packaged agy supports sandboxed executable and read-only review with gemini-4-neon-medium (effort=medium).
        try:
            reviewer, same = agents.resolve_reviewer("agy", builder, executable_review=True, which=which)
            ro_agy, ro_same = agents.resolve_reviewer("agy", builder, executable_review=False, which=which)
            hi_agy, hi_same = agents.resolve_reviewer("agy:gemini-4-neon-high", builder, executable_review=True, which=which)
            xh_agy, _ = agents.resolve_reviewer("agy:gemini-4-neon-xhigh", builder, executable_review=True, which=which)
        except Refused as exc:
            self.fail(f"packaged agy profile must resolve cleanly: {exc}")
        self.assertFalse(same)
        self.assertFalse(ro_same)
        self.assertFalse(hi_same)
        self.assertEqual((reviewer.mode, reviewer.model, reviewer.effort, reviewer.output_form), ("review-run", "gemini-4-neon-medium", "medium", "agy-json"))
        self.assertEqual((ro_agy.mode, ro_agy.model, ro_agy.effort, ro_agy.output_form), ("review-read", "gemini-4-neon-medium", "medium", "agy-json"))
        self.assertEqual((hi_agy.mode, hi_agy.model, hi_agy.effort, hi_agy.output_form), ("review-run", "gemini-4-neon-high", "high", "agy-json"))
        self.assertEqual((xh_agy.model, xh_agy.effort), ("gemini-4-neon-xhigh", "xhigh"))
        # effort_in_model_name is opt-in per profile (builder + reviewer), and LocalAdmission prints
        # the agy web-search note for both review-run and review-read agy profiles, never for an agy builder.
        which_all = _fake_which({"claude", "codex", "agy"})
        codex_max_builder = agents.resolve_builder("codex:gpt-5.1-codex-max", which=which_all)
        self.assertEqual(codex_max_builder.effort, "high")
        self.assertIs(codex_max_builder.effort_in_model_name, False)
        agy_builder = agents.resolve_builder("agy:gemini-4-neon-high", which=which_all)
        self.assertEqual(agy_builder.effort, "high")
        self.assertIs(agy_builder.effort_in_model_name, True)
        bare_agy_builder = agents.resolve_builder("agy", which=which_all)
        self.assertEqual((bare_agy_builder.model, bare_agy_builder.effort), ("gemini-4-neon-xhigh", "xhigh"))
        claude_rev, _ = agents.resolve_reviewer("claude", agy_builder, executable_review=True, which=which_all)
        from sortie_kit.models import LocalAdmission, RunConfig, Seat
        import io
        self.assertEqual(Seat("builder", "custom", "custom-max", "other", "builder", "/bin/x", ("{model}", "{prompt}")).effort, "not set")
        ro_admit = io.StringIO()
        LocalAdmission(stream=ro_admit).authorize(RunConfig(repo=Path("/work/r"), direction_path=Path("/work/d.md"), builder=builder, reviewer=ro_agy))
        self.assertIn("agy built-in web search runs outside the sandbox", ro_admit.getvalue())
        ab_admit = io.StringIO()
        LocalAdmission(stream=ab_admit).authorize(RunConfig(repo=Path("/work/r"), direction_path=Path("/work/d.md"), builder=agy_builder, reviewer=claude_rev))
        self.assertNotIn("agy built-in web search", ab_admit.getvalue())

        # Assert exact argv lists (single --settings, no extra loosening flags) for BOTH review modes of agy.
        agy_prof = agents.load_profile("agy")
        self.assertIs(agy_prof["effort_in_model_name"], True)
        for form_key in ("interactive_argv", "headless_argv", "review_argv", "review_run_argv"):
            if agy_prof.get(form_key):
                self.assertNotIn("--dangerously-skip-permissions", agy_prof[form_key], form_key)
        expected_ro_settings = (
            '{"agentMode":"","enableTerminalSandbox":true,"toolPermission":"request-review",'
            '"allowNonWorkspaceAccess":false,"permissions":{"allow":[],"ask":[],'
            '"deny":["read_url(*)","execute_url(*)","download_url(*)","mcp(*)","unsandboxed(*)","command(*)","write_file(*)"]}}'
        )
        expected_run_settings = (
            '{"agentMode":"accept-edits","enableTerminalSandbox":true,"toolPermission":"proceed-in-sandbox",'
            '"allowNonWorkspaceAccess":false,"permissions":{"allow":[],"ask":[],'
            '"deny":["read_url(*)","execute_url(*)","download_url(*)","mcp(*)","unsandboxed(*)"]}}'
        )
        self.assertEqual(
            agy_prof["review_argv"],
            ("--print", "{prompt}", "--sandbox", "--disable-slash-commands", "--settings", expected_ro_settings, "--output-format", "json", "--model", "{model}"),
        )
        self.assertEqual(
            agy_prof["review_run_argv"],
            ("--print", "{prompt}", "--sandbox", "--disable-slash-commands", "--settings", expected_run_settings, "--output-format", "json", "--model", "{model}"),
        )
        for key in ("review_argv", "review_run_argv"):
            args = agy_prof[key]
            self.assertEqual(args.count("--settings"), 1, key)
            settings = json.loads(args[args.index("--settings") + 1])
            self.assertNotIn("search_web(*)", settings["permissions"]["deny"], key)

        # Custom profile without review_run_argv still fails closed, and non-bool effort_in_model_name is refused.
        import tempfile
        scratch_dir = Path(__file__).resolve().parents[2] / ".scratch" / "tests"
        scratch_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=scratch_dir) as td:
            udir = Path(td)
            ro_only = {
                "version": 1, "name": "roonly", "executable": "roonly",
                "headless_argv": ["{model}", "{prompt}"],
                "review_argv": ["--model", "{model}", "{prompt}"],
                "models": {"ro-max": "other"}, "default_model": "ro-max",
                "review_model": "ro-max", "unlisted_family": None,
            }
            (udir / "roonly.json").write_text(json.dumps(ro_only), encoding="utf-8")
            with self.assertRaises(Refused) as ctx:
                agents.resolve_reviewer("roonly", builder, executable_review=True, which=_fake_which({"codex", "roonly"}), user_dir=udir)
            self.assertIn("review_run_argv", str(ctx.exception))
            ro_seat, _ = agents.resolve_reviewer("roonly", builder, executable_review=False, which=_fake_which({"codex", "roonly"}), user_dir=udir)
            self.assertEqual(ro_seat.mode, "review-read")
            self.assertEqual(ro_seat.effort, "not set")
            ro_bld = agents.resolve_builder("roonly:ro-max", which=_fake_which({"roonly"}), user_dir=udir)
            self.assertEqual(ro_bld.effort, "not set")
            for idx_b, bad_val in enumerate(("yes", 1, 0)):
                bname = f"badeimn{idx_b}"
                bad_eimn = {**ro_only, "name": bname, "effort_in_model_name": bad_val}
                (udir / f"{bname}.json").write_text(json.dumps(bad_eimn), encoding="utf-8")
                with self.assertRaises(Refused, msg=f"bad_val={bad_val!r}") as ctx_eimn:
                    agents.load_profile(bname, user_dir=udir)
                self.assertIn("effort_in_model_name", str(ctx_eimn.exception))

    def test_same_family_reviewer_refused_unless_allowed(self) -> None:
        which = _fake_which({"claude"})
        builder = agents.resolve_builder("claude:claude-sonnet-5-5", which=which)
        with self.assertRaises(Refused):
            agents.resolve_reviewer("claude:claude-sonnet-5-5", builder, which=which)
        reviewer, same = agents.resolve_reviewer(
            "claude:claude-sonnet-5-5", builder, allow_same_family=True, which=which
        )
        self.assertTrue(same)
        self.assertEqual(reviewer.mode, "review-run")

    def test_render_argv_substitutes_whole_placeholders_only(self) -> None:
        which = _fake_which({"codex"})
        seat = agents.resolve_builder("codex:gpt-6.1-sol", network=True, which=which)
        argv = agents.render_argv(seat, prompt="do work", cwd=Path("/tmp/repo"))
        self.assertEqual(argv[0], "/usr/local/bin/codex")
        self.assertIn("sandbox_workspace_write.network_access=true", argv)
        self.assertIn("do work", argv)
        self.assertIn("/tmp/repo", argv)
        # Read-only codex profile must pass --skip-git-repo-check for non-git scratch dirs.
        ro = agents.load_profile("codex")["review_argv"]
        self.assertIn("--skip-git-repo-check", ro)
        # All headless claude modes must isolate from global settings, MCP servers, and background tasks.
        def _flag_span(args: list[str], flag: str) -> list[str]:
            i = args.index(flag) + 1
            out: list[str] = []
            while i < len(args) and not args[i].startswith("--"):
                out.append(args[i])
                i += 1
            return out

        cl = agents.load_profile("claude")
        expected_modes = {"headless_argv": "dontAsk", "review_argv": "plan", "review_run_argv": "dontAsk"}
        expected_sandbox = {"enabled": True, "allowUnsandboxedCommands": False, "failIfUnavailable": True}
        for key, mode in expected_modes.items():
            args = cl[key]
            self.assertIn("--setting-sources=", args, key)
            self.assertIn("--strict-mcp-config", args, key)
            self.assertNotIn("--mcp-config", args, key)
            self.assertEqual(args[args.index("--permission-mode") + 1], mode, key)
            self.assertEqual(args[args.index("--permission-prompts") + 1], "none", key)
            settings = json.loads(args[args.index("--settings") + 1])
            self.assertEqual(settings["env"]["CLAUDE_CODE_DISABLE_BACKGROUND_TASKS"], "1", key)
            disallowed = set(_flag_span(args, "--disallowedTools"))
            allowed = set(_flag_span(args, "--tools")) | set(_flag_span(args, "--allowedTools"))
            for forbidden in ("Agent", "WebFetch", "WebSearch"):
                self.assertIn(forbidden, disallowed, (key, forbidden))
                self.assertNotIn(forbidden, allowed, (key, forbidden))
            if key == "headless_argv":
                self.assertEqual(settings["sandbox"], expected_sandbox)
                self.assertIs(settings["permissions"]["blockWritesOutsideWorkingDirectories"], True)
                self.assertEqual(args[args.index("--effort") + 1], "high")
            elif key == "review_argv":
                self.assertIs(settings["useAutoModeDuringPlan"], False)
                self.assertEqual(args[args.index("--effort") + 1], "high")
                for ro_forbidden in ("Bash", "Edit", "Write"):
                    self.assertIn(ro_forbidden, disallowed, ro_forbidden)
                    self.assertNotIn(ro_forbidden, allowed, ro_forbidden)
            elif key == "review_run_argv":
                self.assertEqual(settings["sandbox"], expected_sandbox)
                self.assertEqual(args[args.index("--effort") + 1], "high")
                for rr_forbidden in ("Edit", "Write"):
                    self.assertIn(rr_forbidden, disallowed, rr_forbidden)
                    self.assertNotIn(rr_forbidden, allowed, rr_forbidden)
        from importlib.resources import files as pkg_files
        from sortie_kit.models import extract_effort
        raw_cl = json.loads(pkg_files("sortie_kit").joinpath("data", "agents", "claude.json").read_text(encoding="utf-8"))
        self.assertNotIn("--effort", raw_cl["interactive_argv"])
        self.assertEqual(raw_cl["headless_argv"][raw_cl["headless_argv"].index("--effort") + 1], "high")
        for pname in agents.list_builtin_names():
            prof = agents.load_profile(pname)
            for bform in ("headless_argv", "headless_network_argv"):
                if prof.get(bform) is not None:
                    exp_b = "not set" if pname == "agy" else "high"
                    self.assertEqual(extract_effort(prof[bform]), exp_b, (pname, bform))
            if pname == "agy":
                for model_id in prof["models"]:
                    self.assertNotEqual(extract_effort(prof["headless_argv"], model_id), "not set", model_id)
            for rform in ("review_argv", "review_run_argv"):
                self.assertIsNotNone(prof.get(rform), (pname, rform))
                exp_eff = "high" if pname == "claude" else "medium"
                self.assertEqual(extract_effort(prof[rform], prof["review_model"]), exp_eff, (pname, rform))
        # Model-suffix effort fallback: used only when no CLI flag is set; plain names stay 'not set'.
        self.assertEqual(extract_effort(("--model", "{model}"), "gemini-4-neon-xhigh"), "xhigh")
        self.assertEqual(extract_effort(("--model", "{model}"), "gemini-4-neon-medium"), "medium")
        self.assertEqual(extract_effort(("--model", "{model}"), "custom-model-v2"), "not set")
        self.assertEqual(extract_effort(("--effort", "xhigh", "--model", "{model}"), "gemini-4-neon-medium"), "xhigh")
        self.assertEqual(extract_effort(("-c", "model_reasoning_effort=xhigh"), "gpt-6.1-sol"), "xhigh")


class ReviewContractTests(unittest.TestCase):
    def _wrap(self, obj: dict, nonce: str = "1234abcd") -> tuple[str, str, str]:
        begin, end = review.make_markers(nonce)
        return f"Notes here.\n{begin}\n{json.dumps(obj)}\n{end}\n", begin, end

    def _valid_obj(self, **overrides) -> dict:
        base = {
            "schema": REVIEW_SCHEMA,
            "verdict": "ACCEPT",
            "target": {"kind": "commit", "commit": COMMIT},
            "requirements": [{"asked": "fix bug", "status": "met", "where": "app.py:12"}],
            "findings": [],
            "prior": [],
            "runs": [{"command": "python3 -m unittest", "ran": True, "exit_code": 0, "summary": "5 OK", "why": ""}],
            "examined": ["change.patch", "candidate/app.py"],
            "not_examined": [],
        }
        base.update(overrides)
        return base

    def test_prompt_includes_calibrated_severity_guidance_and_mode_rules(self) -> None:
        prompt = review.render_review_prompt(
            commit=COMMIT, nonce="deadbeef", executable=True, throwaway_repos=True, review_limit_seconds=600,
        )
        self.assertIn("Contract and impact first", prompt)
        self.assertIn("explicitly requested deliverable", prompt)
        self.assertIn("incidental procedural reminders", prompt)
        self.assertIn("live branch", prompt)
        self.assertIn("commit list from base to candidate with builder-written subjects", prompt)
        self.assertIn("candidate/", prompt)
        self.assertIn("10m 0s", prompt)
        self.assertIn("Keep short fields", prompt)
        self.assertIn("500 characters", prompt)
        self.assertIn("2000 characters", prompt)
        self.assertIn("===BEGIN-SORTIE-REVIEW-deadbeef===", prompt)
        # Ensure template has no fenced ```json block inside markers.
        between = prompt.split("===BEGIN-SORTIE-REVIEW-deadbeef===")[1].split("===END-SORTIE-REVIEW-deadbeef===")[0]
        self.assertNotIn("```", between)
        self.assertIn("verdict MUST be `BLOCKED`", prompt)
        self.assertIn("permission denied, missing executable, sandbox block, or exit 126/127", prompt)
        self.assertIn("record at least one attempt", prompt)
        self.assertIn("do not commit to the live repository", prompt)
        self.assertIn("Every command runs inside the sandbox; never ask to run one outside it or with elevated permissions.", prompt)
        self.assertIn("record it under `runs` with `ran: false` and the error in `why`,", prompt)
        self.assertIn("When a requirement depended on a blocked command, judging it by reading alone is `not_checked`, never `met`.", prompt)
        self.assertIn("repos/r1", prompt)
        self.assertIn("repos/r3", prompt)
        self.assertIn("yours to commit in", prompt)
        self.assertIn("git worktree add` works after a first commit", prompt)
        self.assertIn("can be cited for requirements about the builder's commits and tree", prompt)
        self.assertIn("without running Git", prompt)
        self.assertIn("run it in `repos/`; judging that by reading alone is `not_checked`", prompt)
        no_repo_prompt = review.render_review_prompt(
            commit=COMMIT, nonce="deadbeef", executable=True, review_limit_seconds=600, throwaway_repos=False,
        )
        self.assertNotIn("repos/r1", no_repo_prompt)
        self.assertIn("No throwaway Git repository is available", no_repo_prompt)
        self.assertIn("can be cited for requirements about the builder's commits and tree", no_repo_prompt)
        self.assertIn("without running Git", no_repo_prompt)
        self.assertIn("mark that requirement `not_checked`", no_repo_prompt)
        ro_prompt = review.render_review_prompt(
            commit=COMMIT, nonce="deadbeef", executable=False, throwaway_repos=False, review_limit_seconds=600,
        )
        self.assertIn("do not use the network", ro_prompt)
        self.assertNotIn("elevated permissions", ro_prompt)
        self.assertNotIn("BLOCKED", ro_prompt)
        self.assertNotIn("UNVERIFIED", ro_prompt)
        self.assertNotIn("repos/r1", ro_prompt)
        self.assertNotIn("No throwaway Git repository is available", ro_prompt)
        self.assertNotIn("yours to commit in", ro_prompt)
        self.assertNotIn("can be cited for requirements about the builder's commits and tree", ro_prompt)
        self.assertNotIn("without running Git", ro_prompt)
        self.assertNotIn("git worktree add", ro_prompt)
        self.assertNotIn("git init", ro_prompt)
        rule_f = (
            "3. In `change.patch`, find every edit or deletion of a test or an expected-output file "
            "that existed before this change. Such a file states what the repository meant before the task. "
            "Unless the brief explicitly asks for that behaviour to change, treat the edit as a defect in the code, "
            "not a correction of the file: report it as a `major` finding whose fix is to restore the file "
            "and make the code satisfy it. Where the brief can be read two ways, the unedited files decide."
        )
        self.assertIn(rule_f, prompt)
        self.assertIn(rule_f, no_repo_prompt)
        self.assertIn(rule_f, ro_prompt)
        # Pin exact sequential step order 1..6 in How to Review (Rule F = 3, verify = 4, then 5, 6).
        import re
        step5 = (
            "5. For each proposed mandatory edit, identify the relevant requirement or established regression contract, "
            "the source of the expectation and the exact file and line. Put the input, expected and observed results "
            "and a short, self-contained way to repeat the check in `evidence`. Show why the proposed change would fix "
            "the failure while preserving the nearby case. Fit the complete check in the 2,000-character evidence "
            "field, including how to invoke it without your scratch files. For a build break or missing deliverable, "
            "show the exact command or before-and-after evidence that establishes the loss. Retain "
            "other material observations as advice. Never promote an unresolved interpretation to a mandatory edit. "
            "When no defect is demonstrated, apply the verdict rules below. For each independent defect, give one "
            "complete, single-line check in the finding. Include its working directory, setup, input and assertion. It "
            "must fail for the reported reason on this version and exit zero when that behavior is corrected. For "
            "expected exceptions, call the function inside the assertion. Report observed output separately. Avoid "
            "scratch dependencies, heredocs, newlines, tabs and repeated spaces. Reuse the setup for nearby controls "
            "when possible. Once you have established the defect and its boundary, stop expanding the sweep unless a "
            "material question remains."
        )
        for p_text, verify_prefix in (
            (prompt, "4. Run the project's test suite"),
            (no_repo_prompt, "4. Run the project's test suite"),
            (ro_prompt, "4. Inspect the patch, source, and tests carefully"),
        ):
            how = p_text.split("## How to Review\n", 1)[1].split("\n## ", 1)[0].splitlines()
            self.assertEqual([line.split(" ", 1)[0] for line in how], ["1.", "2.", "3.", "4.", "5.", "6."])
            self.assertEqual(how[4], step5)
            self.assertNotIn("lost test coverage", p_text)
            self.assertIn("dropping or altering user-visible behavior preserved by the original code", p_text)
            self.assertIn("cookies, flash/error messages, or persisted state) unless explicitly requested by `brief.md`", p_text)
            self.assertIn("Optional extra tests, speculative edge cases outside normal contract scope", p_text)
            self.assertIn("Style or personal preference is not a finding.", p_text)
            self.assertTrue(how[2].startswith(rule_f), how[2])
            self.assertIn("requirement conflict", how[2])
            self.assertTrue(how[3].startswith(verify_prefix), how[3])
            self.assertIsNone(re.search(r"\$\{?[A-Z_]+", p_text))
        prot_prompt = review.render_review_prompt(
            commit=COMMIT, nonce="deadbeef", executable=True, review_limit_seconds=600,
            throwaway_repos=True, protected_behaviors=("keep legacy format",),
        )
        self.assertIn("keep legacy format", prot_prompt)
        self.assertIn(step5, prot_prompt)
        self.assertIsNone(re.search(r"\$\{?[A-Z_]+", prot_prompt))
        # throwaway_repos is required (keyword-only, no default).
        with self.assertRaises(TypeError):
            review.render_review_prompt(commit=COMMIT, nonce="deadbeef", executable=True)  # type: ignore[call-arg]
        # Rule R + scope freeze: verbatim in repair-round prompts (both modes) between prior JSON and Output Format; absent at round 0.
        rule_r = (
            "A prior finding is resolved when the discrepancy it cited no longer occurs. "
            "Re-run its own evidence: the command, fixture or input it named. "
            "If that now passes, mark it `resolved: true`, even when a related case still fails. "
            "A prior finding stays unresolved only when its own cited evidence still fails, or when "
            "the repair hid the symptom without fixing the behaviour (for example by editing the test "
            "or special-casing the cited input).\n"
            "Scope freeze on repair rounds: inspect `evidence/repair.patch` (diff since the prior reviewed commit, capped at 8 MiB). "
            "Keep the loop running (`blocker` or `major` -> `CHANGES`) ONLY for an unresolved prior blocking finding or a regression introduced by the repair itself. "
            "Any newly noticed pre-existing issue that already existed before the repair must be filed as `minor` (noting it as pre-existing) and must NOT mark a requirement `not_met` (use `disclosed` if surfacing in the report header)."
        )
        self.assertNotIn(rule_r, prompt)
        self.assertNotIn(rule_r, ro_prompt)
        # Gate 103 m1: round 0 passes prior_findings=[] (not just None); Rule R and Prior section must stay absent.
        for is_exec in (True, False):
            empty_prior_prompt = review.render_review_prompt(
                commit=COMMIT, nonce="deadbeef", executable=is_exec,
                throwaway_repos=is_exec, prior_findings=[], review_limit_seconds=600,
            )
            self.assertNotIn(rule_r, empty_prior_prompt)
            self.assertNotIn("## Prior Findings to Verify", empty_prior_prompt)
        prior_one = [{"id": "F1", "severity": "major", "claim": "bad", "evidence": "cmd failed"}]
        for is_exec in (True, False):
            rep_prompt = review.render_review_prompt(
                commit=COMMIT, nonce="deadbeef", executable=is_exec,
                throwaway_repos=is_exec, prior_findings=prior_one, review_limit_seconds=600,
            )
            self.assertIn(f"```\n\n{rule_r}\n\n## Output Format", rep_prompt)
        # Optional test_cmd: verbatim at end of Files Present Here in executable mode; absent when omitted or read-only.
        runs_line = "- `runs/` and `tmp/`: empty directories for your own temporary files if running commands."
        self.assertNotIn("The project's tests run from candidate/ with:", prompt)
        self.assertIn(f"{runs_line}\n\n## How to Review", prompt)
        cmd = "PYTHONPATH=lib:test .venv/bin/pytest -q -k 'not slow'"
        tc_prompt = review.render_review_prompt(
            commit=COMMIT, nonce="deadbeef", executable=True, throwaway_repos=True,
            review_limit_seconds=600, test_cmd=cmd,
        )
        self.assertIn(f"{runs_line}\n- The project's tests run from candidate/ with: {cmd}\n\n## How to Review", tc_prompt)
        trailing_ws_cmd = r"pytest tests/my\ "
        tws_prompt = review.render_review_prompt(
            commit=COMMIT, nonce="deadbeef", executable=True, throwaway_repos=True,
            review_limit_seconds=600, test_cmd=trailing_ws_cmd,
        )
        self.assertIn(f"{runs_line}\n- The project's tests run from candidate/ with: {trailing_ws_cmd}\n\n## How to Review", tws_prompt)
        blank_tc_prompt = review.render_review_prompt(
            commit=COMMIT, nonce="deadbeef", executable=True, throwaway_repos=True,
            review_limit_seconds=600, test_cmd="   ",
        )
        self.assertNotIn("The project's tests run from candidate/ with:", blank_tc_prompt)
        ro_tc_prompt = review.render_review_prompt(
            commit=COMMIT, nonce="deadbeef", executable=False, throwaway_repos=False,
            review_limit_seconds=600, test_cmd=cmd,
        )
        self.assertNotIn("The project's tests run from candidate/ with:", ro_tc_prompt)
        for is_exec in (True, False):
            cli_p = review.render_reviewer_cli_prompt("/work/stage", executable=is_exec)
            self.assertIn("do not load external skills, slash commands, or files outside this directory", cli_p)
        self.assertIn(f"{runs_line}\n\n## How to Review", ro_tc_prompt)
        two_space_cmd = "pytest 'a  b.py'"
        ts_prompt = review.render_review_prompt(
            commit=COMMIT, nonce="deadbeef", executable=True, throwaway_repos=True,
            review_limit_seconds=600, test_cmd=two_space_cmd,
        )
        self.assertIn(f"{runs_line}\n- The project's tests run from candidate/ with: {two_space_cmd}\n\n## How to Review", ts_prompt)
        self.assertIsNone(validate_test_cmd(""))
        empty_tc_prompt = review.render_review_prompt(
            commit=COMMIT, nonce="deadbeef", executable=True, throwaway_repos=True,
            review_limit_seconds=600, test_cmd="",
        )
        self.assertNotIn("The project's tests run from candidate/ with:", empty_tc_prompt)
        non_ascii_cmd = "pytest -q tests/café"
        self.assertEqual(validate_test_cmd(non_ascii_cmd), non_ascii_cmd)
        non_ascii_prompt = review.render_review_prompt(
            commit=COMMIT, nonce="deadbeef", executable=True, throwaway_repos=True,
            review_limit_seconds=600, test_cmd=non_ascii_cmd,
        )
        self.assertIn(f"{runs_line}\n- The project's tests run from candidate/ with: {non_ascii_cmd}\n\n## How to Review", non_ascii_prompt)
        # Decomposed combining mark (U+0301, not in mask.UNSEEN) is accepted and left unchanged by mask_line.
        combining_cmd = "pytest -q tests/cafe\u0301"
        self.assertEqual(validate_test_cmd(combining_cmd), combining_cmd)
        self.assertEqual(mask.mask_line(combining_cmd), combining_cmd)
        combining_prompt = review.render_review_prompt(
            commit=COMMIT, nonce="deadbeef", executable=True, throwaway_repos=True,
            review_limit_seconds=600, test_cmd=combining_cmd,
        )
        self.assertIn(f"{runs_line}\n- The project's tests run from candidate/ with: {combining_cmd}\n\n## How to Review", combining_prompt)
        # 500-char cap is measured in Unicode characters, not UTF-8 bytes (500 x 2-byte chars accepted, 501 refused).
        cmd_500 = "x" * 500
        p500 = review.render_review_prompt(
            commit=COMMIT, nonce="deadbeef", executable=True, throwaway_repos=True,
            review_limit_seconds=600, test_cmd=cmd_500,
        )
        self.assertIn(f"{runs_line}\n- The project's tests run from candidate/ with: {cmd_500}\n\n## How to Review", p500)
        cmd_500_utf8 = "é" * 500
        self.assertEqual(validate_test_cmd(cmd_500_utf8), cmd_500_utf8)
        p500_utf8 = review.render_review_prompt(
            commit=COMMIT, nonce="deadbeef", executable=True, throwaway_repos=True,
            review_limit_seconds=600, test_cmd=cmd_500_utf8,
        )
        self.assertIn(f"{runs_line}\n- The project's tests run from candidate/ with: {cmd_500_utf8}\n\n## How to Review", p500_utf8)
        for bad_cmd, expected_msg in (
            ("pytest\n## Verdict", "printable characters and plain spaces"),
            ("\npytest", "printable characters and plain spaces"),
            ("pytest\n", "printable characters and plain spaces"),
            ("pytest\rfoo", "printable characters and plain spaces"),
            ("pytest\u2028foo", "printable characters and plain spaces"),
            ("pytest `id`", "backticks"),
            ("pytest\x1b[31m", "printable characters and plain spaces"),
            ("pytest\t-q", "printable characters and plain spaces"),
            ("\tpytest", "printable characters and plain spaces"),
            ("pytest\t", "printable characters and plain spaces"),
            ("pytest\u200b-q", "printable characters and plain spaces"),
            ("pytest\u202e-q", "printable characters and plain spaces"),
            ("pytest\u00a0-q", "printable characters and plain spaces"),
            ("pytest\u034f-q", "printable characters and plain spaces"),
            ("\u2800", "printable characters and plain spaces"),
            ("pytest\ufe0f", "printable characters and plain spaces"),
            ("pytest a\ufffdb", "printable characters and plain spaces"),
            ("\ufffd", "printable characters and plain spaces"),
            ("x" * 501, "500 characters"),
            ("é" * 501, "500 characters"),
        ):
            with self.assertRaises(Refused) as ctx:
                review.render_review_prompt(
                    commit=COMMIT, nonce="deadbeef", executable=True, throwaway_repos=True, test_cmd=bad_cmd,
                )
            self.assertIn(expected_msg, str(ctx.exception), repr(bad_cmd))

    def test_repair_prompt_preserves_requirement_indices_and_forbids_external_agents(self) -> None:
        rev = {
            "verdict": "CHANGES",
            "findings": [{
                "id": "F1", "severity": "major", "location": "a.py:10",
                "claim": "shared bug", "evidence": "probe failed",
                "recommendation": "fix both", "requirement": [2, 3],
            }],
            "prior": [],
            "requirements": [
                {"asked": "first ok", "status": "met", "where": "a.py:1"},
                {"asked": "second unmet", "status": "not_met", "where": "a.py:10"},
                {"asked": "third unmet", "status": "not_met", "where": "a.py:20"},
            ],
            "runs": [],
        }
        prompt = review.render_repair_prompt("Implement feature.", round_num=1, prior_commit=COMMIT, review_record=rev)
        self.assertIn("Do not contact external agents, external review services, or MCP tools", prompt)
        block = prompt.split("```json\n", 1)[1].split("\n```", 1)[0]
        payload = json.loads(block)
        self.assertEqual([r["index"] for r in payload["unmet_requirements"]], [2, 3])
        self.assertEqual([r["asked"] for r in payload["unmet_requirements"]], ["second unmet", "third unmet"])

    def test_parse_review_masks_command_summary_and_why_for_unmade_run(self) -> None:
        # Regression: secrets in command, summary, AND why ("could not run") must be masked.
        secret_cmd = "pytest --password hunter2secret --api-key sk-projA1b2C3d4E5f6G7h8"
        secret_why = "failed auth with Authorization: Bearer A1b2C3d4E5f6G7h8J9k0"
        secret_sum = "stderr showed api_key=A1b2C3d4E5f6G7h8J9k0"
        obj = self._valid_obj(
            runs=[
                {"command": "python3 -m unittest", "ran": True, "exit_code": 0, "summary": "ok", "why": ""},
                {"command": secret_cmd, "ran": False, "exit_code": None, "summary": secret_sum, "why": secret_why},
            ]
        )
        text, begin, end = self._wrap(obj)
        parsed = review.parse_review(text, begin_marker=begin, end_marker=end, expected_commit=COMMIT)
        run = parsed["runs"][1]
        for leaked in ("hunter2secret", "sk-proj", "A1b2C3d4E5f6G7h8"):
            self.assertNotIn(leaked, run["command"])
            self.assertNotIn(leaked, run["summary"])
            self.assertNotIn(leaked, run["why"])
        self.assertIn(mask.LEFT_OUT, run["why"])

    def test_unverified_accept_and_invalid_run_exit_code_refused(self) -> None:
        # All not_checked -> refused for ACCEPT
        t1, b1, e1 = self._wrap(self._valid_obj(
            requirements=[{"asked": "x", "status": "not_checked", "where": ""}],
        ))
        with self.assertRaises(Refused):
            review.parse_review(t1, begin_marker=b1, end_marker=e1, expected_commit=COMMIT, executable=True)

        # Executable mode with runs=[] -> refused for ACCEPT (allowed in read-only mode)
        t2, b2, e2 = self._wrap(self._valid_obj(runs=[]))
        with self.assertRaises(Refused):
            review.parse_review(t2, begin_marker=b2, end_marker=e2, expected_commit=COMMIT, executable=True)
        ok_ro = review.parse_review(t2, begin_marker=b2, end_marker=e2, expected_commit=COMMIT, executable=False)
        self.assertEqual(ok_ro["verdict"], "ACCEPT")

        # Executable mode with failure-only run (ran=True, exit_code=1) -> refused for ACCEPT
        t2b, b2b, e2b = self._wrap(self._valid_obj(
            runs=[{"command": "pytest", "ran": True, "exit_code": 1, "summary": "failed", "why": ""}]
        ))
        with self.assertRaises(Refused):
            review.parse_review(t2b, begin_marker=b2b, end_marker=e2b, expected_commit=COMMIT, executable=True)

        # ran=False with non-null exit_code -> refused
        t3, b3, e3 = self._wrap(self._valid_obj(
            runs=[{"command": "pytest", "ran": False, "exit_code": 0, "summary": "", "why": "blocked"}]
        ))
        with self.assertRaises(Refused):
            review.parse_review(t3, begin_marker=b3, end_marker=e3, expected_commit=COMMIT, executable=False)

        # ran=True omitting "why" normalizes to ""; ran=False still requires non-empty "why", and bad keys/types stay refused.
        t_no_why, b_nw, e_nw = self._wrap(self._valid_obj(
            runs=[
                {"command": "pytest", "ran": True, "exit_code": 0, "summary": "12 passed"},
                {"command": "net_test", "ran": False, "exit_code": None, "summary": "", "why": "sandbox blocked"},
            ]
        ))
        parsed_nw = review.parse_review(t_no_why, begin_marker=b_nw, end_marker=e_nw, expected_commit=COMMIT, executable=True)
        self.assertEqual(parsed_nw["verdict"], "ACCEPT")
        self.assertEqual(parsed_nw["runs"][0]["why"], "")
        self.assertEqual(parsed_nw["runs"][1]["why"], "sandbox blocked")

        for bad_run, expected_msg in (
            ({"command": "pytest", "ran": False, "exit_code": None, "summary": ""}, "invalid run entry"),
            ({"command": "pytest", "ran": False, "exit_code": None, "summary": "", "why": ""}, "cannot be empty"),
            ({"command": "pytest", "ran": True, "exit_code": 0, "summary": "ok", "why": None}, "must be a string"),
            ({"command": "pytest", "ran": True, "exit_code": 0, "summary": "ok", "why": 123}, "must be a string"),
            ({"command": "pytest", "ran": True, "exit_code": 0, "summary": "ok", "extra": 1}, "invalid run entry"),
            ({"command": "pytest", "ran": True, "exit_code": 0}, "invalid run entry"),
            ({"command": "pytest", "ran": 1, "exit_code": 0, "summary": "ok"}, "run.ran must be boolean"),
        ):
            t_br, b_br, e_br = self._wrap(self._valid_obj(runs=[bad_run]))
            with self.assertRaises(Refused, msg=repr(bad_run)) as ctx_br:
                review.parse_review(t_br, begin_marker=b_br, end_marker=e_br, expected_commit=COMMIT, executable=False)
            self.assertIn(expected_msg, str(ctx_br.exception), repr(bad_run))

        # not_met requirement without any finding -> refused
        t4, b4, e4 = self._wrap(self._valid_obj(
            verdict="CHANGES",
            requirements=[{"asked": "x", "status": "not_met", "where": "a.py:1"}],
            findings=[],
        ))
        with self.assertRaises(Refused):
            review.parse_review(t4, begin_marker=b4, end_marker=e4, expected_commit=COMMIT)

        # One root-cause blocking finding covering [1, 2] passes; unrelated uncovered not_met [3] still fails!
        f_shared = {
            "id": "F1", "severity": "major", "location": "a.py:10",
            "claim": "shared wait-advice bug", "evidence": "probe failed",
            "recommendation": "compute remaining cooldown", "requirement": [1, 2],
        }
        t5, b5, e5 = self._wrap(self._valid_obj(
            verdict="CHANGES",
            requirements=[
                {"asked": "consistent exhaustion messages", "status": "not_met", "where": "a.py:10"},
                {"asked": "never report 0s retry", "status": "not_met", "where": "a.py:10"},
            ],
            findings=[f_shared],
        ))
        parsed_shared = review.parse_review(t5, begin_marker=b5, end_marker=e5, expected_commit=COMMIT)
        self.assertEqual(parsed_shared["verdict"], "CHANGES")
        self.assertEqual(parsed_shared["findings"][0]["requirement"], [1, 2])

        # Unrelated unmet requirement [3] NOT covered by F1([1, 2]) must fail validation.
        t6, b6, e6 = self._wrap(self._valid_obj(
            verdict="CHANGES",
            requirements=[
                {"asked": "consistent exhaustion messages", "status": "not_met", "where": "a.py:10"},
                {"asked": "never report 0s retry", "status": "not_met", "where": "a.py:10"},
                {"asked": "unrelated unmet req", "status": "not_met", "where": "b.py:5"},
            ],
            findings=[f_shared],
        ))
        with self.assertRaises(Refused) as ctx_uncov:
            review.parse_review(t6, begin_marker=b6, end_marker=e6, expected_commit=COMMIT)
        self.assertIn("[3]", str(ctx_uncov.exception))

        # Scalar int requirement is preserved as exact int (not wrapped into a list).
        t_scalar, b_scalar, e_scalar = self._wrap(self._valid_obj(
            verdict="CHANGES",
            requirements=[{"asked": "single req", "status": "not_met", "where": "a.py:1"}],
            findings=[{**f_shared, "requirement": 1}],
        ))
        parsed_scalar = review.parse_review(t_scalar, begin_marker=b_scalar, end_marker=e_scalar, expected_commit=COMMIT)
        self.assertIs(type(parsed_scalar["findings"][0]["requirement"]), int)
        self.assertEqual(parsed_scalar["findings"][0]["requirement"], 1)

        # Invalid scalar/list forms (True, [], duplicates, [True], out-of-range, blocking ref to not_checked) fail.
        for bad_req in (True, [], [1, 1], [True], [1, 99], 3, [1, 3]):
            reqs_chk = [
                {"asked": "unmet", "status": "not_met", "where": "a.py:1"},
                {"asked": "already met", "status": "met", "where": "a.py:2"},
                {"asked": "unchecked", "status": "not_checked", "where": "a.py:3"},
            ]
            tb, bb, eb = self._wrap(self._valid_obj(
                verdict="CHANGES",
                requirements=reqs_chk,
                findings=[{**f_shared, "requirement": bad_req}],
            ))
            with self.assertRaises(Refused, msg=f"bad_req={bad_req!r}"):
                review.parse_review(tb, begin_marker=bb, end_marker=eb, expected_commit=COMMIT)

        # Blocking finding referencing a disclosed requirement stays legal and leaves status disclosed.
        t_disc, b_disc, e_disc = self._wrap(self._valid_obj(
            verdict="CHANGES",
            requirements=[{"asked": "disclosed req", "status": "disclosed", "where": "a.py:4"}],
            findings=[{**f_shared, "requirement": 1}],
        ))
        parsed_disc = review.parse_review(t_disc, begin_marker=b_disc, end_marker=e_disc, expected_commit=COMMIT)
        self.assertEqual(parsed_disc["verdict"], "CHANGES")
        self.assertEqual(parsed_disc["requirements"][0]["status"], "disclosed")
        self.assertNotIn("status_by_host", parsed_disc["requirements"][0])

    def test_blocking_finding_flips_met_requirement_with_host_mark_and_report_note(self) -> None:
        from sortie_kit import report as report_mod

        f_major = {
            "id": "F2", "severity": "major", "location": "app.py:12",
            "claim": "misses edge case", "evidence": "test failed",
            "recommendation": "handle edge case", "requirement": 1,
        }
        # CHANGES with a major finding pointing at a requirement marked met flips it to not_met + status_by_host.
        t_flip, b_flip, e_flip = self._wrap(self._valid_obj(
            verdict="CHANGES",
            requirements=[
                {"asked": "fix bug", "status": "met", "where": "app.py:12"},
                {"asked": "keep api", "status": "met", "where": "app.py:20"},
            ],
            findings=[f_major],
        ))
        parsed = review.parse_review(t_flip, begin_marker=b_flip, end_marker=e_flip, expected_commit=COMMIT)
        self.assertEqual(parsed["verdict"], "CHANGES")
        self.assertEqual(parsed["requirements"][0]["status"], "not_met")
        self.assertIs(parsed["requirements"][0].get("status_by_host"), True)
        self.assertEqual(parsed["requirements"][1]["status"], "met")
        self.assertNotIn("status_by_host", parsed["requirements"][1])

        # Repair prompt includes the flipped requirement with its 1-based index.
        repair = review.render_repair_prompt("Fix bug.", round_num=1, prior_commit=COMMIT, review_record=parsed)
        repair_payload = json.loads(repair.split("```json\n", 1)[1].split("\n```", 1)[0])
        self.assertEqual(len(repair_payload["unmet_requirements"]), 1)
        self.assertEqual(repair_payload["unmet_requirements"][0]["index"], 1)
        self.assertIs(repair_payload["unmet_requirements"][0].get("status_by_host"), True)

        # Report Markdown appends the host-flip note where the not_met requirement is listed.
        rep = {
            "run_id": "r1", "repo": "/repo", "stop_reason": "max_repairs_exhausted",
            "rounds_completed": 1, "repair_rounds": 0, "accepted": False,
            "base_head": "0" * 40, "final_commit": COMMIT,
            "total_elapsed_seconds": 1.0, "total_builder_seconds": 0.5, "total_review_seconds": 0.5,
            "builder": {"agent": "codex", "model": "m", "family": "gpt"},
            "reviewer": {"agent": "claude", "model": "m", "family": "claude", "mode": "review-run"},
            "rounds": [{
                "round": 0, "commit": COMMIT, "builder_exit": 0, "builder_timed_out": False,
                "builder_seconds": 0.5, "review": {**parsed, "valid": True, "elapsed_seconds": 0.5},
            }],
        }
        md = report_mod.render_report_md(rep)
        self.assertIn("#1 fix bug (app.py:12) (marked met by the reviewer; a blocking finding names it)", md)

        # ACCEPT with a major finding on a met requirement is still refused.
        t_acc, b_acc, e_acc = self._wrap(self._valid_obj(
            verdict="ACCEPT",
            requirements=[{"asked": "fix bug", "status": "met", "where": "app.py:12"}],
            findings=[f_major],
        ))
        with self.assertRaises(Refused):
            review.parse_review(t_acc, begin_marker=b_acc, end_marker=e_acc, expected_commit=COMMIT)

    def test_accept_allows_minor_finding_referencing_met_requirement(self) -> None:
        minor = {
            "id": "F1", "severity": "minor", "location": "app.py:12",
            "claim": "exotic input rejected", "evidence": "Fraction raises ValueError",
            "recommendation": "document accepted types", "requirement": 1,
        }
        obj = self._valid_obj(verdict="ACCEPT", findings=[minor])
        text, begin, end = self._wrap(obj)
        parsed = review.parse_review(text, begin_marker=begin, end_marker=end, expected_commit=COMMIT)
        self.assertEqual(parsed["verdict"], "ACCEPT")
        self.assertEqual(len(parsed["findings"]), 1)

    def test_accept_forbidden_with_major_or_not_met_or_unresolved_prior(self) -> None:
        obj1 = self._valid_obj(
            verdict="ACCEPT",
            requirements=[{"asked": "fix bug", "status": "not_met", "where": "app.py:12"}],
        )
        text, begin, end = self._wrap(obj1)
        with self.assertRaises(Refused):
            review.parse_review(text, begin_marker=begin, end_marker=end, expected_commit=COMMIT)

        prior = [{"id": "F1", "severity": "major", "claim": "broken"}]
        obj2 = self._valid_obj(
            verdict="ACCEPT",
            prior=[{"id": "F1", "resolved": False, "reason": "still fails"}],
        )
        text2, b2, e2 = self._wrap(obj2)
        with self.assertRaises(Refused):
            review.parse_review(text2, begin_marker=b2, end_marker=e2, expected_commit=COMMIT, prior_findings=prior)

    def test_wrong_commit_or_missing_prior_answer_refused(self) -> None:
        obj = self._valid_obj(target={"kind": "commit", "commit": "b" * 40})
        text, begin, end = self._wrap(obj)
        with self.assertRaises(Refused):
            review.parse_review(text, begin_marker=begin, end_marker=end, expected_commit=COMMIT)

        prior = [{"id": "F1", "severity": "major", "claim": "broken"}]
        obj2 = self._valid_obj(prior=[])
        text2, b2, e2 = self._wrap(obj2)
        with self.assertRaises(Refused):
            review.parse_review(text2, begin_marker=b2, end_marker=e2, expected_commit=COMMIT, prior_findings=prior)

    def test_changes_requires_blocking_finding_and_rejects_secret_id_and_deep_json(self) -> None:
        # CHANGES with all requirements met and zero blocking findings is refused.
        text, begin, end = self._wrap(self._valid_obj(verdict="CHANGES", findings=[]))
        with self.assertRaises(Refused):
            review.parse_review(text, begin_marker=begin, end_marker=end, expected_commit=COMMIT)

        # Secret-shaped finding ID is refused.
        bad_f = {
            "id": "sk-projA1b2C3d4E5f6G7h8", "severity": "major", "location": "a.py:1",
            "claim": "x", "evidence": "y", "recommendation": "z", "requirement": None,
        }
        t2, b2, e2 = self._wrap(self._valid_obj(verdict="CHANGES", findings=[bad_f]))
        with self.assertRaises(Refused):
            review.parse_review(t2, begin_marker=b2, end_marker=e2, expected_commit=COMMIT)

        # Deeply nested JSON raises Refused, never uncaught RecursionError.
        begin3, end3 = review.make_markers("deep0001")
        deep = f"{begin3}\n" + "[" * 2000 + "]" * 2000 + f"\n{end3}\n"
        with self.assertRaises(Refused):
            review.parse_review(deep, begin_marker=begin3, end_marker=end3, expected_commit=COMMIT)

    def test_blocked_verdict_contract(self) -> None:
        base_blk = self._valid_obj(
            verdict="BLOCKED",
            requirements=[{"asked": "passes tests", "status": "not_checked", "where": ""}],
            findings=[],
            runs=[
                {"command": "swift test", "ran": False, "exit_code": None, "summary": "", "why": "sandbox blocked swiftpm"},
                {"command": "swift build", "ran": False, "exit_code": None, "summary": "", "why": "sandbox blocked swiftpm"},
            ],
        )
        t_ok, b_ok, e_ok = self._wrap(base_blk)
        parsed = review.parse_review(t_ok, begin_marker=b_ok, end_marker=e_ok, expected_commit=COMMIT, executable=True)
        self.assertEqual(parsed["verdict"], "BLOCKED")
        self.assertEqual(len(parsed["runs"]), 2)

        # Refused in read-only mode.
        with self.assertRaises(Refused) as ctx_ro:
            review.parse_review(t_ok, begin_marker=b_ok, end_marker=e_ok, expected_commit=COMMIT, executable=False)
        self.assertIn("executable", str(ctx_ro.exception))

        # Refused when runs is empty (must record at least one blocked attempt).
        t_empty, b_empty, e_empty = self._wrap({**base_blk, "runs": []})
        with self.assertRaises(Refused) as ctx_empty:
            review.parse_review(t_empty, begin_marker=b_empty, end_marker=e_empty, expected_commit=COMMIT, executable=True)
        self.assertIn("blocked or failed-to-start run", str(ctx_empty.exception))

        # Five recorded ran=false attempts still parse cleanly.
        five_runs = [
            {"command": f"swift test --filter t{i}", "ran": False, "exit_code": None, "summary": "", "why": f"blocked {i}"}
            for i in range(5)
        ]
        t_five, b_five, e_five = self._wrap({**base_blk, "runs": five_runs})
        self.assertEqual(len(review.parse_review(t_five, begin_marker=b_five, end_marker=e_five, expected_commit=COMMIT, executable=True)["runs"]), 5)

        # Refused when no blocked/126/127 run is recorded, or when a command ran and passed AND a requirement is met.
        t_ran, b_ran, e_ran = self._wrap({
            **base_blk,
            "runs": [{"command": "pytest", "ran": True, "exit_code": 1, "summary": "failed", "why": ""}],
        })
        with self.assertRaises(Refused) as ctx_ran:
            review.parse_review(t_ran, begin_marker=b_ran, end_marker=e_ran, expected_commit=COMMIT, executable=True)
        self.assertIn("blocked or failed-to-start run", str(ctx_ran.exception))

        mixed_runs = [
            {"command": "swift build", "ran": True, "exit_code": 0, "summary": "built", "why": ""},
            {"command": "swift test", "ran": False, "exit_code": None, "summary": "", "why": "sandbox blocked"},
        ]
        t_mix_met, b_mix_met, e_mix_met = self._wrap({
            **base_blk,
            "requirements": [{"asked": "passes tests", "status": "met", "where": "a.py:1"}],
            "runs": mixed_runs,
        })
        with self.assertRaises(Refused) as ctx_mix:
            review.parse_review(t_mix_met, begin_marker=b_mix_met, end_marker=e_mix_met, expected_commit=COMMIT, executable=True)
        self.assertIn("ran=true, exit_code=0", str(ctx_mix.exception))

        # Gate probe cases A to E (mixed ran=true + ran=false and all-blocked runs).
        t_a, b_a, e_a = self._wrap(self._valid_obj(
            verdict="ACCEPT",
            requirements=[{"asked": "passes loopback test", "status": "met", "where": "a.py:1"}],
            runs=mixed_runs,
        ))
        self.assertEqual(review.parse_review(t_a, begin_marker=b_a, end_marker=e_a, expected_commit=COMMIT, executable=True)["verdict"], "ACCEPT")

        t_b, b_b, e_b = self._wrap(self._valid_obj(
            verdict="ACCEPT",
            requirements=[
                {"asked": "unit check", "status": "met", "where": "a.py:1"},
                {"asked": "loopback check", "status": "not_checked", "where": "blocked"},
            ],
            runs=mixed_runs,
        ))
        self.assertEqual(review.parse_review(t_b, begin_marker=b_b, end_marker=e_b, expected_commit=COMMIT, executable=True)["verdict"], "ACCEPT")

        # Case C: all requirements not_checked + mixed runs -> valid as BLOCKED, refused as ACCEPT and CHANGES.
        t_c_blk, b_c_blk, e_c_blk = self._wrap({**base_blk, "runs": mixed_runs})
        self.assertEqual(review.parse_review(t_c_blk, begin_marker=b_c_blk, end_marker=e_c_blk, expected_commit=COMMIT, executable=True)["verdict"], "BLOCKED")
        for bad_verdict in ("ACCEPT", "CHANGES"):
            t_c_bad, b_c_bad, e_c_bad = self._wrap({**base_blk, "verdict": bad_verdict, "runs": mixed_runs})
            with self.assertRaises(Refused):
                review.parse_review(t_c_bad, begin_marker=b_c_bad, end_marker=e_c_bad, expected_commit=COMMIT, executable=True)

        # Case D: ACCEPT with only ran=false -> refused; Case E: BLOCKED with only ran=false -> valid (even with host-met req).
        t_e_host, b_e_host, e_e_host = self._wrap({
            **base_blk,
            "requirements": [
                {"asked": "single commit on branch", "status": "met", "where": "evidence/HOST.md"},
                {"asked": "passes tests", "status": "not_checked", "where": "blocked"},
            ],
        })
        self.assertEqual(review.parse_review(t_e_host, begin_marker=b_e_host, end_marker=e_e_host, expected_commit=COMMIT, executable=True)["verdict"], "BLOCKED")
        t_d, b_d, e_d = self._wrap({
            **base_blk, "verdict": "ACCEPT",
            "requirements": [{"asked": "passes tests", "status": "met", "where": "a.py:1"}],
        })
        with self.assertRaises(Refused) as ctx_d:
            review.parse_review(t_d, begin_marker=b_d, end_marker=e_d, expected_commit=COMMIT, executable=True)
        self.assertIn("ran=true, exit_code=0", str(ctx_d.exception))

        # Failing ran=true (exit 1) + ran=false, all not_checked, no findings -> valid BLOCKED, refused ACCEPT/CHANGES.
        failing_mixed = [
            {"command": "pytest", "ran": True, "exit_code": 1, "summary": "failed", "why": ""},
            {"command": "net_test", "ran": False, "exit_code": None, "summary": "", "why": "sandbox blocked"},
        ]
        t_m2, b_m2, e_m2 = self._wrap({**base_blk, "runs": failing_mixed})
        self.assertEqual(review.parse_review(t_m2, begin_marker=b_m2, end_marker=e_m2, expected_commit=COMMIT, executable=True)["verdict"], "BLOCKED")
        for bad_verdict in ("ACCEPT", "CHANGES"):
            t_m2b, b_m2b, e_m2b = self._wrap({**base_blk, "verdict": bad_verdict, "runs": failing_mixed})
            with self.assertRaises(Refused):
                review.parse_review(t_m2b, begin_marker=b_m2b, end_marker=e_m2b, expected_commit=COMMIT, executable=True)

        # Host-evidence met + not_checked with mixed runs: exit 0 -> refused BLOCKED, valid ACCEPT; exit 1 -> valid BLOCKED.
        host_reqs = [
            {"asked": "single commit on branch", "status": "met", "where": "evidence/HOST.md"},
            {"asked": "passes tests", "status": "not_checked", "where": "blocked"},
        ]
        t_m1u, b_m1u, e_m1u = self._wrap({**base_blk, "requirements": host_reqs, "runs": mixed_runs})
        with self.assertRaises(Refused) as ctx_m1u:
            review.parse_review(t_m1u, begin_marker=b_m1u, end_marker=e_m1u, expected_commit=COMMIT, executable=True)
        self.assertIn("ran=true, exit_code=0", str(ctx_m1u.exception))
        t_m1a, b_m1a, e_m1a = self._wrap({**base_blk, "verdict": "ACCEPT", "requirements": host_reqs, "runs": mixed_runs})
        parsed_m1a = review.parse_review(t_m1a, begin_marker=b_m1a, end_marker=e_m1a, expected_commit=COMMIT, executable=True)
        self.assertEqual(parsed_m1a["verdict"], "ACCEPT")
        self.assertEqual([r["status"] for r in parsed_m1a["requirements"]], ["met", "not_checked"])
        t_m1fu, b_m1fu, e_m1fu = self._wrap({**base_blk, "requirements": host_reqs, "runs": failing_mixed})
        self.assertEqual(review.parse_review(t_m1fu, begin_marker=b_m1fu, end_marker=e_m1fu, expected_commit=COMMIT, executable=True)["verdict"], "BLOCKED")
        for v in ("ACCEPT", "CHANGES"):
            t_m1f, b_m1f, e_m1f = self._wrap({**base_blk, "verdict": v, "requirements": host_reqs, "runs": failing_mixed})
            with self.assertRaises(Refused):
                review.parse_review(t_m1f, begin_marker=b_m1f, end_marker=e_m1f, expected_commit=COMMIT, executable=True)

        # Disclosed-only requirements: valid BLOCKED with mixed/failing runs; valid ACCEPT with passing run; refused ACCEPT with failing_mixed.
        disc_reqs = [{"asked": "known conflict", "status": "disclosed", "where": "a.py:1"}]
        for runs_case in (mixed_runs, failing_mixed):
            t_du, b_du, e_du = self._wrap({**base_blk, "requirements": disc_reqs, "runs": runs_case})
            self.assertEqual(review.parse_review(t_du, begin_marker=b_du, end_marker=e_du, expected_commit=COMMIT, executable=True)["verdict"], "BLOCKED")
        t_da, b_da, e_da = self._wrap({**base_blk, "verdict": "ACCEPT", "requirements": disc_reqs, "runs": mixed_runs})
        self.assertEqual(review.parse_review(t_da, begin_marker=b_da, end_marker=e_da, expected_commit=COMMIT, executable=True)["verdict"], "ACCEPT")
        t_df, b_df, e_df = self._wrap({**base_blk, "verdict": "ACCEPT", "requirements": disc_reqs, "runs": failing_mixed})
        with self.assertRaises(Refused):
            review.parse_review(t_df, begin_marker=b_df, end_marker=e_df, expected_commit=COMMIT, executable=True)

        # BLOCKED preserves read-only findings, not_met reqs, and unresolved prior findings for operator visibility without launching repairs.
        major = {
            "id": "F1", "severity": "major", "location": "a.py:1",
            "claim": "bug", "evidence": "bad code", "recommendation": "fix", "requirement": None,
        }
        t_maj, b_maj, e_maj = self._wrap({**base_blk, "findings": [major]})
        self.assertEqual(review.parse_review(t_maj, begin_marker=b_maj, end_marker=e_maj, expected_commit=COMMIT, executable=True)["verdict"], "BLOCKED")
        t_unmet, b_unmet, e_unmet = self._wrap({
            **base_blk,
            "requirements": [{"asked": "passes tests", "status": "not_met", "where": "a.py:1"}],
        })
        self.assertEqual(review.parse_review(t_unmet, begin_marker=b_unmet, end_marker=e_unmet, expected_commit=COMMIT, executable=True)["verdict"], "BLOCKED")
        prior = [{"id": "F0", "severity": "major", "claim": "old bug"}]
        t_pr, b_pr, e_pr = self._wrap({
            **base_blk,
            "prior": [{"id": "F0", "resolved": False, "reason": "still broken"}],
        })
        self.assertEqual(review.parse_review(t_pr, begin_marker=b_pr, end_marker=e_pr, expected_commit=COMMIT, prior_findings=prior, executable=True)["verdict"], "BLOCKED")

    def test_wave1_calibration_blocked_host_promotion_and_repair_scope(self) -> None:
        # Fix 1: Prompt explicitly establishes zero findings / Round-0 ACCEPT and conflict disclosure.
        prompt = review.render_review_prompt(commit=COMMIT, nonce="w1a", executable=True, throwaway_repos=True)
        self.assertIn("zero findings", prompt.lower())
        self.assertIn("disclosed", prompt)
        self.assertIn("BLOCKED", prompt)
        self.assertNotIn("UNVERIFIED", prompt)

        # Fix 1: All-disclosed requirements with passing run is valid ACCEPT (all not_checked still refused).
        t_disc_ok, b_d, e_d = self._wrap(self._valid_obj(
            verdict="ACCEPT",
            requirements=[{"asked": "brief vs existing test conflict", "status": "disclosed", "where": "test.py:10"}],
            findings=[{"id": "F1", "severity": "minor", "location": "test.py:10", "claim": "conflict", "evidence": "brief vs test", "recommendation": "confirm with user", "requirement": 1}],
            runs=[{"command": "pytest", "ran": True, "exit_code": 0, "summary": "ok", "why": ""}],
        ))
        self.assertEqual(review.parse_review(t_disc_ok, begin_marker=b_d, end_marker=e_d, expected_commit=COMMIT, executable=True)["verdict"], "ACCEPT")
        t_nc_bad, b_nc, e_nc = self._wrap(self._valid_obj(
            verdict="ACCEPT",
            requirements=[{"asked": "unchecked", "status": "not_checked", "where": ""}],
            runs=[{"command": "pytest", "ran": True, "exit_code": 0, "summary": "ok", "why": ""}],
        ))
        with self.assertRaises(Refused):
            review.parse_review(t_nc_bad, begin_marker=b_nc, end_marker=e_nc, expected_commit=COMMIT, executable=True)

        # Fix 2: Explicit BLOCKED allows exit 126/127 or ran=false, even with read-only findings; refused on empty/ordinary runs.
        major_f = {"id": "F1", "severity": "major", "location": "a.py:1", "claim": "bug", "evidence": "read code", "recommendation": "fix", "requirement": None}
        for blk_runs in (
            [{"command": "jest", "ran": False, "exit_code": None, "summary": "", "why": "Permission denied"}],
            [{"command": "jest", "ran": True, "exit_code": 127, "summary": "jest: Permission denied", "why": ""}],
            [{"command": "jest", "ran": True, "exit_code": 126, "summary": "not executable", "why": ""}],
        ):
            t_b, b_m, e_m = self._wrap(self._valid_obj(
                verdict="BLOCKED",
                requirements=[{"asked": "tests pass", "status": "not_checked", "where": ""}],
                findings=[major_f],
                runs=blk_runs,
            ))
            p_b = review.parse_review(t_b, begin_marker=b_m, end_marker=e_m, expected_commit=COMMIT, executable=True)
            self.assertEqual(p_b["verdict"], "BLOCKED")
            self.assertFalse(p_b.get("blocked_by_host", False))
            self.assertEqual(len(p_b["findings"]), 1)

        # Fix 2: Host promotes CHANGES -> BLOCKED when executable=True and 0 ordinary runs executed.
        for bad_chg_runs in (
            [],
            [{"command": "jest", "ran": False, "exit_code": None, "summary": "", "why": "sandbox blocked"}],
            [{"command": "jest", "ran": True, "exit_code": None, "summary": "killed", "why": ""}],
            [{"command": "jest", "ran": True, "exit_code": 127, "summary": "jest: Permission denied", "why": ""}],
            [{"command": "jest", "ran": True, "exit_code": 126, "summary": "Permission denied", "why": ""}],
        ):
            t_p, b_p, e_p = self._wrap(self._valid_obj(
                verdict="CHANGES",
                requirements=[{"asked": "req", "status": "not_met", "where": "a.py:1"}],
                findings=[{**major_f, "requirement": 1}],
                runs=bad_chg_runs,
            ))
            p_prom = review.parse_review(t_p, begin_marker=b_p, end_marker=e_p, expected_commit=COMMIT, executable=True)
            self.assertEqual(p_prom["verdict"], "BLOCKED")
            self.assertTrue(p_prom.get("blocked_by_host"))
            self.assertTrue(p_prom.get("blocked_reason"))

        # Fix 2: Read-only CHANGES (executable=False, runs=[]) is NEVER promoted to BLOCKED.
        t_ro_chg, b_rc, e_rc = self._wrap(self._valid_obj(
            verdict="CHANGES",
            requirements=[{"asked": "req", "status": "not_met", "where": "a.py:1"}],
            findings=[{**major_f, "requirement": 1}],
            runs=[],
        ))
        p_ro = review.parse_review(t_ro_chg, begin_marker=b_rc, end_marker=e_rc, expected_commit=COMMIT, executable=False)
        self.assertEqual(p_ro["verdict"], "CHANGES")
        self.assertFalse(p_ro.get("blocked_by_host", False))

        # Fix 2: Ordinary run (exit 1) alongside a 126/ran=false run keeps CHANGES (NOT promoted).
        t_ord, b_o, e_o = self._wrap(self._valid_obj(
            verdict="CHANGES",
            requirements=[{"asked": "req", "status": "not_met", "where": "a.py:1"}],
            findings=[{**major_f, "requirement": 1}],
            runs=[
                {"command": "./helper.sh", "ran": True, "exit_code": 126, "summary": "not executable", "why": ""},
                {"command": "pytest", "ran": True, "exit_code": 1, "summary": "1 failed", "why": ""},
            ],
        ))
        p_ord = review.parse_review(t_ord, begin_marker=b_o, end_marker=e_o, expected_commit=COMMIT, executable=True)
        self.assertEqual(p_ord["verdict"], "CHANGES")
        self.assertFalse(p_ord.get("blocked_by_host", False))

        # Fix 3: Repair-round review prompt references evidence/repair.patch and freezes scope; repair prompt asks for minimal edits.
        rep_rev_prompt = review.render_review_prompt(
            commit=COMMIT, nonce="w1r", executable=True, throwaway_repos=True,
            prior_findings=[{**major_f, "requirement": 1}],
        )
        self.assertIn("evidence/repair.patch", rep_rev_prompt)
        self.assertIn("pre-existing", rep_rev_prompt.lower())
        self.assertIn("regression", rep_rev_prompt.lower())
        minor_f = {"id": "F2", "severity": "minor", "location": "test.py:9", "claim": "brief vs existing test conflict", "evidence": "conflict", "recommendation": "confirm", "requirement": None}
        rep_b_prompt = review.render_repair_prompt("Fix add", round_num=1, prior_commit=COMMIT, review_record={"verdict": "CHANGES", "findings": [major_f, minor_f]})
        self.assertIn("smallest", rep_b_prompt.lower())
        self.assertIn('"F1"', rep_b_prompt)
        self.assertNotIn('"F2"', rep_b_prompt)

    def test_overlong_review_strings_truncate_visibly_and_empty_after_mask_refused(self) -> None:
        long_cmd = "python3 -c 'print(1)' && " + ("arg " * 200) + "api_key=SecretTokenValue99"
        long_short = "word " * 150
        long_text = "detail " * 400
        obj = self._valid_obj(
            verdict="CHANGES",
            requirements=[{"asked": long_short, "status": "not_met", "where": long_short}],
            findings=[{
                "id": "F1", "severity": "major", "location": long_short,
                "claim": long_text, "evidence": long_text, "recommendation": long_text, "requirement": 1,
            }],
            prior=[{"id": "F0", "resolved": False, "reason": long_text}],
            runs=[
                {"command": long_cmd, "ran": True, "exit_code": 1, "summary": long_text, "why": ""},
                {"command": long_short, "ran": False, "exit_code": None, "summary": "", "why": long_text},
            ],
            examined=[long_short],
            not_examined=[long_short],
        )
        text, b, e = self._wrap(obj)
        try:
            parsed = review.parse_review(
                text, begin_marker=b, end_marker=e, expected_commit=COMMIT,
                prior_findings=[{"id": "F0", "severity": "major", "claim": "old"}], executable=True,
            )
        except Refused as exc:
            self.fail(f"overlong review strings must truncate instead of refusing: {exc}")
        self.assertEqual(parsed["verdict"], "CHANGES")
        for val, limit in (
            (parsed["runs"][0]["command"], review.MAX_SHORT),
            (parsed["requirements"][0]["asked"], review.MAX_SHORT),
            (parsed["requirements"][0]["where"], review.MAX_SHORT),
            (parsed["findings"][0]["location"], review.MAX_SHORT),
            (parsed["examined"][0], review.MAX_SHORT),
            (parsed["not_examined"][0], review.MAX_SHORT),
            (parsed["findings"][0]["claim"], review.MAX_LONG),
            (parsed["findings"][0]["evidence"], review.MAX_LONG),
            (parsed["findings"][0]["recommendation"], review.MAX_LONG),
            (parsed["prior"][0]["reason"], review.MAX_LONG),
            (parsed["runs"][0]["summary"], review.MAX_LONG),
            (parsed["runs"][1]["why"], review.MAX_LONG),
        ):
            self.assertLessEqual(len(val), limit)
            self.assertTrue(val.endswith(" [cut]"), val[-20:])
        self.assertNotIn("SecretTokenValue99", parsed["runs"][0]["command"])
        self.assertEqual(
            parsed["truncated_fields"],
            [
                "requirements[0].asked", "requirements[0].where",
                "prior[0].reason",
                "findings[0].location", "findings[0].claim", "findings[0].evidence", "findings[0].recommendation",
                "runs[0].command", "runs[0].summary", "runs[1].command", "runs[1].why",
                "examined[0]", "not_examined[0]",
            ],
        )

        # Short field literally ending with ' [cut]' is NOT flagged as truncated.
        lit_t, lit_b, lit_e = self._wrap(self._valid_obj(
            requirements=[{"asked": "handle literal [cut]", "status": "met", "where": "a.py:1"}],
        ))
        lit_parsed = review.parse_review(lit_t, begin_marker=lit_b, end_marker=lit_e, expected_commit=COMMIT, executable=True)
        self.assertEqual(lit_parsed["truncated_fields"], [])

        # Control-only string that becomes empty after masking is still refused on required fields and lists.
        for bad_override, needle in (
            ({"runs": [{"command": "\x1b[31m\x1b[0m", "ran": True, "exit_code": 0, "summary": "ok", "why": ""}]}, "cannot be empty"),
            ({"examined": ["\x1b[31m\x1b[0m"]}, "examined entries must be non-empty strings"),
            ({"not_examined": ["\x1b[31m\x1b[0m"]}, "not_examined entries must be non-empty strings"),
        ):
            t_ansi, b_ansi, e_ansi = self._wrap(self._valid_obj(**bad_override))
            with self.assertRaises(Refused, msg=repr(bad_override)) as ctx_ansi:
                review.parse_review(t_ansi, begin_marker=b_ansi, end_marker=e_ansi, expected_commit=COMMIT, executable=True)
            self.assertIn(needle, str(ctx_ansi.exception))

    def test_strict_loads_masks_duplicate_key_and_bad_constant_without_repr(self) -> None:
        from unittest import mock

        tok = "gh" + "p_" + "A1b2C3d4E5f6G7h8J9k0"
        dup_key = "foo\n" + tok + " " + ("word " * 20)
        dup_key_json = json.dumps(dup_key)
        b_m, e_m = review.make_markers("dupkey01")
        raw_text = f"{b_m}\n{{{dup_key_json}: 1, {dup_key_json}: 2}}\n{e_m}\n"
        with self.assertRaises(Refused) as ctx_dup:
            review.parse_review(raw_text, begin_marker=b_m, end_marker=e_m, expected_commit=COMMIT)
        dup_msg = str(ctx_dup.exception)
        dup_val = dup_msg.split(": ", 1)[1]
        self.assertNotIn(tok, dup_msg)
        self.assertNotIn("\\n", dup_msg)
        self.assertIn(mask.LEFT_OUT, dup_msg)
        self.assertLessEqual(len(dup_val), 80)
        self.assertTrue(dup_val.endswith(mask.CUT), dup_val)

        bad_const = "bad\n" + tok + " " + ("word " * 20)
        with mock.patch.object(review.json, "loads", side_effect=lambda s, **kw: kw["parse_constant"](bad_const)):
            with self.assertRaises(Refused) as ctx_const:
                review._strict_loads("{}")
        const_msg = str(ctx_const.exception)
        const_val = const_msg.split(": ", 1)[1]
        self.assertNotIn(tok, const_msg)
        self.assertNotIn("\\n", const_msg)
        self.assertIn(mask.LEFT_OUT, const_msg)
        self.assertLessEqual(len(const_val), 80)
        self.assertTrue(const_val.endswith(mask.CUT), const_val)

        with self.assertRaises(Refused) as ctx_nan:
            review._strict_loads('{"x": NaN}')
        self.assertEqual(str(ctx_nan.exception), "invalid JSON constant in review: NaN")

    def test_schema_refusals_mask_strings_and_hide_containers_without_repr(self) -> None:
        tok = "gh" + "p_" + "A1b2C3d4E5f6G7h8J9k0"
        base_finding = {
            "id": "F1", "severity": "minor", "location": "a.py:1",
            "claim": "c", "evidence": "e", "recommendation": "r", "requirement": 1,
        }
        fields = (
            ("schema", "unsupported review schema:", lambda v: self._valid_obj(schema=v)),
            ("verdict", "invalid verdict:", lambda v: self._valid_obj(verdict=v)),
            ("requirement.status", "invalid requirement status:", lambda v: self._valid_obj(
                requirements=[{"asked": "req", "status": v, "where": "a.py:1"}],
            )),
            ("prior.id", "unexpected or duplicate prior finding id:", lambda v: self._valid_obj(
                prior=[{"id": v, "resolved": True, "reason": "ok"}],
            )),
            ("finding.id", "invalid, secret-shaped, or colliding finding id:", lambda v: self._valid_obj(
                findings=[{**base_finding, "id": v}],
            )),
            ("finding.severity", "invalid finding severity:", lambda v: self._valid_obj(
                findings=[{**base_finding, "severity": v}],
            )),
            ("finding.requirement", "requirement must be null, 1-based int, or unique non-empty int list:", lambda v: self._valid_obj(
                findings=[{**base_finding, "requirement": v}],
            )),
        )
        payloads = (
            ("newline_tok", "foo\n" + tok, tok, mask.LEFT_OUT),
            ("ansi_name", "pass\x1b[0mword=hunter2secret", "hunter2secret", mask.LEFT_OUT),
            ("list_container", ["foo\n" + tok], tok, "<list>"),
        )
        for field_name, prefix, make_obj in fields:
            for kind, payload, secret, expected in payloads:
                with self.subTest(field=field_name, kind=kind):
                    raw, b_m, e_m = self._wrap(make_obj(payload))
                    with self.assertRaises(Refused) as ctx:
                        review.parse_review(raw, begin_marker=b_m, end_marker=e_m, expected_commit=COMMIT)
                    raw_msg = str(ctx.exception)
                    shown = mask.mask_line(raw_msg, max_len=300)
                    for msg in (raw_msg, shown):
                        self.assertIn(prefix, msg)
                        self.assertNotIn(secret, msg)
                        self.assertNotIn("\\n", msg)
                        self.assertNotIn("\\x1b", msg)
                        self.assertIn(expected, msg)
