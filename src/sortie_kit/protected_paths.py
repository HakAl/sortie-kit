"""Effective protected-path validation against pinned Git trees."""
from __future__ import annotations

from dataclasses import dataclass, replace
import os
from pathlib import Path
from typing import Any
import unicodedata

from .compat_spec import CompatibilityError, verify_preloaded_compatibility
from .mask import mask_line
from .models import Refused
from .repair_auth import (
    MAX_PATH_LEN, RepairScope, RepairScopeError, check_test_boundary,
    load_repair_scope, validate_protected_paths_list, verify_scope_binding,
)

SUBMODULE_MODE = "160000"
LINK_MODE = "120000"
TREE_MODE = "040000"


@dataclass(frozen=True)
class TreeEntry:
    """One parsed entry from a bounded NUL-delimited Git commit tree listing."""

    mode: str
    oid: str
    size: int | None
    path: str
    parts: tuple[str, ...]

    @property
    def kind(self) -> str:
        if self.mode == SUBMODULE_MODE:
            return "gitlink"
        if self.mode == LINK_MODE:
            return "symlink"
        return "file"


@dataclass(frozen=True)
class TreeSnapshot:
    """Indexed commit tree preserving exact Git path bytes alongside casefolded lookup tables."""

    entries: dict[str, TreeEntry]
    dir_prefixes: frozenset[str]
    casefold_entries: dict[str, tuple[str, ...]]
    casefold_dirs: dict[str, tuple[str, ...]]


@dataclass(frozen=True)
class PathClassification:
    """Effective protection state of one declared protected_paths entry."""

    path: str
    status: str  # candidate_file, candidate_only, removed_since_base, reserved_future, base_file, provisional_absent

    def to_report_dict(self) -> dict[str, str]:
        return {"path": mask_line(self.path, max_len=MAX_PATH_LEN), "status": self.status}


def _casefold_path(path: str) -> str:
    return "/".join(unicodedata.normalize("NFC", part).casefold() for part in path.split("/"))


def _strict_prefixes(parts: tuple[str, ...]) -> tuple[str, ...]:
    if len(parts) <= 1:
        return ()
    out: list[str] = []
    cur = parts[0]
    out.append(cur)
    for part in parts[1:-1]:
        cur = f"{cur}/{part}"
        out.append(cur)
    return tuple(out)


def build_tree_snapshot(
    rows: list[tuple[str, str, int | None, tuple[str, ...]]],
) -> TreeSnapshot:
    """Build an indexed TreeSnapshot from export.list_commit_tree rows."""
    entries: dict[str, TreeEntry] = {}
    dir_set: set[str] = set()
    cf_entries: dict[str, list[str]] = {}
    cf_dirs: dict[str, list[str]] = {}
    for mode, oid, size, parts in rows:
        path = "/".join(parts)
        if mode == TREE_MODE:
            if path not in dir_set:
                dir_set.add(path)
                cf_dirs.setdefault(_casefold_path(path), []).append(path)
            for pref in _strict_prefixes(parts):
                if pref not in dir_set:
                    dir_set.add(pref)
                    cf_dirs.setdefault(_casefold_path(pref), []).append(pref)
            continue
        entries[path] = TreeEntry(mode=mode, oid=oid, size=size, path=path, parts=parts)
        cf_entries.setdefault(_casefold_path(path), []).append(path)
        for pref in _strict_prefixes(parts):
            if pref not in dir_set:
                dir_set.add(pref)
                cf_dirs.setdefault(_casefold_path(pref), []).append(pref)
    return TreeSnapshot(
        entries=entries,
        dir_prefixes=frozenset(dir_set),
        casefold_entries={k: tuple(sorted(v)) for k, v in cf_entries.items()},
        casefold_dirs={k: tuple(sorted(v)) for k, v in cf_dirs.items()},
    )


def _check_path_in_tree(
    path: str, tree: TreeSnapshot, *, tree_label: str, error_reason: str,
) -> str:
    """Return 'exact_file' or 'absent', or raise RepairScopeError with masked diagnostic."""
    masked = mask_line(path, max_len=160)
    entry = tree.entries.get(path)
    if entry is not None:
        if entry.kind == "gitlink":
            raise RepairScopeError(error_reason, f"protected path is a gitlink in {tree_label}: {masked}")
        return "exact_file"
    if path in tree.dir_prefixes:
        raise RepairScopeError(error_reason, f"protected path is a directory in {tree_label}: {masked}")
    parts = tuple(path.split("/"))
    for pref in _strict_prefixes(parts):
        if pref in tree.entries:
            raise RepairScopeError(
                error_reason,
                f"protected path is obstructed by a non-directory ancestor in {tree_label}: {masked}",
            )
        if pref not in tree.dir_prefixes:
            cf_pref = _casefold_path(pref)
            if cf_pref in tree.casefold_dirs or cf_pref in tree.casefold_entries:
                raise RepairScopeError(
                    error_reason,
                    f"protected path has a wrong-case parent in {tree_label}: {masked}",
                )
    cf_full = _casefold_path(path)
    if cf_full in tree.casefold_entries or cf_full in tree.casefold_dirs:
        raise RepairScopeError(
            error_reason,
            f"protected path has a case-only mismatch in {tree_label}: {masked}",
        )
    return "absent"


def classify_protected_paths(
    paths: tuple[str, ...],
    *,
    base_tree: TreeSnapshot,
    candidate_tree: TreeSnapshot | None = None,
    error_reason: str = "repair_auth_contradictory",
) -> tuple[PathClassification, ...]:
    """Validate and classify every protected path against pinned base/candidate trees."""
    out: list[PathClassification] = []
    if candidate_tree is None:
        for path in paths:
            st = _check_path_in_tree(path, base_tree, tree_label="base_commit", error_reason=error_reason)
            out.append(PathClassification(path=path, status="base_file" if st == "exact_file" else "provisional_absent"))
        return tuple(out)

    for path in paths:
        cand_st = _check_path_in_tree(path, candidate_tree, tree_label="candidate_commit", error_reason=error_reason)
        if cand_st == "exact_file":
            base_entry = base_tree.entries.get(path)
            if base_entry is not None and base_entry.kind != "gitlink":
                out.append(PathClassification(path=path, status="candidate_file"))
            else:
                out.append(PathClassification(path=path, status="candidate_only"))
            continue
        # Absent and unobstructed in candidate: consult base_tree using the exact same rules.
        base_st = _check_path_in_tree(path, base_tree, tree_label="base_commit", error_reason=error_reason)
        if base_st == "exact_file":
            out.append(PathClassification(path=path, status="removed_since_base"))
        else:
            out.append(PathClassification(path=path, status="reserved_future"))
    return tuple(out)


def load_tree_snapshot(
    git: Any, repo: Path, commit: str, *, timeout: float = 15.0, label: str = "commit",
) -> TreeSnapshot:
    """Query git.list_tree and index into a TreeSnapshot (failing closed on missing helper)."""
    if not hasattr(git, "list_tree"):
        raise RepairScopeError("repair_auth_contradictory", "git backend does not support tree inspection for protected_paths")
    rows = git.list_tree(repo, commit, timeout=timeout, label=label)
    return build_tree_snapshot(rows)


def bind_and_validate_scope(
    scope: RepairScope,
    *,
    git: Any,
    repo: Path,
    base_commit: str,
    candidate_head: str,
    supplied_mode: bool,
    branch: str,
    timeout: float = 15.0,
) -> tuple[RepairScope, TreeSnapshot | None, TreeSnapshot | None]:
    """Pin branch/initial HEAD and validate protected_paths against pinned Git trees."""
    base_tree: TreeSnapshot | None = None
    cand_tree: TreeSnapshot | None = None
    classifications: tuple[dict[str, str], ...] = ()
    if scope.protected_paths:
        base_tree = load_tree_snapshot(git, repo, base_commit, timeout=timeout, label="base commit")
        if supplied_mode:
            cand_tree = load_tree_snapshot(git, repo, candidate_head, timeout=timeout, label="candidate commit")
        classes = classify_protected_paths(
            scope.protected_paths, base_tree=base_tree, candidate_tree=cand_tree,
        )
        classifications = tuple(c.to_report_dict() for c in classes)
    bound = replace(
        scope,
        pinned_branch=branch,
        pinned_head=candidate_head,
        path_classifications=classifications,
    )
    return bound, base_tree, cand_tree


def resolve_scope_preflight(
    *,
    config: Any,
    git: Any,
    repo: Path,
    direction_bytes: bytes,
    base_head: str,
    candidate_head: str,
    supplied_mode: bool,
    initial_branch: str,
    forbidden_roots: tuple[Path, ...],
    preloaded_scope_error: tuple[str, str] | None,
    timeout: float,
    reviewer_reads: bool = False,
) -> tuple[RepairScope | None, tuple[str, str] | None, TreeSnapshot | None]:
    """Validate preloaded or path-referenced repair scope during run_loop preflight."""
    if preloaded_scope_error is not None:
        if config.dry_run:
            raise Refused(f"{preloaded_scope_error[0]}: {preloaded_scope_error[1]}")
        return None, preloaded_scope_error, None
    try:
        if config.repair_scope is not None:
            clean_paths = validate_protected_paths_list(config.repair_scope.protected_paths)
            if config.repair_scope.compatibility is not None:
                try:
                    verify_preloaded_compatibility(config.repair_scope.compatibility, reviewer_reads=reviewer_reads)
                except CompatibilityError as exc:
                    raise RepairScopeError("repair_auth_contradictory", str(exc)) from exc
            pre_scope = replace(config.repair_scope, protected_paths=clean_paths)
            verify_scope_binding(
                pre_scope, direction_bytes=direction_bytes, base_commit=base_head,
                branch=initial_branch, head=candidate_head,
            )
            scope, base_tree, _ = bind_and_validate_scope(
                pre_scope, git=git, repo=repo, base_commit=base_head,
                candidate_head=candidate_head, supplied_mode=supplied_mode,
                branch=initial_branch, timeout=timeout,
            )
            return scope, None, base_tree
        if config.repair_scope_path is not None:
            raw_scope = load_repair_scope(
                config.repair_scope_path, repo=repo, direction_bytes=direction_bytes,
                base_commit=base_head, extra_forbidden_roots=forbidden_roots,
                reviewer_reads=reviewer_reads,
            )
            scope, base_tree, _ = bind_and_validate_scope(
                raw_scope, git=git, repo=repo, base_commit=base_head,
                candidate_head=candidate_head, supplied_mode=supplied_mode,
                branch=initial_branch, timeout=timeout,
            )
            return scope, None, base_tree
        return None, None, None
    except RepairScopeError as exc:
        if config.dry_run:
            raise Refused(f"{exc.stop_reason}: {exc}") from exc
        return None, (exc.stop_reason, mask_line(str(exc), max_len=300)), None


def check_post_build_boundary(
    *,
    rnd: int,
    scope: RepairScope | None,
    base_tree: TreeSnapshot | None,
    git: Any,
    repo: Path,
    base_head: str,
    prior_commit: str,
    head_cur: str,
    rnd_record: dict[str, Any],
    scope_fields: dict[str, Any],
    timeout: float,
) -> tuple[RepairScope | None, TreeSnapshot | None, str | None]:
    """Run committed repair diff boundary gate and reclassify protected_paths on head_cur."""
    if scope is None or not scope.protected_paths:
        return scope, base_tree, None
    if rnd > 0:
        violations = check_test_boundary(
            git.diff_name_status(repo, prior_commit, head_cur, timeout=timeout),
            scope,
        )
        if violations:
            rnd_record["boundary_violations"] = [[st, mask_line(p, max_len=500)] for st, p in violations]
            return scope, base_tree, "repair_test_boundary_violation"
    if base_tree is None:
        base_tree = load_tree_snapshot(git, repo, base_head, timeout=min(15.0, timeout), label="base commit")
    cand_tree = load_tree_snapshot(git, repo, head_cur, timeout=min(15.0, timeout), label="candidate commit")
    try:
        classes = classify_protected_paths(
            scope.protected_paths, base_tree=base_tree, candidate_tree=cand_tree,
            error_reason=("repair_auth_contradictory" if rnd == 0 else "repair_test_boundary_violation"),
        )
    except RepairScopeError as exc:
        msg = mask_line(str(exc), max_len=300)
        if rnd == 0:
            scope_fields["repair_scope_error"] = msg
        else:
            rnd_record["boundary_violations"] = [["T", msg]]
        return scope, base_tree, exc.stop_reason
    rnd_record["protected_path_statuses"] = [c.to_report_dict() for c in classes]
    updated = replace(scope, path_classifications=tuple(c.to_report_dict() for c in classes))
    scope_fields["repair_scope"] = updated.to_report_dict()
    return updated, base_tree, None


def _resolve_output_target(out_dir: Path) -> Path:
    raw = out_dir if out_dir.is_absolute() else (Path.cwd() / out_dir)
    if ".." in raw.parts:
        raise Refused(f"output path cannot contain '..': {mask_line(str(out_dir), max_len=200)}")
    tail_rev: list[str] = []
    cur = raw
    while not os.path.lexists(cur):
        if cur.parent == cur:
            break
        tail_rev.append(cur.name)
        cur = cur.parent
    base = Path(os.path.realpath(cur))
    for part in reversed(tail_rev):
        base = base / part
    return base


def _relative_inside_repo(target: Path, repo_real: Path) -> tuple[str, ...] | None:
    """Return target's path components relative to repo_real, matching both path prefix and (st_dev, st_ino) aliases."""
    repo_parts = repo_real.parts
    tgt_parts = target.parts
    if len(tgt_parts) >= len(repo_parts) and tuple(_casefold_path(p) for p in tgt_parts[: len(repo_parts)]) == tuple(_casefold_path(p) for p in repo_parts):
        return tgt_parts[len(repo_parts) :]
    try:
        repo_st = os.stat(repo_real)
        repo_id = (repo_st.st_dev, repo_st.st_ino)
    except OSError:
        return None
    tail_rev: list[str] = []
    cur = target
    while True:
        try:
            st = os.stat(cur)
            if (st.st_dev, st.st_ino) == repo_id:
                return tuple(reversed(tail_rev))
        except OSError:
            pass
        if cur.parent == cur:
            break
        tail_rev.append(cur.name)
        cur = cur.parent
    return None


def _refuse_overlap(out: str, protected: str, declared: str) -> None:
    left, right = _casefold_path(out), _casefold_path(protected)
    if left == right or right.startswith(left + "/") or left.startswith(right + "/"):
        raise Refused(
            f"--out directory overlaps protected path {mask_line(declared, max_len=160)}; choose an output directory outside protected paths"
        )


def check_out_dir_overlap(
    out_dir: Path | None, repo: Path, paths: tuple[str, ...], *, refuse_any_in_repo: bool = False,
) -> None:
    """Check declared names and destinations reached through symlinked parents, even on a rejected scope."""
    if out_dir is None or (not paths and not refuse_any_in_repo):
        return
    repo_real = Path(os.path.realpath(repo))
    target = _resolve_output_target(out_dir)
    for p in paths:
        declared = repo_real / p
        try:
            parent = _resolve_output_target(declared.parent)
        except OSError:
            continue  # Still check the literal Git path below.
        if parent != declared.parent:
            # A symlink at the leaf is itself the protected Git entry.
            _refuse_overlap(str(target), str(parent / declared.name), p)
    rel_parts = _relative_inside_repo(target, repo_real)
    if rel_parts is None:
        return
    if refuse_any_in_repo:
        raise Refused("--out directory cannot be inside the repository when --repair-scope cannot be parsed; choose an output directory outside the repository")
    if not rel_parts:
        raise Refused("--out directory cannot be the repository root when protected_paths are configured")
    relative = "/".join(rel_parts)
    for p in paths:
        _refuse_overlap(relative, p, p)
