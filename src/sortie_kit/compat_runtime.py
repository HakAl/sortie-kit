"""Canonical runtime rootfs digest (SORTIE-COMPAT-ROOTFS-V2) and installation identity verification.

Ported from a standalone runner that passed a separate Linux qualification:
  - Derive path strictly as <base_dir>/<64-lowercase-hex>/rootfs.
  - Reject mutable roots, symlinked ancestors, unexpected mounts (including descendant submounts),
    and writable or untrusted ownership along the installation path.
  - Compute SHA-256 over globally sorted complete relative path bytes with 8-byte big-endian
    length prefixes, entry type (D/F/L), 4-digit octal mode, and file bytes or symlink target.
  - Reject special files, escaping or chained symlinks, and shells; bound work to deadline.
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import posixpath
import re
import stat
import struct
import time
from typing import Any, Callable

from .models import Refused

HEX64_RE = re.compile(r"[0-9a-f]{64}\Z")
RUNTIME_BASE_DIR = "/opt/sortie/compat"
DIGEST_MAGIC = b"SORTIE-COMPAT-ROOTFS-V2\n"
DEFAULT_ALLOWED_FS_TYPES = frozenset({"ext4", "xfs", "btrfs", "erofs", "squashfs", "overlay", "apfs"})
FORBIDDEN_SHELL_RELPATHS = ("bin/sh", "usr/bin/sh", "bin/bash", "usr/bin/bash", "bin/dash", "usr/bin/dash")


class RuntimePinError(Refused):
    """Fail-closed error with a machine-readable reason code."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


def validate_hex64(digest: Any, label: str = "runtime_sha256") -> str:
    if not isinstance(digest, str) or not HEX64_RE.fullmatch(digest):
        raise RuntimePinError("invalid_digest", f"{label} must be 64 lowercase hex chars")
    return digest


def _unescape_mountinfo_field(raw: str) -> str:
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), raw)


def parse_mountinfo(text: str) -> list[dict[str, Any]]:
    """Parse Linux /proc/self/mountinfo lines."""
    mounts: list[dict[str, Any]] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        if " - " not in line:
            raise RuntimePinError("mountinfo_malformed", f"missing separator in mountinfo line: {line[:80]}")
        left, right = line.split(" - ", 1)
        lparts, rparts = left.split(), right.split()
        if len(lparts) < 6 or len(rparts) < 3:
            raise RuntimePinError("mountinfo_malformed", f"short mountinfo line: {line[:80]}")
        mounts.append({
            "mount_id": int(lparts[0]),
            "parent_id": int(lparts[1]),
            "major_minor": lparts[2],
            "root": _unescape_mountinfo_field(lparts[3]),
            "mount_point": _unescape_mountinfo_field(lparts[4]),
            "mount_options": tuple(lparts[5].split(",")),
            "fs_type": rparts[0],
            "mount_source": _unescape_mountinfo_field(rparts[1]),
            "super_options": tuple(rparts[2].split(",")),
        })
    return mounts


def find_mount_for_path(mounts: list[dict[str, Any]], path_str: str) -> dict[str, Any]:
    """Return the deepest mount entry covering absolute POSIX path_str."""
    norm = posixpath.normpath(path_str)
    if not norm.startswith("/"):
        raise RuntimePinError("invalid_path", f"path must be absolute: {path_str!r}")
    best: dict[str, Any] | None = None
    best_len = -1
    for m in mounts:
        mp = m["mount_point"]
        matched = True if mp == "/" else (norm == mp or norm.startswith(mp + "/"))
        if matched and len(mp) > best_len:
            best, best_len = m, len(mp)
    if best is None:
        raise RuntimePinError("mount_not_found", f"no mount covers {norm}")
    return best


def find_descendant_mounts(mounts: list[dict[str, Any]], subtree_path: str) -> list[dict[str, Any]]:
    """Return any mount strictly beneath subtree_path (e.g. hidden submount inside rootfs)."""
    norm = posixpath.normpath(subtree_path)
    prefix = "/" if norm == "/" else norm + "/"
    return [m for m in mounts if m["mount_point"].startswith(prefix)]


def _pack_u64(n: int) -> bytes:
    return struct.pack(">Q", n)


def _check_deadline(deadline: float | None, clock: Callable[[], float]) -> None:
    if deadline is not None and clock() >= deadline:
        raise RuntimePinError("runtime_digest_timeout", "deadline exhausted during runtime verification")


def _check_link_in_tree(rel_posix: str, target: str) -> None:
    if not target or "\x00" in target:
        raise RuntimePinError("runtime_invalid_symlink", f"empty or NUL symlink target at {rel_posix}")
    if target.startswith("/"):
        raise RuntimePinError("runtime_escaping_symlink", f"absolute symlink forbidden in runtime: {rel_posix}")
    reached = posixpath.normpath(posixpath.join(posixpath.dirname(rel_posix), target))
    if reached == ".." or reached.startswith("../") or reached.startswith("/"):
        raise RuntimePinError("runtime_escaping_symlink", f"escaping symlink in runtime: {rel_posix}")


def compute_rootfs_digest(
    rootfs: Path,
    *,
    require_readonly: bool = True,
    require_root_owner: bool = False,
    forbid_shells: bool = True,
    deadline: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Deterministically hash a rootfs tree over globally sorted complete relative path bytes."""
    _check_deadline(deadline, clock)
    root_str = os.fspath(rootfs)
    open_dir_flags = os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0)
    try:
        root_fd = os.open(root_str, open_dir_flags)
    except OSError as exc:
        raise RuntimePinError("runtime_unreadable", f"cannot open runtime rootfs: {exc}") from exc

    dir_count = file_count = link_count = total_bytes = 0
    seen_links: list[str] = []
    records: list[tuple[bytes, bytes, bytes, tuple[str, ...], bytes | None, int, int]] = []

    try:
        root_st = os.fstat(root_fd)
        if not stat.S_ISDIR(root_st.st_mode):
            raise RuntimePinError("runtime_not_dir", "runtime rootfs is not a directory")
        if require_root_owner and (root_st.st_uid != 0 or root_st.st_gid != 0):
            raise RuntimePinError("runtime_untrusted_owner", f"rootfs owner {root_st.st_uid}:{root_st.st_gid} != 0:0")
        if require_readonly and (root_st.st_mode & 0o222) != 0:
            raise RuntimePinError("runtime_not_readonly", f"rootfs mode {stat.S_IMODE(root_st.st_mode):04o} is writable")

        def _collect(dir_fd: int, rel_parts: tuple[str, ...]) -> None:
            nonlocal dir_count, file_count, link_count
            _check_deadline(deadline, clock)
            for name in sorted(os.listdir(dir_fd), key=os.fsencode):
                parts = (*rel_parts, name)
                rel_posix = "/".join(parts)
                if forbid_shells and rel_posix in FORBIDDEN_SHELL_RELPATHS:
                    raise RuntimePinError("runtime_contains_shell", f"shell forbidden in runtime: {rel_posix}")
                st = os.lstat(name, dir_fd=dir_fd)
                mode = st.st_mode
                if require_root_owner and (st.st_uid != 0 or st.st_gid != 0):
                    raise RuntimePinError("runtime_untrusted_owner", f"entry {rel_posix} owner {st.st_uid}:{st.st_gid} != 0:0")
                rel_bytes = os.fsencode(rel_posix)
                mode_bytes = f"{stat.S_IMODE(mode):04o}".encode("ascii")
                if stat.S_ISDIR(mode):
                    if require_readonly and (mode & 0o222) != 0:
                        raise RuntimePinError("runtime_not_readonly", f"directory {rel_posix} mode {stat.S_IMODE(mode):04o} is writable")
                    dir_count += 1
                    records.append((rel_bytes, b"D", mode_bytes, parts, None, st.st_dev, st.st_ino))
                    child_fd = os.open(name, open_dir_flags, dir_fd=dir_fd)
                    try:
                        child_st = os.fstat(child_fd)
                        if child_st.st_dev != st.st_dev or child_st.st_ino != st.st_ino:
                            raise RuntimePinError("runtime_race_detected", f"directory changed during walk: {rel_posix}")
                        _collect(child_fd, parts)
                    finally:
                        os.close(child_fd)
                elif stat.S_ISREG(mode):
                    if require_readonly and (mode & 0o222) != 0:
                        raise RuntimePinError("runtime_not_readonly", f"file {rel_posix} mode {stat.S_IMODE(mode):04o} is writable")
                    file_count += 1
                    records.append((rel_bytes, b"F", mode_bytes, parts, None, st.st_dev, st.st_ino))
                elif stat.S_ISLNK(mode):
                    target = os.readlink(name, dir_fd=dir_fd)
                    _check_link_in_tree(rel_posix, target)
                    link_count += 1
                    seen_links.append(rel_posix)
                    records.append((rel_bytes, b"L", mode_bytes, parts, os.fsencode(target), st.st_dev, st.st_ino))
                else:
                    raise RuntimePinError("runtime_special_file", f"special file forbidden in runtime: {rel_posix}")

        _collect(root_fd, ())
        records.sort(key=lambda rec: rec[0])

        hasher = hashlib.sha256()
        hasher.update(DIGEST_MAGIC)
        file_open_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)

        def _open_file_rel(parts: tuple[str, ...]) -> int:
            cur_fd = root_fd
            owned: list[int] = []
            try:
                for comp in parts[:-1]:
                    nxt = os.open(comp, open_dir_flags, dir_fd=cur_fd)
                    owned.append(nxt)
                    cur_fd = nxt
                return os.open(parts[-1], file_open_flags, dir_fd=cur_fd)
            finally:
                for fd_c in reversed(owned):
                    os.close(fd_c)

        for idx, (rel_bytes, kind_byte, mode_bytes, parts, target_bytes, exp_dev, exp_ino) in enumerate(records):
            if (idx & 31) == 0:
                _check_deadline(deadline, clock)
            hasher.update(_pack_u64(len(rel_bytes)))
            hasher.update(rel_bytes)
            hasher.update(kind_byte)
            hasher.update(mode_bytes)
            if kind_byte == b"D":
                hasher.update(_pack_u64(0))
            elif kind_byte == b"L":
                assert target_bytes is not None
                hasher.update(_pack_u64(len(target_bytes)))
                hasher.update(target_bytes)
            else:
                f_fd = _open_file_rel(parts)
                try:
                    f_st = os.fstat(f_fd)
                    if not stat.S_ISREG(f_st.st_mode) or f_st.st_dev != exp_dev or f_st.st_ino != exp_ino:
                        raise RuntimePinError("runtime_race_detected", f"file changed during digest: {'/'.join(parts)}")
                    chunks: list[bytes] = []
                    while True:
                        _check_deadline(deadline, clock)
                        chunk = os.read(f_fd, 65536)
                        if not chunk:
                            break
                        chunks.append(chunk)
                    data = b"".join(chunks)
                finally:
                    os.close(f_fd)
                total_bytes += len(data)
                hasher.update(_pack_u64(len(data)))
                hasher.update(data)
    finally:
        os.close(root_fd)

    _check_deadline(deadline, clock)
    real_root = os.path.realpath(root_str)
    for rel_posix in seen_links:
        reached = os.path.realpath(os.path.join(real_root, rel_posix))
        if reached != real_root and not reached.startswith(real_root + os.sep):
            raise RuntimePinError("runtime_escaping_symlink", f"chained symlink escapes runtime rootfs: {rel_posix}")

    return {
        "runtime_sha256": hasher.hexdigest(),
        "digest_version": "SORTIE-COMPAT-ROOTFS-V2",
        "entry_count": dir_count + file_count + link_count,
        "dir_count": dir_count,
        "file_count": file_count,
        "link_count": link_count,
        "total_bytes": total_bytes,
    }


def verify_runtime_installation(
    runtime_sha256: str,
    *,
    base_dir: str = RUNTIME_BASE_DIR,
    require_root_owner: bool = True,
    require_readonly: bool = True,
    check_mountinfo: bool = True,
    mountinfo_path: str = "/proc/self/mountinfo",
    allowed_fs_types: frozenset[str] = DEFAULT_ALLOWED_FS_TYPES,
    expected_identity: dict[str, Any] | None = None,
    deadline: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Verify pinned runtime path, ancestors, mounts (including descendants), identity, and full tree digest."""
    _check_deadline(deadline, clock)
    pin = validate_hex64(runtime_sha256, "runtime_sha256")
    norm_base = posixpath.normpath(base_dir)
    if not norm_base.startswith("/") or norm_base == "/":
        raise RuntimePinError("invalid_base_dir", f"invalid runtime base_dir: {base_dir!r}")

    pin_dir = f"{norm_base}/{pin}"
    rootfs_path = f"{pin_dir}/rootfs"
    parts = [p for p in rootfs_path.split("/") if p]
    cur = ""
    rootfs_st: os.stat_result | None = None
    for idx, comp in enumerate(parts):
        cur = f"{cur}/{comp}"
        try:
            st = os.lstat(cur)
        except OSError as exc:
            raise RuntimePinError("runtime_missing", f"runtime path missing at {cur}: {exc}") from exc
        if stat.S_ISLNK(st.st_mode):
            raise RuntimePinError("runtime_symlink_ancestor", f"symlinked ancestor forbidden: {cur}")
        if not stat.S_ISDIR(st.st_mode):
            raise RuntimePinError("runtime_not_dir", f"non-directory ancestor: {cur}")
        if require_root_owner and (st.st_uid != 0 or st.st_gid != 0):
            raise RuntimePinError("runtime_untrusted_owner", f"ancestor {cur} owner {st.st_uid}:{st.st_gid} != 0:0")
        in_base = (cur == norm_base) or cur.startswith(norm_base + "/")
        if (require_root_owner or in_base) and (st.st_mode & 0o022) != 0:
            raise RuntimePinError("runtime_writable_ancestor", f"ancestor {cur} mode {stat.S_IMODE(st.st_mode):04o} is group/world writable")
        if cur in (pin_dir, rootfs_path) and require_readonly and (st.st_mode & 0o222) != 0:
            raise RuntimePinError("runtime_not_readonly", f"runtime directory {cur} mode {stat.S_IMODE(st.st_mode):04o} is writable")
        if idx == len(parts) - 1:
            rootfs_st = st

    assert rootfs_st is not None
    mount_info: dict[str, Any] = {}
    if check_mountinfo:
        try:
            mi_text = Path(mountinfo_path).read_text(encoding="utf-8")
        except OSError as exc:
            raise RuntimePinError("mountinfo_unreadable", f"cannot read {mountinfo_path}: {exc}") from exc
        mounts = parse_mountinfo(mi_text)
        base_m = find_mount_for_path(mounts, norm_base)
        pin_m = find_mount_for_path(mounts, pin_dir)
        rootfs_m = find_mount_for_path(mounts, rootfs_path)
        for label, m in (("base_dir", base_m), ("pin_dir", pin_m), ("rootfs", rootfs_m)):
            if m["fs_type"] not in allowed_fs_types:
                raise RuntimePinError("runtime_unexpected_mount", f"disallowed fs_type {m['fs_type']!r} on {label}")
        if rootfs_m["mount_id"] != base_m["mount_id"] and "ro" not in rootfs_m["mount_options"]:
            raise RuntimePinError("runtime_unexpected_mount", f"unexpected writable overmount at {rootfs_m['mount_point']}")
        if pin_m["mount_id"] != base_m["mount_id"] and "ro" not in pin_m["mount_options"]:
            raise RuntimePinError("runtime_unexpected_mount", f"unexpected writable overmount at {pin_m['mount_point']}")
        desc_mounts = find_descendant_mounts(mounts, pin_dir)
        unexpected_desc = [m for m in desc_mounts if m["mount_point"] != rootfs_path or "ro" not in m["mount_options"]]
        if unexpected_desc:
            raise RuntimePinError("runtime_descendant_mount", f"unexpected descendant mount under {pin_dir}")
        mount_info = {
            "mount_id": rootfs_m["mount_id"],
            "mount_point": rootfs_m["mount_point"],
            "fs_type": rootfs_m["fs_type"],
            "mount_source": rootfs_m["mount_source"],
            "mount_options": list(rootfs_m["mount_options"]),
            "descendant_mount_count": 0,
        }

    for req_rel in ("usr/bin/python3", "trusted/bootstrap.py"):
        if not os.path.lexists(os.path.join(rootfs_path, req_rel)):
            raise RuntimePinError("runtime_incomplete", f"missing required runtime file: {req_rel}")

    digest_info = compute_rootfs_digest(
        Path(rootfs_path), require_readonly=require_readonly, require_root_owner=require_root_owner,
        forbid_shells=True, deadline=deadline, clock=clock,
    )
    if digest_info["runtime_sha256"] != pin:
        raise RuntimePinError("runtime_pin_mismatch", f"runtime digest mismatch: expected {pin}, got {digest_info['runtime_sha256']}")

    identity = {
        "rootfs_path": rootfs_path,
        "runtime_sha256": pin,
        "st_dev": rootfs_st.st_dev,
        "st_ino": rootfs_st.st_ino,
        "st_uid": rootfs_st.st_uid,
        "st_gid": rootfs_st.st_gid,
        "st_mode": f"{stat.S_IMODE(rootfs_st.st_mode):04o}",
        "mount": mount_info,
        "tree": digest_info,
    }
    if expected_identity is not None:
        check_keys = ("runtime_sha256", "st_dev", "st_ino") + (("rootfs_path",) if "rootfs_path" in expected_identity else ())
        for key in check_keys:
            if identity.get(key) != expected_identity.get(key):
                raise RuntimePinError("runtime_identity_changed", f"runtime {key} changed between preflight and launch")
        if check_mountinfo:
            exp_mount = expected_identity.get("mount")
            exp_mid = exp_mount.get("mount_id") if isinstance(exp_mount, dict) else expected_identity.get("mount_id")
            if identity["mount"].get("mount_id") != exp_mid:
                raise RuntimePinError("runtime_identity_changed", "runtime mount_id changed between preflight and launch")
    return identity
