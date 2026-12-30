"""Argument parser definitions for the sortie CLI."""
from __future__ import annotations

import argparse
from pathlib import Path

from . import __version__, review_gate, verify_gate
from .models import DEFAULT_REVIEW_LIMIT, Refused


def parse_family_overrides(items: list[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for item in items:
        role, sep, fam = item.partition("=")
        role = role.strip().lower()
        fam = fam.strip().lower()
        if not sep or role not in ("builder", "reviewer") or not fam or role in out:
            raise Refused("use --family builder=FAMILY or --family reviewer=FAMILY (each at most once)")
        out[role] = fam
    return out


def _add_shared_execution_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--reviewer", default=None, help="Reviewer seat AGENT[:MODEL] (auto-picked if omitted)")
    p.add_argument("--duration", default="30m", help="Total wall-clock budget (default: 30m)")
    p.add_argument("--review-limit", default=DEFAULT_REVIEW_LIMIT, help=f"Per-review timeout (default: {DEFAULT_REVIEW_LIMIT})")
    p.add_argument("--builder-network", action="store_true", help="Enable network access for builder if profile supports it")
    p.add_argument("--reviewer-reads", action="store_true", help="Use read-only reviewer instead of sandboxed executable reviewer")
    p.add_argument("--allow-same-family", action="store_true", help="Allow reviewer from the same model family as builder")
    p.add_argument("--family", action="append", default=[], help="Model family override: builder=FAM or reviewer=FAM")
    p.add_argument("--setup-cmd", default=None, help="Optional shell command to prepare candidate/ before executable review (and before --verify-repair-cmd when enabled)")
    p.add_argument("--test-cmd", default=None, help="Optional test command stated in executable REVIEW.md (not run by host)")
    p.add_argument("--verify-repair-cmd", default=None, metavar="CMD", help="Optional host shell command run in disposable candidate/ on C0 and ACCEPTed repairs to veto regressions")
    p.add_argument("--verify-timeout", default=None, metavar="DURATION", help=f"Per-command timeout for --verify-repair-cmd (default: {verify_gate.DEFAULT_VERIFY_TIMEOUT})")
    p.add_argument("--out", type=Path, default=None, help="Output directory for logs and reports")
    ls_grp = p.add_mutually_exclusive_group()
    ls_grp.add_argument("--local-sockets", dest="local_sockets", action="store_true", default=None, help="Allow local sockets in sandbox (claude default: on, codex default: off, agy: refused)")
    ls_grp.add_argument("--no-local-sockets", dest="local_sockets", action="store_false", help="Keep local sockets off in sandbox")
    p.add_argument("--probe-sandbox", action="store_true", help="Run live sandbox socket probe before starting")
    p.add_argument("--pass-env", action="append", default=[], metavar="NAME", help="Pass an exact environment variable name to seats, setup_cmd, and verify_repair_cmd (repeatable; no patterns or reserved names)")
    p.add_argument("--repair-scope", type=Path, default=None, metavar="PATH", help="Optional trusted sortie.repair_scope.v1 JSON file outside the repo (binds protected behaviors and protected paths)")
    p.add_argument("--dry-run", action="store_true", help="Validate seats and print exact commands without running")
    p.add_argument("-v", "--verbose", action="store_true", help="Print full command templates before running and full Markdown report on stdout")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="sortie",
        description="Give your coding agent's work a second opinion from an agent that can run it.",
    )
    parser.add_argument("--version", action="version", version=f"sortie-kit {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    rev_p = sub.add_parser("review", help="Review an existing commit (and optionally repair with --fix)")
    rev_p.add_argument("repo", nargs="?", type=Path, default=Path("."), help="Path to target Git repository (default: current directory)")
    rev_p.add_argument("--brief", dest="direction", required=True, type=Path, metavar="PATH", help="Path to task brief markdown file")
    rev_p.add_argument("--base", dest="review_existing", default="HEAD~1", metavar="REF", help="Base commit to compare HEAD against (default: HEAD~1)")
    rev_p.add_argument("--fix", action="store_true", help="Run bounded repair rounds if review requests changes (default: review only)")
    rev_p.add_argument("--builder", default=None, help="Builder seat AGENT[:MODEL] for --fix repairs (auto-picked if omitted)")
    rev_p.add_argument("--max-repairs", type=int, default=None, help="Max repair rounds after initial review (default: 0, or 2 with --fix)")
    _add_shared_execution_args(rev_p)

    run_p = sub.add_parser("run", help="Run a full build -> review -> repair loop on a local Git repo")
    run_p.add_argument("repo", type=Path, help="Path to target Git repository")
    run_p.add_argument("direction", type=Path, help="Path to direction markdown file")
    run_p.add_argument("--builder", required=True, help="Builder seat AGENT[:MODEL] (e.g. codex:gpt-6.1-sol)")
    run_p.add_argument("--max-repairs", type=int, default=None, help="Max repair rounds after initial review (default: 2; 0 with --review-existing)")
    run_p.add_argument("--review-existing", default=None, metavar="BASE", help="Review existing HEAD against BASE commit (skips round 0 build; defaults --max-repairs to 0 unless set explicitly)")
    run_p.add_argument("--review-when", choices=review_gate.REVIEW_WHEN_CHOICES, default="always", help="When to run review after round 0 build: always (default), auto (skip tiny clean diffs), or never")
    run_p.add_argument("--review-min-lines", type=int, default=None, metavar="N", help=f"With --review-when auto, minimum changed lines that trigger review (default: {review_gate.DEFAULT_REVIEW_MIN_LINES})")
    run_p.add_argument("--review-min-bytes", type=int, default=None, metavar="N", help=f"With --review-when auto, minimum patch bytes that trigger review (default: {review_gate.DEFAULT_REVIEW_MIN_BYTES})")
    run_p.add_argument("--review-max-skip-files", type=int, default=None, metavar="N", help=f"With --review-when auto, maximum touched files allowed to skip review (default: {review_gate.DEFAULT_REVIEW_MAX_SKIP_FILES})")
    _add_shared_execution_args(run_p)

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
