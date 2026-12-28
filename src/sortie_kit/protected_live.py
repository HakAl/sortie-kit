"""Wave 2b Part 2: Three-input live protected-path verification (commit tree vs Git index vs live filesystem)."""
from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import stat
import time
from typing import Any
import unicodedata

from .export import MAX_EXPORT_BYTES, MAX_LINK_BYTES
from .mask import mask_line
from .models import Refused
from .protected_paths import SUBMODULE_MODE, TreeEntry, TreeSnapshot, load_tree_snapshot

MAX_LIVE_BLOB_BYTES = 8 * 1024 * 1024
MAX_DIR_SCAN_ENTRIES = 100_000
MAX_DIR_DEPTH = 64
SPARSE_DIR_MODE = "040000"


@dataclass(frozen=True)
class LiveCheckFinding:
    """One masked-at-serialization finding from a live protected-path check."""

    path: str
    status: str  # "dirty" | "unverified"
    reason: str

    def to_report_dict(self) -> dict[str, str]:
        return {"path": mask_line(self.path, max_len=500), "status": self.status, "reason": mask_line(self.reason, max_len=240)}


@dataclass(frozen=True)
class LiveCheckResult:
    """Outcome of comparing commit tree, Git index, and live filesystem for protected_paths."""

    ok: bool
    stop_reason: str | None  # None | "repair_protected_path_dirty" | "repair_protected_path_unverified"
    checkpoint: str
    commit: str
    findings: tuple[LiveCheckFinding, ...]

    def to_report_dict(self) -> dict[str, Any]:
        return {"ok": self.ok, "stop_reason": self.stop_reason, "checkpoint": self.checkpoint, "commit": self.commit, "findings": [f.to_report_dict() for f in self.findings]}


def _cf_name(name: str) -> str:
    return unicodedata.normalize("NFC", name).casefold()


def _cf_path(path: str) -> str:
    return "/".join(_cf_name(p) for p in path.split("/"))


def _strict_prefixes(parts: tuple[str, ...]) -> tuple[str, ...]:
    return tuple("/".join(parts[: i + 1]) for i in range(len(parts) - 1))


def _finalize(checkpoint: str, commit: str, findings: list[LiveCheckFinding]) -> LiveCheckResult:
    if not findings:
        return LiveCheckResult(ok=True, stop_reason=None, checkpoint=checkpoint, commit=commit, findings=())
    has_dirty = any(f.status == "dirty" for f in findings)
    stop = "repair_protected_path_dirty" if has_dirty else "repair_protected_path_unverified"
    return LiveCheckResult(ok=False, stop_reason=stop, checkpoint=checkpoint, commit=commit, findings=tuple(findings))


def _check_index_entries(
    paths: tuple[str, ...], tree: TreeSnapshot, index_rows: list[tuple[str, str, str, int, str]], rem_fn: Any,
) -> list[LiveCheckFinding]:
    findings: list[LiveCheckFinding] = []
    prot_set = set(paths)
    prot_prefs = {pref for p in paths for pref in _strict_prefixes(tuple(p.split("/")))}
    prot_cf = {_cf_path(p) for p in paths}
    prot_cf_prefs = {_cf_path(pref) for pref in prot_prefs}
    prot_cf_slash = tuple(_cf_path(p) + "/" for p in paths)
    prot_pref_pairs = tuple((pref, pref + "/", _cf_path(pref) + "/") for pref in sorted(prot_prefs))
    idx_by_path: dict[str, list[tuple[str, str, str, int]]] = {}
    sparse_dirs: set[str] = set()
    idx_cf: dict[str, list[str]] = {}
    idx_cf_dir_children: dict[str, list[str]] = {}
    idx_wrong_case_prefs: set[str] = set()
    for row_i, (tag, mode, oid, stage, ipath) in enumerate(index_rows):
        if (row_i & 1023) == 1023 and rem_fn() <= 0:
            return [LiveCheckFinding(paths[0], "unverified", "deadline exhausted during index inspection")]
        tag_up = tag.upper()
        clean_p = ipath.rstrip("/") if (mode == SPARSE_DIR_MODE and ipath.endswith("/")) else ipath
        if (mode == SPARSE_DIR_MODE or (tag_up == "S" and ipath.endswith("/"))) and (clean_p in prot_set or clean_p in prot_prefs):
            sparse_dirs.add(clean_p)
        cf_clean = _cf_path(clean_p)
        relevant = clean_p in prot_set or clean_p in prot_prefs or cf_clean in prot_cf or cf_clean in prot_cf_prefs
        for p, cf_sl in zip(paths, prot_cf_slash):
            if cf_clean.startswith(cf_sl):
                idx_cf_dir_children.setdefault(p, []).append(clean_p)
                relevant = True
        for pref, pref_sl, cf_pref_sl in prot_pref_pairs:
            if cf_clean.startswith(cf_pref_sl) and not clean_p.startswith(pref_sl):
                idx_wrong_case_prefs.add(pref)
        if relevant:
            idx_by_path.setdefault(clean_p, []).append((tag_up, mode, oid, stage))
        if cf_clean in prot_cf or cf_clean in prot_cf_prefs:
            idx_cf.setdefault(cf_clean, []).append(clean_p)

    def _index_matches_tree(path_key: str) -> bool:
        rows = idx_by_path.get(path_key, [])
        te = tree.entries.get(path_key)
        if te is None:
            return not rows
        return len(rows) == 1 and rows[0][0] not in ("S", "M") and rows[0][1] == te.mode and rows[0][2] == te.oid and rows[0][3] == 0

    for p in paths:
        parts = tuple(p.split("/"))
        prefs = _strict_prefixes(parts)
        t_entry = tree.entries.get(p)
        if p in sparse_dirs or any(pref in sparse_dirs for pref in prefs):
            findings.append(LiveCheckFinding(p, "unverified", "unverifiable sparse index directory covering protected path"))
            continue
        p_rows = idx_by_path.get(p, [])
        if len(p_rows) > 1 or any(stage != 0 or tag == "M" for tag, _, _, stage in p_rows):
            findings.append(LiveCheckFinding(p, "dirty", "unmerged or ambiguous Git index entry for protected path"))
            continue
        if p_rows:
            tag, imode, ioid, _ = p_rows[0]
            if imode == SUBMODULE_MODE:
                findings.append(LiveCheckFinding(p, "unverified", "unsupported gitlink entry in Git index"))
                continue
            if tag == "S":
                findings.append(LiveCheckFinding(p, "unverified", "unverifiable skip-worktree (sparse) index entry"))
                continue
            if t_entry is None:
                findings.append(LiveCheckFinding(p, "dirty", "staged addition of protected path in Git index"))
            elif imode != t_entry.mode or ioid != t_entry.oid:
                findings.append(LiveCheckFinding(p, "dirty", "staged modification or mode change of protected path in Git index"))
        elif t_entry is not None:
            findings.append(LiveCheckFinding(p, "dirty", "staged deletion or rename of protected path in Git index"))

        # Check index ancestor/descendant obstructions: allow obstructions matching the pinned commit tree (M1).
        if any(pref in idx_by_path and not _index_matches_tree(pref) for pref in prefs):
            findings.append(LiveCheckFinding(p, "dirty", "staged non-directory ancestor obstructing protected path"))
        cf_p = _cf_path(p)
        tree_desc = [k for k in tree.entries if k.startswith(p + "/")]
        idx_all_desc = idx_cf_dir_children.get(p, [])
        idx_exact_desc = [d for d in idx_all_desc if d.startswith(p + "/")]
        if idx_exact_desc or tree_desc:
            if set(idx_exact_desc) != set(tree_desc) or any(not _index_matches_tree(d) for d in idx_exact_desc):
                findings.append(LiveCheckFinding(p, "dirty", "staged directory entries obstructing protected path"))

        # When exact protected path is absent, verify all committed obstructions and reject staged folded obstructions (N1, N5, R4-2, M3).
        if t_entry is None:
            tree_cf_files = [k for k in tree.casefold_entries.get(cf_p, ()) if k != p]
            tree_cf_dirs = [d for d in tree.casefold_dirs.get(cf_p, ()) if d != p]
            obs_dirs = ([p] if p in tree.dir_prefixes else []) + tree_cf_dirs
            if len(obs_dirs) + len(tree_cf_files) > 1:
                findings.append(LiveCheckFinding(p, "dirty", "ambiguous committed obstructions for protected path"))
            elif len(tree_cf_files) == 1 and not _index_matches_tree(tree_cf_files[0]):
                findings.append(LiveCheckFinding(p, "dirty", "staged change to committed case-colliding entry for protected path"))
            obs_sl = tuple(d + "/" for d in obs_dirs)
            allowed_cf_desc = {k for k in tree.entries if any(k.startswith(sl) for sl in obs_sl)} if obs_sl else set()
            if set(idx_all_desc) != allowed_cf_desc or any(not _index_matches_tree(d) for d in idx_all_desc):
                findings.append(LiveCheckFinding(p, "dirty", "staged folded directory entries obstructing protected path"))
            if any(pref in idx_wrong_case_prefs and pref not in tree.dir_prefixes for pref in prefs):
                findings.append(LiveCheckFinding(p, "dirty", "staged wrong-case parent directory for protected path"))
            if any(any(not _index_matches_tree(anc) for anc in idx_cf.get(_cf_path(pref), ())) for pref in prefs):
                findings.append(LiveCheckFinding(p, "dirty", "staged folded non-directory ancestor obstructing protected path"))
            for sib in idx_cf.get(cf_p, ()):
                if sib == p or sib in tree_cf_files:
                    continue
                findings.append(LiveCheckFinding(p, "dirty", "staged case-colliding path change in Git index"))
                break
    return findings


def _read_bounded_fd(fd: int, limit: int, rem_fn: Any) -> tuple[bytes | None, bool, bool]:
    chunks: list[bytes] = []
    total = 0
    while total <= limit:
        if rem_fn() <= 0:
            return None, False, True
        buf = os.read(fd, min(65536, limit + 1 - total))
        if not buf:
            break
        chunks.append(buf)
        total += len(buf)
    if total > limit:
        return None, True, False
    return b"".join(chunks), False, False


def _scan_dir_names(fd: int, rem_fn: Any) -> tuple[set[str] | None, str | None]:
    names: set[str] = set()
    try:
        with os.scandir(fd) as it:
            for idx, entry in enumerate(it):
                if idx % 1024 == 0 and rem_fn() <= 0:
                    return None, "deadline exhausted during directory scan"
                if idx >= MAX_DIR_SCAN_ENTRIES:
                    return None, "directory entry count exceeds verification bound"
                names.add(entry.name)
    except OSError:
        return None, "failed to read directory entries on disk"
    return names, None


def _verify_committed_subtree_fs(
    *, repo: Path, parent_fd: int, subdir_name: str, subdir_prefix: str, tree: TreeSnapshot,
    git: Any, rem_fn: Any, max_blob_bytes: int, budget_state: list[int],
) -> LiveCheckFinding | None:
    """Verify a committed directory obstructing a reserved path with depth-bounded FD usage (1 child at a time)."""
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0)
    try:
        sub_fd = os.open(subdir_name, dir_flags, dir_fd=parent_fd)
    except OSError:
        return LiveCheckFinding(subdir_prefix, "dirty", "committed obstructing directory missing or unreadable on disk")
    stack: list[tuple[int, str, list[str] | None]] = [(sub_fd, subdir_prefix, None)]
    try:
        expected_children = {k for k in tree.entries if k.startswith(subdir_prefix + "/")}
        seen_files: set[str] = set()
        while stack:
            cur_fd, cur_pref, pending_dirs = stack[-1]
            if pending_dirs is None:
                names, err = _scan_dir_names(cur_fd, rem_fn)
                if err or names is None:
                    return LiveCheckFinding(subdir_prefix, "unverified", err or "directory scan failed")
                child_dirs: list[str] = []
                for name in names:
                    rel = f"{cur_pref}/{name}"
                    linfo = os.lstat(name, dir_fd=cur_fd)
                    if stat.S_ISDIR(linfo.st_mode) and not stat.S_ISLNK(linfo.st_mode):
                        if rel not in tree.dir_prefixes:
                            return LiveCheckFinding(subdir_prefix, "dirty", "uncommitted subdirectory inside obstructing tree")
                        if len(stack) > MAX_DIR_DEPTH:
                            return LiveCheckFinding(subdir_prefix, "unverified", "obstructing directory exceeds max depth")
                        child_dirs.append(name)
                    else:
                        te = tree.entries.get(rel)
                        if te is None:
                            return LiveCheckFinding(subdir_prefix, "dirty", "uncommitted file inside obstructing tree")
                        seen_files.add(rel)
                        err_f = _check_leaf_matches_entry(
                            repo=repo, parent_fd=cur_fd, leaf=name, path=rel, t_entry=te,
                            git=git, rem_fn=rem_fn, max_blob_bytes=max_blob_bytes, budget_state=budget_state,
                        )
                        if err_f is not None:
                            return LiveCheckFinding(subdir_prefix, err_f.status, err_f.reason)
                stack[-1] = (cur_fd, cur_pref, child_dirs)
                pending_dirs = child_dirs
            if pending_dirs:
                nxt_name = pending_dirs.pop()
                nxt_fd = os.open(nxt_name, dir_flags, dir_fd=cur_fd)
                stack.append((nxt_fd, f"{cur_pref}/{nxt_name}", None))
            else:
                stack.pop()
                os.close(cur_fd)
        if seen_files != expected_children:
            return LiveCheckFinding(subdir_prefix, "dirty", "missing committed file inside obstructing tree")
        return None
    except OSError:
        return LiveCheckFinding(subdir_prefix, "unverified", "failed inspecting obstructing tree on disk")
    finally:
        while stack:
            pending_fd, _, _ = stack.pop()
            try:
                os.close(pending_fd)
            except OSError:
                pass


def _check_leaf_matches_entry(
    *, repo: Path, parent_fd: int, leaf: str, path: str, t_entry: TreeEntry,
    git: Any, rem_fn: Any, max_blob_bytes: int, budget_state: list[int],
) -> LiveCheckFinding | None:
    try:
        linfo = os.lstat(leaf, dir_fd=parent_fd)
    except OSError:
        return LiveCheckFinding(path, "unverified", "cannot stat protected path on disk")
    if t_entry.kind == "symlink":
        if not stat.S_ISLNK(linfo.st_mode):
            return LiveCheckFinding(path, "dirty", "protected symlink replaced by non-symlink on disk")
        if rem_fn() <= 0:
            return LiveCheckFinding(path, "unverified", "deadline exhausted during symlink verification")
        try:
            actual_link = os.readlink(leaf, dir_fd=parent_fd).encode("utf-8", "surrogateescape")
            expected_link = git.read_blob(repo, t_entry.oid, timeout=rem_fn(), max_bytes=MAX_LINK_BYTES)
        except (OSError, Refused):
            return LiveCheckFinding(path, "unverified", "cannot read protected symlink target or committed blob")
        return None if actual_link == expected_link else LiveCheckFinding(path, "dirty", "protected symlink target modified on disk")
    if stat.S_ISLNK(linfo.st_mode):
        return LiveCheckFinding(path, "dirty", "protected file replaced by symlink on disk")
    if not stat.S_ISREG(linfo.st_mode):
        return LiveCheckFinding(path, "dirty", "protected file replaced by non-regular entry on disk")
    file_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        leaf_fd = os.open(leaf, file_flags, dir_fd=parent_fd)
    except OSError:
        return LiveCheckFinding(path, "unverified", "cannot open protected file on disk")
    try:
        finfo = os.fstat(leaf_fd)
        if not stat.S_ISREG(finfo.st_mode):
            return LiveCheckFinding(path, "dirty", "protected file replaced by non-regular entry on disk")
        if (t_entry.mode == "100755") != bool(finfo.st_mode & stat.S_IXUSR):
            return LiveCheckFinding(path, "dirty", "protected file executable mode changed on disk")
        if finfo.st_size > max_blob_bytes or budget_state[0] + finfo.st_size > MAX_EXPORT_BYTES:
            return LiveCheckFinding(path, "unverified", "protected file exceeds verification size limit")
        disk_bytes, too_big, timed_out = _read_bounded_fd(leaf_fd, max_blob_bytes, rem_fn)
        if timed_out:
            return LiveCheckFinding(path, "unverified", "deadline exhausted reading protected file")
        if too_big or disk_bytes is None:
            return LiveCheckFinding(path, "unverified", "protected file exceeds verification size limit")
        budget_state[0] += len(disk_bytes)
    except OSError:
        return LiveCheckFinding(path, "unverified", "failed reading protected file bytes on disk")
    finally:
        os.close(leaf_fd)
    if rem_fn() <= 0:
        return LiveCheckFinding(path, "unverified", "deadline exhausted before reading committed blob")
    try:
        blob_bytes = git.read_blob(repo, t_entry.oid, timeout=rem_fn(), max_bytes=max_blob_bytes)
    except (OSError, Refused):
        return LiveCheckFinding(path, "unverified", "failed reading committed blob for protected path")
    if rem_fn() <= 0:
        return LiveCheckFinding(path, "unverified", "deadline exhausted after reading committed blob")
    return None if disk_bytes == blob_bytes else LiveCheckFinding(path, "dirty", "protected file contents modified on disk")


def _verify_fs_entry(
    *, repo: Path, root_fd: int, dir_cache: dict[tuple[int, int], set[str]], path: str,
    t_entry: TreeEntry | None, tree: TreeSnapshot, git: Any, rem_fn: Any,
    max_blob_bytes: int, budget_state: list[int],
) -> LiveCheckFinding | None:
    if t_entry is not None and t_entry.kind == "gitlink":
        return LiveCheckFinding(path, "unverified", "unsupported gitlink in pinned commit tree")

    def _entries_of(fd: int) -> tuple[set[str] | None, str | None]:
        st = os.fstat(fd)
        key = (st.st_dev, st.st_ino)
        cached = dir_cache.get(key)
        if cached is not None:
            return cached, None
        names, err = _scan_dir_names(fd, rem_fn)
        if names is not None:
            dir_cache[key] = names
        return names, err

    parts = tuple(path.split("/"))
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0)
    cur_fd = os.dup(root_fd)
    try:
        for idx, part in enumerate(parts[:-1]):
            if rem_fn() <= 0:
                return LiveCheckFinding(path, "unverified", "deadline exhausted during protected path filesystem check")
            names, err = _entries_of(cur_fd)
            if err or names is None:
                return LiveCheckFinding(path, "unverified", err or "failed to read directory entries on disk")
            if part not in names:
                cf_part = _cf_name(part)
                if any(_cf_name(n) == cf_part for n in names):
                    return LiveCheckFinding(path, "dirty", "wrong-case parent directory on disk for protected path")
                if t_entry is not None:
                    return LiveCheckFinding(path, "dirty", "missing parent directory for protected path on disk")
                missing = _strict_prefixes(parts)[idx:] + (path,)
                if any(_cf_path(p) in tree.casefold_entries for p in missing) or _cf_path(path) in tree.casefold_dirs:
                    return LiveCheckFinding(path, "dirty", "committed obstruction missing under absent parent on disk")
                return None
            pref_path = "/".join(parts[: idx + 1])
            if t_entry is None and pref_path in tree.entries:
                if sum(1 for n in names if _cf_name(n) == _cf_name(part)) > 1:
                    return LiveCheckFinding(path, "dirty", "ambiguous case-colliding ancestor entries on disk for protected path")
                if tree.entries[pref_path].kind == "gitlink":
                    return LiveCheckFinding(path, "unverified", "unsupported gitlink ancestor in pinned commit tree")
                return _check_leaf_matches_entry(
                    repo=repo, parent_fd=cur_fd, leaf=part, path=pref_path, t_entry=tree.entries[pref_path],
                    git=git, rem_fn=rem_fn, max_blob_bytes=max_blob_bytes, budget_state=budget_state,
                )
            if t_entry is None and pref_path not in tree.dir_prefixes and _cf_path(pref_path) in tree.casefold_entries:
                return LiveCheckFinding(path, "dirty", "parent on disk conflicts with differently cased entry in commit")
            try:
                linfo = os.lstat(part, dir_fd=cur_fd)
            except OSError:
                return LiveCheckFinding(path, "unverified", "cannot inspect ancestor of protected path on disk")
            if stat.S_ISLNK(linfo.st_mode) or not stat.S_ISDIR(linfo.st_mode):
                return LiveCheckFinding(path, "dirty", "non-directory or symlink ancestor obstructing protected path on disk")
            try:
                nxt = os.open(part, dir_flags, dir_fd=cur_fd)
            except OSError:
                return LiveCheckFinding(path, "unverified", "cannot traverse parent directory of protected path")
            os.close(cur_fd)
            cur_fd = nxt

        if rem_fn() <= 0:
            return LiveCheckFinding(path, "unverified", "deadline exhausted during protected path filesystem check")
        names, err = _entries_of(cur_fd)
        if err or names is None:
            return LiveCheckFinding(path, "unverified", err or "failed to read parent directory entries on disk")
        leaf = parts[-1]
        prefix_str = "/".join(parts[:-1])

        if t_entry is None:
            cf_leaf = _cf_name(leaf)
            cf_matches = [n for n in names if _cf_name(n) == cf_leaf]
            if len(cf_matches) > 1:
                return LiveCheckFinding(path, "dirty", "ambiguous case-colliding entries on disk for protected path")
            if len(cf_matches) == 1:
                sib_name = cf_matches[0]
                sib_path = f"{prefix_str}/{sib_name}" if prefix_str else sib_name
                if sib_path in tree.entries:
                    err_obs = _check_leaf_matches_entry(
                        repo=repo, parent_fd=cur_fd, leaf=sib_name, path=sib_path, t_entry=tree.entries[sib_path],
                        git=git, rem_fn=rem_fn, max_blob_bytes=max_blob_bytes, budget_state=budget_state,
                    )
                    return LiveCheckFinding(path, err_obs.status, err_obs.reason) if err_obs is not None else None
                if sib_path in tree.dir_prefixes:
                    return _verify_committed_subtree_fs(
                        repo=repo, parent_fd=cur_fd, subdir_name=sib_name, subdir_prefix=sib_path, tree=tree,
                        git=git, rem_fn=rem_fn, max_blob_bytes=max_blob_bytes, budget_state=budget_state,
                    )
                reason = "unexpected untracked or ignored entry exists at protected path" if sib_name == leaf else "unexpected case-colliding entry exists at protected path"
                return LiveCheckFinding(path, "dirty", reason)
            cf_p = _cf_path(path)
            if tree.casefold_entries.get(cf_p) or tree.casefold_dirs.get(cf_p):
                return LiveCheckFinding(path, "dirty", "committed obstructing entry missing on disk for protected path")
            return None

        if leaf not in names:
            cf_leaf = _cf_name(leaf)
            if any(_cf_name(n) == cf_leaf for n in names):
                return LiveCheckFinding(path, "dirty", "wrong-case filename on disk for protected path")
            return LiveCheckFinding(path, "dirty", "protected path missing or deleted on disk")

        return _check_leaf_matches_entry(
            repo=repo, parent_fd=cur_fd, leaf=leaf, path=path, t_entry=t_entry,
            git=git, rem_fn=rem_fn, max_blob_bytes=max_blob_bytes, budget_state=budget_state,
        )
    finally:
        os.close(cur_fd)


def verify_live_protected_paths(
    repo: Path, *, commit: str, protected_paths: tuple[str, ...], git: Any, checkpoint: str,
    tree: TreeSnapshot | None = None, timeout: float = 15.0, deadline: float | None = None,
    clock: Any = time.monotonic, max_blob_bytes: int = MAX_LIVE_BLOB_BYTES,
) -> LiveCheckResult:
    """Compare commit tree, raw Git index, and live filesystem for every protected path."""
    if not protected_paths:
        return LiveCheckResult(ok=True, stop_reason=None, checkpoint=checkpoint, commit=commit, findings=())

    abs_deadline = deadline if deadline is not None else (clock() + float(timeout))

    def _rem() -> float:
        return abs_deadline - clock()

    if _rem() <= 0:
        return _finalize(checkpoint, commit, [LiveCheckFinding(protected_paths[0], "unverified", "deadline exhausted before protected path verification")])
    try:
        snap = tree if tree is not None else load_tree_snapshot(git, repo, commit, timeout=_rem(), label=f"{checkpoint} commit")
    except (Refused, OSError):
        return _finalize(checkpoint, commit, [LiveCheckFinding(protected_paths[0], "unverified", "failed to inspect pinned commit tree")])
    if _rem() <= 0:
        return _finalize(checkpoint, commit, [LiveCheckFinding(protected_paths[0], "unverified", "deadline exhausted after tree inspection")])

    if not hasattr(git, "ls_files_index") or not hasattr(git, "read_blob"):
        return _finalize(checkpoint, commit, [LiveCheckFinding(protected_paths[0], "unverified", "git backend lacks index or blob inspection")])
    try:
        index_rows = git.ls_files_index(repo, timeout=_rem())
    except (Refused, OSError):
        return _finalize(checkpoint, commit, [LiveCheckFinding(protected_paths[0], "unverified", "failed to inspect Git index")])
    if _rem() <= 0:
        return _finalize(checkpoint, commit, [LiveCheckFinding(protected_paths[0], "unverified", "deadline exhausted after index inspection")])

    findings = _check_index_entries(protected_paths, snap, index_rows, _rem)
    already_flagged = {f.path for f in findings}

    try:
        root_fd = os.open(str(repo), os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        findings.append(LiveCheckFinding(protected_paths[0], "unverified", "cannot open repository root directory"))
        return _finalize(checkpoint, commit, findings)

    dir_cache: dict[tuple[int, int], set[str]] = {}
    budget_state = [0]
    try:
        for p in protected_paths:
            if p in already_flagged:
                continue
            fs_finding = _verify_fs_entry(
                repo=repo, root_fd=root_fd, dir_cache=dir_cache, path=p,
                t_entry=snap.entries.get(p), tree=snap, git=git, rem_fn=_rem,
                max_blob_bytes=max_blob_bytes, budget_state=budget_state,
            )
            if fs_finding is not None:
                findings.append(fs_finding)
    finally:
        os.close(root_fd)

    if not findings and _rem() <= 0:
        findings.append(LiveCheckFinding(protected_paths[-1], "unverified", "deadline exhausted during protected path verification"))
    return _finalize(checkpoint, commit, findings)
