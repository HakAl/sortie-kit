"""Bounded, no-follow external file reader strictly outside the target repository."""
from __future__ import annotations

import os
from pathlib import Path
import stat

from .models import Refused, safe_os_error


class ExternalFileError(Refused):
    """Fail-closed error carrying a machine-readable reason code for external file reads."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


def dir_identity(p: Path) -> tuple[int, int] | None:
    try:
        info = os.stat(p)
    except OSError:
        return None
    return (info.st_dev, info.st_ino) if stat.S_ISDIR(info.st_mode) else None


def read_bounded_outside_repo(
    path: Path,
    repo: Path,
    *,
    max_bytes: int,
    label: str = "repair scope",
    extra_forbidden_roots: tuple[Path, ...] = (),
    require_nonempty: bool = False,
) -> tuple[bytes, Path]:
    """Read a regular file strictly outside repo and forbidden roots via dir_fd + O_NOFOLLOW | O_NONBLOCK."""
    forbidden: set[tuple[int, int]] = set()
    repo_id = dir_identity(repo)
    if repo_id is None:
        raise ExternalFileError("repo_missing", "target repository directory does not exist")
    forbidden.add(repo_id)
    for root in extra_forbidden_roots:
        rid = dir_identity(root)
        if rid is None:
            raise ExternalFileError("forbidden_root_missing", "cannot verify forbidden repository directory")
        forbidden.add(rid)
    if ".." in path.parts:
        raise ExternalFileError("invalid_path", f"{label} path cannot contain '..' segments")
    raw_target = path if path.is_absolute() else (Path.cwd() / path)
    if ".." in raw_target.parts:
        raise ExternalFileError("invalid_path", f"{label} path cannot contain '..' segments")
    parts = [p for p in raw_target.parts[1:] if p not in ("", ".")]
    if not parts:
        raise ExternalFileError("not_regular", f"{label} path must be a regular file")
    target = Path(raw_target.anchor).joinpath(*parts)
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0)
    try:
        cur_fd = os.open(target.anchor, os.O_RDONLY | os.O_DIRECTORY)
    except OSError as exc:
        raise ExternalFileError("unreadable", f"cannot open root directory: {safe_os_error(exc)}") from exc
    try:
        rinfo = os.fstat(cur_fd)
        if (rinfo.st_dev, rinfo.st_ino) in forbidden:
            raise ExternalFileError("inside_repo", f"{label} file must live strictly outside the target repository")
        for idx, part in enumerate(parts[:-1], 1):
            if part in ("", ".", ".."):
                raise ExternalFileError("invalid_path", f"invalid component in {label} path")
            try:
                linfo = os.lstat(part, dir_fd=cur_fd)
            except OSError as exc:
                raise ExternalFileError("unreadable", f"cannot inspect {label} path: {safe_os_error(exc)}") from exc
            if stat.S_ISLNK(linfo.st_mode):
                if not (idx == 1 and linfo.st_uid == 0):
                    raise ExternalFileError("symlink_component", f"refusing symlink component in {label} path")
                open_flags = os.O_RDONLY | os.O_DIRECTORY
            else:
                open_flags = dir_flags
            try:
                nxt = os.open(part, open_flags, dir_fd=cur_fd)
            except OSError as exc:
                raise ExternalFileError("unreadable", f"cannot traverse {label} path: {safe_os_error(exc)}") from exc
            os.close(cur_fd)
            cur_fd = nxt
            dinfo = os.fstat(cur_fd)
            if (dinfo.st_dev, dinfo.st_ino) in forbidden:
                raise ExternalFileError("inside_repo", f"{label} file must live strictly outside the target repository")
        leaf = parts[-1]
        if leaf in ("", ".", ".."):
            raise ExternalFileError("invalid_path", f"invalid file name in {label} path")
        file_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        try:
            fd = os.open(leaf, file_flags, dir_fd=cur_fd)
        except OSError as exc:
            raise ExternalFileError("unreadable", f"cannot open {label} file: {safe_os_error(exc)}") from exc
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise ExternalFileError("not_regular", f"{label} path must be a regular file")
            chunks: list[bytes] = []
            total = 0
            while total <= max_bytes:
                buf = os.read(fd, min(8192, max_bytes + 1 - total))
                if not buf:
                    break
                chunks.append(buf)
                total += len(buf)
            if total > max_bytes:
                raise ExternalFileError("too_large", f"{label} file exceeds {max_bytes} byte limit")
            if require_nonempty and total == 0:
                raise ExternalFileError("empty", f"{label} file cannot be empty")
            return b"".join(chunks), target
        except OSError as exc:
            raise ExternalFileError("unreadable", f"cannot read {label} file: {safe_os_error(exc)}") from exc
        finally:
            os.close(fd)
    finally:
        os.close(cur_fd)
