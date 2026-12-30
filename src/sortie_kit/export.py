"""dir_fd-safe commit blob export, review directory staging, and hardened Git queries.

Host Git queries explicitly disable repository-local execution hooks (fsmonitor,
hooksPath, diff.external, textconv) and run with bounded stdout capture and
process-group timeouts. Export uses `git ls-tree` + `git cat-file --batch` via
dir_fd with symlinks created last and verified against tree escape.
"""
from __future__ import annotations

import errno
import os
from pathlib import Path
import posixpath
import select
import subprocess
import time
from typing import Any

from .git_ops import (
    COMMIT_RE, git_common_dir, git_diff_numstat, git_diff_patch,
    git_env, git_head, git_run, git_status_porcelain,
)
from .mask import mask_line
from .models import Refused, safe_os_error
from .runner import OwnedChild, stop_group
from .temp_dir import DIR_OPEN_FLAGS, TempDir

__all__ = [
    "COMMIT_RE", "check_export_bounds", "export_commit", "git_common_dir", "git_diff_numstat", "git_diff_patch",
    "git_head", "git_status_porcelain", "mkdir_fd", "stage_review_copy", "write_file_fd",
]

FILE_MODES = {"100644": 0o644, "100755": 0o755}
LINK_MODE = "120000"
SUBMODULE_MODE = "160000"
CREATE_FLAGS = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW

MAX_EXPORT_FILES = 20_000
MAX_EXPORT_BYTES = 256 * 1024 * 1024
MAX_LINK_BYTES = 4096
MAX_PATH_DEPTH = 64
MAX_LISTING_BYTES = 32 * 1024 * 1024


def _write_all(fd: int, data: bytes) -> None:
    sent = 0
    mv = memoryview(data)
    while sent < len(mv):
        sent += os.write(fd, mv[sent:])


def mkdir_fd(parent_fd: int, name: str, mode: int = 0o700) -> int:
    if not name or "/" in name or name in (".", "..") or "\x00" in name:
        raise Refused(f"invalid single-component directory name: {mask_line(name, max_len=120)}")
    os.mkdir(name, mode, dir_fd=parent_fd)
    fd = os.open(name, DIR_OPEN_FLAGS, dir_fd=parent_fd)
    try:
        os.fchmod(fd, mode)
    except BaseException:
        os.close(fd)
        raise
    return fd


def write_file_fd(parent_fd: int, name: str, data: bytes, mode: int = 0o600) -> None:
    if not name or "/" in name or name in (".", "..") or "\x00" in name:
        raise Refused(f"invalid single-component file name: {mask_line(name, max_len=120)}")
    fd = os.open(name, CREATE_FLAGS, mode, dir_fd=parent_fd)
    try:
        _write_all(fd, data)
        os.fchmod(fd, mode)
    finally:
        os.close(fd)


class _DeadlinePipe:
    """Buffered non-blocking pipe reader that enforces an export wall-clock deadline."""

    def __init__(self, fd: int, deadline: float) -> None:
        self.fd = fd
        self.deadline = deadline
        os.set_blocking(fd, False)
        self.buf = bytearray()

    def _fill(self) -> bool:
        while True:
            rem = self.deadline - time.monotonic()
            if rem <= 0:
                raise Refused("commit export timed out while reading git cat-file")
            ready, _, _ = select.select([self.fd], [], [], min(0.05, rem))
            if not ready:
                continue
            try:
                chunk = os.read(self.fd, 65536)
            except BlockingIOError:
                continue
            if not chunk:
                return False
            self.buf.extend(chunk)
            return True

    def readline(self, max_len: int = 256) -> bytes:
        while True:
            idx = self.buf.find(b"\n")
            if idx >= 0:
                line = bytes(self.buf[: idx + 1])
                del self.buf[: idx + 1]
                return line
            if len(self.buf) > max_len:
                raise Refused("git cat-file header exceeded limit")
            if not self._fill():
                raise Refused("unexpected EOF from git cat-file")

    def read_exact(self, n: int) -> bytes:
        while len(self.buf) < n:
            if not self._fill():
                raise Refused("truncated blob from git cat-file")
        out = bytes(self.buf[:n])
        del self.buf[:n]
        return out

    def at_eof(self) -> bool:
        if self.buf:
            return False
        return not self._fill()


class _Tree:
    """Component-by-component O_DIRECTORY|O_NOFOLLOW tree writer rooted at a dir_fd."""

    def __init__(self, leaf: str, into_fd: int) -> None:
        self.root = os.open(leaf, DIR_OPEN_FLAGS, dir_fd=into_fd)
        self.at: tuple[str, ...] | None = None
        self.fd: int | None = None

    def parent(self, parts: tuple[str, ...]) -> int | None:
        prefix = parts[:-1]
        if self.at != prefix or self.fd is None:
            self.drop()
            fd = os.dup(self.root)
            try:
                for part in prefix:
                    made = False
                    try:
                        os.mkdir(part, 0o755, dir_fd=fd)
                        made = True
                    except FileExistsError:
                        pass
                    try:
                        inner = os.open(part, DIR_OPEN_FLAGS, dir_fd=fd)
                    except (NotADirectoryError, FileNotFoundError):
                        os.close(fd)
                        return None
                    except OSError as exc:
                        if exc.errno in (errno.ELOOP, errno.EMLINK):
                            os.close(fd)
                            return None
                        raise
                    os.close(fd)
                    fd = inner
                    if made:
                        os.fchmod(fd, 0o755)
            except OSError:
                os.close(fd)
                raise
            self.at = prefix
            self.fd = fd
        return self.fd

    def drop(self) -> None:
        if self.fd is not None:
            os.close(self.fd)
        self.at = None
        self.fd = None

    def close(self) -> None:
        self.drop()
        os.close(self.root)


def _parse_tree(
    repo: Path, commit: str, timeout: float, *, collect: bool, label: str = "commit", include_trees: bool = False,
) -> tuple[list[tuple[str, str, int | None, tuple[str, ...]]], int, int]:
    if not COMMIT_RE.fullmatch(commit):
        raise Refused(f"{label} check requires a full 40-char commit SHA")
    bound = float(timeout)
    if bound <= 0:
        raise Refused(f"{label} listing timed out")
    deadline = time.monotonic() + bound
    ls_args = ["ls-tree", "-r", "-t", "-z", "-l", commit] if include_trees else ["ls-tree", "-r", "-z", "-l", commit]
    raw, _ = git_run(repo, ls_args, timeout=bound, max_bytes=MAX_LISTING_BYTES)
    if raw and not raw.endswith(b"\0"):
        raise Refused("malformed git ls-tree output")
    rows: list[tuple[str, str, int | None, tuple[str, ...]]] = []
    file_count = tree_count = total_bytes = 0
    for entry in raw.split(b"\0"):
        if not entry:
            continue
        if (file_count + tree_count) % 2048 == 0 and time.monotonic() >= deadline:
            raise Refused(f"{label} listing timed out")
        meta, sep, rel_b = entry.partition(b"\t")
        fields = meta.decode("ascii", "replace").split() if sep else []
        if len(fields) != 4:
            raise Refused("malformed git ls-tree output")
        mode, kind, oid, size_str = fields
        rel = rel_b.decode("utf-8", "surrogateescape")
        parts = tuple(rel.split("/"))
        if not parts or len(parts) > MAX_PATH_DEPTH or any(not p or p in (".", "..") or p.lower() == ".git" or "\x00" in p for p in parts):
            raise Refused(f"unsafe path in commit tree: {mask_line(rel, max_len=120)}")
        if include_trees and mode == "040000" and kind == "tree":
            tree_count += 1
            if tree_count > MAX_EXPORT_FILES:
                raise Refused(f"{label} {commit[:12]} tree directory count exceeds limit ({MAX_EXPORT_FILES:,})")
            if collect:
                rows.append((mode, oid, None, parts))
            continue
        if mode == SUBMODULE_MODE and kind == "commit":
            size: int | None = None
        elif kind == "blob" and (mode in FILE_MODES or mode == LINK_MODE):
            if size_str == "BAD":
                raise Refused(f"{label} {commit[:12]} has missing blob objects locally (partial clone)")
            if not size_str.isdigit():
                raise Refused(f"invalid blob size in git ls-tree: {size_str!r}")
            size = int(size_str)
            if mode == LINK_MODE and size > MAX_LINK_BYTES:
                raise Refused("symlink target exceeds size limit")
            total_bytes += size
        else:
            raise Refused(f"unsupported tree entry mode/kind: {mode}/{kind}")
        file_count += 1
        if collect and file_count <= MAX_EXPORT_FILES and total_bytes <= MAX_EXPORT_BYTES:
            rows.append((mode, oid, size, parts))
    if time.monotonic() >= deadline:
        raise Refused(f"{label} listing timed out")
    if file_count > MAX_EXPORT_FILES or total_bytes > MAX_EXPORT_BYTES:
        near = MAX_EXPORT_BYTES < total_bytes < MAX_EXPORT_BYTES + 104858
        size_s = f"{total_bytes:,} bytes" if near else f"{total_bytes / 1048576:.1f} MiB"
        limit_s = f"{MAX_EXPORT_BYTES:,} bytes" if near else f"{MAX_EXPORT_BYTES // 1048576} MiB"
        raise Refused(
            f"{label} {commit[:12]} has {file_count:,} files ({size_s}), "
            f"exceeding export limit ({MAX_EXPORT_FILES:,} files / {limit_s})"
        )
    return rows, file_count, total_bytes


def check_export_bounds(repo: Path, commit: str, *, timeout: float = 15.0, label: str = "baseline commit") -> tuple[int, int]:
    """Verify that `commit` is within export file/byte limits and has safe tree paths."""
    _, file_count, total_bytes = _parse_tree(repo, commit, timeout, collect=False, label=label)
    return file_count, total_bytes


def _listing(repo: Path, commit: str, timeout: float) -> list[tuple[str, str, int | None, tuple[str, ...]]]:
    return _parse_tree(repo, commit, timeout, collect=True, label="candidate commit")[0]


def list_commit_tree(
    repo: Path, commit: str, *, timeout: float = 15.0, label: str = "commit",
) -> list[tuple[str, str, int | None, tuple[str, ...]]]:
    """Return bounded, fully parsed git ls-tree -r -t rows [(mode, oid, size, parts), ...] for commit."""
    return _parse_tree(repo, commit, timeout, collect=True, label=label, include_trees=True)[0]


def _link_leaves_tree(parts: tuple[str, ...], target: str) -> bool:
    if target.startswith("/"):
        return True
    reached = posixpath.normpath(posixpath.join("/".join(parts[:-1]), target))
    return reached == ".." or reached.startswith("../")


def export_commit(
    repo: Path, commit: str, dest_name: str, *, into_fd: int, dest_path: str, seconds: float = 60.0
) -> int:
    """Export `commit` blobs into `dest_name` under `into_fd` strictly via dir_fd."""
    if not COMMIT_RE.fullmatch(commit):
        raise Refused("export requires a full 40-char commit SHA")
    if not dest_name or "/" in dest_name or dest_name in (".", ".."):
        raise Refused(f"invalid export directory name: {dest_name!r}")

    end = time.monotonic() + max(5.0, float(seconds))
    os.mkdir(dest_name, 0o700, dir_fd=into_fd)
    rows = _listing(repo, commit, end - time.monotonic())
    wanted = [r for r in rows if r[2] is not None]

    names_file = dest_name + ".objects"
    obj_fd = os.open(names_file, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=into_fd)
    child: OwnedChild | None = None
    tree: _Tree | None = None
    skipped = 0
    links: list[tuple[tuple[str, ...], str]] = []
    made_links: list[tuple[str, ...]] = []
    try:
        _write_all(obj_fd, "".join(oid + "\n" for _, oid, _, _ in wanted).encode("ascii"))
        os.lseek(obj_fd, 0, os.SEEK_SET)
        tree = _Tree(dest_name, into_fd)
        pipe: _DeadlinePipe | None = None
        if wanted:
            child = OwnedChild(
                ["git", "-C", str(repo), "cat-file", "--batch"], stdin=obj_fd,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=git_env(), process_group=0,
            )
            assert child.stdout is not None
            pipe = _DeadlinePipe(child.stdout.fileno(), end)

        for mode, oid, size, parts in rows:
            if time.monotonic() >= end:
                raise Refused("commit export timed out")
            if size is None:
                parent = tree.parent(parts)
                if parent is None:
                    skipped += 1
                    continue
                try:
                    os.close(mkdir_fd(parent, parts[-1], 0o755))
                except FileExistsError:
                    skipped += 1
                continue

            assert pipe is not None
            header = pipe.readline()
            expected = f"{oid} blob {size}\n".encode("ascii")
            if header != expected:
                raise Refused("unexpected git cat-file header")
            body = pipe.read_exact(size)
            if pipe.read_exact(1) != b"\n":
                raise Refused("truncated git cat-file blob")

            if mode == LINK_MODE:
                if b"\x00" in body or not body:
                    raise Refused("commit contains empty or NUL symlink target")
                target = os.fsdecode(body)
                if _link_leaves_tree(parts, target):
                    raise Refused("commit contains symlink escaping the tree")
                links.append((parts, target))
                continue

            parent = tree.parent(parts)
            out_fd: int | None = None
            if parent is not None:
                try:
                    out_fd = os.open(parts[-1], CREATE_FLAGS, 0o600, dir_fd=parent)
                except FileExistsError:
                    pass
            if out_fd is None:
                skipped += 1
                continue
            try:
                _write_all(out_fd, body)
                os.fchmod(out_fd, FILE_MODES[mode])
            finally:
                os.close(out_fd)

        if child is not None and pipe is not None:
            if not pipe.at_eof():
                raise Refused("unexpected trailing git cat-file output")
            try:
                rc = child.wait(timeout=max(0.5, end - time.monotonic()))
            except subprocess.TimeoutExpired as exc:
                raise Refused("git cat-file timed out waiting for exit") from exc
            if rc != 0:
                raise Refused(f"git cat-file exited {rc}")

        real_root = os.path.realpath(dest_path)
        try:
            for parts, target in links:
                if time.monotonic() >= end:
                    raise Refused("commit export timed out")
                parent = tree.parent(parts)
                if parent is None:
                    skipped += 1
                    continue
                try:
                    os.symlink(target, parts[-1], dir_fd=parent)
                    made_links.append(parts)
                except FileExistsError:
                    skipped += 1
            for parts in made_links:
                reached = os.path.realpath(os.path.join(real_root, *parts))
                if reached != real_root and not reached.startswith(real_root + os.sep):
                    raise Refused("symlink chain escapes exported tree")
        except BaseException:
            for parts in made_links:
                parent = tree.parent(parts)
                if parent is not None:
                    try:
                        os.unlink(parts[-1], dir_fd=parent)
                    except OSError:
                        pass
            raise
        return skipped
    except OSError as exc:
        raise Refused(f"commit export OS error: {safe_os_error(exc)}") from exc
    finally:
        if tree is not None:
            tree.close()
        if child is not None:
            if child.stdout is not None:
                try:
                    child.stdout.close()
                except OSError:
                    pass
            if child.poll() is None or child.group_alive():
                stop_group(child, 1.0)
        os.close(obj_fd)
        try:
            os.unlink(names_file, dir_fd=into_fd)
        except FileNotFoundError:
            pass


def stage_review_copy(
    temp_dir: TempDir, *, repo: Path, base_commit: str, candidate_commit: str,
    direction_text: str, review_md_text: str, host_md_text: str,
    builder_claim_text: str = "", allow_incomplete: bool = False, seconds: float = 60.0,
    prior_commit: str | None = None, precomputed_diff_stats: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Populate a TempDir strictly through its dir_fd and verify identity before return."""
    temp_dir.unreplaced()
    assert temp_dir.fd is not None
    fd = temp_dir.fd
    deadline = time.monotonic() + max(5.0, float(seconds))

    def _rem() -> float:
        r = deadline - time.monotonic()
        if r <= 0:
            raise Refused("staging review copy timed out")
        return r

    patch = git_diff_patch(repo, base_commit, candidate_commit, timeout=min(60.0, _rem()))
    diff_stats = (
        dict(precomputed_diff_stats)
        if precomputed_diff_stats is not None
        else git_diff_numstat(repo, base_commit, candidate_commit)
    )
    skipped = export_commit(
        repo, candidate_commit, "candidate", into_fd=fd,
        dest_path=os.path.join(temp_dir.path, "candidate"), seconds=_rem(),
    )
    if skipped > 0 and not allow_incomplete:
        raise Refused(f"refusing incomplete export for executable review ({skipped} path(s) skipped)")

    write_file_fd(fd, "change.patch", patch, 0o600)
    write_file_fd(fd, "brief.md", direction_text.encode("utf-8"), 0o600)
    write_file_fd(fd, "REVIEW.md", review_md_text.encode("utf-8"), 0o600)

    ev_fd = mkdir_fd(fd, "evidence", 0o700)
    try:
        write_file_fd(ev_fd, "HOST.md", host_md_text.encode("utf-8"), 0o600)
        if builder_claim_text.strip():
            write_file_fd(ev_fd, "builder-claim.md", builder_claim_text.encode("utf-8"), 0o600)
        if prior_commit is not None and prior_commit != candidate_commit:
            repair_patch = git_diff_patch(repo, prior_commit, candidate_commit, timeout=min(60.0, _rem()))
            write_file_fd(ev_fd, "repair.patch", repair_patch, 0o600)
    finally:
        os.close(ev_fd)

    for leaf in ("runs", "tmp"):
        os.close(mkdir_fd(fd, leaf, 0o700))

    temp_dir.unreplaced()
    return {
        "path": temp_dir.path, "candidate_path": os.path.join(temp_dir.path, "candidate"),
        "tmp_path": os.path.join(temp_dir.path, "tmp"), "skipped": skipped, "diff_stats": diff_stats,
    }
