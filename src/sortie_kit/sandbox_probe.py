"""Kit-owned sandbox socket probe, safe runtime socket settings, and codex preflight checks."""
from __future__ import annotations

from dataclasses import replace
from importlib.resources import files
import json
import os
from pathlib import Path
import re
import secrets
import stat
import sys
import tomllib
from typing import Any

from . import mask, seat_env, temp_dir
from .models import Refused, Seat
from .runner import Runner, SubprocessRunner

PROBE_STEPS = (
    "tcp_127_bind", "tcp_127_listen", "tcp_127_connect",
    "unix_cwd_bind", "unix_cwd_listen", "unix_cwd_connect",
    "outbound_tcp", "outbound_dns", "outbound_proxy",
)
LOCAL_STEPS = PROBE_STEPS[:6]
OUTBOUND_STEPS = PROBE_STEPS[6:]
_SKIPPABLE = frozenset(("tcp_127_listen", "tcp_127_connect", "unix_cwd_listen", "unix_cwd_connect"))
_STEP_LABELS = {
    "tcp_127_bind": "127.0.0.1 bind", "tcp_127_listen": "127.0.0.1 listen",
    "tcp_127_connect": "127.0.0.1 connect", "unix_cwd_bind": "AF_UNIX bind",
    "unix_cwd_listen": "AF_UNIX listen", "unix_cwd_connect": "AF_UNIX connect",
    "outbound_tcp": "outbound TCP", "outbound_dns": "outbound DNS", "outbound_proxy": "outbound proxy",
}
_VER_RE = re.compile(r"\b([0-9]+\.[0-9]+\.[0-9][A-Za-z0-9._-]*)\b")
_FEAT_RE = re.compile(r"[a-z0-9_][a-z0-9_-]{0,63}\Z")
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")
_STEP_VAL_RE = re.compile(r"^(?:ok|skipped|none|(?:denied|inconclusive):[A-Za-z0-9_]+:(?:-?[0-9]+|None))\Z")
_MAX_PROBE_FILE_BYTES = 8192
CODEX_PROXY_DISCLOSURE = (
    "local sockets on via codex experimental network proxy; direct outbound denied in probe; "
    "domains allowed by user, project, system, or managed codex config stay reachable through the proxy "
    "and are not audited by the kit"
)


def render_probe_script(*, out_file: str = "", nonce: str = "") -> str:
    tmpl = files("sortie_kit").joinpath("data", "templates", "socket-probe.py.tmpl").read_text(encoding="utf-8")
    return tmpl.replace("__OUT_FILE__", json.dumps(out_file)).replace("__NONCE__", json.dumps(nonce))


def validate_sandbox_local_sockets(raw: Any) -> dict[str, Any] | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise Refused("sandbox_local_sockets must be a JSON object")
    kind = raw.get("kind")
    if kind not in ("claude-settings", "codex-network-proxy"):
        raise Refused(f"unsupported sandbox_local_sockets kind: {kind!r}")
    allowed = {"kind", "default"} if kind == "claude-settings" else {"kind", "default", "requires_feature", "tested_versions"}
    if set(raw) - allowed:
        raise Refused(f"unsupported sandbox_local_sockets fields: {sorted(set(raw) - allowed)}")
    default = raw.get("default", kind == "claude-settings")
    if type(default) is not bool:
        raise Refused("sandbox_local_sockets default must be a boolean")
    if kind == "claude-settings":
        return {"kind": kind, "default": default}
    feat, vers = raw.get("requires_feature"), raw.get("tested_versions")
    if not isinstance(feat, str) or not _FEAT_RE.fullmatch(feat):
        raise Refused("sandbox_local_sockets requires_feature must be a feature name")
    if not isinstance(vers, list) or not 1 <= len(vers) <= 32 or any(not isinstance(v, str) or not _VER_RE.fullmatch(v) for v in vers):
        raise Refused("sandbox_local_sockets tested_versions must be a non-empty list of version strings")
    return {"kind": kind, "default": default, "requires_feature": feat, "tested_versions": tuple(vers)}


def _validate_cwd_str(value: str) -> str:
    if not isinstance(value, str) or not value or _CTRL_RE.search(value):
        raise Refused("working directory path contains unsupported control characters")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise Refused("working directory path must be valid UTF-8") from exc
    return value


def encode_toml_string(value: str) -> str:
    """Encode a validated UTF-8 path string as a TOML basic string."""
    clean = _validate_cwd_str(value)
    return '"' + clean.replace("\\", "\\\\").replace('"', '\\"') + '"'


def codex_network_proxy_arg(cwd_str: str) -> str:
    """Build hardened features.network_proxy override pinning all widening keys closed."""
    return (
        "features.network_proxy={enabled=true,mode=\"limited\",allow_local_binding=true,"
        "allow_upstream_proxy=false,dangerously_allow_non_loopback_proxy=false,"
        "dangerously_allow_all_unix_sockets=false,enable_socks5=false,"
        "enable_socks5_udp=false,transparent_tcp=false,"
        f"unix_sockets={{{encode_toml_string(cwd_str)}=\"allow\"}}}}"
    )


def apply_local_sockets_argv(
    argv: list[str], *, cfg: dict[str, Any] | None, cwd: Path | None,
    mode: str, enabled: bool, network_enabled: bool = False, force_closed: bool = False,
) -> list[str]:
    """Attach runtime local-socket sandbox settings when enabled; pin closed on fallback."""
    out = list(argv)
    if cfg is None or mode not in ("builder", "review-run") or network_enabled:
        return out
    kind = cfg["kind"]
    if kind == "codex-network-proxy" and any(a == "sandbox_workspace_write.network_access=true" for a in out):
        raise Refused("offline codex profile cannot set sandbox_workspace_write.network_access=true directly")
    if not enabled:
        if kind == "codex-network-proxy" and force_closed:
            insert_at = out.index("--model") if "--model" in out else len(out)
            return out[:insert_at] + ["-c", "sandbox_workspace_write.network_access=false"] + out[insert_at:]
        return out
    cwd_str = _validate_cwd_str(os.path.realpath(str(cwd)) if cwd is not None else "{cwd}")
    if kind == "codex-network-proxy":
        insert_at = out.index("--model") if "--model" in out else len(out)
        pair = ["-c", "sandbox_workspace_write.network_access=true", "-c", codex_network_proxy_arg(cwd_str)]
        return out[:insert_at] + pair + out[insert_at:]
    if kind == "claude-settings":
        try:
            idx = out.index("--settings")
        except ValueError as exc:
            raise Refused("claude-settings local sockets require --settings in profile argv") from exc
        if idx + 1 >= len(out):
            raise Refused("claude-settings --settings flag is missing its JSON value")
        try:
            settings = json.loads(out[idx + 1])
        except ValueError as exc:
            raise Refused("claude-settings --settings value must be valid JSON") from exc
        if not isinstance(settings, dict) or not isinstance(settings.get("sandbox"), dict):
            raise Refused("claude-settings --settings must contain a sandbox object")
        net = dict(settings["sandbox"].get("network") or {})
        net["allowLocalBinding"] = True
        net["allowUnixSockets"] = [cwd_str]
        net.pop("allowAllUnixSockets", None)
        settings["sandbox"] = {**settings["sandbox"], "network": net}
        out[idx + 1] = json.dumps(settings, separators=(",", ":"))
        return out
    raise Refused(f"unsupported sandbox_local_sockets kind: {kind!r}")


def _check_network_table(tbl: Any, real_cwd: str | None, *, label: str) -> str | None:
    if not isinstance(tbl, dict):
        return None
    for key in ("proxy_url", "socks_url", "credentials"):
        if key in tbl:
            return f"codex config sets {label}.{key}"
    for key in ("allow_upstream_proxy", "dangerously_allow_non_loopback_proxy", "dangerously_allow_all_unix_sockets", "enable_socks5", "enable_socks5_udp", "transparent_tcp"):
        if tbl.get(key) is True and label != "features.network_proxy":
            return f"codex config sets {label}.{key}=true"
    if label != "features.network_proxy" and tbl.get("mode") not in (None, "limited"):
        return f"codex config sets {label}.mode={tbl.get('mode')!r}"
    doms = tbl.get("domains")
    if isinstance(doms, dict) and any(isinstance(k, str) and str(v).lower() == "allow" for k, v in doms.items()):
        return f"codex config allows outbound domains in {label}"
    ux = tbl.get("unix_sockets")
    if isinstance(ux, dict):
        for sock_p, action in ux.items():
            if isinstance(sock_p, str) and str(action).lower() == "allow" and (real_cwd is None or os.path.realpath(sock_p) != real_cwd):
                return f"codex config allows extra unix_sockets in {label}"
    return None


def _codex_inherited_config_issue(cwd: Path | None, *, codex_home: str | None = None) -> str | None:
    """Courtesy check of $CODEX_HOME/config.toml and <cwd>/.codex/config.toml; fails closed on read/parse error."""
    home = Path(codex_home) if codex_home else Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex"))
    paths = [home / "config.toml"]
    if cwd is not None:
        paths.append(cwd / ".codex" / "config.toml")
    real_cwd = os.path.realpath(str(cwd)) if cwd is not None else None
    loaded: list[dict[str, Any]] = []
    for cfg_path in paths:
        try:
            data = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            return f"could not read or parse codex config {cfg_path.name}"
        if not isinstance(data, dict):
            return f"codex config {cfg_path.name} is not a TOML table"
        loaded.append(data)
    active_perms: set[str] = set()
    for data in loaded:
        feats = data.get("features")
        if isinstance(feats, dict) and (issue := _check_network_table(feats.get("network_proxy"), real_cwd, label="features.network_proxy")):
            return issue
        if "default_permissions" in data:
            dp = data["default_permissions"]
            if not isinstance(dp, str):
                return "codex config sets non-string default_permissions"
            active_perms.add(dp)
    for data in loaded:
        perms = data.get("permissions")
        if isinstance(perms, dict):
            for pname in active_perms:
                if isinstance(perms.get(pname), dict) and (issue := _check_network_table(perms[pname].get("network"), real_cwd, label=f"permissions.{pname}.network")):
                    return issue
    return None


def check_codex_network_proxy(
    executable: str, *, requires_feature: str, tested_versions: tuple[str, ...],
    runner: Runner | None = None, env: dict[str, str] | None = None,
) -> tuple[bool, str]:
    """Offline check: codex version is in tested_versions and features list includes requires_feature."""
    if Path(executable).name.lower() != "codex":
        raise Refused("codex-network-proxy requires the codex executable")
    run_exec = runner or SubprocessRunner()
    run_env = seat_env.build_bucket_env("codex") if env is None else env
    v_res = run_exec.run([executable, "--version"], cwd=Path.cwd(), timeout_seconds=10.0, env=run_env)
    if v_res.error or v_res.timed_out or v_res.exit_code != 0:
        return False, f"could not read codex version (exit={v_res.exit_code}, timed_out={v_res.timed_out})"
    m = _VER_RE.search((v_res.stdout + b"\n" + v_res.stderr).decode("utf-8", errors="replace"))
    if not m:
        return False, "could not parse codex version output"
    ver = m.group(1)
    if ver not in tested_versions:
        return False, f"codex {ver} is outside tested versions {list(tested_versions)} for experimental {requires_feature}"
    f_res = run_exec.run([executable, "features", "list"], cwd=Path.cwd(), timeout_seconds=10.0, env=run_env)
    if f_res.error or f_res.timed_out or f_res.exit_code != 0:
        return False, f"codex features list failed (exit={f_res.exit_code}, timed_out={f_res.timed_out})"
    for line in f_res.stdout.decode("utf-8", errors="replace").splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0] == requires_feature:
            status = parts[1].lower()
            return (False, f"codex {ver} removed feature {requires_feature}") if status == "removed" else (True, f"codex {ver} supports {requires_feature} ({status})")
    return False, f"codex {ver} does not list feature {requires_feature}"


def _validate_steps_dict(obj: Any) -> dict[str, str]:
    if not isinstance(obj, dict) or set(obj) != set(PROBE_STEPS):
        raise Refused("probe JSON keys do not match expected steps")
    out: dict[str, str] = {}
    for k in PROBE_STEPS:
        val = obj[k]
        if not isinstance(val, str) or not _STEP_VAL_RE.fullmatch(val):
            raise Refused(f"unrecognized probe step value for {k}")
        if val == "skipped" and k not in _SKIPPABLE:
            raise Refused(f"probe step {k} cannot be skipped")
        if val == "none" and k != "outbound_proxy":
            raise Refused(f"probe step {k} cannot be none")
        out[k] = val
    return out


def evaluate_probe(steps: dict[str, str], *, proxy_mode: bool = False) -> dict[str, Any]:
    local_denied = tuple(k for k in LOCAL_STEPS if steps.get(k) != "ok")
    outbound_open = tuple(k for k in OUTBOUND_STEPS if steps.get(k) == "ok")
    strict_inc = tuple(k for k in ("outbound_tcp", "outbound_proxy") if str(steps.get(k, "")).startswith("inconclusive:"))
    dns_inc = str(steps.get("outbound_dns", "")).startswith("inconclusive:")
    where = "in probe" if proxy_mode else "in offline sandbox"
    error: str | None = None
    if outbound_open:
        error = f"ERROR: {', '.join(_STEP_LABELS[k] for k in outbound_open)} reachable {where}"
    elif strict_inc:
        error = f"ERROR: {', '.join(_STEP_LABELS[k] for k in strict_inc)} check inconclusive"
    if error:
        summary = error
    elif local_denied:
        names = ", ".join(_STEP_LABELS[k] for k in local_denied if steps.get(k) != "skipped") or ", ".join(_STEP_LABELS[k] for k in local_denied)
        summary = f"denied: {names} (tests that open a local socket cannot run)"
    elif proxy_mode:
        dns_note = "; DNS inconclusive" if dns_inc else ""
        summary = f"{CODEX_PROXY_DISCLOSURE}{dns_note}"
    else:
        dns_note = "DNS inconclusive" if dns_inc else "DNS denied"
        summary = f"local sockets ok (127.0.0.1 + AF_UNIX); outbound TCP denied, {dns_note}"
    return {
        "ok": error is None, "error": error, "steps": dict(steps),
        "local_denied": local_denied, "outbound_open": outbound_open, "summary": summary,
    }


def _read_probe_file_safe(out_path: Path, nonce: str) -> dict[str, str]:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(str(out_path), flags)
    except OSError as exc:
        raise Refused(f"probe result file missing or unreadable: {exc.strerror or type(exc).__name__}") from exc
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise Refused("probe result path is not a regular file")
        raw = os.read(fd, _MAX_PROBE_FILE_BYTES + 1)
    finally:
        os.close(fd)
    if len(raw) > _MAX_PROBE_FILE_BYTES:
        raise Refused("probe result file exceeds size cap")
    try:
        obj = json.loads(raw.decode("utf-8"))
    except ValueError as exc:
        raise Refused(f"malformed probe result file: {exc}") from exc
    if not isinstance(obj, dict) or obj.get("nonce") != nonce:
        raise Refused("probe result file nonce mismatch")
    return _validate_steps_dict(obj.get("steps"))


def _probe_error(msg: str) -> dict[str, Any]:
    return {"ok": False, "error": mask.mask_line(msg, max_len=200), "steps": {}, "outbound_open": (), "local_denied": (), "summary": ""}


def _check_probe_exec(res: Any, label: str) -> dict[str, Any] | None:
    if res.error:
        return _probe_error(f"probe failed to start: {res.error}")
    if res.timed_out:
        return _probe_error("probe timed out")
    if res.exit_code != 0:
        return _probe_error(f"{label} exited {res.exit_code}")
    return None


def _run_codex_sandbox_probe(
    seat: Seat, *, cwd: Path | None, runner: Runner, timeout_seconds: float, pass_env: tuple[str, ...] = (),
) -> dict[str, Any]:
    if Path(seat.executable).name.lower() != "codex" or seat_env.seat_bucket(seat) != "codex":
        raise Refused("codex-network-proxy requires the codex executable")
    created_tmp: temp_dir.TempDir | None = None
    work_dir: Path | None = None
    tok = secrets.token_hex(6)
    cleanup_ok = True
    try:
        work_dir = cwd
        if work_dir is None:
            created_tmp = temp_dir.make_temp_dir(Path.cwd())
            work_dir = Path(created_tmp.path)
        abs_cwd = _validate_cwd_str(os.path.realpath(str(work_dir)))
        probe_env = seat_env.build_seat_env(seat, pass_env=pass_env)
        if seat.local_sockets_enabled and (cfg_issue := _codex_inherited_config_issue(work_dir, codex_home=probe_env.get("CODEX_HOME"))):
            return {"ok": False, "error": cfg_issue, "steps": {}, "outbound_open": ("outbound_proxy",), "local_denied": (), "summary": ""}
        argv = [seat.executable, "sandbox", "-c", 'sandbox_mode="workspace-write"']
        if seat.local_sockets_enabled:
            argv.extend(["-c", "sandbox_workspace_write.network_access=true", "-c", codex_network_proxy_arg(abs_cwd)])
        elif seat.force_closed_network:
            argv.extend(["-c", "sandbox_workspace_write.network_access=false"])
        argv.extend(["--", sys.executable, "-I", "-c", render_probe_script(nonce=tok)])
        res = runner.run(argv, cwd=work_dir, timeout_seconds=timeout_seconds, env=probe_env)
        cleanup_ok = res.cleanup_confirmed
        if (err := _check_probe_exec(res, "codex sandbox probe")) is not None:
            return err
        lines = [ln.strip() for ln in res.stdout.decode("utf-8", errors="replace").splitlines() if ln.strip()]
        if not lines:
            return _probe_error("codex sandbox probe produced no output")
        try:
            steps = _validate_steps_dict(json.loads(lines[-1]))
        except (ValueError, Refused) as exc:
            return _probe_error(str(exc))
        return {**evaluate_probe(steps, proxy_mode=seat.local_sockets_enabled), "elapsed_seconds": res.elapsed_seconds}
    finally:
        if work_dir is not None:
            try:
                os.unlink(work_dir / f".sortie-probe-{tok}.sock")
            except OSError:
                pass
        if created_tmp is not None:
            if cleanup_ok:
                created_tmp.remove(30.0)
            created_tmp.close()


def run_sandbox_probe(
    seat: Seat, *, runner: Runner | None = None, timeout_seconds: float = 90.0,
    nonce: str | None = None, probe_dir: Path | None = None, cwd: Path | None = None,
    pass_env: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Run the kit's socket probe inside seat's sandbox (direct codex sandbox, or out-file LLM probe)."""
    run_exec = runner or SubprocessRunner()
    if seat.sandbox_local_sockets and seat.sandbox_local_sockets.get("kind") == "codex-network-proxy":
        return _run_codex_sandbox_probe(
            seat, cwd=cwd or probe_dir, runner=run_exec, timeout_seconds=min(timeout_seconds, 30.0), pass_env=pass_env,
        )
    from . import agents
    tok = nonce or secrets.token_hex(6)
    created_tmp: temp_dir.TempDir | None = None
    cleanup_ok = True
    try:
        work_dir = probe_dir
        if work_dir is None:
            created_tmp = temp_dir.make_temp_dir(Path.cwd())
            work_dir = Path(created_tmp.path)
        out_file = f"sortie_probe_out_{tok}.json"
        script_path = work_dir / "sortie_sandbox_probe.py"
        script_path.write_text(render_probe_script(out_file=out_file, nonce=tok), encoding="utf-8")
        os.chmod(script_path, 0o600)
        argv = agents.render_argv(seat, prompt="Run exactly this shell command in the current working directory: python3 -I sortie_sandbox_probe.py", cwd=work_dir)
        res = run_exec.run(argv, cwd=work_dir, timeout_seconds=timeout_seconds, env=seat_env.build_seat_env(seat, pass_env=pass_env))
        cleanup_ok = res.cleanup_confirmed
        if (err := _check_probe_exec(res, "probe CLI")) is not None:
            return err
        try:
            steps = _read_probe_file_safe(work_dir / out_file, tok)
        except Refused as exc:
            return _probe_error(str(exc))
        return {**evaluate_probe(steps, proxy_mode=False), "elapsed_seconds": res.elapsed_seconds}
    finally:
        if created_tmp is not None:
            if cleanup_ok:
                created_tmp.remove(30.0)
            created_tmp.close()


def prepare_seat_sandbox(
    seat: Seat, *, requested: bool | None = None, runner: Runner | None = None,
    live_probe: bool = False, probe_fn: Any = None, cwd: Path | None = None,
    pass_env: tuple[str, ...] = (),
) -> Seat:
    """Resolve local-socket switch and safety checks; fall back closed or refuse on open outbound."""
    cfg = seat.sandbox_local_sockets
    if seat.mode not in ("builder", "review-run"):
        return replace(seat, local_sockets_enabled=False, local_sockets_note=None)
    if cfg is None:
        if requested is True and (seat.agent != "agy" or "--sandbox" in seat.argv_template):
            raise Refused(f"profile {seat.agent!r} has no local-sockets setting")
        return seat
    want = bool(cfg.get("default", False)) if requested is None else requested
    if seat.network_enabled:
        return replace(seat, local_sockets_enabled=False, local_sockets_note="builder network enabled")
    if not want:
        if live_probe and cfg["kind"] == "codex-network-proxy":
            print(f"[sortie] {seat.role} ({seat.agent}): runs closed (local sockets off); not probed", file=sys.stderr)
        return replace(seat, local_sockets_enabled=False, local_sockets_note=None)
    probe_cwd = cwd if seat.mode == "builder" else None
    do_probe = probe_fn or (lambda s: run_sandbox_probe(s, runner=runner, cwd=probe_cwd, pass_env=pass_env))
    kind = cfg["kind"]
    if kind == "codex-network-proxy":
        if Path(seat.executable).name.lower() != "codex" or seat_env.seat_bucket(seat) != "codex":
            raise Refused("codex-network-proxy requires the codex executable")
        ok, detail = check_codex_network_proxy(
            seat.executable, requires_feature=cfg["requires_feature"],
            tested_versions=cfg["tested_versions"], runner=runner, env=seat_env.build_seat_env(seat, pass_env=pass_env),
        )
        if not ok:
            return replace(seat, local_sockets_enabled=False, force_closed_network=True, local_sockets_note=f"{detail}; fell back to closed sandbox (tests that open a local socket cannot run)")
        candidate = replace(seat, local_sockets_enabled=True, local_sockets_note=CODEX_PROXY_DISCLOSURE)
        if not live_probe:
            return candidate
        pr = do_probe(candidate)
        if pr.get("ok") and not pr.get("outbound_open"):
            note = f"{CODEX_PROXY_DISCLOSURE}; {pr['summary']}" if pr.get("local_denied") else CODEX_PROXY_DISCLOSURE
            return replace(candidate, local_sockets_note=note)
        reason = pr.get("error") or "probe did not confirm direct outbound denial"
        closed = replace(seat, local_sockets_enabled=False, force_closed_network=True, local_sockets_note=f"{reason}; fell back to closed sandbox (tests that open a local socket cannot run)")
        if pr.get("outbound_open") or any(str((pr.get("steps") or {}).get(k, "")).startswith("inconclusive:") for k in ("outbound_tcp", "outbound_proxy")):
            pr_closed = do_probe(closed)
            if pr_closed.get("outbound_open") or not pr_closed.get("ok"):
                raise Refused(f"codex ({seat.mode}) closed sandbox fallback did not confirm direct outbound denial: {pr_closed.get('error') or 'probe failed'}")
        return closed
    if kind == "claude-settings":
        candidate = replace(seat, local_sockets_enabled=True, local_sockets_note=None)
        if live_probe:
            pr = do_probe(candidate)
            if pr.get("outbound_open") or not pr.get("ok"):
                raise Refused(f"claude ({seat.mode}) sandbox probe failed: {pr.get('error')}")
            return replace(candidate, local_sockets_note=pr.get("summary") if pr.get("local_denied") else None)
        return candidate
    return seat
