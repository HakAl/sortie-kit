"""Readable terminal summary renderer for completed sortie-kit runs."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from .mask import mask_line
from .models import REPAIR_AUTH_STOP_REASONS, format_duration
from .report import _accepting_caveats, final_review_summary


def _latest_valid_review(rounds: Any) -> tuple[int | None, dict[str, Any] | None]:
    if not isinstance(rounds, list):
        return None, None
    for rnd in reversed(rounds):
        if not isinstance(rnd, dict):
            continue
        rev = rnd.get("review")
        if isinstance(rev, dict) and rev.get("valid"):
            rnum = rnd.get("round")
            return (rnum if type(rnum) is int else None), rev
    return None, None


def render_terminal_summary(report: dict[str, Any]) -> str:
    """Render a concise, secret-masked terminal summary from an already-masked report dict."""
    nc, disc, _ = _accepting_caveats(report)
    caveats = ([f"{nc} not_checked"] if nc else []) + ([f"{disc} disclosed"] if disc else [])
    summary_commit = report.get("unaccepted_commit") or report.get("final_commit")
    summary = final_review_summary(
        report.get("rounds") or [], accepted=bool(report.get("accepted")), final_commit=summary_commit,
    )
    repairs = int(report.get("repair_rounds") or 0)
    elapsed = format_duration(float(report.get("total_elapsed_seconds") or 0.0))
    stop_reason = mask_line(str(report.get("stop_reason") or "unknown"), max_len=80)

    if report.get("accepted") is True:
        repair_note = f" after {repairs} repair{'s' if repairs != 1 else ''}" if repairs > 0 else ""
        caveat_note = f" ({', '.join(caveats)})" if caveats else ""
        headline = f"Accepted{repair_note}{caveat_note} ({elapsed})"
    elif report.get("review_skipped") is True and report.get("stop_reason") == "review_skipped_by_policy":
        reason = mask_line(str(report.get("review_skip_reason") or ""), max_len=160)
        headline = f"Review skipped by policy ({elapsed})" + (f": {reason}" if reason else "")
    elif summary and summary.get("verdict") in ("BLOCKED", "UNVERIFIED") and report.get("stop_reason") in ("review_blocked", "review_unverified"):
        headline = f"Not accepted: blocked (verification environment could not execute) ({elapsed})"
    elif report.get("stop_reason") in REPAIR_AUTH_STOP_REASONS:
        headline = f"Not accepted: {stop_reason} ({elapsed})"
    else:
        headline = f"Not accepted ({stop_reason}, {elapsed})"

    lines: list[str] = ["", headline]

    rounds = report.get("rounds")
    last_round: int | None = None
    if isinstance(rounds, list):
        for rnd in reversed(rounds):
            if isinstance(rnd, dict) and type(rnd.get("round")) is int:
                last_round = rnd["round"]
                break
    latest_round, latest_rev = _latest_valid_review(rounds)
    round_tag = f", Round {latest_round}" if (latest_round is not None and last_round is not None and latest_round != last_round) else ""
    findings = [f for f in ((latest_rev or {}).get("findings") or []) if isinstance(f, dict)]
    blocking = [f for f in findings if f.get("severity") in ("blocker", "major")]
    minor = [f for f in findings if f.get("severity") not in ("blocker", "major")]
    if blocking:
        lines.append(f"  Blocking issues ({len(blocking)}{round_tag}):")
        for f in blocking[:6]:
            fid = mask_line(str(f.get("id") or ""), max_len=40)
            sev = mask_line(str(f.get("severity") or "major"), max_len=20)
            loc = mask_line(str(f.get("location") or ""), max_len=120)
            claim = mask_line(str(f.get("claim") or ""), max_len=220)
            lines.append(f"    [{sev}] {fid} ({loc}): {claim}")
        if len(blocking) > 6:
            lines.append(f"    ... and {len(blocking) - 6} more (see report.md)")
    elif minor and not report.get("accepted"):
        lines.append(f"  Minor notes ({len(minor)}{round_tag}):")
        for f in minor[:4]:
            fid = mask_line(str(f.get("id") or ""), max_len=40)
            loc = mask_line(str(f.get("location") or ""), max_len=120)
            claim = mask_line(str(f.get("claim") or ""), max_len=220)
            lines.append(f"    [minor] {fid} ({loc}): {claim}")
    elif minor and report.get("accepted"):
        lines.append(f"  Notes: {len(minor)} minor note(s) recorded in report.md")

    if not report.get("accepted") and summary:
        if summary.get("unresolved_prior"):
            lines.append(f"  Unresolved prior ({len(summary['unresolved_prior'])}):")
            for item in summary["unresolved_prior"][:4]:
                pid = mask_line(str(item.get("id") or ""), max_len=40)
                why = mask_line(str(item.get("reason") or ""), max_len=200)
                lines.append(f"    {pid}: {why}")
        if summary.get("unrun_reasons"):
            for why in summary["unrun_reasons"][:3]:
                lines.append(f"  Blocked: {mask_line(str(why), max_len=200)}")

    if report.get("repair_scope_error"):
        lines.append(f"  Repair scope error: {mask_line(str(report['repair_scope_error']), max_len=200)}")
    if report.get("host_error"):
        lines.append(f"  Error: {mask_line(str(report['host_error']), max_len=200)}")

    final_sha = mask_line(str(report.get("final_commit") or "")[:12], max_len=40)
    if final_sha:
        pres = ""
        if report.get("preserved_initial_commit"):
            unacc = mask_line(str(report.get("unaccepted_commit") or "")[:12], max_len=40)
            pres = f" (preserved; unaccepted repair {unacc} discarded)" if unacc else " (preserved)"
        lines.append(f"  Commit:   {final_sha}{pres}")
    rev_info = report.get("reviewer") if isinstance(report.get("reviewer"), dict) else {}
    rev_agent = mask_line(str(rev_info.get("provider") or rev_info.get("agent") or ""), max_len=40)
    rev_model = mask_line(str(rev_info.get("observed_model") or rev_info.get("model") or ""), max_len=80)
    if rev_agent:
        lines.append(f"  Reviewer: {rev_agent}:{rev_model}" if rev_model else f"  Reviewer: {rev_agent}")
    b_info = report.get("builder")
    if isinstance(b_info, dict):
        b_agent = mask_line(str(b_info.get("agent") or ""), max_len=40)
        b_model = mask_line(str(b_info.get("model") or ""), max_len=80)
        if b_agent:
            lines.append(f"  Builder:  {b_agent}:{b_model}" if b_model else f"  Builder:  {b_agent}")
    out_dir = report.get("out_dir")
    if out_dir:
        rep_path = mask_line(str(Path(str(out_dir)) / "report.md"), max_len=240)
        lines.append(f"  Report:   {rep_path}")
    return "\n".join(lines) + "\n"
