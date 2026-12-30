"""CLI entry point for sortie-kit v2: `sortie run`, `sortie doctor`, `sortie report`."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import shutil
import sys
from typing import Callable

from . import __version__, agents, compat_phase, loop, mask, protected_paths, repair_auth, review_gate, sandbox_probe, seat_env, verify_gate
from .models import DEFAULT_REVIEW_LIMIT, Refused, RunConfig, parse_duration, validate_test_cmd


def _parse_family_overrides(items: list[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for item in items:
        role, sep, fam = item.partition("=")
        role = role.strip().lower()
        fam = fam.strip().lower()
        if not sep or role not in ("builder", "reviewer") or not fam or role in out:
            raise Refused("use --family builder=FAMILY or --family reviewer=FAMILY (each at most once)")
        out[role] = fam
    return out


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="sortie",
        description="Lean build + executable-review + bounded-repair loop for coding agent CLIs.",
    )
    parser.add_argument("--version", action="version", version=f"sortie-kit {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    run_p = sub.add_parser("run", help="Run a build -> review -> repair loop on a local Git repo")
    run_p.add_argument("repo", type=Path, help="Path to target Git repository")
    run_p.add_argument("direction", type=Path, help="Path to direction markdown file")
    run_p.add_argument("--builder", required=True, help="Builder seat AGENT[:MODEL] (e.g. codex:gpt-6.1-sol)")
    run_p.add_argument("--reviewer", default=None, help="Reviewer seat AGENT[:MODEL] (auto-picked cross-family if omitted)")
    run_p.add_argument("--duration", default="30m", help="Total wall-clock budget (default: 30m)")
    run_p.add_argument("--review-limit", default=DEFAULT_REVIEW_LIMIT, help=f"Per-review timeout (default: {DEFAULT_REVIEW_LIMIT})")
    run_p.add_argument("--max-repairs", type=int, default=None, help="Max repair rounds after initial review (default: 2; 0 with --review-existing)")
    run_p.add_argument("--builder-network", action="store_true", help="Enable network access for builder if profile supports it")
    run_p.add_argument("--reviewer-reads", action="store_true", help="Use read-only reviewer instead of sandboxed executable reviewer")
    run_p.add_argument("--allow-same-family", action="store_true", help="Allow reviewer from the same model family as builder")
    run_p.add_argument("--family", action="append", default=[], help="Model family override: builder=FAM or reviewer=FAM")
    run_p.add_argument("--setup-cmd", default=None, help="Optional shell command to prepare candidate/ before executable review (and before --verify-repair-cmd when enabled)")
    run_p.add_argument("--test-cmd", default=None, help="Optional test command stated in executable REVIEW.md (not run by host)")
    run_p.add_argument("--verify-repair-cmd", default=None, metavar="CMD", help="Optional host shell command run in disposable candidate/ on C0 and ACCEPTed repairs to veto regressions")
    run_p.add_argument("--verify-timeout", default=None, metavar="DURATION", help=f"Per-command timeout for --verify-repair-cmd (default: {verify_gate.DEFAULT_VERIFY_TIMEOUT})")
    run_p.add_argument("--out", type=Path, default=None, help="Output directory for logs and reports")
    ls_grp = run_p.add_mutually_exclusive_group()
    ls_grp.add_argument("--local-sockets", dest="local_sockets", action="store_true", default=None, help="Allow local sockets in sandbox (claude default: on, codex default: off, agy: refused)")
    ls_grp.add_argument("--no-local-sockets", dest="local_sockets", action="store_false", help="Keep local sockets off in sandbox")
    run_p.add_argument("--probe-sandbox", action="store_true", help="Run live sandbox socket probe before starting")
    run_p.add_argument("--pass-env", action="append", default=[], metavar="NAME", help="Pass an exact environment variable name to seats, setup_cmd, and verify_repair_cmd (repeatable; no patterns or reserved names)")
    run_p.add_argument("--review-existing", default=None, metavar="BASE", help="Review existing HEAD against BASE commit (skips round 0 build; defaults --max-repairs to 0 unless set explicitly)")
    run_p.add_argument("--review-when", choices=review_gate.REVIEW_WHEN_CHOICES, default="always", help="When to run review after round 0 build: always (default), auto (skip tiny clean diffs), or never")
    run_p.add_argument("--review-min-lines", type=int, default=None, metavar="N", help=f"With --review-when auto, minimum changed lines that trigger review (default: {review_gate.DEFAULT_REVIEW_MIN_LINES})")
    run_p.add_argument("--review-min-bytes", type=int, default=None, metavar="N", help=f"With --review-when auto, minimum patch bytes that trigger review (default: {review_gate.DEFAULT_REVIEW_MIN_BYTES})")
    run_p.add_argument("--review-max-skip-files", type=int, default=None, metavar="N", help=f"With --review-when auto, maximum touched files allowed to skip review (default: {review_gate.DEFAULT_REVIEW_MAX_SKIP_FILES})")
    run_p.add_argument("--repair-scope", type=Path, default=None, metavar="PATH", help="Optional trusted sortie.repair_scope.v1 JSON file outside the repo (binds protected behaviors and protected paths)")
    run_p.add_argument("--dry-run", action="store_true", help="Validate seats and print exact commands without running")

    doc_p = sub.add_parser("doctor", help="Check installed agent CLIs and probe sandbox socket isolation")
    doc_p.add_argument("--profile", action="append", default=[], help="Profile name to check/probe (repeatable; defaults to built-ins)")
    doc_p.add_argument("--role", choices=("builder", "review-run", "both"), default="both", help="Seat role(s) to probe (default: both)")
    doc_ls = doc_p.add_mutually_exclusive_group()
    doc_ls.add_argument("--local-sockets", dest="local_sockets", action="store_true", default=None, help="Probe with local sockets enabled")
    doc_ls.add_argument("--no-local-sockets", dest="local_sockets", action="store_false", help="Probe with local sockets off")
    doc_p.add_argument("--pass-env", action="append", default=[], metavar="NAME", help="Pass an exact environment variable name to sandbox probes (repeatable)")
    doc_p.add_argument("--no-probe", action="store_true", help="Check installed CLIs only without running live sandbox probes")

    rep_p = sub.add_parser("report", help="Print summary from a completed run directory")
    rep_p.add_argument("run_dir", type=Path, help="Path to a run output directory containing report.json")
    return parser


def _is_sandboxed_argv(argv: tuple[str, ...] | None) -> bool:
    if not argv:
        return False
    if "--sandbox" in argv:
        return True
    if "--settings" in argv and (idx := argv.index("--settings")) + 1 < len(argv):
        try:
            obj = json.loads(argv[idx + 1])
            return isinstance(obj, dict) and isinstance(obj.get("sandbox"), dict) and obj["sandbox"].get("enabled") is True
        except ValueError:
            return False
    return False


def _short_step(val: str | None) -> str:
    if val in ("ok", "none"):
        return val
    if val == "skipped":
        return "skip"
    if isinstance(val, str) and val.startswith("denied"):
        return "DENIED"
    return "INC" if isinstance(val, str) and val.startswith("inconclusive") else "err"


def _cmd_doctor(
    *, profiles: list[str] | None = None, role: str = "both", probe: bool = True,
    local_sockets: bool | None = None, pass_env: list[str] | tuple[str, ...] = (),
    which: Callable[[str], str | None] = shutil.which, runner=None, probe_fn=None, stream=None,
) -> int:
    clean_pass = seat_env.validate_pass_env(pass_env)
    out = stream or sys.stdout
    out.write(f"sortie-kit {__version__}\n")
    selected = list(profiles) if profiles else list(agents.list_builtin_names())
    installed_profiles: list[tuple[str, dict]] = []
    installed, run_capable, had_error = 0, 0, False
    for name in selected:
        profile = agents.load_profile(name)
        exe = which(profile["executable"])
        can_run = profile["review_run_argv"] is not None
        if exe:
            installed += 1
            installed_profiles.append((name, profile))
            run_capable += int(can_run)
        elif profiles:
            had_error = True
        out.write(f"  {name:8s} executable={exe or 'not found'}  review-run={'yes' if can_run else 'no (read-only)'}\n")
    out.write(f"Summary: {installed} CLI(s) installed, {run_capable} executable-review capable\n")
    if not probe or not installed_profiles:
        return 0 if (installed > 0 and not had_error) else 1
    roles = ("builder", "review-run") if role == "both" else (role,)
    out.write("Sandbox socket probes:\n")
    for name, profile in installed_profiles:
        for rname in roles:
            if rname == "builder":
                if not _is_sandboxed_argv(profile.get("headless_argv")):
                    out.write(f"  {name:8s} [builder   ] unsandboxed (headless_argv has no sandbox); skipped\n")
                    continue
                seat = agents.resolve_builder(name, which=which)
            else:
                if profile.get("review_run_argv") is None:
                    out.write(f"  {name:8s} [review-run] no executable review profile; skipped\n")
                    continue
                seat = agents._seat_for_reviewer_profile(profile, None, True, None, which)
            req = local_sockets if (profiles or name != "agy") else None
            seat_env.validate_pass_env_against_seats(clean_pass, (seat,))
            seat = sandbox_probe.prepare_seat_sandbox(seat, requested=req, runner=runner, live_probe=False, pass_env=clean_pass)
            pr = probe_fn(seat) if probe_fn is not None else sandbox_probe.run_sandbox_probe(seat, runner=runner, pass_env=clean_pass)
            if seat.local_sockets_note and not seat.local_sockets_enabled:
                out.write(f"  {name:8s} [{rname:10s}] note: {seat.local_sockets_note}\n")
            steps = pr.get("steps") or {}
            if steps:
                tcp_s = "/".join(_short_step(steps.get(k)) for k in ("tcp_127_bind", "tcp_127_listen", "tcp_127_connect"))
                ux_s = "/".join(_short_step(steps.get(k)) for k in ("unix_cwd_bind", "unix_cwd_listen", "unix_cwd_connect"))
                px = f"  outbound_proxy={_short_step(steps.get('outbound_proxy'))}" if steps.get("outbound_proxy") not in (None, "none") else ""
                out.write(f"  {name:8s} [{rname:10s}] 127.0.0.1={tcp_s}  unix={ux_s}  outbound_tcp={_short_step(steps.get('outbound_tcp'))}  outbound_dns={_short_step(steps.get('outbound_dns'))}{px}\n")
                out.write(f"             -> {pr.get('summary') or pr.get('error')}\n")
            else:
                out.write(f"  {name:8s} [{rname:10s}] ERROR: {pr.get('error') or 'probe failed'}\n")
            had_error = had_error or not pr.get("ok") or bool(pr.get("outbound_open"))
    return 0 if (installed > 0 and not had_error) else 1


def _cmd_report(run_dir: Path, *, stream=None) -> int:
    out = stream or sys.stdout
    report_json = run_dir / "report.json"
    if not report_json.is_file():
        raise Refused(f"report.json not found in {run_dir}")
    try:
        data = json.loads(report_json.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("report.json must be a JSON object")
        rendered = loop.render_report_md(data)
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise Refused(f"malformed report.json in {run_dir}: {exc}") from exc
    out.write(rendered)
    return 0


def _cmd_run(
    args: argparse.Namespace, *, which: Callable[[str], str | None] = shutil.which,
    runner=None, git_ops=None, admission=None, sandbox_check=None, compat_runner=None,
) -> int:
    max_repairs = (0 if args.review_existing is not None else 2) if args.max_repairs is None else args.max_repairs
    if max_repairs < 0 or max_repairs > 10:
        raise Refused("--max-repairs must be between 0 and 10")
    review_when = getattr(args, "review_when", "always")
    review_min_lines = getattr(args, "review_min_lines", None)
    review_min_bytes = getattr(args, "review_min_bytes", None)
    review_max_skip_files = getattr(args, "review_max_skip_files", None)
    review_gate.validate_review_policy_args(
        review_when=review_when, min_lines=review_min_lines, min_bytes=review_min_bytes,
        max_skip_files=review_max_skip_files, review_existing=args.review_existing,
        has_repair_scope=(args.repair_scope is not None),
        has_verify_cmd=(getattr(args, "verify_repair_cmd", None) is not None),
    )
    families = _parse_family_overrides(args.family)
    duration_s = parse_duration(args.duration)
    review_limit_s = parse_duration(args.review_limit)
    test_cmd = validate_test_cmd(args.test_cmd)
    verify_cmd, verify_timeout_s = verify_gate.validate_verify_args(
        verify_repair_cmd=getattr(args, "verify_repair_cmd", None),
        verify_timeout=getattr(args, "verify_timeout", None),
        max_repairs=max_repairs,
    )
    pass_env = seat_env.validate_pass_env(getattr(args, "pass_env", ()))
    executable_review = not args.reviewer_reads

    builder = agents.resolve_builder(
        args.builder, network=bool(args.builder_network),
        family_override=families.get("builder"), which=which,
    )
    reviewer, same_family = agents.resolve_reviewer(
        args.reviewer, builder, executable_review=executable_review,
        allow_same_family=bool(args.allow_same_family),
        family_override=families.get("reviewer"), which=which,
    )
    seat_env.validate_pass_env_against_seats(pass_env, (builder, reviewer))
    is_dry = bool(args.dry_run)
    requested_ls = getattr(args, "local_sockets", None)
    probe_all = bool(getattr(args, "probe_sandbox", False)) and not is_dry
    if not is_dry or args.repair_scope is not None:
        if not args.repo.is_dir():
            raise Refused(f"repository directory does not exist: {args.repo}")
        if not args.direction.is_file():
            raise Refused(f"direction file not found: {args.direction}")
    loaded_scope: repair_auth.RepairScope | None = None
    preloaded_scope_error: tuple[str, str] | None = None
    preloaded_compat_preflight = None
    if args.repair_scope is not None:
        pre_git = git_ops or loop.RealGitOps()
        repo_res = args.repo.resolve()
        forbidden_roots = loop._require_repo_root(pre_git, repo_res, timeout=10.0)
        dir_bytes = args.direction.resolve().read_bytes()
        pre_head = pre_git.head(repo_res, timeout=30.0)
        pre_base = (
            pre_git.resolve_commit(repo_res, args.review_existing, timeout=30.0)
            if args.review_existing is not None
            else pre_head
        )
        pre_branch = pre_git.branch_name(repo_res, timeout=10.0) if hasattr(pre_git, "branch_name") else ""
        if args.out is not None:
            raw_decl, raw_unparseable = repair_auth.extract_raw_protected_paths(
                args.repair_scope, None, repo_res, extra_forbidden_roots=forbidden_roots,
            )
            protected_paths.check_out_dir_overlap(args.out, repo_res, raw_decl, refuse_any_in_repo=raw_unparseable)
        try:
            raw_scope = repair_auth.load_repair_scope(
                args.repair_scope, repo=repo_res, direction_bytes=dir_bytes, base_commit=pre_base,
                extra_forbidden_roots=forbidden_roots, reviewer_reads=(reviewer.mode == "review-read"),
            )
            loaded_scope, _, _ = protected_paths.bind_and_validate_scope(
                raw_scope, git=pre_git, repo=repo_res, base_commit=pre_base,
                candidate_head=pre_head, supplied_mode=(args.review_existing is not None),
                branch=pre_branch, timeout=15.0,
            )
            if args.out is not None and loaded_scope.protected_paths:
                protected_paths.check_out_dir_overlap(args.out, repo_res, loaded_scope.protected_paths)
        except repair_auth.RepairScopeError as exc:
            if is_dry:
                raise Refused(f"{exc.stop_reason}: {exc}") from exc
            preloaded_scope_error = (exc.stop_reason, mask.mask_line(str(exc), max_len=300))
        if preloaded_scope_error is None and loaded_scope is not None and loaded_scope.compatibility is not None:
            preloaded_compat_preflight = compat_phase.run_cli_compat_preflight(
                scope=loaded_scope, is_dry=is_dry, duration_seconds=duration_s, compat_runner=compat_runner,
            )
    if preloaded_scope_error is None and (preloaded_compat_preflight is None or preloaded_compat_preflight.ok):
        for idx, seat in enumerate((builder, reviewer)):
            want_probe_flag = bool(getattr(args, "probe_sandbox", False))
            skip_rev_probe = idx == 1 and review_when == "never" and not want_probe_flag
            want_codex_proxy = _needs_live_proxy_probe(seat, requested_ls)
            live_flag = False if skip_rev_probe else (probe_all or (not is_dry and want_codex_proxy))
            if callable(sandbox_check):
                seat = sandbox_check(seat, requested=requested_ls, live_probe=live_flag)
            elif (is_dry or skip_rev_probe) and want_codex_proxy:
                note = (
                    "review skipped (--review-when never); reviewer sandbox not probed"
                    if skip_rev_probe
                    else "codex experimental network_proxy is probed at run start (closed sandbox shown in dry-run)"
                )
                seat = sandbox_probe.replace(seat, local_sockets_enabled=False, local_sockets_note=note)
            else:
                seat = sandbox_probe.prepare_seat_sandbox(
                    seat, requested=requested_ls, runner=runner,
                    live_probe=live_flag, cwd=args.repo, pass_env=pass_env,
                )
            if idx == 0:
                builder = seat
            else:
                reviewer = seat
    config = RunConfig(
        repo=args.repo, direction_path=args.direction, builder=builder, reviewer=reviewer,
        duration_seconds=duration_s, review_limit_seconds=review_limit_s,
        max_repairs=max_repairs, setup_cmd=args.setup_cmd, test_cmd=test_cmd, out_dir=args.out,
        dry_run=is_dry, same_family_review=same_family, review_existing_base=args.review_existing,
        pass_env=pass_env, repair_scope_path=args.repair_scope, repair_scope=loaded_scope,
        verify_repair_cmd=verify_cmd, verify_timeout_seconds=verify_timeout_s,
        review_when=review_when, review_min_lines=review_min_lines,
        review_min_bytes=review_min_bytes, review_max_skip_files=review_max_skip_files,
    )
    report = loop.run_loop(
        config, runner=runner, git_ops=git_ops, admission=admission,
        preloaded_scope_error=preloaded_scope_error,
        compat_runner=compat_runner, preloaded_compat_preflight=preloaded_compat_preflight,
    )
    if config.dry_run:
        return 0
    sys.stdout.write(loop.render_report_md(report))
    nc, disc = int(report.get("accepted_not_checked") or 0), int(report.get("accepted_disclosed") or 0)
    if report.get("accepted") and (nc or disc):
        print(
            f"sortie: warning: accepted with {nc} not_checked, {disc} disclosed requirement(s); review report before merging",
            file=sys.stderr,
        )
    skip_ok = (
        report.get("review_skipped") is True
        and report.get("stop_reason") == review_gate.STOP_REVIEW_SKIPPED
        and not report.get("host_error")
    )
    return 0 if (report.get("accepted") is True or skip_ok) else 1


def _needs_live_proxy_probe(seat, requested_ls: bool | None) -> bool:
    cfg = seat.sandbox_local_sockets
    if not (cfg and cfg.get("kind") == "codex-network-proxy" and not seat.network_enabled and seat.mode in ("builder", "review-run")):
        return False
    return bool(cfg.get("default", False)) if requested_ls is None else bool(requested_ls)


def main(
    argv: list[str] | None = None,
    *,
    which: Callable[[str], str | None] = shutil.which,
    runner=None,
    git_ops=None,
    admission=None,
    sandbox_check=None,
    doctor_probe_fn=None,
    compat_runner=None,
) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2
    try:
        if args.command == "doctor":
            return _cmd_doctor(
                profiles=args.profile, role=args.role, probe=not args.no_probe,
                local_sockets=args.local_sockets, pass_env=args.pass_env,
                which=which, runner=runner, probe_fn=doctor_probe_fn,
            )
        if args.command == "report":
            return _cmd_report(args.run_dir)
        if args.command == "run":
            return _cmd_run(
                args, which=which, runner=runner, git_ops=git_ops,
                admission=admission, sandbox_check=sandbox_check, compat_runner=compat_runner,
            )
        return 2
    except Refused as exc:
        print(f"sortie: refused: {mask.mask_line(str(exc), max_len=400)}", file=sys.stderr)
        return 2
