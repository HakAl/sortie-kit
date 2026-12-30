"""Compact Markdown report and report finalization."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .mask import mask_line
from .models import REPAIR_AUTH_STOP_REASONS, format_duration
from .out_dir import OutDir
from .usage import ORDER as _USAGE_ORDER


def _accepting_caveats(report: dict[str, Any]) -> tuple[int, int, list[dict[str, Any]]]:
    items: list[dict[str, Any]] = []
    if report.get("accepted"):
        for rnd in reversed(report.get("rounds") or []):
            rev = rnd.get("review") if isinstance(rnd, dict) else None
            if isinstance(rev, dict) and rev.get("verdict") == "ACCEPT":
                items = [
                    r for r in (rev.get("requirements") or [])
                    if isinstance(r, dict) and r.get("status") in ("not_checked", "disclosed")
                ]
                break
    if "accepted_not_checked" in report or "accepted_disclosed" in report:
        return int(report.get("accepted_not_checked") or 0), int(report.get("accepted_disclosed") or 0), items
    nc = sum(1 for r in items if r.get("status") == "not_checked")
    disc = sum(1 for r in items if r.get("status") == "disclosed")
    return nc, disc, items


def _blocked_run_entries(runs: Any) -> list[tuple[str, str]]:
    entries: list[tuple[str, str]] = []
    seen_why: set[str] = set()
    for run in runs if isinstance(runs, list) else []:
        if not isinstance(run, dict):
            continue
        if not run.get("ran"):
            detail = mask_line(str(run.get("why") or ""), max_len=2000)
        elif run.get("exit_code") in (None, 126, 127):
            detail = mask_line(str(run.get("summary") or run.get("why") or f"exited {run.get('exit_code')}"), max_len=2000)
        else:
            continue
        if detail and detail not in seen_why:
            seen_why.add(detail)
            cmd = mask_line(str(run.get("command") or ""), max_len=120)
            entries.append((cmd, detail))
    return entries


def final_review_summary(
    rounds: list[dict[str, Any]], *, accepted: bool, final_commit: str | None = None
) -> dict[str, Any] | None:
    """Summarize unresolved prior findings, unmet requirements, and resolved prior IDs for a non-ACCEPT final review."""
    if accepted or not rounds:
        return None
    last_commit = rounds[-1].get("commit") if isinstance(rounds[-1], dict) else None
    if final_commit is not None and last_commit != final_commit:
        return None
    target_commit = final_commit if final_commit is not None else last_commit
    for rnd in reversed(rounds):
        if not isinstance(rnd, dict):
            continue
        rev = rnd.get("review")
        if not isinstance(rev, dict) or not rev:
            continue
        if rnd.get("commit") != target_commit or not rev.get("valid") or rev.get("verdict") == "ACCEPT":
            return None
        unresolved_prior = [
            {
                "id": mask_line(str(p.get("id") or ""), max_len=100),
                "reason": mask_line(str(p.get("reason") or ""), max_len=2000),
            }
            for p in (rev.get("prior") or [])
            if isinstance(p, dict) and not p.get("resolved")
        ]
        resolved_prior = [
            mask_line(str(p.get("id") or ""), max_len=100)
            for p in (rev.get("prior") or [])
            if isinstance(p, dict) and p.get("resolved")
        ]
        unmet_requirements = [
            {
                "index": idx,
                "asked": mask_line(str(req.get("asked") or ""), max_len=500),
                "where": mask_line(str(req.get("where") or ""), max_len=500),
                **({"status_by_host": True} if req.get("status_by_host") else {}),
            }
            for idx, req in enumerate(rev.get("requirements") or [], 1)
            if isinstance(req, dict) and req.get("status") == "not_met"
        ]
        summary: dict[str, Any] = {
            "round": rnd.get("round"),
            "verdict": rev.get("verdict"),
            "unresolved_prior": unresolved_prior,
            "resolved_prior": resolved_prior,
            "unmet_requirements": unmet_requirements,
        }
        blocked_reasons = [why for _, why in _blocked_run_entries(rev.get("runs"))]
        if rev.get("verdict") in ("BLOCKED", "UNVERIFIED") or blocked_reasons:
            summary["unrun_reasons"] = blocked_reasons
        if rev.get("verdict") in ("BLOCKED", "UNVERIFIED") and rev.get("blocked_by_host"):
            summary["blocked_by_host"] = True
            if rev.get("blocked_reason"):
                summary["blocked_reason"] = mask_line(str(rev["blocked_reason"]), max_len=300)
        return summary
    return None


def _md_code(text: str) -> str:
    safe = text.replace("\r", "\\r").replace("\n", "\\n")
    ticks = "`"
    while ticks in safe:
        ticks += "`"
    pad = " " if safe.startswith("`") or safe.endswith("`") else ""
    return f"{ticks}{pad}{safe}{pad}{ticks}"


def round_observed_models(usage_rec: Any) -> list[str]:
    if not isinstance(usage_rec, dict):
        return []
    if isinstance(usage_rec.get("observed_models"), list):
        return [m for m in usage_rec["observed_models"] if isinstance(m, str) and m]
    obs = usage_rec.get("observed_model")
    return [obs] if isinstance(obs, str) and obs else []


def _format_usage_line(role: str, summary: Any) -> str | None:
    if not isinstance(summary, dict):
        return None
    runs = summary.get("runs")
    counted = summary.get("counted")
    kinds = summary.get("kinds")
    if type(runs) is not int or runs < 0 or type(counted) is not int or not 0 <= counted <= runs:
        return None
    if kinds is not None and not isinstance(kinds, dict):
        return None
    if counted == 0:
        return f"- Tokens stated by {role} CLI: none stated (0 of {runs} CLI runs)"
    if not isinstance(kinds, dict):
        return None
    parts = [f"{k}={kinds[k]:,}" for k in _USAGE_ORDER if type(kinds.get(k)) is int and kinds[k] >= 0]
    if not parts:
        return None
    return f"- Tokens stated by {role} CLI: {' '.join(parts)} ({counted} of {runs} CLI runs)"


def render_report_md(report: dict[str, Any]) -> str:
    nc, disc, caveat_items = _accepting_caveats(report)
    caveats = ([f"{nc} not_checked"] if nc else []) + ([f"{disc} disclosed"] if disc else [])
    summary_commit = report.get("unaccepted_commit") or report.get("final_commit")
    summary = final_review_summary(
        report.get("rounds") or [], accepted=bool(report.get("accepted")), final_commit=summary_commit
    )
    rev_info = report["reviewer"]
    if report["accepted"]:
        outcome = f"ACCEPTED ({', '.join(caveats)})" if caveats else "ACCEPTED"
    elif report.get("review_skipped") is True and report.get("stop_reason") == "review_skipped_by_policy":
        outcome = "REVIEW SKIPPED BY POLICY"
    elif summary and summary.get("verdict") in ("BLOCKED", "UNVERIFIED") and report.get("stop_reason") in ("review_blocked", "review_unverified"):
        promo = "; promoted from CHANGES by host" if summary.get("blocked_by_host") else ""
        outcome = f"NOT ACCEPTED (blocked: verification environment could not execute{promo})"
    elif report.get("stop_reason") in REPAIR_AUTH_STOP_REASONS:
        outcome = f"NOT ACCEPTED ({report['stop_reason']})"
    else:
        rem = []
        if summary:
            if summary["unresolved_prior"]:
                rem.append(f"{len(summary['unresolved_prior'])} unresolved prior")
            if summary["unmet_requirements"]:
                rem.append(f"{len(summary['unmet_requirements'])} not_met")
        outcome = f"NOT ACCEPTED ({', '.join(rem)})" if rem else "NOT ACCEPTED"
    preserve_note = ""
    if report.get("preserved_initial_commit"):
        label = "original commit preserved" if report.get("initial_commit_source") == "supplied" else "round 0 commit preserved"
        unacc = report.get("unaccepted_commit")
        if isinstance(unacc, str) and unacc:
            if unacc == report.get("base_head"):
                preserve_note = f" ({label}; HEAD had moved back to base `{unacc[:12]}`)"
            else:
                preserve_note = f" ({label}; unaccepted repair `{unacc[:12]}` not kept on HEAD)"
        else:
            preserve_note = f" ({label})"

    lines = [
        f"# sortie-kit Report: {outcome}", "",
        f"- Commits: base=`{report['base_head'][:12]}` final=`{report['final_commit'][:12]}`{preserve_note}",
        f"- Stop reason: `{report['stop_reason']}` (rounds={report['rounds_completed']}, repairs={report['repair_rounds']})",
        f"- Elapsed: {format_duration(report['total_elapsed_seconds'])} (builder={format_duration(report['total_builder_seconds'])}, review={format_duration(report['total_review_seconds'])})",
    ]
    if report.get("out_dir"):
        lines.append(f"- Output: `{report['out_dir']}`")
    lines.append("")

    if report["accepted"] and caveats:
        lines.append(f"> WARNING: Accepted with unchecked or disclosed requirements ({', '.join(caveats)}):")
        for req in caveat_items:
            lines.append(f"> - [{req['status']}] {req['asked']} ({req.get('where') or 'no location'})")
        lines.append("")
    if report.get("repair_scope_error"):
        lines.extend([f"> Repair scope error: `{report['repair_scope_error']}`", ""])
    if report.get("host_error"):
        lines.extend([f"> Host error: `{report['host_error']}`", ""])
    if report.get("same_family_review"):
        lines.extend(["> Note: same-family review (builder and reviewer share a model family).", ""])

    latest_findings: list[dict[str, Any]] = []
    latest_round_num: int | None = None
    for rnd in reversed(report.get("rounds") or []):
        rev = rnd.get("review") if isinstance(rnd, dict) else None
        if isinstance(rev, dict) and rev.get("valid"):
            latest_round_num = rnd.get("round")
            latest_findings = [f for f in (rev.get("findings") or []) if isinstance(f, dict)]
            break
    if latest_findings:
        r_tag = f" (Round {latest_round_num})" if latest_round_num is not None else ""
        lines.append(f"## Findings{r_tag}")
        for f in latest_findings:
            sev = mask_line(str(f.get("severity") or ""), max_len=30)
            fid = mask_line(str(f.get("id") or ""), max_len=60)
            loc = mask_line(str(f.get("location") or ""), max_len=200)
            claim = mask_line(str(f.get("claim") or ""), max_len=500)
            lines.append(f"- [{sev}] {_md_code(fid)} ({loc}): {claim}")
        lines.append("")

    if not report["accepted"] and summary and (
        summary["unresolved_prior"] or summary["unmet_requirements"]
        or summary["resolved_prior"] or summary.get("unrun_reasons")
    ):
        lines.append(f"## Final Review Summary (Round {summary['round']}: {summary['verdict']})")
        if summary.get("unrun_reasons"):
            lines.append("- Attempted runs that could not execute:")
            for why in summary["unrun_reasons"]:
                lines.append(f"  - {why}")
        if summary["unresolved_prior"]:
            lines.append("- Unresolved prior findings:")
            for item in summary["unresolved_prior"]:
                lines.append(f"  - `{item['id']}`: {item['reason']}")
        if summary["unmet_requirements"]:
            lines.append("- Unmet requirements:")
            for req in summary["unmet_requirements"]:
                host_note = " (marked met by the reviewer; a blocking finding names it)" if req.get("status_by_host") else ""
                lines.append(f"  - #{req['index']} {req['asked']} ({req['where'] or 'no location'}){host_note}")
        if summary["resolved_prior"]:
            resolved_ids = ", ".join(f"`{fid}`" for fid in summary["resolved_prior"])
            lines.append(f"- Resolved prior findings in final round: {resolved_ids}")
        lines.append("")

    provider = rev_info.get("provider") or rev_info["agent"]
    effort = rev_info.get("effort") or "not set"
    res_how = rev_info.get("model_resolution") or "not recorded"
    obs_model = rev_info.get("observed_model")
    id_status = rev_info.get("model_id_status")
    if obs_model and id_status == obs_model:
        model_disp = f"`{rev_info['model']}` (observed=`{obs_model}`)" if obs_model != rev_info["model"] else f"`{rev_info['model']}` (observed)"
    elif id_status:
        model_disp = f"`{rev_info['model']}` ({id_status})"
    else:
        model_disp = f"`{rev_info['model']}`"
    b_info = report.get("builder")
    r_ls = f", local_sockets={'on' if rev_info['local_sockets_enabled'] else 'off'}" if "local_sockets_enabled" in rev_info else ""
    if isinstance(b_info, dict):
        b_effort = b_info.get("effort")
        b_eff_part = f", effort=`{b_effort}`" if b_effort else ""
        b_ls = f", local_sockets={'on' if b_info['local_sockets_enabled'] else 'off'}" if "local_sockets_enabled" in b_info else ""
        builder_line = f"- Builder: `{b_info['agent']}:{b_info['model']}`{b_eff_part}{b_ls} ({b_info['family']})"
    else:
        builder_line = "- Builder: none (review-only; commit author unknown, same-family check not applicable)"
    lines.extend([
        "## Run Details",
        f"- Run ID: `{report['run_id']}`",
        f"- Repo: `{report['repo']}`",
        *([f"- Review gate: skipped ({mask_line(str(report.get('review_skip_reason') or ''), max_len=240)})"] if report.get("review_skipped") is True else []),
        *(
            [
                f"- Review gate: {mask_line(str(report['review_gate'].get('decision') or 'review'), max_len=40)} "
                f"({', '.join(mask_line(str(r), max_len=80) for r in (report['review_gate'].get('reasons') or [])[:8])})"
            ]
            if isinstance(report.get("review_gate"), dict) and report.get("review_skipped") is not True else []
        ),
        builder_line,
        f"- Reviewer: provider=`{provider}`, model={model_disp}, effort=`{effort}`, resolution=`{res_how}`{r_ls} "
        f"({rev_info['family']}, {rev_info['mode']})",
    ])
    for role_label, info in (("builder", b_info), ("reviewer", rev_info)):
        if isinstance(info, dict) and info.get("local_sockets_note"):
            lines.append(f"- Sandbox note ({role_label}): {info['local_sockets_note']}")
    if rev_info.get("override_hint"):
        hint_line = f"- Reviewer override: {rev_info['override_hint']}"
        hint_logs = [p for p in (rev_info.get("override_hint_logs") or []) if isinstance(p, str) and p]
        if hint_logs:
            hint_line += " (logs: " + ", ".join(_md_code(p) for p in hint_logs) + ")"
        lines.append(hint_line)
    lines.extend([
        *([f"- Observed final HEAD: `{str(report['observed_final_head'])[:12]}` (moved after review)"] if report.get("observed_final_head") else []),
        *(["- Initial commit: supplied (round 0 not built by sortie-kit; author unknown to the kit)"] if report.get("initial_commit_source") == "supplied" else []),
        *([f"- Preserve warning: `{report['preserve_error']}`"] if report.get("preserve_error") else []),
        *([f"- Preserve note: {report['preserve_skipped_reason']}"] if report.get("preserve_skipped_reason") else []),
        *([f"- Restore protected check: refused (`{report['restore_protected_check'].get('stop_reason')}`)"] if isinstance(report.get("restore_protected_check"), dict) and not report["restore_protected_check"].get("ok") else []),
        *([f"- Leftover untracked paths ({len(report['leftover_untracked_paths'])}): {', '.join(_md_code(str(p)) for p in report['leftover_untracked_paths'][:8])}"] if report.get("leftover_untracked_paths") else []),
        *(
            [f"- Repair scope: `{report['repair_scope'].get('path', '')}` (sha256=`{str(report['repair_scope'].get('scope_sha256') or '')[:12]}`, protected_behaviors={len(report['repair_scope'].get('protected_behaviors') or [])}, protected_paths={len(report['repair_scope'].get('protected_paths') or [])})"]
            + (["- Protected paths: " + ", ".join(f"{_md_code(mask_line(str(item.get('path') or ''), max_len=160))} ({mask_line(str(item.get('status') or ''), max_len=40)})" for item in (report["repair_scope"].get("protected_path_statuses") or []) if isinstance(item, dict))] if report["repair_scope"].get("protected_path_statuses") else [])
            + (
                [
                    f"- Compatibility check: probe={_md_code(mask_line(str(report['repair_scope']['compatibility'].get('probe_path') or ''), max_len=160))} "
                    f"(probe=`{str(report['repair_scope']['compatibility'].get('probe_sha256') or '')[:12]}`, "
                    f"expected_stdout=`{str(report['repair_scope']['compatibility'].get('expected_stdout_sha256') or '')[:12]}`, "
                    f"runtime=`{str(report['repair_scope']['compatibility'].get('runtime_sha256') or '')[:12]}`)"
                ]
                if isinstance(report["repair_scope"].get("compatibility"), dict) else []
            )
            if isinstance(report.get("repair_scope"), dict) else []
        ),
        *(
            [
                f"- Compatibility preflight: `{mask_line(str(report['compatibility_preflight'].get('status') or ''), max_len=40)}` "
                f"(`{mask_line(str(report['compatibility_preflight'].get('reason') or ''), max_len=120)}`)"
            ]
            if isinstance(report.get("compatibility_preflight"), dict) else []
        ),
    ])
    for role, key in (("builder", "builder_usage_summary"), ("reviewer", "reviewer_usage_summary")):
        usage_line = _format_usage_line(role, report.get(key))
        if usage_line:
            lines.append(usage_line)
    lines.append("")
    for rnd in report.get("rounds") or []:
        rnum = rnd["round"]
        commit = (rnd.get("commit") or "")[:12]
        rev = rnd.get("review") or {}
        if not rev and rnum == 0 and report.get("review_skipped") is True:
            verdict = "review skipped by policy"
        else:
            verdict = rev.get("verdict") or rev.get("error") or "no review"
        failed_chks = [c for c in (rnd.get("protected_path_checks") or []) if isinstance(c, dict) and not c.get("ok")]
        acc_refused = rnd.get("accept_refused_reason")
        refused_tag = " (controller refused)" if (verdict == "ACCEPT" and (failed_chks or acc_refused)) else ""
        lines.append(f"## Round {rnum} (`{commit}`): {verdict}{refused_tag}")
        if rnd.get("supplied"):
            lines.append("- Builder: not run (first commit supplied; author unknown to sortie-kit)")
        else:
            b_obs = round_observed_models(rnd.get("builder_usage"))
            b_obs_part = f" observed_model=`{', '.join(b_obs)}`" if b_obs else ""
            lines.append(
                f"- Builder: exit={rnd['builder_exit']} timed_out={rnd['builder_timed_out']} "
                f"elapsed={format_duration(rnd['builder_seconds'])} dirty_paths={len(rnd.get('dirty_paths') or [])}{b_obs_part}"
            )
        if rnd.get("builder_error"):
            lines.append(f"- Builder error: `{rnd['builder_error']}`")
        if rnd.get("builder_error_tail"):
            lines.append(f"- Builder tail: `{rnd['builder_error_tail'][-1]}`")
        if rnd.get("boundary_violations"):
            bvs = ", ".join(f"{st} {_md_code(mask_line(str(p), max_len=200))}" for st, p in rnd["boundary_violations"][:8])
            lines.append(f"- Boundary violations ({len(rnd['boundary_violations'])}): {bvs}")
        for chk in failed_chks:
            details = ", ".join(
                f"{f.get('status')} {_md_code(mask_line(str(f.get('path') or ''), max_len=160))} ({mask_line(str(f.get('reason') or ''), max_len=120)})"
                for f in (chk.get("findings") or [])[:4] if isinstance(f, dict)
            )
            lines.append(f"- Controller check (`{chk.get('checkpoint')}`): refused (`{chk.get('stop_reason')}`){(': ' + details) if details else ''}")
        if acc_refused and not any(c.get("stop_reason") == acc_refused for c in failed_chks):
            lines.append(f"- Controller refusal: `{mask_line(str(acc_refused), max_len=120)}`")
        cc = rnd.get("compatibility_check")
        if isinstance(cc, dict):
            obs_s = str(cc.get("observed_stdout_sha256") or "")[:12] or "none"
            exp_s = str(cc.get("expected_stdout_sha256") or "")[:12] or "none"
            lines.append(
                f"- Compatibility check: `{mask_line(str(cc.get('status') or ''), max_len=40)}` "
                f"(reason=`{mask_line(str(cc.get('reason') or ''), max_len=120)}`, "
                f"observed_stdout=`{obs_s}`, expected_stdout=`{exp_s}`, "
                f"exit={cc.get('exit_code')}, elapsed={format_duration(float(cc.get('elapsed_seconds') or 0.0))})"
            )
        vg = rnd.get("verify_gate")
        if isinstance(vg, dict):
            vg_logs = ", ".join(_md_code(str(vg[k])) for k in ("stdout_log", "stderr_log") if vg.get(k))
            vg_log_part = f", logs={vg_logs}" if vg_logs else ""
            lines.append(
                f"- Verify gate ({mask_line(str(vg.get('phase') or ''), max_len=20)}): "
                f"`{mask_line(str(vg.get('outcome') or ''), max_len=40)}` "
                f"(exit={vg.get('exit_code')}, elapsed={format_duration(float(vg.get('elapsed_seconds') or 0.0))}, "
                f"baseline_ok={vg.get('baseline_ok')}, repair_ok={vg.get('repair_ok')}{vg_log_part})"
            )
            if vg.get("error"):
                lines.append(f"- Verify gate error: `{mask_line(str(vg['error']), max_len=240)}`")
            elif vg.get("tail"):
                lines.append(f"- Verify gate tail: `{mask_line(str(vg['tail'][-1]), max_len=200)}`")
        ra = rnd.get("repair_authorization")
        if isinstance(ra, dict) and not ra.get("authorized"):
            lines.append(f"- Repair authorization: stopped (`{ra.get('stop_reason')}`)")
        if rev:
            runs = rev.get("runs") if isinstance(rev.get("runs"), list) else []
            not_run_n = sum(1 for r in runs if isinstance(r, dict) and ((not r.get("ran")) or r.get("exit_code") in (None, 126, 127)))
            runs_part = f"runs={len(runs)} ({not_run_n} not run)" if not_run_n else f"runs={len(runs)}"
            r_obs = round_observed_models(rev.get("usage"))
            obs_part = f" observed_model=`{', '.join(r_obs)}`" if r_obs else ""
            lines.append(
                f"- Review: valid={rev.get('valid')} verdict={rev.get('verdict')} "
                f"elapsed={format_duration(rev.get('elapsed_seconds') or 0.0)} "
                f"{runs_part}{obs_part}"
            )
            for cmd, why in _blocked_run_entries(runs):
                lines.append(f"- Not run: {_md_code(cmd) if cmd else '(command omitted)'}: {why}")
            if rev.get("error"):
                lines.append(f"- Review error: `{rev['error']}`")
            if rev.get("scratch_remove_error"):
                lines.append(f"- Scratch cleanup error: `{rev['scratch_remove_error']}`")
            cut_fields = [str(x) for x in (rev.get("truncated_fields") or []) if isinstance(x, str) and x]
            if cut_fields:
                log_name = f"round-{rnum}-review.stdout.log"
                log_path = str(Path(report["out_dir"]) / log_name) if report.get("out_dir") else log_name
                shown = ", ".join(cut_fields[:8]) + (", ..." if len(cut_fields) > 8 else "")
                lines.append(f"- Review fields cut ({len(cut_fields)}: {shown}); verbatim log: {_md_code(log_path)}")
            if rev.get("not_examined"):
                lines.append(f"- Not examined: {', '.join(str(x) for x in rev['not_examined'][:8])}")
            for req in rev.get("requirements") or []:
                if req.get("status") in ("not_checked", "disclosed"):
                    lines.append(f"  - [{req['status']}] {req['asked']} ({req.get('where') or 'no location'})")
            for f in rev.get("findings") or []:
                lines.append(f"  - [{f['severity']}] `{f['id']}` ({f['location']}): {f['claim']}")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def build_dry_run_report(
    *, schema: str, run_id: str, repo: Path, direction_path: Path, base_head: str,
    candidate_head: str, extra_fields: dict[str, Any], pass_env: tuple[str, ...],
    admit_record: dict[str, Any], builder_dict: dict[str, Any] | None, reviewer_dict: dict[str, Any],
    same_family_review: bool,
) -> dict[str, Any]:
    return {
        "schema": schema, "run_id": run_id, "dry_run": True,
        "repo": str(repo), "direction": str(direction_path),
        "base_head": base_head, "final_commit": candidate_head,
        **extra_fields, **({"pass_env": list(pass_env)} if pass_env else {}),
        "accepted": False, "accepted_not_checked": 0, "accepted_disclosed": 0,
        "stop_reason": "dry_run", "admission": admit_record,
        "builder": builder_dict, "reviewer": reviewer_dict,
        "same_family_review": same_family_review,
        "rounds_completed": 0, "repair_rounds": 0,
        "total_elapsed_seconds": 0.0, "total_builder_seconds": 0.0, "total_review_seconds": 0.0,
        "rounds": [],
    }


def write_final_reports(out: OutDir, report: dict[str, Any]) -> None:
    out.write_text("report.json", json.dumps(report, indent=2, sort_keys=True) + "\n")
    out.write_text("report.md", render_report_md(report))
