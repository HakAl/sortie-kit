"""CLI entry point for sortie-kit v2: `sortie run`, `sortie doctor`, `sortie report`."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import shutil
import sys
from typing import Callable

from . import __version__, agents, loop, mask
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
    run_p.add_argument("--max-repairs", type=int, default=2, help="Max repair rounds after initial review (default: 2)")
    run_p.add_argument("--builder-network", action="store_true", help="Enable network access for builder if profile supports it")
    run_p.add_argument("--reviewer-reads", action="store_true", help="Use read-only reviewer instead of sandboxed executable reviewer")
    run_p.add_argument("--allow-same-family", action="store_true", help="Allow reviewer from the same model family as builder")
    run_p.add_argument("--family", action="append", default=[], help="Model family override: builder=FAM or reviewer=FAM")
    run_p.add_argument("--setup-cmd", default=None, help="Optional shell command to prepare candidate/ before executable review")
    run_p.add_argument("--test-cmd", default=None, help="Optional test command stated in executable REVIEW.md (not run by host)")
    run_p.add_argument("--out", type=Path, default=None, help="Output directory for logs and reports")
    run_p.add_argument("--dry-run", action="store_true", help="Validate seats and print exact commands without running")

    sub.add_parser("doctor", help="Check installed agent CLIs and executable-review capability")

    rep_p = sub.add_parser("report", help="Print summary from a completed run directory")
    rep_p.add_argument("run_dir", type=Path, help="Path to a run output directory containing report.json")
    return parser


def _cmd_doctor(*, which: Callable[[str], str | None] = shutil.which, stream=None) -> int:
    out = stream or sys.stdout
    out.write(f"sortie-kit {__version__}\n")
    installed = 0
    run_capable = 0
    for name in agents.list_builtin_names():
        profile = agents.load_profile(name)
        exe = which(profile["executable"])
        can_run = profile["review_run_argv"] is not None
        status = exe if exe else "not found"
        if exe:
            installed += 1
            if can_run:
                run_capable += 1
        out.write(
            f"  {name:8s} executable={status}  review-run={'yes' if can_run else 'no (read-only)'}\n"
        )
    out.write(f"Summary: {installed} CLI(s) installed, {run_capable} executable-review capable\n")
    return 0 if installed > 0 else 1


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
    runner=None, git_ops=None, admission=None,
) -> int:
    if args.max_repairs < 0 or args.max_repairs > 10:
        raise Refused("--max-repairs must be between 0 and 10")
    families = _parse_family_overrides(args.family)
    duration_s = parse_duration(args.duration)
    review_limit_s = parse_duration(args.review_limit)
    test_cmd = validate_test_cmd(args.test_cmd)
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
    config = RunConfig(
        repo=args.repo, direction_path=args.direction, builder=builder, reviewer=reviewer,
        duration_seconds=duration_s, review_limit_seconds=review_limit_s,
        max_repairs=args.max_repairs, setup_cmd=args.setup_cmd, test_cmd=test_cmd, out_dir=args.out,
        dry_run=bool(args.dry_run), same_family_review=same_family,
    )
    report = loop.run_loop(config, runner=runner, git_ops=git_ops, admission=admission)
    if config.dry_run:
        return 0
    sys.stdout.write(loop.render_report_md(report))
    nc, disc = int(report.get("accepted_not_checked") or 0), int(report.get("accepted_disclosed") or 0)
    if report.get("accepted") and (nc or disc):
        print(
            f"sortie: warning: accepted with {nc} not_checked, {disc} disclosed requirement(s); review report before merging",
            file=sys.stderr,
        )
    return 0 if report.get("accepted") else 1


def main(
    argv: list[str] | None = None,
    *,
    which: Callable[[str], str | None] = shutil.which,
    runner=None,
    git_ops=None,
    admission=None,
) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2
    try:
        if args.command == "doctor":
            return _cmd_doctor(which=which)
        if args.command == "report":
            return _cmd_report(args.run_dir)
        if args.command == "run":
            return _cmd_run(args, which=which, runner=runner, git_ops=git_ops, admission=admission)
        return 2
    except Refused as exc:
        print(f"sortie: refused: {mask.mask_line(str(exc), max_len=400)}", file=sys.stderr)
        return 2
