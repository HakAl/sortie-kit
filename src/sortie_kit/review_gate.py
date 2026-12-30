"""Opt-in conditional review gating (--review-when {always,auto,never})."""
from __future__ import annotations

import os
from pathlib import Path
import re
from typing import Any, Callable

from . import mask
from .models import Refused, RunConfig

REVIEW_WHEN_CHOICES: tuple[str, ...] = ("always", "auto", "never")
DEFAULT_REVIEW_MIN_LINES = 40
MAX_REVIEW_MIN_LINES = 1_000_000
DEFAULT_REVIEW_MIN_BYTES = 3072
MAX_REVIEW_MIN_BYTES = 8 * 1024 * 1024
DEFAULT_REVIEW_MAX_SKIP_FILES = 2
MAX_REVIEW_MAX_SKIP_FILES = 10_000
STOP_REVIEW_SKIPPED = "review_skipped_by_policy"
GATE_TIMEOUT_SECONDS = 30.0
MAX_BLOB_SCAN_BYTES = 1024 * 1024
MAX_TOTAL_BLOB_SCAN_BYTES = 4 * 1024 * 1024
_MAX_RECORDED_PATHS = 16
_SPECIAL_MODES = ("120000", "160000")
_ZERO_OID_RE = re.compile(r"^0+\Z")
_KIT_ROUND0_OUT_FILES = (
    "round-0-builder-prompt.md",
    "round-0-builder.stdout.log",
    "round-0-builder.stderr.log",
)

_MODE_RE = re.compile(r"^[0-7]{6}\Z")
_OID_RE = re.compile(r"^[0-9a-f]{40,64}\Z")
_STATUS_RE = re.compile(r"^[AMDTUXB]\Z")

_TEST_CONFIG_RE = re.compile(
    r"(?:^|/)(?:conftest\.py|\.?pytest\.ini|tox\.ini|noxfile\.py|pyproject\.toml|setup\.cfg|package\.json|jest\.config\.[^/]+|vitest\.config\.[^/]+|\.mocharc(?:\.[^/]+)?)\Z",
    re.IGNORECASE,
)
_TEST_OR_FIXTURE_RE = re.compile(
    r"(?:^|/)(?:tests?|__tests__|specs?|fixtures?|testdata|__snapshots__)/"
    r"|(?:^|/)test_[^/]+\Z|_tests?\.[^/]+\Z|_specs?\.[^/]+\Z|\.(?:spec|test|snap)\.[^/]+\Z|\.snap\Z|(?:^|/)tests?\.[^/]+\Z",
    re.IGNORECASE,
)
_CAMEL_TEST_RE = re.compile(r"Tests?\.[A-Za-z0-9]+\Z")


def _check_threshold(name: str, value: int | None, upper: int) -> None:
    if value is None:
        return
    if isinstance(value, bool) or not isinstance(value, int) or value < 0 or value > upper:
        raise Refused(f"{name} must be an integer between 0 and {upper}")


def validate_review_policy_args(
    *,
    review_when: str,
    min_lines: int | None,
    min_bytes: int | None,
    max_skip_files: int | None,
    review_existing: str | None,
    has_repair_scope: bool,
    has_verify_cmd: bool = False,
) -> tuple[str, int, int, int]:
    """Validate --review-when and threshold options fail-closed; return effective thresholds."""
    if not isinstance(review_when, str) or review_when not in REVIEW_WHEN_CHOICES:
        raise Refused(f"--review-when must be one of {', '.join(REVIEW_WHEN_CHOICES)}")
    if review_existing is not None and review_when != "always":
        raise Refused(f"--review-when {review_when} cannot be combined with --review-existing")
    if has_repair_scope and review_when == "never":
        raise Refused("--review-when never cannot be combined with --repair-scope")
    if has_verify_cmd and review_when == "never":
        raise Refused("--review-when never cannot be combined with --verify-repair-cmd")
    if review_when != "auto" and any(v is not None for v in (min_lines, min_bytes, max_skip_files)):
        raise Refused("--review-min-lines, --review-min-bytes, and --review-max-skip-files require --review-when auto")
    _check_threshold("--review-min-lines", min_lines, MAX_REVIEW_MIN_LINES)
    _check_threshold("--review-min-bytes", min_bytes, MAX_REVIEW_MIN_BYTES)
    _check_threshold("--review-max-skip-files", max_skip_files, MAX_REVIEW_MAX_SKIP_FILES)
    return (
        review_when,
        DEFAULT_REVIEW_MIN_LINES if min_lines is None else min_lines,
        DEFAULT_REVIEW_MIN_BYTES if min_bytes is None else min_bytes,
        DEFAULT_REVIEW_MAX_SKIP_FILES if max_skip_files is None else max_skip_files,
    )


def validate_review_policy(config: RunConfig) -> tuple[str, int, int, int]:
    """Validate RunConfig review-when settings at loop preflight."""
    return validate_review_policy_args(
        review_when=config.review_when,
        min_lines=config.review_min_lines,
        min_bytes=config.review_min_bytes,
        max_skip_files=config.review_max_skip_files,
        review_existing=config.review_existing_base,
        has_repair_scope=(config.repair_scope_path is not None or config.repair_scope is not None),
        has_verify_cmd=(config.verify_repair_cmd is not None),
    )


def check_preflight_status(git: Any, repo: Path, *, review_when: str) -> tuple[bool, frozenset[str] | None]:
    """Capture preflight dirty/untracked state; refuse tracked/staged dirt upfront under --review-when never."""
    try:
        pre_status = git.status(repo)
    except (Refused, OSError) as exc:
        if review_when == "never":
            raise Refused(f"could not inspect working tree before --review-when never: {exc}") from exc
        return True, None
    if review_when == "never" and any(not p.startswith("?? ") for p in pre_status):
        raise Refused("repository has uncommitted tracked or staged edits; commit or stash before --review-when never")
    return bool(pre_status), frozenset(p for p in pre_status if p.startswith("?? "))


def safe_diff_numstat(git: Any, repo: Path, base_head: str, head_cur: str) -> dict[str, Any]:
    """Read reporting-only diff_numstat, falling back to an unavailable marker on Git errors."""
    if head_cur == base_head:
        return {"files_touched": 0, "lines_added": 0, "lines_deleted": 0}
    try:
        return git.diff_numstat(repo, base_head, head_cur)
    except (Refused, OSError):
        return {"files_touched": 0, "lines_added": 0, "lines_deleted": 0, "unavailable": True}


def is_test_config_path(path: str) -> bool:
    return bool(_TEST_CONFIG_RE.search(path))


def is_test_or_fixture_path(path: str) -> bool:
    if _TEST_CONFIG_RE.search(path) or _TEST_OR_FIXTURE_RE.search(path):
        return True
    base = path.rsplit("/", 1)[-1]
    return bool(_CAMEL_TEST_RE.search(base))


def parse_numstat_z(raw: bytes) -> list[tuple[int | None, int | None, str]]:
    """Strictly parse `git diff --numstat -z --no-renames` output; raise Refused on any malformed entry."""
    if not raw:
        return []
    if not raw.endswith(b"\x00"):
        raise Refused("malformed git diff --numstat -z output")
    rows: list[tuple[int | None, int | None, str]] = []
    seen: set[str] = set()
    for item in raw.removesuffix(b"\x00").split(b"\x00"):
        entry = item.decode("utf-8", "surrogateescape")
        parts = entry.split("\t", 2)
        if len(parts) != 3 or not parts[2]:
            raise Refused("malformed git diff --numstat -z entry")
        a_s, d_s, path = parts
        if path in seen:
            raise Refused("duplicate path in git diff --numstat -z output")
        seen.add(path)
        if a_s == "-" and d_s == "-":
            rows.append((None, None, path))
        elif a_s.isascii() and a_s.isdigit() and d_s.isascii() and d_s.isdigit():
            rows.append((int(a_s), int(d_s), path))
        else:
            raise Refused("invalid counts in git diff --numstat -z output")
    return rows


def parse_raw_z(raw: bytes) -> list[tuple[str, str, str, str, str, str]]:
    """Strictly parse `git diff --raw -z --no-abbrev --no-renames` into (old_mode, new_mode, old_oid, new_oid, status, path)."""
    if not raw:
        return []
    if not raw.endswith(b"\x00"):
        raise Refused("malformed git diff --raw -z output")
    parts = raw.removesuffix(b"\x00").split(b"\x00")
    if len(parts) % 2 != 0:
        raise Refused("malformed git diff --raw -z output")
    rows: list[tuple[str, str, str, str, str, str]] = []
    seen: set[str] = set()
    for i in range(0, len(parts), 2):
        try:
            hdr = parts[i].decode("ascii")
        except UnicodeDecodeError as exc:
            raise Refused("non-ASCII header in git diff --raw -z output") from exc
        if not hdr.startswith(":"):
            raise Refused("malformed git diff --raw -z header")
        toks = hdr[1:].split(" ")
        if len(toks) != 5:
            raise Refused("malformed git diff --raw -z header tokens")
        old_m, new_m, old_oid, new_oid, status = toks
        if (
            not _MODE_RE.fullmatch(old_m)
            or not _MODE_RE.fullmatch(new_m)
            or not _OID_RE.fullmatch(old_oid)
            or not _OID_RE.fullmatch(new_oid)
            or not _STATUS_RE.fullmatch(status)
        ):
            raise Refused("invalid fields in git diff --raw -z header")
        path = parts[i + 1].decode("utf-8", "surrogateescape")
        if not path or path in seen:
            raise Refused("invalid or duplicate path in git diff --raw -z output")
        seen.add(path)
        rows.append((old_m, new_m, old_oid, new_oid, status, path))
    return rows


def _scan_blobs_for_nul(
    git: Any,
    repo: Path,
    meta_rows: list[tuple[str, str, str, str, str, str]],
    *,
    rem_fn: Callable[[], float],
) -> tuple[bool, bool]:
    """Read committed old/new blobs boundedly to detect NUL bytes independent of diff attributes.

    Returns (blob_has_nul, inspection_failed).
    """
    if not hasattr(git, "read_blob"):
        return False, True
    scanned = 0
    seen_oids: set[str] = set()
    for old_m, new_m, old_oid, new_oid, _st, _path in meta_rows:
        for mode, oid in ((old_m, old_oid), (new_m, new_oid)):
            if mode == "000000" or _ZERO_OID_RE.fullmatch(oid) or oid in seen_oids:
                continue
            seen_oids.add(oid)
            rem = rem_fn()
            avail = MAX_TOTAL_BLOB_SCAN_BYTES - scanned
            if rem <= 0 or avail <= 0:
                return False, True
            try:
                blob = git.read_blob(repo, oid, timeout=rem, max_bytes=min(MAX_BLOB_SCAN_BYTES, avail))
            except (Refused, OSError):
                return False, True
            scanned += len(blob)
            if b"\x00" in blob:
                return True, False
    return False, False


def _kit_round0_out_entries(out_path: Path, repo: Path, *, out_in_working_tree: bool) -> frozenset[str]:
    if not out_in_working_tree:
        return frozenset()
    try:
        out_real = Path(os.path.realpath(out_path))
        repo_real = Path(os.path.realpath(repo))
        rel_dir = out_real.relative_to(repo_real)
    except (OSError, ValueError):
        return frozenset()
    return frozenset(f"?? {(rel_dir / name).as_posix()}" for name in _KIT_ROUND0_OUT_FILES)


def _mask_paths(paths: list[str]) -> list[str]:
    return [mask.mask_line(p, max_len=200) for p in paths[:_MAX_RECORDED_PATHS]]


def evaluate_review_gate(
    *,
    config: RunConfig,
    repo: Path,
    base_head: str,
    head_cur: str,
    round0_commit: str | None,
    b_res: Any,
    builder_why: str | None = None,
    diff_summary_unavailable: bool = False,
    dirty_paths: list[str],
    initial_untracked: frozenset[str] | None,
    out_path: Path,
    out_in_working_tree: bool,
    scope: Any,
    git: Any,
    deadline: float,
    clock: Callable[[], float],
) -> tuple[str, str | None, dict[str, Any]]:
    """Evaluate round-0 review policy. Returns (action, stop_reason, gate_record)."""
    policy, min_lines, min_bytes, max_skip_files = validate_review_policy(config)
    if policy == "always":
        return "review", None, {}

    builder_output_incomplete = bool(getattr(b_res, "stdout_truncated", False)) or (
        getattr(b_res, "pipe_drained", True) is not True
    )
    builder_reported_fail = config.builder.output_form is not None and builder_why not in (None, "no_answer")
    builder_clean = (
        b_res.exit_code == 0
        and not b_res.timed_out
        and not b_res.error
        and not builder_output_incomplete
        and not builder_reported_fail
    )
    has_tracked_dirt = any(not p.startswith("?? ") for p in dirty_paths)
    exempt_out = _kit_round0_out_entries(out_path, repo, out_in_working_tree=out_in_working_tree)
    new_untracked = [
        p[3:] for p in dirty_paths
        if p.startswith("?? ")
        and p not in exempt_out
        and (initial_untracked is None or p not in initial_untracked)
    ]

    record: dict[str, Any] = {"policy": policy, "decision": "review" if policy == "auto" else "stop", "reasons": []}
    if policy == "auto":
        record["thresholds"] = {
            "min_lines": min_lines, "min_bytes": min_bytes, "max_skip_files": max_skip_files,
        }

    def _rem() -> float:
        return deadline - clock()

    reasons: list[str] = []
    if not builder_clean:
        if b_res.timed_out:
            reasons.append("builder_timed_out")
        elif b_res.exit_code != 0 or b_res.error:
            reasons.append("builder_exit_nonzero")
        if builder_output_incomplete:
            reasons.append("builder_output_incomplete")
        if builder_reported_fail:
            reasons.append("builder_reported_failure")
    if initial_untracked is None:
        reasons.append("initial_status_unverified")
    if diff_summary_unavailable:
        reasons.append("diff_summary_unavailable")
    if has_tracked_dirt:
        reasons.append("tracked_or_staged_dirt")
    if new_untracked:
        reasons.append("new_untracked_files")
        record["new_untracked_paths"] = _mask_paths(new_untracked)
    if policy == "auto" and scope is not None:
        reasons.append("repair_scope_present")

    history_ok = round0_commit == head_cur
    if history_ok:
        rem_anc = _rem()
        if rem_anc <= 0:
            history_ok = False
            reasons.append("git_diff_inspection_failed")
        else:
            try:
                history_ok = bool(git.is_ancestor(repo, base_head, head_cur, timeout=rem_anc))
            except (Refused, OSError):
                history_ok = False
                reasons.append("git_diff_inspection_failed")
    if not history_ok and "git_diff_inspection_failed" not in reasons:
        reasons.append("branch_or_history_changed")

    include_patch = policy == "auto"
    stats_ok = False
    files_touched = lines_changed = patch_bytes = binary_files = 0
    patch_truncated = patch_has_nul = blob_has_nul = False
    edited_test_paths: list[str] = []
    special_mode_paths: list[str] = []
    meta_rows: list[tuple[str, str, str, str, str, str]] = []

    if policy == "auto" or not reasons:
        rem_diff = _rem()
        if rem_diff <= 0 or not hasattr(git, "diff_gate_raw"):
            reasons.append("git_diff_inspection_failed")
        else:
            try:
                raw_data = git.diff_gate_raw(
                    repo, base_head, head_cur,
                    max_patch_bytes=min_bytes, include_patch=include_patch, timeout=rem_diff,
                )
                num_rows = parse_numstat_z(raw_data["numstat_raw"])
                meta_rows = parse_raw_z(raw_data["raw_meta"])
                if len(num_rows) != len(meta_rows) or {p for _, _, p in num_rows} != {p for _, _, _, _, _, p in meta_rows}:
                    raise Refused("git diff --numstat and --raw path sets diverged")
                files_touched = len(num_rows)
                lines_changed = sum((a or 0) + (d or 0) for a, d, _ in num_rows)
                binary_files = sum(1 for a, d, _ in num_rows if a is None or d is None)
                if include_patch:
                    patch_bytes = int(raw_data["patch_bytes"])
                    patch_truncated = bool(raw_data["patch_truncated"])
                    patch_has_nul = bool(raw_data.get("patch_has_nul", False))
                for old_m, new_m, _old_oid, _new_oid, status, path in meta_rows:
                    if old_m in _SPECIAL_MODES or new_m in _SPECIAL_MODES:
                        special_mode_paths.append(path)
                    if status in ("M", "D", "T") and is_test_or_fixture_path(path):
                        edited_test_paths.append(path)
                    elif status == "A" and is_test_config_path(path):
                        edited_test_paths.append(path)
                stats_ok = True
            except (Refused, OSError, KeyError, TypeError, ValueError):
                reasons.append("git_diff_inspection_failed")

    if stats_ok:
        if files_touched == 0:
            reasons.append("empty_diff")
        if policy == "auto":
            if lines_changed >= min_lines:
                reasons.append("lines_at_or_above_threshold")
            if patch_truncated or patch_bytes >= min_bytes:
                reasons.append("bytes_at_or_above_threshold")
            if files_touched > max_skip_files:
                reasons.append("files_above_threshold")
            if binary_files > 0 or patch_has_nul:
                reasons.append("binary_files_changed")
            if special_mode_paths:
                reasons.append("symlink_or_gitlink_changed")
                record["special_mode_paths"] = _mask_paths(special_mode_paths)
            if edited_test_paths:
                reasons.append("preexisting_test_or_fixture_edited")
                record["edited_test_paths"] = _mask_paths(edited_test_paths)
            if not reasons:
                blob_has_nul, blob_failed = _scan_blobs_for_nul(git, repo, meta_rows, rem_fn=_rem)
                if blob_has_nul:
                    reasons.append("binary_files_changed")
                elif blob_failed:
                    reasons.append("git_diff_inspection_failed")
        record["observed"] = {
            "files_touched": files_touched,
            "lines_changed": lines_changed,
            "binary_files": binary_files,
            **({"patch_bytes": patch_bytes, "patch_truncated": patch_truncated} if include_patch else {}),
            **({"patch_has_nul": True} if patch_has_nul else {}),
            **({"blob_has_nul": True} if blob_has_nul else {}),
        }

    dedup_reasons = list(dict.fromkeys(reasons))
    if not dedup_reasons:
        if policy == "never":
            skip_reason = "review_when=never"
        else:
            skip_reason = (
                f"review_when=auto (lines={lines_changed}<{min_lines}, "
                f"bytes={patch_bytes}<{min_bytes}, files={files_touched}<={max_skip_files})"
            )
        record["decision"] = "skip"
        record["reasons"] = [skip_reason]
        record["skip_reason"] = skip_reason
        return "skip", STOP_REVIEW_SKIPPED, record

    record["reasons"] = dedup_reasons
    if policy == "never":
        record["decision"] = "stop"
        if any(r in dedup_reasons for r in ("builder_timed_out", "builder_exit_nonzero", "builder_reported_failure", "builder_output_incomplete")):
            stop = "builder_failed"
        elif "tracked_or_staged_dirt" in dedup_reasons or "new_untracked_files" in dedup_reasons:
            stop = "builder_dirty_tree"
        elif "branch_or_history_changed" in dedup_reasons:
            stop = "builder_history_changed"
        elif "empty_diff" in dedup_reasons:
            stop = "empty_commit"
        else:
            stop = "review_gate_inspection_failed"
        return "stop", stop, record
    record["decision"] = "review"
    return "review", None, record


def run_round0_gate(
    *,
    config: RunConfig,
    repo: Path,
    base_head: str,
    head_cur: str,
    round0_commit: str | None,
    b_res: Any,
    builder_why: str | None = None,
    diff_summary_unavailable: bool = False,
    dirty_paths: list[str],
    initial_untracked: frozenset[str] | None,
    out_path: Path,
    out_in_working_tree: bool,
    scope: Any,
    git: Any,
    run_deadline: float,
    cleanup_reserve: float,
    clock: Callable[[], float],
    pre_skip_verify_fn: Callable[[], tuple[bool, str | None]] | None = None,
) -> tuple[str, str | None, dict[str, Any], bool | None]:
    """Run round-0 gate under a shared deadline; optionally gate an auto skip on C0 verify_repair_cmd."""
    gate_deadline = min(run_deadline - cleanup_reserve, clock() + GATE_TIMEOUT_SECONDS)
    action, g_stop, g_rec = evaluate_review_gate(
        config=config, repo=repo, base_head=base_head, head_cur=head_cur,
        round0_commit=round0_commit, b_res=b_res, builder_why=builder_why,
        diff_summary_unavailable=diff_summary_unavailable, dirty_paths=dirty_paths,
        initial_untracked=initial_untracked, out_path=out_path,
        out_in_working_tree=out_in_working_tree, scope=scope, git=git,
        deadline=gate_deadline, clock=clock,
    )
    verify_baseline_ok: bool | None = None
    if action == "skip" and config.review_when == "auto" and pre_skip_verify_fn is not None:
        v_ok, v_stop = pre_skip_verify_fn()
        verify_baseline_ok = v_ok
        g_rec["verify_gate_checked"] = True
        if v_stop is not None:
            g_rec["decision"] = "stop"
            g_rec["reasons"] = [v_stop]
            g_rec.pop("skip_reason", None)
            return "stop", v_stop, {"review_gate": g_rec}, verify_baseline_ok
        if not v_ok:
            g_rec["decision"] = "review"
            g_rec["reasons"] = ["verify_repair_cmd_failed"]
            g_rec.pop("skip_reason", None)
            return "review", None, {"review_gate": g_rec}, verify_baseline_ok
        g_rec["skip_reason"] = f"{g_rec.get('skip_reason') or 'review_when=auto'}; verify_repair_cmd passed"
        g_rec["reasons"] = [g_rec["skip_reason"]]
    fields: dict[str, Any] = {"review_gate": g_rec} if g_rec else {}
    if action == "skip":
        fields["review_skipped"] = True
        fields["review_skip_reason"] = g_rec.get("skip_reason") or "review_when"
    return action, g_stop, fields, verify_baseline_ok
