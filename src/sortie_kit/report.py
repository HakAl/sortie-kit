"""Symlink-safe output directory writer (dir_fd + O_NOFOLLOW) and compact Markdown report."""
from __future__ import annotations

import json
import os
from pathlib import Path
import secrets
import stat
from typing import Any

from .mask import mask_line
from .models import Refused, format_duration
from .usage import ORDER as _USAGE_ORDER

_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_CREATE_FLAGS = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW


def _write_all(fd: int, data: bytes) -> None:
    mv = memoryview(data)
    sent = 0
    while sent < len(mv):
        sent += os.write(fd, mv[sent:])


def _validate_leaf(name: str) -> None:
    if not name or "/" in name or name in (".", "..") or "\x00" in name:
        raise Refused(f"invalid output file name: {name!r}")


def _check_no_user_symlinks(target: Path) -> None:
    parts = target.parts
    cur = Path(parts[0])
    for idx, part in enumerate(parts[1:], 1):
        if part in ("", "."):
            continue
        if part == "..":
            raise Refused(f"output path cannot contain '..': {target}")
        cur = cur / part
        try:
            info = os.lstat(cur)
        except FileNotFoundError:
            break
        except OSError as exc:
            raise Refused(f"cannot inspect output path {cur}: {exc}") from exc
        if stat.S_ISLNK(info.st_mode):
            if idx == 1 and info.st_uid == 0 and idx < len(parts) - 1:
                continue
            raise Refused(f"refusing symlink component in output path: {part!r}")


class OutDir:
    """Output directory anchored by dir_fd with O_NOFOLLOW exclusive writes."""

    def __init__(self, path: Path, *, anchor: Path | None = None) -> None:
        self.path = path
        self.fd: int | None = None
        self._open_anchored(anchor)

    def _open_anchored(self, anchor: Path | None) -> None:
        if anchor is not None:
            anchor_real = Path(os.path.realpath(anchor))
            try:
                rel = self.path.relative_to(anchor)
            except ValueError:
                rel = self.path.relative_to(anchor_real)
            if any(p == ".." for p in rel.parts):
                raise Refused(f"output path escapes anchor: {self.path}")
            try:
                cur_fd = os.open(anchor_real, _DIR_FLAGS)
            except OSError as exc:
                raise Refused(f"cannot open output anchor {anchor}: {exc}") from exc
            tail = [p for p in rel.parts if p not in ("", ".")]
        else:
            target = self.path if self.path.is_absolute() else (Path.cwd() / self.path)
            _check_no_user_symlinks(target)
            tail_rev: list[str] = []
            base = target
            while not os.path.lexists(base):
                if base.parent == base:
                    raise Refused(f"output path has no existing ancestor: {target}")
                tail_rev.append(base.name)
                base = base.parent
            tail = list(reversed(tail_rev))
            try:
                cur_fd = os.open(os.path.realpath(base), _DIR_FLAGS)
            except OSError as exc:
                raise Refused(f"cannot open output directory {base}: {exc}") from exc

        try:
            for part in tail:
                if part == "..":
                    raise Refused(f"output path cannot contain '..': {self.path}")
                created = False
                try:
                    info = os.lstat(part, dir_fd=cur_fd)
                    if stat.S_ISLNK(info.st_mode):
                        raise Refused(f"refusing symlink component in output path: {part!r}")
                    nxt = os.open(part, _DIR_FLAGS, dir_fd=cur_fd)
                except FileNotFoundError:
                    os.mkdir(part, 0o700, dir_fd=cur_fd)
                    nxt = os.open(part, _DIR_FLAGS, dir_fd=cur_fd)
                    created = True
                os.close(cur_fd)
                cur_fd = nxt
                if created:
                    os.fchmod(cur_fd, 0o700)
            info = os.fstat(cur_fd)
            if info.st_uid != os.getuid():
                raise Refused(f"output directory is not owned by current user: {self.path}")
            if anchor is None:
                try:
                    os.lstat("report.json", dir_fd=cur_fd)
                    raise Refused(f"output directory already contains report.json: {self.path}")
                except FileNotFoundError:
                    pass
            self.fd = cur_fd
        except BaseException:
            os.close(cur_fd)
            raise

    def write_bytes(self, name: str, data: bytes) -> None:
        _validate_leaf(name)
        if self.fd is None:
            raise Refused("output directory handle is closed")
        tmp_name = f".{name}.{secrets.token_hex(4)}.tmp"
        fd = os.open(tmp_name, _CREATE_FLAGS, 0o600, dir_fd=self.fd)
        try:
            _write_all(fd, data)
            os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
        try:
            info = os.lstat(name, dir_fd=self.fd)
            if stat.S_ISLNK(info.st_mode) or stat.S_ISDIR(info.st_mode):
                os.unlink(tmp_name, dir_fd=self.fd)
                raise Refused(f"refusing to overwrite symlink or directory in output dir: {name!r}")
        except FileNotFoundError:
            pass
        os.replace(tmp_name, name, src_dir_fd=self.fd, dst_dir_fd=self.fd)

    def write_text(self, name: str, text: str) -> None:
        self.write_bytes(name, text.encode("utf-8"))

    def close(self) -> None:
        if self.fd is not None:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = None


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


def _unrun_entries(runs: Any) -> list[tuple[str, str]]:
    entries: list[tuple[str, str]] = []
    seen_why: set[str] = set()
    for run in runs if isinstance(runs, list) else []:
        if isinstance(run, dict) and not run.get("ran"):
            why = mask_line(str(run.get("why") or ""), max_len=2000)
            if why and why not in seen_why:
                seen_why.add(why)
                cmd = mask_line(str(run.get("command") or ""), max_len=120)
                entries.append((cmd, why))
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
        if rev.get("verdict") == "UNVERIFIED":
            summary["unrun_reasons"] = [why for _, why in _unrun_entries(rev.get("runs"))]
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
    summary = final_review_summary(
        report.get("rounds") or [], accepted=bool(report.get("accepted")), final_commit=report.get("final_commit")
    )
    rev_info = report["reviewer"]
    if report["accepted"]:
        outcome = f"ACCEPTED ({', '.join(caveats)})" if caveats else "ACCEPTED"
    elif summary and summary.get("verdict") == "UNVERIFIED" and report.get("stop_reason") == "review_unverified":
        outcome = "NOT ACCEPTED (unverified: commands the review needed could not run)"
    else:
        rem = []
        if summary:
            if summary["unresolved_prior"]:
                rem.append(f"{len(summary['unresolved_prior'])} unresolved prior")
            if summary["unmet_requirements"]:
                rem.append(f"{len(summary['unmet_requirements'])} not_met")
        outcome = f"NOT ACCEPTED ({', '.join(rem)})" if rem else "NOT ACCEPTED"
    lines = [
        f"# sortie-kit Report: {outcome}", "",
        f"- Run ID: `{report['run_id']}`",
        f"- Repo: `{report['repo']}`",
    ]
    if report.get("out_dir"):
        lines.append(f"- Output: `{report['out_dir']}`")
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
    lines.extend([
        f"- Stop reason: `{report['stop_reason']}` (rounds={report['rounds_completed']}, repairs={report['repair_rounds']})",
        f"- Builder: `{report['builder']['agent']}:{report['builder']['model']}` ({report['builder']['family']})",
        f"- Reviewer: provider=`{provider}`, model={model_disp}, effort=`{effort}`, resolution=`{res_how}` "
        f"({rev_info['family']}, {rev_info['mode']})",
    ])
    if rev_info.get("override_hint"):
        hint_line = f"- Reviewer override: {rev_info['override_hint']}"
        hint_logs = [p for p in (rev_info.get("override_hint_logs") or []) if isinstance(p, str) and p]
        if hint_logs:
            hint_line += " (logs: " + ", ".join(_md_code(p) for p in hint_logs) + ")"
        lines.append(hint_line)
    lines.extend([
        f"- Commits: base=`{report['base_head'][:12]}` final=`{report['final_commit'][:12]}`",
        f"- Elapsed: {format_duration(report['total_elapsed_seconds'])} "
        f"(builder={format_duration(report['total_builder_seconds'])}, "
        f"review={format_duration(report['total_review_seconds'])})",
    ])
    for role, key in (("builder", "builder_usage_summary"), ("reviewer", "reviewer_usage_summary")):
        usage_line = _format_usage_line(role, report.get(key))
        if usage_line:
            lines.append(usage_line)
    lines.append("")
    if report["accepted"] and caveats:
        lines.append(f"> WARNING: Accepted with unchecked or disclosed requirements ({', '.join(caveats)}):")
        for req in caveat_items:
            lines.append(f"> - [{req['status']}] {req['asked']} ({req.get('where') or 'no location'})")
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
    if report.get("host_error"):
        lines.extend([f"> Host error: `{report['host_error']}`", ""])
    if report.get("same_family_review"):
        lines.extend(["> Note: same-family review (builder and reviewer share a model family).", ""])
    for rnd in report.get("rounds") or []:
        rnum = rnd["round"]
        commit = (rnd.get("commit") or "")[:12]
        rev = rnd.get("review") or {}
        verdict = rev.get("verdict") or rev.get("error") or "no review"
        lines.append(f"## Round {rnum} (`{commit}`): {verdict}")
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
        if rev:
            runs = rev.get("runs") if isinstance(rev.get("runs"), list) else []
            not_run_n = sum(1 for r in runs if isinstance(r, dict) and not r.get("ran"))
            runs_part = f"runs={len(runs)} ({not_run_n} not run)" if not_run_n else f"runs={len(runs)}"
            r_obs = round_observed_models(rev.get("usage"))
            obs_part = f" observed_model=`{', '.join(r_obs)}`" if r_obs else ""
            lines.append(
                f"- Review: valid={rev.get('valid')} verdict={rev.get('verdict')} "
                f"elapsed={format_duration(rev.get('elapsed_seconds') or 0.0)} "
                f"{runs_part}{obs_part}"
            )
            for cmd, why in _unrun_entries(runs):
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


def write_final_reports(out: OutDir, report: dict[str, Any]) -> None:
    out.write_text("report.json", json.dumps(report, indent=2, sort_keys=True) + "\n")
    out.write_text("report.md", render_report_md(report))
