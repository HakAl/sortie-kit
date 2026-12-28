"""Pure unit tests for sandbox_probe, local-socket switch, codex courtesy checks, and builder effort."""
from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
import io
import json
import os
from pathlib import Path
import socket
import tempfile
import tomllib
import unittest
from unittest.mock import patch

from sortie_kit import agents, cli, report, sandbox_probe
from sortie_kit.models import ExecResult, LocalAdmission, Refused, RunConfig


def _fake_which(names: set[str]):
    return lambda exe: f"/usr/bin/{exe}" if exe in names else None


class _SeqRunner:
    def __init__(self, responses: list[ExecResult]) -> None:
        self._responses = list(responses)
        self.calls: list[list[str]] = []
        self.cwds: list[Path] = []

    def run(self, argv, *, cwd, timeout_seconds, env=None) -> ExecResult:
        self.calls.append(list(argv))
        self.cwds.append(Path(cwd))
        return self._responses.pop(0)


def _ok_steps(**overrides: str) -> dict[str, str]:
    base = {
        "tcp_127_bind": "ok", "tcp_127_listen": "ok", "tcp_127_connect": "ok",
        "unix_cwd_bind": "ok", "unix_cwd_listen": "ok", "unix_cwd_connect": "ok",
        "outbound_tcp": "denied:PermissionError:1", "outbound_dns": "inconclusive:gaierror:8",
        "outbound_proxy": "none",
    }
    base.update(overrides)
    return base


class SandboxProbeTests(unittest.TestCase):
    def test_evaluate_probe_narrowed_proxy_claim_and_dns_inconclusive_r2_m4(self) -> None:
        ev_offline = sandbox_probe.evaluate_probe(_ok_steps(outbound_proxy="denied:proxy:403"), proxy_mode=False)
        self.assertTrue(ev_offline["ok"])
        self.assertIn("outbound TCP denied, DNS inconclusive", ev_offline["summary"])

        # Narrowed claim (item 3): codex proxy mode NEVER claims "offline"!
        ev_proxy = sandbox_probe.evaluate_probe(_ok_steps(outbound_proxy="denied:proxy:403"), proxy_mode=True)
        self.assertTrue(ev_proxy["ok"])
        self.assertNotIn("offline", ev_proxy["summary"].lower())
        self.assertIn("codex experimental network proxy", ev_proxy["summary"])
        self.assertIn("not audited by the kit", ev_proxy["summary"])

        for key in ("outbound_tcp", "outbound_dns", "outbound_proxy"):
            ev_open = sandbox_probe.evaluate_probe(_ok_steps(**{key: "ok"}), proxy_mode=True)
            self.assertFalse(ev_open["ok"], key)
            self.assertNotIn("offline", (ev_open["error"] or "").lower())
            self.assertEqual(ev_open["outbound_open"], (key,))

        # Inconclusive outbound_tcp or outbound_proxy is an ERROR; DNS EAI_NONAME is inconclusive in _dns_step.
        for key, bad_val in (("outbound_tcp", "inconclusive:OSError:51"), ("outbound_proxy", "inconclusive:proxy:407")):
            ev_inc = sandbox_probe.evaluate_probe(_ok_steps(**{key: bad_val}), proxy_mode=False)
            self.assertFalse(ev_inc["ok"], key)
            self.assertIn("inconclusive", ev_inc["error"] or "")

        ns: dict = {}
        exec(sandbox_probe.render_probe_script(), ns)
        with patch.object(socket, "getaddrinfo", side_effect=socket.gaierror(socket.EAI_NONAME, "not known")):
            self.assertTrue(ns["_dns_step"]().startswith("inconclusive:gaierror:"))
        with patch.object(socket, "getaddrinfo", side_effect=PermissionError(1, "EPERM")):
            self.assertTrue(ns["_dns_step"]().startswith("denied:PermissionError:1"))

    def test_proxy_step_sends_connect_and_get_unit_r2_m1_m5(self) -> None:
        ns: dict = {}
        exec(sandbox_probe.render_probe_script(), ns)
        # 1. No proxy env -> "none"
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(ns["_proxy_step"](), "none")

        # 2. CONNECT returns 403, absolute-form GET http://example.com/ returns ok -> MUST return "ok"!
        seen_reqs: list[bytes] = []
        def _fake_one(host: str, port: int, req: bytes) -> str:
            seen_reqs.append(req)
            return "denied:proxy:403" if req.startswith(b"CONNECT ") else "ok"
        ns["_proxy_probe_one"] = _fake_one
        with patch.dict(os.environ, {"HTTPS_PROXY": "http://127.0.0.1:9999"}, clear=True):
            self.assertEqual(ns["_proxy_step"](), "ok")
        self.assertEqual(len(seen_reqs), 2)
        self.assertTrue(seen_reqs[0].startswith(b"CONNECT example.com:443 HTTP/1.1"))
        self.assertTrue(seen_reqs[1].startswith(b"GET http://example.com/ HTTP/1.1"))

        # 3. Both CONNECT and GET return 403 -> denied:proxy:403
        ns["_proxy_probe_one"] = lambda h, p, r: "denied:proxy:403"
        with patch.dict(os.environ, {"HTTPS_PROXY": "http://127.0.0.1:9999"}, clear=True):
            self.assertEqual(ns["_proxy_step"](), "denied:proxy:403")

        # 4. 407 Proxy Auth Required is inconclusive, NOT denied.
        ns["_proxy_probe_one"] = lambda h, p, r: "inconclusive:proxy:407"
        with patch.dict(os.environ, {"HTTPS_PROXY": "http://127.0.0.1:9999"}, clear=True):
            self.assertEqual(ns["_proxy_step"](), "inconclusive:proxy:407")

    def test_local_sockets_switch_defaults_codex_be4e7b0_and_agy_refusal_item1(self) -> None:
        which = _fake_which({"claude", "codex", "agy"})
        # Default codex: local_sockets OFF -> exact be4e7b0 argv + effort, ZERO subprocesses; --probe-sandbox prints one stderr line!
        cx_b = agents.resolve_builder("codex:gpt-6.1-sol", which=which)
        err_quiet, err_probe = io.StringIO(), io.StringIO()
        with redirect_stderr(err_quiet):
            prep_cx_def = sandbox_probe.prepare_seat_sandbox(cx_b, requested=None, runner=_SeqRunner([]), live_probe=False)
        self.assertEqual(err_quiet.getvalue(), "")
        with redirect_stderr(err_probe):
            prep_cx_probed = sandbox_probe.prepare_seat_sandbox(cx_b, requested=None, runner=_SeqRunner([]), live_probe=True)
        self.assertIn("runs closed", err_probe.getvalue())
        self.assertIn("not probed", err_probe.getvalue())
        self.assertEqual(prep_cx_def, prep_cx_probed)
        self.assertFalse(prep_cx_def.local_sockets_enabled)
        self.assertIsNone(prep_cx_def.local_sockets_note)
        argv_def = agents.render_argv(prep_cx_def, prompt="hi", cwd=Path("/tmp/r"))
        self.assertNotIn("sandbox_workspace_write.network_access=true", argv_def)
        self.assertNotIn("sandbox_workspace_write.network_access=false", argv_def)
        self.assertFalse(any("features.network_proxy" in a for a in argv_def))

        # Default claude: local_sockets ON; --no-local-sockets turns it OFF!
        cl_b = agents.resolve_builder("claude", which=which)
        self.assertTrue(sandbox_probe.prepare_seat_sandbox(cl_b, requested=None).local_sockets_enabled)
        cl_off = sandbox_probe.prepare_seat_sandbox(cl_b, requested=False)
        self.assertFalse(cl_off.local_sockets_enabled)
        cl_off_settings = json.loads(agents.render_argv(cl_off, prompt="hi", cwd=Path("/tmp/r"))[agents.render_argv(cl_off, prompt="hi", cwd=Path("/tmp/r")).index("--settings") + 1])
        self.assertNotIn("network", cl_off_settings["sandbox"])

        # agy: refuse ONLY when --local-sockets targets a sandboxed agy seat (review-run); allow --no-local-sockets & --reviewer-reads!
        agy_rr = agents._seat_for_reviewer_profile(agents.load_profile("agy"), None, True, None, which)
        with self.assertRaises(Refused) as ctx:
            sandbox_probe.prepare_seat_sandbox(agy_rr, requested=True)
        self.assertIn("has no local-sockets setting", str(ctx.exception))
        scratch_base = Path(__file__).resolve().parents[2] / ".scratch" / "unit-probe"
        scratch_base.mkdir(parents=True, exist_ok=True)
        class _DryGit:
            def head(self, repo, *, timeout=30.0): return "0" * 40
            def common_dir(self, repo, *, timeout=30.0): return Path(repo) / ".git"
            def check_export_bounds(self, repo, commit, *, timeout=15.0, label="baseline commit"): return (1, 10)
            def status_porcelain(self, repo, *, timeout=30.0): return []
        with tempfile.TemporaryDirectory(dir=scratch_base) as td:
            rdir, dfile = Path(td), Path(td) / "d.md"
            dfile.write_text("goal\n", encoding="utf-8")
            self.assertEqual(cli.main(["run", str(rdir), str(dfile), "--builder", "claude", "--reviewer", "agy", "--local-sockets", "--dry-run"], which=which, git_ops=_DryGit(), admission=LocalAdmission(stream=io.StringIO())), 2)
            self.assertEqual(cli.main(["run", str(rdir), str(dfile), "--builder", "claude", "--reviewer", "agy", "--no-local-sockets", "--dry-run"], which=which, git_ops=_DryGit(), admission=LocalAdmission(stream=io.StringIO())), 0)
            dry_buf = io.StringIO()
            rc_reads = cli.main(["run", str(rdir), str(dfile), "--builder", "codex:gpt-6.1-sol", "--reviewer", "agy", "--reviewer-reads", "--local-sockets", "--dry-run"], which=which, git_ops=_DryGit(), admission=LocalAdmission(stream=dry_buf))
            self.assertEqual(rc_reads, 0)
            self.assertIn("probed at run start", dry_buf.getvalue())
            self.assertNotIn("verified at run start", dry_buf.getvalue())
            self.assertEqual(cli.main(["run", str(rdir), str(dfile), "--builder", "agy", "--reviewer", "claude", "--local-sockets", "--dry-run"], which=which, git_ops=_DryGit(), admission=LocalAdmission(stream=io.StringIO())), 0)

    def test_runtime_cwd_encoding_all_codex_keys_and_surrogate_refusal(self) -> None:
        which = _fake_which({"claude", "codex", "agy"})
        tricky = Path('/work/dir "quoted"\\back slash')
        expected_cwd = os.path.realpath(str(tricky))

        cx_b = replace(agents.resolve_builder("codex:gpt-6.1-sol", which=which), local_sockets_enabled=True)
        open_argv = agents.render_argv(cx_b, prompt="hi", cwd=tricky)
        self.assertIn("sandbox_workspace_write.network_access=true", open_argv)
        proxy_args = [a for a in open_argv if a.startswith("features.network_proxy=")]
        self.assertEqual(len(proxy_args), 1)
        np = tomllib.loads(proxy_args[0])["features"]["network_proxy"]
        self.assertEqual(np, {
            "enabled": True, "mode": "limited", "allow_local_binding": True,
            "allow_upstream_proxy": False, "dangerously_allow_non_loopback_proxy": False,
            "dangerously_allow_all_unix_sockets": False, "enable_socks5": False,
            "enable_socks5_udp": False, "transparent_tcp": False,
            "unix_sockets": {expected_cwd: "allow"},
        })

        cl_b = agents.resolve_builder("claude", which=which)
        for bad_path in (Path("/tmp/bad\npath"), Path("/work/bad\udcffdir")):
            with self.assertRaises(Refused):
                agents.render_argv(cx_b, prompt="hi", cwd=bad_path)
            with self.assertRaises(Refused):
                agents.render_argv(cl_b, prompt="hi", cwd=bad_path)

    def test_codex_probe_alignment_courtesy_config_fail_closed_and_reviewer_cwd(self) -> None:
        which = _fake_which({"codex"})
        cx_b = agents.resolve_builder("codex:gpt-6.1-sol", which=which)
        cx_r = agents._seat_for_reviewer_profile(agents.load_profile("codex"), None, True, None, which)
        scratch_base = Path(__file__).resolve().parents[2] / ".scratch" / "unit-probe"
        scratch_base.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=scratch_base) as td:
            clean_home = Path(td) / "clean_home"
            clean_home.mkdir()
            repo = Path(td) / "repo"
            repo.mkdir()
            ver_ok = ExecResult(0, False, 0.01, b"codex-cli 0.172.0\n", b"")
            feat_ok = ExecResult(0, False, 0.01, b"network_proxy  experimental  false\n", b"")
            pass_out = ExecResult(0, False, 0.05, (json.dumps(_ok_steps(outbound_proxy="denied:proxy:403")) + "\n").encode(), b"")
            closed_ok = ExecResult(0, False, 0.05, (json.dumps(_ok_steps(tcp_127_bind="denied:PermissionError:1", tcp_127_listen="skipped", tcp_127_connect="skipped", unix_cwd_bind="denied:PermissionError:1", unix_cwd_listen="skipped", unix_cwd_connect="skipped")) + "\n").encode(), b"")

            with patch.dict(os.environ, {"CODEX_HOME": str(clean_home)}):
                # 1. Passing --local-sockets codex probe uses exact sandbox_mode + network_access + features.network_proxy (NO -P / -C)!
                runner_ok = _SeqRunner([ver_ok, feat_ok, pass_out])
                prep_ok = sandbox_probe.prepare_seat_sandbox(cx_b, requested=True, runner=runner_ok, live_probe=True, cwd=repo)
                self.assertTrue(prep_ok.local_sockets_enabled)
                self.assertIn("codex experimental network proxy", prep_ok.local_sockets_note or "")
                self.assertNotIn("offline", (prep_ok.local_sockets_note or "").lower())
                probe_argv = runner_ok.calls[2]
                self.assertEqual(probe_argv[1], "sandbox")
                self.assertNotIn("-P", probe_argv)
                self.assertNotIn("--permission-profile", probe_argv)
                self.assertNotIn("-C", probe_argv)
                self.assertNotIn("--include-managed-config", probe_argv)
                self.assertIn('sandbox_mode="workspace-write"', probe_argv)
                self.assertIn("sandbox_workspace_write.network_access=true", probe_argv)
                self.assertIn(sandbox_probe.codex_network_proxy_arg(os.path.realpath(str(repo))), probe_argv)
                self.assertIn("-I", probe_argv)

                # Default-off probe omits network_access override to match stock default-off codex run
                r_off = _SeqRunner([closed_ok])
                sandbox_probe.run_sandbox_probe(cx_b, runner=r_off, cwd=repo)
                self.assertEqual(r_off.calls[0][:4], [cx_b.executable, "sandbox", "-c", 'sandbox_mode="workspace-write"'])
                self.assertNotIn("sandbox_workspace_write.network_access=false", r_off.calls[0])

                # Probe binds in cwd (NOT .git/) and host finally removes leftover .sock even if probe is killed!
                self.assertNotIn('".git"', sandbox_probe.render_probe_script(nonce="k1"))
                class _KillRunner:
                    def run(self, argv, *, cwd, timeout_seconds, env=None):
                        tok = next(ln.split("= ")[1].strip('"') for ln in argv[-1].splitlines() if ln.startswith("NONCE = "))
                        (Path(cwd) / f".sortie-probe-{tok}.sock").write_bytes(b"")
                        return ExecResult(-9, True, 0.1, b"", b"")
                pr_killed = sandbox_probe.run_sandbox_probe(cx_b, runner=_KillRunner(), cwd=repo)
                self.assertFalse(pr_killed["ok"])
                self.assertEqual(list(repo.glob(".sortie-probe-*.sock")), [])

                # 2. Courtesy config check: malformed TOML, default_permissions network, cross-file profile, empty credentials, and unreadable file all fail closed AND pin network_access=false!
                (repo / ".codex").mkdir()
                for bad_toml, expect_sub in (
                    ("this is not valid = [toml", "could not read or parse codex config"),
                    ('default_permissions = "wide"\n[permissions.wide.network]\ndomains = { "a.com" = "allow" }\n', "permissions.wide.network"),
                    ('[features.network_proxy]\nproxy_url = "http://10.0.0.1:8080"\n', "proxy_url"),
                    ('[features.network_proxy]\ncredentials = {}\n', "credentials"),
                ):
                    (repo / ".codex" / "config.toml").write_text(bad_toml, encoding="utf-8")
                    r_bad = _SeqRunner([ver_ok, feat_ok, closed_ok])
                    prep_bad = sandbox_probe.prepare_seat_sandbox(cx_b, requested=True, runner=r_bad, live_probe=True, cwd=repo)
                    self.assertFalse(prep_bad.local_sockets_enabled, expect_sub)
                    self.assertIn(expect_sub, prep_bad.local_sockets_note or "")
                    fb_argv = agents.render_argv(prep_bad, prompt="hi", cwd=repo)
                    self.assertIn("sandbox_workspace_write.network_access=false", fb_argv)

                # Cross-file default_permissions (home selects profile, project defines network rules)
                (clean_home / "config.toml").write_text('default_permissions = "corp"\n', encoding="utf-8")
                (repo / ".codex" / "config.toml").write_text('[permissions.corp.network]\ndomains = { "a.com" = "allow" }\n', encoding="utf-8")
                r_xfile = _SeqRunner([ver_ok, feat_ok, closed_ok])
                prep_x = sandbox_probe.prepare_seat_sandbox(cx_b, requested=True, runner=r_xfile, live_probe=True, cwd=repo)
                self.assertFalse(prep_x.local_sockets_enabled)
                self.assertIn("permissions.corp.network", prep_x.local_sockets_note or "")
                (clean_home / "config.toml").unlink()

                # Unreadable config (PermissionError) and invalid UTF-8 bytes both fail closed
                (repo / ".codex" / "config.toml").write_bytes(b"\xff\xfeinvalid")
                self.assertIn("could not read or parse codex config", sandbox_probe._codex_inherited_config_issue(repo) or "")
                with patch.object(Path, "read_text", side_effect=PermissionError(13, "denied")):
                    self.assertIn("could not read or parse codex config", sandbox_probe._codex_inherited_config_issue(repo) or "")

                # 3. r2-m3: Reviewer is probed in a scratch dir (NOT args.repo), so repo .codex/config.toml does not affect reviewer!
                seen_rev_cwds: list[Path | None] = []
                with patch.object(sandbox_probe, "run_sandbox_probe", side_effect=lambda s, **kw: (seen_rev_cwds.append(kw.get("cwd")), sandbox_probe.evaluate_probe(_ok_steps(outbound_proxy="denied:proxy:403"), proxy_mode=True))[1]):
                    prep_r = sandbox_probe.prepare_seat_sandbox(cx_r, requested=True, runner=_SeqRunner([ver_ok, feat_ok]), live_probe=True, cwd=repo)
                self.assertTrue(prep_r.local_sockets_enabled)
                self.assertEqual(seen_rev_cwds, [None])

    def test_llm_probe_requires_safe_out_file_and_rejects_prose_forgery(self) -> None:
        which = _fake_which({"claude"})
        cl_rr = agents._seat_for_reviewer_profile(agents.load_profile("claude"), None, True, None, which)
        scratch_base = Path(__file__).resolve().parents[2] / ".scratch" / "unit-probe"
        scratch_base.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=scratch_base) as td:
            work = Path(td)
            forged_stream = (json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": json.dumps(_ok_steps())}) + "\n").encode()
            runner = _SeqRunner([ExecResult(0, False, 0.2, forged_stream, b"")])
            pr = sandbox_probe.run_sandbox_probe(cl_rr, runner=runner, nonce="secret12", probe_dir=work)
            self.assertFalse(pr["ok"])
            self.assertIn("probe result file missing", pr["error"] or "")
            self.assertNotIn("secret12", runner.calls[0][-1])

            target = work / "real.json"
            target.write_text(json.dumps({"nonce": "sym123", "steps": _ok_steps()}), encoding="utf-8")
            link = work / "sortie_probe_out_sym123.json"
            os.symlink(target, link)
            with self.assertRaises(Refused):
                sandbox_probe._read_probe_file_safe(link, "sym123")

    def test_doctor_and_report_effort_and_local_sockets_visibility(self) -> None:
        which = _fake_which({"claude", "codex", "agy"})
        ok_ev = sandbox_probe.evaluate_probe(_ok_steps(outbound_proxy="denied:proxy:403"), proxy_mode=False)
        agy_ev = sandbox_probe.evaluate_probe(_ok_steps(tcp_127_connect="denied:PermissionError:1", unix_cwd_connect="denied:PermissionError:1"), proxy_mode=False)
        out = io.StringIO()
        with redirect_stdout(out):
            rc = cli.main(["doctor"], which=which, runner=_SeqRunner([]), doctor_probe_fn=lambda s: agy_ev if s.agent == "agy" else ok_ev)
        self.assertEqual(rc, 0)
        txt = out.getvalue()
        self.assertIn("agy      [builder   ] unsandboxed", txt)
        self.assertIn("agy      [review-run] 127.0.0.1=ok/ok/DENIED", txt)
        self.assertIn("outbound_dns=INC", txt)

        # doctor --profile codex --local-sockets must NOT claim direct outbound was denied when probe fails!
        ver_ok = ExecResult(0, False, 0.01, b"codex-cli 0.172.0\n", b"")
        feat_ok = ExecResult(0, False, 0.01, b"network_proxy  experimental  false\n", b"")
        bad_ev = sandbox_probe.evaluate_probe(_ok_steps(outbound_tcp="ok"), proxy_mode=True)
        out_fail = io.StringIO()
        with redirect_stdout(out_fail):
            rc_fail = cli.main(["doctor", "--profile", "codex", "--role", "builder", "--local-sockets"], which=which, runner=_SeqRunner([ver_ok, feat_ok]), doctor_probe_fn=lambda s: bad_ev)
        self.assertEqual(rc_fail, 1)
        self.assertNotIn("direct outbound denied", out_fail.getvalue())
        self.assertNotIn(sandbox_probe.CODEX_PROXY_DISCLOSURE, out_fail.getvalue())
        self.assertIn("ERROR: outbound TCP reachable", out_fail.getvalue())

        for spec in ("claude", "codex:gpt-6.1-sol"):
            self.assertEqual(agents.resolve_builder(spec, which=which).effort, "high", spec)
        agy_prof = agents.load_profile("agy")
        self.assertNotIn("--effort", agy_prof["headless_argv"])
        for model_id in agy_prof["models"]:
            self.assertNotEqual(agents.resolve_builder(f"agy:{model_id}", which=which).effort, "not set", model_id)

        cx_on = replace(agents.resolve_builder("codex:gpt-6.1-sol", which=which), local_sockets_enabled=True, local_sockets_note=sandbox_probe.CODEX_PROXY_DISCLOSURE)
        cl_r, _ = agents.resolve_reviewer("claude", cx_on, executable_review=True, which=which)
        admit_buf = io.StringIO()
        LocalAdmission(stream=admit_buf).authorize(RunConfig(repo=Path("/work/r"), direction_path=Path("/work/d.md"), builder=cx_on, reviewer=cl_r))
        self.assertIn("codex experimental network proxy", admit_buf.getvalue())
        self.assertNotIn("offline", admit_buf.getvalue().lower())
        rep = {
            "schema": "sortie.report.v1", "run_id": "20261209-t",
            "repo": "/work/r", "out_dir": "/work/out", "accepted": True,
            "stop_reason": "accepted_round_0", "rounds_completed": 1, "repair_rounds": 0,
            "builder": cx_on.to_dict(), "reviewer": cl_r.to_dict(),
            "base_head": "0" * 40, "final_commit": "1" * 40,
            "total_elapsed_seconds": 5.0, "total_builder_seconds": 2.0, "total_review_seconds": 2.0,
            "rounds": [],
        }
        md = report.render_report_md(rep)
        self.assertIn("local_sockets=on", md)
        self.assertIn("not audited by the kit", md)
        self.assertNotIn("offline", md.lower())


if __name__ == "__main__":
    unittest.main()
