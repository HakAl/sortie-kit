"""Single-schema review contract (sortie.review.v1), prompt rendering, validation, and masking."""
from __future__ import annotations

from importlib.resources import files
import json
import re
from string import Template
from typing import Any

from . import repair_auth
from .mask import CUT, mask_line
from .models import REVIEW_SCHEMA, Refused, format_duration, validate_test_cmd

COMMIT_RE = re.compile(r"[0-9a-f]{40}\Z")
FINDING_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")

VERDICTS = ("ACCEPT", "CHANGES", "BLOCKED")
REQ_STATUSES = ("met", "not_met", "not_checked", "disclosed")
SEVERITIES = ("blocker", "major", "minor")
REQUIRED_TOP_KEYS = {
    "schema", "verdict", "target", "requirements", "findings",
    "prior", "runs", "examined", "not_examined",
}
MAX_LIST = 64
MAX_SHORT = 500
MAX_LONG = 2000


def make_markers(nonce: str) -> tuple[str, str]:
    return f"===BEGIN-SORTIE-REVIEW-{nonce}===", f"===END-SORTIE-REVIEW-{nonce}==="


def _load_template(name: str) -> str:
    return files("sortie_kit").joinpath("data", "templates", name).read_text(encoding="utf-8")


def render_builder_prompt(direction_text: str) -> str:
    tmpl = Template(_load_template("builder.md"))
    return tmpl.safe_substitute(DIRECTION=direction_text.strip())


render_repair_prompt = repair_auth.render_repair_prompt


def commit_provenance_words(*, supplied: bool = False, supplied_initial: bool = False) -> tuple[str, str, str, str]:
    """Single source for commit/tree provenance wording shared by REVIEW.md and evidence/HOST.md."""
    if supplied:
        return ("supplied commit subjects (author unknown)", "subjects are supplied; author unknown", "the supplied commits and tree", "Live working tree (supplied commit)")
    if supplied_initial:
        return ("supplied or builder-written subjects", "subjects are supplied or builder-written", "the supplied and repair commits and tree", "Live working tree after builder turn")
    return ("builder-written subjects", "subjects are builder-written", "the builder's commits and tree", "Live working tree after builder turn")


def render_review_prompt(
    *, commit: str, nonce: str, executable: bool, throwaway_repos: bool,
    prior_findings: list[dict[str, Any]] | None = None, review_limit_seconds: float | None = None,
    test_cmd: str | None = None, supplied: bool = False, supplied_initial: bool = False,
    protected_behaviors: tuple[str, ...] | list[str] = (),
) -> str:
    begin, end = make_markers(nonce)
    clean_test_cmd = validate_test_cmd(test_cmd)
    subject_provenance, _, tree_owner, _ = commit_provenance_words(supplied=supplied, supplied_initial=supplied_initial)
    if executable:
        git_clause = (
            "For a check that needs a real Git repository, use `repos/r1` to `repos/r3` (empty, "
            "writable, yours to commit in; `git worktree add` works after a first commit). "
            "When code under review must be exercised against a Git repository to show behavior, run it in `repos/`; judging that by reading alone is `not_checked`."
            if throwaway_repos else
            "No throwaway Git repository is available; when code under review must be exercised "
            "against a Git repository to show behavior, mark that requirement `not_checked`."
        )
        mode_rules = (
            "- `candidate/` is a disposable scratch copy of the candidate commit. You SHOULD run "
            "the project's tests and targeted counterexamples inside `candidate/` (using `tmp/` for "
            "temporary files). Do not modify anything outside this review directory, do not commit to "
            "the live repository, push, use the network, or start another agent.\n"
            "- Every command runs inside the sandbox; never ask to run one outside it or with "
            "elevated permissions. If the sandbox blocks a command, record it under `runs` with "
            "`ran: false` and the error in `why`, and continue the review (in-sandbox adjustments "
            "such as using `tmp/` or skipping only the blocked test are allowed). When a requirement "
            "depended on a blocked command, judging it by reading alone is `not_checked`, never `met`.\n"
            "- `candidate/` is not a Git repository and `git init` may be denied by the sandbox. "
            "Facts in `evidence/HOST.md` (live branch, commit list, working tree state) were read by the host "
            f"and can be cited for requirements about {tree_owner} without running Git. {git_clause}"
        )
        verify_step = (
            "Run the project's test suite and targeted edge-case checks inside `candidate/` "
            "to verify whether the change works. Record each command you ran (or could not run) under `runs`."
        )
        blocked_rule = (
            "\n- `BLOCKED`: if no requirement can be verified as `met` with a passing run because required verification "
            "commands cannot execute due to environment or sandbox failure (permission denied, missing executable, "
            "sandbox block, or exit 126/127), the verdict MUST be `BLOCKED` even if you think you see issues by reading "
            "the code. Infrastructure failure must never masquerade as `CHANGES`: requirements you could not exercise "
            "are `not_checked`, and `runs` records each blocked or failed-to-start attempt (record at least one attempt). "
            "When another command does pass and verifies at least one `met` requirement while a separate command is blocked, "
            "mark only the blocked requirement `not_checked` and return `ACCEPT` or `CHANGES` instead."
        )
    else:
        mode_rules = (
            "- Read-only review: do not edit, create, or delete files, do not run project code or tests, "
            "and do not use the network. Record `runs` as an empty list `[]` (or explain any unrun verification under `not_examined`)."
        )
        verify_step = "Inspect the patch, source, and tests carefully by reading `change.patch` and `candidate/`."
        blocked_rule = ""

    if review_limit_seconds is not None and review_limit_seconds > 0:
        time_limit = (
            f"- Time limit: you have approximately {format_duration(review_limit_seconds)} for this review. "
            "Prefer fast targeted tests and debug builds; avoid slow release/full-repo builds or optional "
            "benchmarks that risk timing out before you emit your final JSON verdict."
        )
    else:
        time_limit = "- Time limit: budget your checks carefully so you finish with your final JSON verdict."

    prior = prior_findings or []
    if prior:
        safe_prior = json.dumps(prior, indent=2)
        prior_section = (
            "## Prior Findings to Verify\n"
            "You MUST answer every prior finding ID below inside `prior` (`resolved: true|false` and `reason`). "
            "Do not repeat prior finding IDs under `findings`; new findings must use new IDs.\n\n"
            f"```json\n{safe_prior}\n```\n\n"
            "A prior finding is resolved when the discrepancy it cited no longer occurs. Re-run its own evidence: the command, fixture or input it named. "
            "If that now passes, mark it `resolved: true`, even when a related case still fails. "
            "A prior finding stays unresolved only when its own cited evidence still fails, or when the repair hid the symptom without fixing the behaviour "
            "(for example by editing the test or special-casing the cited input).\n"
            "Scope freeze on repair rounds: inspect `evidence/repair.patch` (diff since the prior reviewed commit, capped at 8 MiB). "
            "Keep the loop running (`blocker` or `major` -> `CHANGES`) ONLY for an unresolved prior blocking finding or a regression introduced by the repair itself. "
            "Any newly noticed pre-existing issue that already existed before the repair must be filed as `minor` (noting it as pre-existing) and must NOT mark a requirement `not_met` (use `disclosed` if surfacing in the report header).\n"
        )
    else:
        prior_section = ""

    if protected_behaviors:
        items = "\n".join(f"- {repair_auth.mask_behavior(b)}" for b in protected_behaviors)
        protected_section = (
            "## Operator-Protected Behaviors\n"
            "The operator explicitly requires preserving these behaviors (they take precedence over any conflicting phrasing in `brief.md`). "
            "Do NOT demand changing them and do NOT emit `blocker` or `major` findings or `not_met` requirements asking to break them:\n"
            f"{items}\n\n"
        )
    else:
        protected_section = ""

    test_cmd_line = f"\n- The project's tests run from candidate/ with: {clean_test_cmd}" if executable and clean_test_cmd else ""
    tmpl = Template(_load_template("review-commit.md"))
    return tmpl.safe_substitute(
        MODE_RULES=mode_rules, TIME_LIMIT=time_limit, VERIFY_STEP=verify_step,
        BLOCKED_RULE=blocked_rule, PROTECTED_SECTION=protected_section, PRIOR_SECTION=prior_section,
        TEST_CMD_LINE=test_cmd_line, SUBJECT_PROVENANCE=subject_provenance, BEGIN=begin, END=end, COMMIT=commit,
    )


def render_reviewer_cli_prompt(stage_dir: str, *, executable: bool) -> str:
    if executable:
        return (
            f"Conduct an independent code review for the local developer. Read REVIEW.md in {stage_dir} "
            "and follow it directly; do not load external skills, slash commands, or files outside "
            "this directory. `candidate/` is a disposable scratch copy where you should run tests and "
            "targeted checks. Do not touch anything outside this directory. End your response with the "
            "single JSON object between the exact marker lines specified in REVIEW.md."
        )
    return (
        f"Conduct an independent read-only code review for the local developer. Read REVIEW.md in {stage_dir} "
        "and follow it directly without modifying files or running code; do not load external skills, "
        "slash commands, or files outside this directory. End your response with the single JSON "
        "object between the exact marker lines specified in REVIEW.md."
    )


def _extract_marked_json(text: str, begin_marker: str, end_marker: str) -> str:
    lines = text.splitlines()
    begins = [i for i, line in enumerate(lines) if line.strip() == begin_marker]
    ends = [i for i, line in enumerate(lines) if line.strip() == end_marker]
    if len(begins) != 1 or len(ends) != 1 or ends[0] <= begins[0]:
        raise Refused("review output missing unique begin/end marker lines")
    body = "\n".join(lines[begins[0] + 1 : ends[0]]).strip()
    if body.startswith("```"):
        # Strip accidental single fenced block only if it wraps the entire body cleanly.
        inner = body.splitlines()
        if len(inner) >= 3 and inner[-1].strip() == "```":
            body = "\n".join(inner[1:-1]).strip()
    if not body:
        raise Refused("empty body between review markers")
    return body


def _safe_val(val: Any) -> str:
    return mask_line(val, max_len=80) if isinstance(val, str) else f"<{type(val).__name__}>"


def _strict_loads(raw_json: str) -> Any:
    def _no_dupes(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for k, v in pairs:
            if k in out:
                raise Refused(f"duplicate JSON key in review: {_safe_val(k)}")
            out[k] = v
        return out

    def _no_const(tok: str) -> None:
        raise Refused(f"invalid JSON constant in review: {_safe_val(tok)}")

    try:
        return json.loads(raw_json, object_pairs_hook=_no_dupes, parse_constant=_no_const)
    except Refused:
        raise
    except RecursionError as exc:
        raise Refused("review JSON nested too deep") from exc
    except ValueError as exc:
        raise Refused(f"invalid JSON between review markers: {exc}") from exc


def _mask_cut(val: str, *, max_len: int, field: str, cut: list[str] | None) -> str:
    full = mask_line(val)
    if len(full) <= max_len:
        return full
    if cut is not None:
        cut.append(field)
    return full[: max_len - len(CUT)] + CUT if max_len > len(CUT) else full[:max_len]


def _req_str(
    obj: dict[str, Any], key: str, *, max_len: int, allow_empty: bool = False,
    cut: list[str] | None = None, field: str = "",
) -> str:
    val = obj.get(key)
    if not isinstance(val, str):
        raise Refused(f"field {key!r} must be a string")
    if not allow_empty and not val.strip():
        raise Refused(f"field {key!r} cannot be empty")
    out = _mask_cut(val, max_len=max_len, field=field or key, cut=cut)
    if not allow_empty and not out:
        raise Refused(f"field {key!r} cannot be empty")
    return out


def parse_review(
    text: str, *, begin_marker: str, end_marker: str, expected_commit: str,
    prior_findings: list[dict[str, Any]] | None = None, executable: bool = True,
) -> dict[str, Any]:
    """Extract, strictly validate, and mask a sortie.review.v1 object."""
    if not isinstance(text, str) or not text.strip():
        raise Refused("empty review output")
    body = _extract_marked_json(text, begin_marker, end_marker)
    obj = _strict_loads(body)
    if not isinstance(obj, dict) or set(obj) != REQUIRED_TOP_KEYS:
        raise Refused("review JSON keys do not match sortie.review.v1 schema")
    if obj["schema"] != REVIEW_SCHEMA:
        raise Refused(f"unsupported review schema: {_safe_val(obj['schema'])}")
    verdict = obj["verdict"]
    if verdict not in VERDICTS:
        raise Refused(f"invalid verdict: {_safe_val(verdict)}")
    target = obj["target"]
    if target != {"kind": "commit", "commit": expected_commit}:
        raise Refused("review target does not match candidate commit")

    # Requirements
    cut: list[str] = []
    reqs_in = obj["requirements"]
    if not isinstance(reqs_in, list) or not 1 <= len(reqs_in) <= MAX_LIST:
        raise Refused("requirements must be a non-empty list (<= 64 items)")
    reqs: list[dict[str, Any]] = []
    for i, item in enumerate(reqs_in):
        if not isinstance(item, dict) or set(item) != {"asked", "status", "where"}:
            raise Refused("invalid requirement entry")
        status = item["status"]
        if status not in REQ_STATUSES:
            raise Refused(f"invalid requirement status: {_safe_val(status)}")
        reqs.append({
            "asked": _req_str(item, "asked", max_len=MAX_SHORT, cut=cut, field=f"requirements[{i}].asked"),
            "status": status,
            "where": _req_str(item, "where", max_len=MAX_SHORT, allow_empty=(status == "not_checked"), cut=cut, field=f"requirements[{i}].where"),
        })

    # Prior findings
    prior_expected = {p["id"]: p for p in (prior_findings or [])}
    prior_in = obj["prior"]
    if not isinstance(prior_in, list) or len(prior_in) > MAX_LIST:
        raise Refused("prior must be a list")
    prior_out: list[dict[str, Any]] = []
    seen_prior: set[str] = set()
    for i, item in enumerate(prior_in):
        if not isinstance(item, dict) or set(item) != {"id", "resolved", "reason"}:
            raise Refused("invalid prior entry")
        pid = item["id"]
        if not isinstance(pid, str) or pid not in prior_expected or pid in seen_prior:
            raise Refused(f"unexpected or duplicate prior finding id: {_safe_val(pid)}")
        if type(item["resolved"]) is not bool:
            raise Refused(f"prior finding {pid!r} resolved must be boolean")
        seen_prior.add(pid)
        prior_out.append({
            "id": pid,
            "resolved": item["resolved"],
            "reason": _req_str(item, "reason", max_len=MAX_LONG, cut=cut, field=f"prior[{i}].reason"),
        })
    if seen_prior != set(prior_expected):
        missing = sorted(set(prior_expected) - seen_prior)
        raise Refused(f"review did not answer prior findings: {missing}")

    # New findings
    findings_in = obj["findings"]
    if not isinstance(findings_in, list) or len(findings_in) > MAX_LIST:
        raise Refused("findings must be a list")
    findings_out: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for i, item in enumerate(findings_in):
        keys = {"id", "severity", "location", "claim", "evidence", "recommendation", "requirement"}
        if not isinstance(item, dict) or set(item) != keys:
            raise Refused("invalid finding entry")
        fid = item["id"]
        if (
            not isinstance(fid, str)
            or not FINDING_ID_RE.fullmatch(fid)
            or fid in seen_ids
            or fid in prior_expected
            or mask_line(fid) != fid
        ):
            raise Refused(f"invalid, secret-shaped, or colliding finding id: {_safe_val(fid)}")
        sev = item["severity"]
        if sev not in SEVERITIES:
            raise Refused(f"invalid finding severity: {_safe_val(sev)}")
        req_idx = item["requirement"]
        if req_idx is None:
            ref_indices: tuple[int, ...] = ()
        elif type(req_idx) is int and 1 <= req_idx <= len(reqs):
            ref_indices = (req_idx,)
        elif (
            isinstance(req_idx, list) and 1 <= len(req_idx) <= MAX_LIST
            and all(type(x) is int and 1 <= x <= len(reqs) for x in req_idx)
            and len(set(req_idx)) == len(req_idx)
        ):
            ref_indices = tuple(req_idx)
            req_idx = list(req_idx)
        else:
            raise Refused(f"finding {fid!r} requirement must be null, 1-based int, or unique non-empty int list: {_safe_val(req_idx)}")
        for idx in ref_indices:
            if sev in ("blocker", "major"):
                st = reqs[idx - 1]["status"]
                if st == "met":
                    reqs[idx - 1]["status"] = "not_met"
                    reqs[idx - 1]["status_by_host"] = True
                elif st == "not_checked":
                    raise Refused(f"blocking finding {fid!r} cannot reference requirement {idx} marked {st}")
        seen_ids.add(fid)
        findings_out.append({
            "id": fid, "severity": sev,
            "location": _req_str(item, "location", max_len=MAX_SHORT, cut=cut, field=f"findings[{i}].location"),
            "claim": _req_str(item, "claim", max_len=MAX_LONG, cut=cut, field=f"findings[{i}].claim"),
            "evidence": _req_str(item, "evidence", max_len=MAX_LONG, cut=cut, field=f"findings[{i}].evidence"),
            "recommendation": _req_str(item, "recommendation", max_len=MAX_LONG, cut=cut, field=f"findings[{i}].recommendation"),
            "requirement": req_idx,
        })

    # Runs (command, summary, and why all pass through mask_line)
    runs_in = obj["runs"]
    if not isinstance(runs_in, list) or len(runs_in) > MAX_LIST:
        raise Refused("runs must be a list")
    runs_out: list[dict[str, Any]] = []
    for i, item in enumerate(runs_in):
        if not isinstance(item, dict):
            raise Refused("invalid run entry")
        keys = set(item)
        if keys not in (
            {"command", "ran", "exit_code", "summary", "why"},
            {"command", "ran", "exit_code", "summary"},
        ):
            raise Refused("invalid run entry")
        ran = item["ran"]
        if type(ran) is not bool:
            raise Refused("run.ran must be boolean")
        if not ran and "why" not in item:
            raise Refused("invalid run entry")
        exit_code = item["exit_code"]
        if not ran and exit_code is not None:
            raise Refused("run.exit_code must be null when ran is false")
        if exit_code is not None and type(exit_code) is not int:
            raise Refused("run.exit_code must be int or null")
        runs_out.append({
            "command": _req_str(item, "command", max_len=MAX_SHORT, cut=cut, field=f"runs[{i}].command"),
            "ran": ran,
            "exit_code": exit_code,
            "summary": _req_str(item, "summary", max_len=MAX_LONG, allow_empty=not ran, cut=cut, field=f"runs[{i}].summary"),
            "why": _req_str(item, "why", max_len=MAX_LONG, allow_empty=ran, cut=cut, field=f"runs[{i}].why") if "why" in item else "",
        })

    # Examined / not_examined
    examined = obj["examined"]
    not_examined = obj["not_examined"]
    if not isinstance(examined, list) or not 1 <= len(examined) <= MAX_LIST:
        raise Refused("examined must be a non-empty list")
    if not isinstance(not_examined, list) or len(not_examined) > MAX_LIST:
        raise Refused("not_examined must be a list")
    ex_out = [m for i, x in enumerate(examined) if isinstance(x, str) and x.strip() and (m := _mask_cut(x, max_len=MAX_SHORT, field=f"examined[{i}]", cut=cut))]
    if len(ex_out) != len(examined):
        raise Refused("examined entries must be non-empty strings")
    ne_out = [m for i, x in enumerate(not_examined) if isinstance(x, str) and x.strip() and (m := _mask_cut(x, max_len=MAX_SHORT, field=f"not_examined[{i}]", cut=cut))]
    if len(ne_out) != len(not_examined):
        raise Refused("not_examined entries must be non-empty strings")

    # Verdict and requirement-to-finding consistency checks
    blocking_new = [f for f in findings_out if f["severity"] in ("blocker", "major")]
    unmet_indices = [i for i, r in enumerate(reqs, 1) if r["status"] == "not_met"]
    met_reqs = [r for r in reqs if r["status"] == "met"]
    all_disclosed = bool(reqs) and all(r["status"] == "disclosed" for r in reqs)
    ran_commands = [r for r in runs_out if r["ran"]]
    blocked_runs = [r for r in runs_out if (not r["ran"]) or (r["exit_code"] in (None, 126, 127))]
    ordinary_runs = [r for r in ran_commands if r["exit_code"] not in (None, 126, 127)]
    passing_runs = [r for r in ran_commands if r["exit_code"] == 0]
    unresolved_blocking_prior = [
        p for p in prior_out
        if not p["resolved"] and prior_expected[p["id"]].get("severity") in ("blocker", "major")
    ]
    if unmet_indices and not unresolved_blocking_prior and verdict != "BLOCKED":
        covered: set[int] = set()
        for f in blocking_new:
            r = f["requirement"]
            if isinstance(r, list):
                covered.update(r)
            elif r is not None:
                covered.add(r)
        uncovered = [i for i in unmet_indices if i not in covered]
        if uncovered:
            raise Refused(f"not_met requirement(s) {uncovered} require a referencing blocker/major finding or unresolved prior")
    blocked_by_host = False
    blocked_reason: str | None = None
    if verdict == "ACCEPT":
        if blocking_new or unmet_indices or unresolved_blocking_prior:
            raise Refused("ACCEPT is invalid when blocker/major findings, unmet requirements, or unresolved prior majors stand")
        if not (met_reqs or all_disclosed):
            raise Refused("ACCEPT requires at least one requirement marked met (or all requirements disclosed)")
        if executable and not passing_runs:
            raise Refused("executable review ACCEPT requires at least one passing command run (ran=true, exit_code=0)")
    elif verdict == "CHANGES":
        if not (blocking_new or unmet_indices or unresolved_blocking_prior):
            raise Refused("CHANGES requires at least one blocker/major finding, unmet requirement, or unresolved blocking prior finding")
        if executable and not ordinary_runs:
            verdict = "BLOCKED"
            blocked_by_host = True
            blocked_reason = "no verification command executed normally (0 ordinary runs)"
    elif verdict == "BLOCKED":
        if not executable:
            raise Refused("BLOCKED is only valid in executable review")
        if not blocked_runs:
            raise Refused("BLOCKED requires at least one blocked or failed-to-start run (ran=false or exit_code 126/127)")
        if passing_runs and met_reqs:
            raise Refused("BLOCKED is invalid when a command ran and passed (ran=true, exit_code=0) and a requirement is met")

    out: dict[str, Any] = {
        "schema": REVIEW_SCHEMA, "verdict": verdict, "target": target,
        "requirements": reqs, "findings": findings_out, "prior": prior_out,
        "runs": runs_out, "examined": ex_out, "not_examined": ne_out,
        "truncated_fields": cut,
    }
    if blocked_by_host:
        out["blocked_by_host"] = True
        out["blocked_reason"] = blocked_reason
    return out
