"""Wave 2a repair authorization: trusted scope loading, stop-on-conflict, file-boundary gate, and safe restore."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re
from typing import Any

from .compat_spec import CompatibilityError, CompatibilitySpec, load_compatibility_spec
from .external_file import ExternalFileError, dir_identity as _dir_identity, read_bounded_outside_repo
from .mask import LEFT_OUT, NO_TEXT, UNSEEN, mask_line
from .models import REPAIR_SCOPE_SCHEMA, Refused

MAX_SCOPE_BYTES = 64 * 1024
MAX_PROTECTED_BEHAVIORS = 32
MAX_PROTECTED_PATHS = 64
MAX_BEHAVIOR_LEN = 500
MAX_PATH_LEN = 500
SHA256_RE = re.compile(r"[0-9a-f]{64}\Z")
COMMIT_RE = re.compile(r"[0-9a-f]{40}\Z")
SCOPE_KEYS = frozenset({"schema", "direction_sha256", "base_commit", "protected_behaviors", "protected_paths"})
OPTIONAL_SCOPE_KEYS = frozenset({"compatibility"})
GLOB_CHARS = frozenset("*?[")


def mask_behavior(text: str) -> str:
    """Keep literal ASCII spaces when masking leaves the normalized instruction intact."""
    masked = mask_line(text, max_len=MAX_BEHAVIOR_LEN)
    if not isinstance(text, str):
        return masked
    stripped = text.strip()
    if (
        "  " in stripped
        and len(stripped) <= MAX_BEHAVIOR_LEN
        and stripped.isprintable()
        and NO_TEXT not in stripped
        and UNSEEN.search(stripped) is None
        and all(c == " " or not c.isspace() for c in stripped)
        and LEFT_OUT not in masked
        and masked == " ".join(stripped.split())
    ):
        return stripped
    return masked


class RepairScopeError(Refused):
    """Fail-closed error for repair-scope loading carrying an enumerated stop_reason."""

    def __init__(self, stop_reason: str, message: str) -> None:
        super().__init__(message)
        self.stop_reason = stop_reason


@dataclass(frozen=True)
class RepairScope:
    """Validated, hash-bound operator repair scope loaded from outside the target repo."""

    path: Path
    scope_sha256: str
    direction_sha256: str
    base_commit: str
    protected_behaviors: tuple[str, ...]
    protected_paths: tuple[str, ...]
    pinned_branch: str | None = None
    pinned_head: str | None = None
    path_classifications: tuple[dict[str, str], ...] = ()
    compatibility: CompatibilitySpec | None = None

    def to_report_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "schema": REPAIR_SCOPE_SCHEMA,
            "path": mask_line(str(self.path), max_len=240),
            "scope_sha256": self.scope_sha256,
            "direction_sha256": self.direction_sha256,
            "base_commit": self.base_commit,
            "protected_behaviors": [mask_behavior(b) for b in self.protected_behaviors],
            "protected_paths": [mask_line(p, max_len=MAX_PATH_LEN) for p in self.protected_paths],
        }
        if self.path_classifications:
            out["protected_path_statuses"] = [
                {
                    "path": mask_line(str(item.get("path") or ""), max_len=MAX_PATH_LEN),
                    "status": mask_line(str(item.get("status") or ""), max_len=64),
                }
                for item in self.path_classifications if isinstance(item, dict)
            ]
        if self.compatibility is not None:
            out["compatibility"] = self.compatibility.to_report_dict()
        return out


@dataclass(frozen=True)
class RepairAuthorization:
    """Single controller authorization decision governing repair dispatch."""

    authorized: bool
    stop_reason: str | None
    protected_behaviors: tuple[str, ...]
    conflict_requirements: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "authorized": self.authorized,
            "stop_reason": self.stop_reason,
            "protected_behaviors": [mask_behavior(b) for b in self.protected_behaviors],
            "conflict_requirements": [mask_line(c, max_len=500) for c in self.conflict_requirements],
        }


def _strict_json_loads(raw_text: str) -> Any:
    def _no_dupes(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for k, v in pairs:
            if k in out:
                raise RepairScopeError("repair_auth_contradictory", f"duplicate JSON key in repair scope: {mask_line(k, max_len=80)}")
            out[k] = v
        return out

    def _no_const(tok: str) -> None:
        raise RepairScopeError("repair_auth_contradictory", f"invalid JSON constant in repair scope: {mask_line(tok, max_len=40)}")

    try:
        return json.loads(raw_text, object_pairs_hook=_no_dupes, parse_constant=_no_const)
    except RepairScopeError:
        raise
    except (ValueError, RecursionError) as exc:
        raise RepairScopeError("repair_auth_contradictory", f"invalid repair scope JSON: {exc}") from exc


def _require_clean_text(val: Any, *, label: str, max_len: int) -> str:
    if not isinstance(val, str) or not val.strip() or len(val) > max_len:
        raise RepairScopeError("repair_auth_contradictory", f"{label} must be non-empty strings (<= {max_len} chars)")
    try:
        val.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise RepairScopeError("repair_auth_contradictory", f"{label} must be valid UTF-8 text") from exc
    if not val.isprintable() or NO_TEXT in val or UNSEEN.search(val):
        raise RepairScopeError("repair_auth_contradictory", f"{label} must contain only printable characters")
    if not mask_line(val, max_len=max_len).strip():
        raise RepairScopeError("repair_auth_contradictory", f"{label} cannot be empty after masking")
    return val


def _validate_protected_path(raw: Any) -> str:
    clean = _require_clean_text(raw, label="protected_paths entries", max_len=MAX_PATH_LEN)
    if "\\" in clean:
        raise RepairScopeError("repair_auth_contradictory", "protected_paths entries must be clean POSIX relative paths")
    if clean.startswith("/") or clean.endswith("/"):
        raise RepairScopeError("repair_auth_contradictory", f"protected_paths entry must be repo-relative without leading/trailing slash: {mask_line(clean, max_len=120)}")
    if any(ch in GLOB_CHARS for ch in clean):
        raise RepairScopeError("repair_auth_contradictory", f"protected_paths does not allow glob wildcards: {mask_line(clean, max_len=120)}")
    for part in clean.split("/"):
        if part in ("", ".", "..") or part.lower() == ".git":
            raise RepairScopeError("repair_auth_contradictory", f"invalid path segment in protected_paths: {mask_line(clean, max_len=120)}")
    return clean


def validate_protected_paths_list(paths_in: Any) -> tuple[str, ...]:
    """Validate protected_paths list syntax, uniqueness, and count (shared by file-loaded and preloaded scopes)."""
    if not isinstance(paths_in, (list, tuple)) or len(paths_in) > MAX_PROTECTED_PATHS:
        raise RepairScopeError("repair_auth_contradictory", f"protected_paths must be a list (<= {MAX_PROTECTED_PATHS} items)")
    paths: list[str] = []
    seen_paths: set[str] = set()
    for item in paths_in:
        clean = _validate_protected_path(item)
        if clean in seen_paths:
            raise RepairScopeError("repair_auth_contradictory", f"duplicate path in protected_paths: {mask_line(clean, max_len=120)}")
        seen_paths.add(clean)
        paths.append(clean)
    return tuple(paths)


def extract_raw_protected_paths(
    scope_path: Path | None,
    preloaded: RepairScope | None,
    repo: Path,
    *,
    extra_forbidden_roots: tuple[Path, ...] = (),
) -> tuple[tuple[str, ...], bool]:
    """Extract exact declared protected_paths for --out overlap checks even when scope validation fails.

    Returns (paths, unparseable). When unparseable is True, a scope was supplied but its protected_paths
    could not be reliably established, so callers must refuse any in-repository --out directory.
    """
    raw_items: list[str] = []
    if preloaded is not None:
        if not isinstance(preloaded.protected_paths, (list, tuple)):
            return (), True
        for p in preloaded.protected_paths:
            if not isinstance(p, str):
                return (), True
            raw_items.append(p)
    elif scope_path is not None:
        try:
            raw_bytes, _ = _read_bounded_outside_repo(scope_path, repo, extra_forbidden_roots=extra_forbidden_roots)
            obj = _strict_json_loads(raw_bytes.decode("utf-8"))
        except (RepairScopeError, UnicodeDecodeError, OSError):
            return (), True
        if not isinstance(obj, dict) or not isinstance(obj.get("protected_paths"), list):
            return (), True
        for p in obj["protected_paths"]:
            if not isinstance(p, str):
                return (), True
            raw_items.append(p)
    else:
        return (), False
    out: list[str] = []
    for item in raw_items:
        try:
            out.append(_validate_protected_path(item))
        except RepairScopeError:
            return (), True
    return tuple(out), False


def _read_bounded_outside_repo(
    path: Path, repo: Path, *, extra_forbidden_roots: tuple[Path, ...] = (),
) -> tuple[bytes, Path]:
    try:
        return read_bounded_outside_repo(
            path, repo, max_bytes=MAX_SCOPE_BYTES, label="repair scope",
            extra_forbidden_roots=extra_forbidden_roots,
        )
    except ExternalFileError as exc:
        raise RepairScopeError("repair_auth_missing", str(exc)) from exc


def verify_scope_binding(
    scope: RepairScope,
    *,
    direction_bytes: bytes,
    base_commit: str,
    branch: str | None = None,
    head: str | None = None,
) -> None:
    """Re-verify an already-loaded immutable RepairScope against live direction, base, branch, and HEAD."""
    if scope.direction_sha256 != hashlib.sha256(direction_bytes).hexdigest():
        raise RepairScopeError("repair_auth_stale", "repair scope direction_sha256 does not match direction file bytes")
    if scope.base_commit != base_commit:
        raise RepairScopeError("repair_auth_stale", "repair scope base_commit does not match resolved base commit")
    if scope.pinned_branch is not None and branch is not None and scope.pinned_branch != branch:
        raise RepairScopeError("repair_auth_stale", "repository branch changed after repair scope preflight")
    if scope.pinned_head is not None and head is not None and scope.pinned_head != head:
        raise RepairScopeError("repair_auth_stale", "repository HEAD changed after repair scope preflight")


def load_repair_scope(
    path: Path, *, repo: Path, direction_bytes: bytes, base_commit: str,
    extra_forbidden_roots: tuple[Path, ...] = (), reviewer_reads: bool = False,
) -> RepairScope:
    """Load, validate, and hash-bind a sortie.repair_scope.v1 file strictly outside repo."""
    raw, resolved = _read_bounded_outside_repo(path, repo, extra_forbidden_roots=extra_forbidden_roots)
    scope_sha256 = hashlib.sha256(raw).hexdigest()
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise RepairScopeError("repair_auth_contradictory", "repair scope file must be valid UTF-8") from exc
    obj = _strict_json_loads(text)
    if not isinstance(obj, dict) or not SCOPE_KEYS.issubset(obj) or not set(obj).issubset(SCOPE_KEYS | OPTIONAL_SCOPE_KEYS):
        raise RepairScopeError("repair_auth_contradictory", "repair scope JSON keys do not match sortie.repair_scope.v1")
    if obj["schema"] != REPAIR_SCOPE_SCHEMA:
        raise RepairScopeError("repair_auth_contradictory", f"unsupported repair scope schema: {mask_line(str(obj['schema']), max_len=80)}")
    dir_sha = obj["direction_sha256"]
    if not isinstance(dir_sha, str) or not SHA256_RE.fullmatch(dir_sha):
        raise RepairScopeError("repair_auth_contradictory", "repair scope direction_sha256 must be a 64-char lowercase hex SHA-256")
    base_sha = obj["base_commit"]
    if not isinstance(base_sha, str) or not COMMIT_RE.fullmatch(base_sha):
        raise RepairScopeError("repair_auth_contradictory", "repair scope base_commit must be a 40-char lowercase hex commit SHA")
    behaviors_in = obj["protected_behaviors"]
    if not isinstance(behaviors_in, list) or len(behaviors_in) > MAX_PROTECTED_BEHAVIORS:
        raise RepairScopeError("repair_auth_contradictory", f"protected_behaviors must be a list (<= {MAX_PROTECTED_BEHAVIORS} items)")
    behaviors: list[str] = [
        _require_clean_text(item, label="protected_behaviors entries", max_len=MAX_BEHAVIOR_LEN).strip()
        for item in behaviors_in
    ]
    paths = validate_protected_paths_list(obj["protected_paths"])
    compat: CompatibilitySpec | None = None
    if "compatibility" in obj:
        try:
            compat = load_compatibility_spec(
                obj["compatibility"], repo_root=repo, reviewer_reads=reviewer_reads,
                extra_forbidden_roots=extra_forbidden_roots,
            )
        except CompatibilityError as exc:
            raise RepairScopeError("repair_auth_contradictory", str(exc)) from exc

    scope = RepairScope(
        path=resolved, scope_sha256=scope_sha256, direction_sha256=dir_sha,
        base_commit=base_sha, protected_behaviors=tuple(behaviors), protected_paths=paths,
        compatibility=compat,
    )
    verify_scope_binding(scope, direction_bytes=direction_bytes, base_commit=base_commit)
    return scope


def evaluate_repair_authorization(
    review_record: dict[str, Any], *, scope: RepairScope | None,
) -> RepairAuthorization:
    """Stop automatic repair before dispatch whenever CHANGES carries a disclosed requirement conflict."""
    conflicts = tuple(
        str(r.get("asked") or "")
        for r in (review_record.get("requirements") or [])
        if isinstance(r, dict) and r.get("status") == "disclosed"
    )
    behaviors = scope.protected_behaviors if scope is not None else ()
    if conflicts:
        return RepairAuthorization(
            authorized=False, stop_reason="repair_scope_unresolvable",
            protected_behaviors=behaviors, conflict_requirements=conflicts,
        )
    return RepairAuthorization(
        authorized=True, stop_reason=None, protected_behaviors=behaviors, conflict_requirements=(),
    )


def check_test_boundary(
    diff_entries: list[tuple[str, str]], scope: RepairScope | None,
) -> list[list[str]]:
    """Return [[status, path], ...] for any diff entry touching a protected path."""
    if scope is None or not scope.protected_paths:
        return []
    protected = set(scope.protected_paths)
    return [[status, path] for status, path in diff_entries if path in protected]


def carry_open_findings(prior_findings: list[dict[str, Any]], parsed: dict[str, Any]) -> list[dict[str, Any]]:
    prior_by_id = {p["id"]: p for p in prior_findings}
    carried: list[dict[str, Any]] = []
    for item in parsed.get("prior") or []:
        if not item.get("resolved") and item["id"] in prior_by_id:
            carried.append({**prior_by_id[item["id"]], "prior_review_reason": item["reason"]})
    carried.extend(dict(f) for f in (parsed.get("findings") or []) if f.get("severity") in ("blocker", "major"))
    return carried


def render_repair_prompt(
    direction_text: str,
    *,
    round_num: int,
    prior_commit: str,
    review_record: dict[str, Any],
    protected_behaviors: tuple[str, ...] | list[str] = (),
) -> str:
    """Build a masked, structured repair prompt for the builder after CHANGES."""
    payload = {
        "verdict": review_record.get("verdict"),
        "findings": [f for f in (review_record.get("findings") or []) if isinstance(f, dict) and f.get("severity") in ("blocker", "major")],
        "unresolved_prior": [p for p in (review_record.get("prior") or []) if not p.get("resolved")],
        "unmet_requirements": [
            {**r, "index": idx}
            for idx, r in enumerate(review_record.get("requirements") or [], 1)
            if isinstance(r, dict) and r.get("status") == "not_met"
        ],
        "reviewer_runs": review_record.get("runs") or [],
    }
    findings_json = json.dumps(payload, indent=2)
    protected_block = ""
    if protected_behaviors:
        bullets = "\n".join(f"- {mask_behavior(b)}" for b in protected_behaviors)
        protected_block = (
            "## Protected Behaviors (Operator Constraint, Takes Precedence)\n\n"
            "The operator explicitly requires preserving the behaviors below. "
            "These constraints take precedence over any conflicting phrasing in the original direction, review findings, reviewer commands or run summaries, and any other reviewer-provided text. "
            "Do NOT break or alter them:\n"
            f"{bullets}\n\n"
        )
    return (
        f"# Repair Round {round_num} (Operator Run via sortie)\n\n"
        f"You are fixing commit `{prior_commit[:12]}` in the developer's local repository.\n"
        "An independent review returned `CHANGES` with the findings below.\n"
        "- Fix ONLY the valid `blocker` and `major` findings with the smallest targeted change (do not act on minor/disclosed notes).\n"
        "- Avoid rewriting unrelated code, and do not modify pre-existing passing tests or fixtures unless a finding explicitly cites a broken test.\n"
        "- Re-run the relevant tests and verify your fixes.\n"
        "- Do not undo working behavior that already satisfies the direction.\n"
        "- Leave the working tree clean and commit your updated work on the current branch.\n"
        "- Do not contact external agents, external review services, or MCP tools; `sortie run` runs independent review automatically after you commit.\n\n"
        "## Review Findings\n\n"
        f"```json\n{findings_json}\n```\n\n"
        f"{protected_block}"
        "## Original Direction\n\n"
        f"{direction_text.strip()}\n"
    )


def restore_initial_commit_if_safe(**kwargs: Any) -> tuple[str, dict[str, Any]]:
    """Delegate independent restore decision to restore_guard.restore_initial_commit_if_safe."""
    from . import restore_guard
    return restore_guard.restore_initial_commit_if_safe(**kwargs)
