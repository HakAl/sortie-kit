"""Symlink-safe output directory writer anchored by dir_fd with O_NOFOLLOW exclusive writes."""
from __future__ import annotations

import os
from pathlib import Path
import secrets
import stat

from .models import Refused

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
            self._dir_id = (info.st_dev, info.st_ino)
            self._canon_path = Path(os.path.realpath(self.path))
        except BaseException:
            os.close(cur_fd)
            raise

    def _verify_ancestry_intact(self) -> None:
        cur = Path(self._canon_path.parts[0])
        st = os.lstat(cur)
        for part in self._canon_path.parts[1:]:
            cur = cur / part
            try:
                st = os.lstat(cur)
            except OSError as exc:
                raise Refused(f"output directory moved or unavailable since run start: {self.path}") from exc
            if stat.S_ISLNK(st.st_mode):
                raise Refused(f"output directory ancestry replaced with symlink since run start: {self.path}")
        if (st.st_dev, st.st_ino) != self._dir_id or Path(os.path.realpath(self.path)) != self._canon_path:
            raise Refused(f"output directory moved or replaced since run start: {self.path}")

    def write_bytes(self, name: str, data: bytes) -> None:
        _validate_leaf(name)
        if self.fd is None:
            raise Refused("output directory handle is closed")
        self._verify_ancestry_intact()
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
