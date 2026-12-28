"""Short-path trusted temporary directories with dir_fd identity checks and bounded removal.

Placed under /tmp (e.g. /private/tmp/sortie-XXXXXXXX on macOS, ~28 bytes) so tests
that bind AF_UNIX sockets (103-byte limit) or expect to run outside any Git checkout
work reliably. Core staging and removal inside the directory go through its open dir_fd.
"""
from __future__ import annotations

import fcntl
import os
from pathlib import Path
import secrets
import stat
import sys
import threading
import time
from typing import Callable

from .models import Refused, safe_os_error

NAMED_ENV = ("TMPDIR", "TEMP", "TMP")
OVERRIDE_ENV = "SORTIE_TEMP_DIR"
DEFAULT_BASES = ("/tmp",)
PREFIX = "sortie-"
REMOVE_SECONDS = 30.0
MAX_DEPTH = 64
MAX_BASE_BYTES = 64  # keeps <base>/sortie-XXXXXXXX/tmp/<sock> well under macOS 103-byte AF_UNIX sun_path
DIR_OPEN_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


class _Late(Exception):
    pass


class _Replaced(Exception):
    pass


class _HostError(Exception):
    pass


def _candidates(bases: list[str] | tuple[str, ...] | None, environ: dict[str, str] | None = None) -> list[str]:
    if bases is not None:
        return list(bases)
    env = os.environ if environ is None else environ
    return list(DEFAULT_BASES) + [env[name] for name in NAMED_ENV if env.get(name)]


def find_git_checkout(path: str, ceiling: str | None = None) -> str | None:
    ceil = None if ceiling is None else os.path.realpath(ceiling)
    cur = path
    while cur != ceil:
        if os.path.lexists(os.path.join(cur, ".git")):
            return cur
        parent = os.path.dirname(cur)
        if parent == cur:
            return None
        cur = parent
    return None


def is_guarded_parent(info: os.stat_result, *, own: bool = False, private: bool = False) -> bool:
    if info.st_mode & stat.S_ISVTX and info.st_uid == 0:
        return True
    if not (own and info.st_uid == os.getuid()):
        return False
    if private:
        return stat.S_IMODE(info.st_mode) == 0o700
    return bool((not info.st_mode & 0o022) or (info.st_mode & stat.S_ISVTX))


def is_anchored(real: str, *, ceiling: str | None = None, own: bool = False) -> bool:
    ceil = None if ceiling is None else os.path.realpath(ceiling)
    owners = (0, os.getuid()) if own else (0,)
    cur = os.path.dirname(real)
    while cur != ceil:
        try:
            info = os.lstat(cur)
        except OSError:
            return False
        if not stat.S_ISDIR(info.st_mode) or info.st_uid not in owners or (info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX):
            return False
        parent = os.path.dirname(cur)
        if parent == cur:
            return True
        cur = parent
    return True


def usable_bases(
    repo: Path | str, *, bases: list[str] | tuple[str, ...] | None = None, ceiling: str | None = None,
    own: bool = False, private: bool = False,
) -> list[str]:
    repo_real = os.path.realpath(str(repo))
    found: list[str] = []
    for item in _candidates(bases):
        try:
            real = os.path.realpath(item, strict=True)
            info = os.stat(real)
        except (OSError, ValueError):
            continue
        if (
            real in found or not os.path.isabs(real) or len(os.fsencode(real)) > MAX_BASE_BYTES
            or not stat.S_ISDIR(info.st_mode) or not is_guarded_parent(info, own=own, private=private)
            or not is_anchored(real, ceiling=ceiling, own=own) or not os.access(real, os.W_OK | os.X_OK)
            or real == repo_real or real.startswith(repo_real.rstrip(os.sep) + os.sep)
            or find_git_checkout(real, ceiling) is not None
        ):
            continue
        found.append(real)
    return found


def _timely(end: float, clock: Callable[[], float]) -> None:
    if clock() >= end:
        raise _Late()


def _listed(fd: int, end: float, clock: Callable[[], float]) -> tuple[list[str], list[str]]:
    files: list[str] = []
    dirs: list[str] = []
    with os.scandir(fd) as entries:
        for idx, entry in enumerate(entries, 1):
            try:
                is_dir = entry.is_dir(follow_symlinks=False)
            except FileNotFoundError:
                continue
            (dirs if is_dir else files).append(entry.name)
            if idx % 256 == 0 and clock() >= end:
                raise _Late()
    _timely(end, clock)
    return files, dirs


def _clear_dir(parent_fd: int, end: float, clock: Callable[[], float], dev: int, depth: int) -> None:
    files, dirs = _listed(parent_fd, end, clock)
    for name in files:
        _timely(end, clock)
        try:
            os.unlink(name, dir_fd=parent_fd)
        except FileNotFoundError:
            continue
        except (IsADirectoryError, PermissionError):
            try:
                info = os.lstat(name, dir_fd=parent_fd)
            except FileNotFoundError:
                continue
            if stat.S_ISDIR(info.st_mode):
                dirs.append(name)
            else:
                raise
    for name in dirs:
        _timely(end, clock)
        if depth <= 0:
            raise _HostError(f"directories nested deeper than {MAX_DEPTH}")
        try:
            fd = os.open(name, DIR_OPEN_FLAGS, dir_fd=parent_fd)
        except FileNotFoundError:
            continue
        try:
            sub = os.fstat(fd)
            if sub.st_dev != dev:
                raise _HostError("directory on another filesystem encountered")
            if stat.S_IMODE(sub.st_mode) & 0o700 != 0o700:
                _timely(end, clock)
                os.fchmod(fd, 0o700)
            _clear_dir(fd, end, clock, dev, depth - 1)
        finally:
            os.close(fd)
        _timely(end, clock)
        os.rmdir(name, dir_fd=parent_fd)


def _vanished(fd: int, same: tuple[int, int]) -> bool | None:
    try:
        if os.fstat(fd).st_nlink == 0:
            return True
        if sys.platform.startswith("linux"):
            return False
        flag = getattr(fcntl, "F_GETPATH", None)
        if flag is None:
            return None
        path = os.fsdecode(fcntl.fcntl(fd, flag, bytes(1024)).split(b"\0", 1)[0])
        if not os.path.isabs(path):
            return None
        try:
            info = os.lstat(path)
        except (FileNotFoundError, NotADirectoryError):
            return True
        return (info.st_dev, info.st_ino) != same
    except (OSError, ValueError):
        return None


class TempDir:
    """Trusted short-path directory held open by descriptor from creation to removal."""

    def __init__(self, path: str, fd: int, parent_fd: int) -> None:
        self.path = path
        self.leaf = os.path.basename(path)
        self.fd: int | None = fd
        self.parent_fd: int | None = parent_fd
        info = os.fstat(fd)
        self.same: tuple[int, int] = (info.st_dev, info.st_ino)
        self.state = "in_use"
        self.why: str | None = None

    @property
    def path_bytes(self) -> int:
        return len(os.fsencode(self.path))

    def unreplaced(self) -> None:
        """Verify that both parent/leaf and self.path still name the exact directory created."""
        if self.fd is None or self.parent_fd is None:
            raise Refused("temp directory handle is closed")
        try:
            by_parent = os.lstat(self.leaf, dir_fd=self.parent_fd)
            by_path = os.lstat(self.path)
        except OSError as exc:
            raise Refused(f"temp directory disappeared before use: {safe_os_error(exc)}") from exc
        if (by_parent.st_dev, by_parent.st_ino) != self.same or not stat.S_ISDIR(by_parent.st_mode):
            raise Refused("temp directory entry in parent was replaced")
        if (by_path.st_dev, by_path.st_ino) != self.same or not stat.S_ISDIR(by_path.st_mode):
            raise Refused("temp directory path no longer resolves to the directory created")

    def close(self) -> None:
        for attr in ("fd", "parent_fd"):
            fd = getattr(self, attr)
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
                setattr(self, attr, None)

    def remove(self, seconds: float = REMOVE_SECONDS, *, clock: Callable[[], float] = time.monotonic) -> bool:
        """Remove the directory and all contents strictly via dir_fd within `seconds`.

        Never raises. Returns True if cleanly removed, False otherwise (reason in self.why).
        """
        if self.state != "in_use" or self.fd is None or self.parent_fd is None:
            return self.state == "removed"
        limit = min(max(0.05, float(seconds)), REMOVE_SECONDS)
        stop_event = threading.Event()
        lock = threading.Lock()
        done = False
        abandoned = False
        why_holder: list[str | None] = [None]
        fd, parent_fd, same, leaf = self.fd, self.parent_fd, self.same, self.leaf

        def _guarded_clock() -> float:
            return float("inf") if stop_event.is_set() else clock()

        def _worker() -> None:
            nonlocal done
            end = clock() + limit
            err: str | None = None
            try:
                _timely(end, _guarded_clock)
                if stat.S_IMODE(os.fstat(fd).st_mode) & 0o700 != 0o700:
                    _timely(end, _guarded_clock)
                    os.fchmod(fd, 0o700)
                _clear_dir(fd, end, _guarded_clock, same[0], MAX_DEPTH)
                _timely(end, _guarded_clock)
                try:
                    info = os.lstat(leaf, dir_fd=parent_fd)
                except FileNotFoundError:
                    raise _Replaced("temp directory entry vanished before rmdir") from None
                if (info.st_dev, info.st_ino) != same or not stat.S_ISDIR(info.st_mode):
                    raise _Replaced("temp directory entry was replaced before rmdir")
                _timely(end, _guarded_clock)
                os.rmdir(leaf, dir_fd=parent_fd)
                if _vanished(fd, same) is False:
                    raise _Replaced("a replacement directory was removed instead of the original")
            except _Late:
                err = f"removal timed out after {limit:.1f}s"
            except _Replaced as exc:
                err = str(exc)
            except _HostError as exc:
                err = f"removal failed: {exc}"
            except (OSError, RecursionError) as exc:
                err = f"removal failed: {safe_os_error(exc)}"
            why_holder[0] = err
            with lock:
                done = True
                if abandoned:
                    for h in (fd, parent_fd):
                        try:
                            os.close(h)
                        except OSError:
                            pass

        until = time.monotonic() + limit
        thread = threading.Thread(target=_worker, name="sortie-temp-removal", daemon=True)
        thread.start()
        thread.join(max(0.0, until - time.monotonic()))
        with lock:
            if not done:
                abandoned = True
                stop_event.set()
                self.fd = None
                self.parent_fd = None
        if abandoned:
            self.state = "left"
            self.why = f"removal did not finish within {limit:.1f}s bound"
            return False
        self.close()
        if why_holder[0] is not None:
            self.state = "left"
            self.why = why_holder[0][:300]
            return False
        self.state = "removed"
        return True


def make_temp_dir(
    repo: Path | str,
    *,
    bases: list[str] | tuple[str, ...] | None = None,
    ceiling: str | None = None,
    own: bool = False,
) -> TempDir:
    """Create a mode-0700 short-path temp directory in the first trusted base."""
    private = False
    if bases is None and OVERRIDE_ENV in os.environ:
        override = os.environ[OVERRIDE_ENV]
        if not override or "\x00" in override or not os.path.isabs(override):
            raise Refused(f"{OVERRIDE_ENV} must be a non-empty absolute path")
        bases, own, private = (override,), True, True
    failed: list[str] = []
    for where in usable_bases(repo, bases=bases, ceiling=ceiling, own=own, private=private):
        parent_fd: int | None = None
        fd: int | None = None
        leaf: str | None = None
        try:
            parent_fd = os.open(where, DIR_OPEN_FLAGS)
            if (
                not is_guarded_parent(os.fstat(parent_fd), own=own, private=private)
                or not os.path.samestat(os.fstat(parent_fd), os.stat(where))
            ):
                raise _HostError("base directory changed during validation")
            for _ in range(16):
                name = PREFIX + secrets.token_hex(4)
                try:
                    os.mkdir(name, 0o700, dir_fd=parent_fd)
                    leaf = name
                    break
                except FileExistsError:
                    continue
            if leaf is None:
                raise _HostError("could not allocate unique temp name")
            fd = os.open(leaf, DIR_OPEN_FLAGS, dir_fd=parent_fd)
            info = os.fstat(fd)
            if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700 or os.listdir(fd):
                raise _HostError("created directory did not match expected uid/mode/empty invariants")
            full_path = os.path.join(where, leaf)
            if not os.path.samestat(info, os.lstat(full_path)):
                raise _HostError("created path does not match opened directory")
            return TempDir(full_path, fd, parent_fd)
        except (_HostError, OSError) as exc:
            failed.append(f"{where}: {exc if isinstance(exc, _HostError) else safe_os_error(exc)}")
            if leaf is not None and parent_fd is not None and fd is not None:
                try:
                    if os.path.samestat(os.fstat(fd), os.lstat(leaf, dir_fd=parent_fd)):
                        os.rmdir(leaf, dir_fd=parent_fd)
                except OSError:
                    pass
            if fd is not None:
                os.close(fd)
            if parent_fd is not None:
                os.close(parent_fd)
    detail = "; ".join(failed) if failed else "no trusted base directory outside repo and Git checkout"
    raise Refused(f"could not create short-path scratch directory: {detail[:300]}")
