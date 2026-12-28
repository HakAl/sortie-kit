"""Wave 2b Part 3: Sandbox isolation evidence verifier, cgroup discovery, and clean candidate export.

Ported from a standalone runner that passed a separate Linux qualification.
Note: BOOTSTRAP_PROTOCOL ('sortie.compat.bootstrap.v2') is an external protocol identifier baked
into the administrator-provisioned read-only runtime's /trusted/bootstrap.py, not a sortie-kit
report/review/scope schema version.
"""
from __future__ import annotations

import os
from pathlib import Path
import posixpath
import re
import secrets
import stat
import time
from typing import Any, Callable

from .compat_spec import CompatibilityError, sha256_bytes
from .git_ops import git_branch_name, git_head, git_status_porcelain
from .models import Refused
from .temp_dir import DIR_OPEN_FLAGS, TempDir, make_temp_dir

BOOTSTRAP_PROTOCOL = "sortie.compat.bootstrap.v2"
DEFAULT_TMPFS_BYTES = 16 * 1024 * 1024
MIN_EXPORT_SECONDS = 5.0
COMMIT_RE = re.compile(r"[0-9a-f]{40}\Z")
ALLOWED_SANDBOX_ENV = {
    "LC_ALL": "C",
    "PWD": "/tmp",
    "PYTHONDONTWRITEBYTECODE": "1",
    "PYTHONNOUSERSITE": "1",
    "TMPDIR": "/tmp",
}
REQUIRED_ABSENT_PATHS = (
    "/home", "/opt", "/root", "/sys", "/sys/fs/cgroup",
    "/bin/sh", "/usr/bin/sh", "/usr/bin/bash", "/var/run/docker.sock",
)
REQUIRED_RO_MOUNTS = ("/", "/usr", "/trusted", "/probe/check.py", "/candidate")
REQUIRED_RO_PROBES = (
    "root_create", "candidate_create", "probe_create",
    "trusted_create", "probe_write", "trusted_write",
)


def read_host_namespaces() -> dict[str, str]:
    return {ns: os.readlink(f"/proc/self/ns/{ns}") for ns in ("user", "pid", "net", "ipc", "uts", "mnt")}


def parse_ns_inode(ns_name: str, ns_link: Any) -> int | None:
    if not isinstance(ns_link, str):
        return None
    m = re.fullmatch(rf"{re.escape(ns_name)}:\[(\d+)\]", ns_link)
    return int(m.group(1)) if m else None


def parse_cgroup_populated(events_path: Path) -> int | None:
    try:
        text = events_path.read_text(encoding="utf-8")
    except OSError:
        return None
    for line in text.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0] == "populated":
            try:
                return int(parts[1])
            except ValueError:
                return None
    return None


def check_cgroup_jobs_dir(jobs_dir: str | None) -> bool:
    """Return True iff jobs_dir is a writable delegated cgroup v2 directory with pids and memory."""
    if not isinstance(jobs_dir, str) or not jobs_dir.startswith("/"):
        return False
    p = Path(jobs_dir)
    if p.is_symlink() or not p.is_dir():
        return False
    sub = p / "cgroup.subtree_control"
    procs = p / "cgroup.procs"
    if not (sub.is_file() and procs.is_file()):
        return False
    try:
        text = sub.read_text(encoding="utf-8")
    except OSError:
        return False
    controllers = set(text.split())
    if "pids" not in controllers or "memory" not in controllers:
        return False
    return os.access(p, os.W_OK | os.X_OK)


def discover_cgroup_jobs_dir(proc_cgroup_path: str = "/proc/self/cgroup", cgroup_root: str = "/sys/fs/cgroup") -> str | None:
    """Derive delegated sibling jobs dir (/sys/fs/cgroup<parent>/jobs) when running in 0::<parent>/ctrl."""
    try:
        text = Path(proc_cgroup_path).read_text(encoding="utf-8")
    except OSError:
        return None
    rel_cg: str | None = None
    for line in text.splitlines():
        if line.startswith("0::"):
            rel_cg = line[3:].strip()
            break
    if not rel_cg or not rel_cg.startswith("/") or not rel_cg.endswith("/ctrl"):
        return None
    parent = posixpath.normpath(rel_cg[: -len("/ctrl")])
    if not parent.startswith("/") or parent == "/" or ".." in parent.split("/"):
        return None
    candidate = f"{cgroup_root.rstrip('/')}{parent}/jobs"
    return candidate if check_cgroup_jobs_dir(candidate) else None


def export_clean_candidate(
    *,
    export_mod: Any = None,
    repo: Path,
    commit: str,
    scratch_dir: Path,
    work_deadline: float,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Reject gitlinks via list_commit_tree and call export_commit with 5-second minimum and skipped==0."""
    if export_mod is None:
        from . import export as export_mod
    if not COMMIT_RE.fullmatch(commit):
        raise CompatibilityError("invalid_commit", f"invalid 40-char commit SHA: {commit!r}")
    rem_list = work_deadline - clock()
    if rem_list < MIN_EXPORT_SECONDS:
        raise CompatibilityError(
            "insufficient_export_budget",
            f"remaining budget before tree listing {rem_list:.2f}s < {MIN_EXPORT_SECONDS:.2f}s minimum",
        )
    rows = export_mod.list_commit_tree(repo, commit, timeout=rem_list, label="candidate commit")
    for mode, _oid, _size, parts in rows:
        if mode == "160000":
            raise CompatibilityError("gitlink_in_tree", f"gitlink forbidden in candidate tree: {'/'.join(parts)}")
    rem_export = work_deadline - clock()
    if rem_export < MIN_EXPORT_SECONDS:
        raise CompatibilityError(
            "insufficient_export_budget",
            f"remaining budget before export_commit {rem_export:.2f}s < {MIN_EXPORT_SECONDS:.2f}s minimum",
        )
    into_fd = os.open(str(scratch_dir), os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0))
    try:
        dest_path = os.path.join(str(scratch_dir), "candidate")
        skipped = export_mod.export_commit(repo, commit, "candidate", into_fd=into_fd, dest_path=dest_path, seconds=rem_export)
        if skipped != 0:
            raise CompatibilityError("incomplete_export", f"export_commit skipped {skipped} entry/entries")
        return {"candidate_path": dest_path, "tree_entries": len(rows), "skipped": skipped}
    finally:
        os.close(into_fd)


def verify_isolation_evidence(
    *,
    host_namespaces: dict[str, str],
    bwrap_info: dict[str, Any] | None,
    bootstrap_evidence: dict[str, Any] | None,
    expected_uid: int,
    expected_gid: int,
    expected_groups: list[int] | None = None,
    expected_ctrl_fd: int | None = None,
    expected_gate_fd: int | None = None,
    expected_env: dict[str, str] = ALLOWED_SANDBOX_ENV,
    expected_tmpfs_size: int = DEFAULT_TMPFS_BYTES,
) -> tuple[bool, list[str], dict[str, Any]]:
    """Validate complete, typed isolation evidence from both bwrap --info-fd and bootstrap control fd."""
    failures: list[str] = []
    if not isinstance(bwrap_info, dict) or not bwrap_info:
        failures.append("missing_bwrap_info")
    if not isinstance(bootstrap_evidence, dict) or not bootstrap_evidence:
        failures.append("missing_bootstrap_evidence")
    if failures:
        return False, failures, {}

    assert bwrap_info is not None and bootstrap_evidence is not None
    if bootstrap_evidence.get("schema") != BOOTSTRAP_PROTOCOL:
        failures.append("bad_bootstrap_schema")

    exp_groups = [] if expected_groups is None else sorted(expected_groups)
    for fld, exp_val in (("uid", expected_uid), ("euid", expected_uid), ("gid", expected_gid), ("egid", expected_gid)):
        got = bootstrap_evidence.get(fld)
        if not isinstance(got, int) or isinstance(got, bool) or got != exp_val:
            failures.append(f"credential_mismatch:{fld}={got!r}!={exp_val}")
    got_groups = bootstrap_evidence.get("groups")
    if not isinstance(got_groups, list) or got_groups != exp_groups:
        failures.append(f"credential_mismatch:groups={got_groups!r}!={exp_groups!r}")

    child_ns = bootstrap_evidence.get("namespaces")
    if not isinstance(child_ns, dict):
        failures.append("missing_child_namespaces")
        child_ns = {}

    ns_diff: dict[str, bool] = {}
    parsed_child_inos: dict[str, int] = {}
    for ns in ("user", "pid", "net", "ipc", "uts", "mnt"):
        h_ino = parse_ns_inode(ns, host_namespaces.get(ns))
        c_ino = parse_ns_inode(ns, child_ns.get(ns))
        if c_ino is not None:
            parsed_child_inos[ns] = c_ino
        different = bool(h_ino is not None and c_ino is not None and h_ino != c_ino)
        ns_diff[ns] = different
        if c_ino is None:
            failures.append(f"invalid_child_namespace_format:{ns}")
        elif h_ino is None:
            failures.append(f"invalid_host_namespace_format:{ns}")
        elif not different:
            failures.append(f"namespace_not_isolated:{ns}")

    if not isinstance(bwrap_info.get("child-pid"), int) or isinstance(bwrap_info.get("child-pid"), bool) or bwrap_info["child-pid"] <= 0:
        failures.append("invalid_bwrap_child_pid")

    required_info_ns = {"mnt": "mnt-namespace", "net": "net-namespace", "pid": "pid-namespace", "ipc": "ipc-namespace", "uts": "uts-namespace"}
    bwrap_verified_ns: list[str] = []
    for ns, info_key in required_info_ns.items():
        val = bwrap_info.get(info_key)
        if not isinstance(val, int) or isinstance(val, bool):
            failures.append(f"missing_bwrap_info:{info_key}")
            continue
        c_ino = parsed_child_inos.get(ns)
        if c_ino is None or int(val) != c_ino:
            failures.append(f"namespace_info_mismatch:{ns}")
        else:
            bwrap_verified_ns.append(ns)
    if "user-namespace" in bwrap_info:
        uval = bwrap_info.get("user-namespace")
        if not isinstance(uval, int) or isinstance(uval, bool):
            failures.append("invalid_bwrap_info:user-namespace")
        elif parsed_child_inos.get("user") != int(uval):
            failures.append("namespace_info_mismatch:user")
        else:
            bwrap_verified_ns.append("user")

    child_pid = bootstrap_evidence.get("pid")
    if not isinstance(child_pid, int) or isinstance(child_pid, bool) or child_pid not in (1, 2):
        failures.append(f"unexpected_inner_pid:{child_pid}")

    status = bootstrap_evidence.get("status")
    if not isinstance(status, dict):
        failures.append("missing_status")
        status = {}
    for cap_field in ("CapEff", "CapPrm", "CapInh", "CapAmb"):
        if status.get(cap_field) != "0000000000000000":
            failures.append(f"nonzero_capability:{cap_field}={status.get(cap_field)}")

    net = bootstrap_evidence.get("network")
    if not isinstance(net, dict):
        failures.append("missing_network_info")
    else:
        if net.get("interfaces") != ["lo"]:
            failures.append(f"unexpected_net_interfaces:{net.get('interfaces')}")
        rc_val = net.get("route_count")
        if not isinstance(rc_val, int) or isinstance(rc_val, bool) or rc_val != 0:
            failures.append(f"unexpected_net_routes:{rc_val!r}")

    mounts = bootstrap_evidence.get("mounts")
    mount_by_mp: dict[str, dict[str, Any]] = {}
    if isinstance(mounts, list):
        for m in mounts:
            if isinstance(m, dict) and isinstance(m.get("mount_point"), str):
                mount_by_mp[m["mount_point"]] = m
    else:
        failures.append("missing_mounts")

    ro_mounts_observed: dict[str, list[str]] = {}
    for ro_mp in REQUIRED_RO_MOUNTS:
        m = mount_by_mp.get(ro_mp)
        if m is None:
            failures.append(f"missing_ro_mount:{ro_mp}")
        else:
            opts = list(m.get("mount_options") or [])
            ro_mounts_observed[ro_mp] = opts
            if "ro" not in opts:
                failures.append(f"mount_not_ro:{ro_mp}")

    tmp_m = mount_by_mp.get("/tmp")
    tmpfs_super_opts: list[str] = []
    if tmp_m is None or tmp_m.get("fs_type") != "tmpfs":
        failures.append("tmp_not_tmpfs")
    else:
        expected_kb = f"size={expected_tmpfs_size // 1024}k"
        tmpfs_super_opts = list(tmp_m.get("super_options") or [])
        if expected_kb not in tmpfs_super_opts:
            failures.append(f"tmp_missing_size_cap:{expected_kb}")

    for forbidden_mp in ("/sys", "/sys/fs/cgroup", "/home", "/opt", "/root"):
        if forbidden_mp in mount_by_mp:
            failures.append(f"forbidden_mount:{forbidden_mp}")

    ro_probes = bootstrap_evidence.get("ro_probes")
    ro_probe_errnos: dict[str, str | None] = {}
    if not isinstance(ro_probes, dict):
        failures.append("missing_ro_probes")
    else:
        for k in REQUIRED_RO_PROBES:
            res = ro_probes.get(k)
            if not isinstance(res, dict):
                failures.append(f"missing_ro_probe:{k}")
                ro_probe_errnos[k] = None
            else:
                ename = res.get("errno_name")
                ro_probe_errnos[k] = str(ename) if ename is not None else None
                allowed_errnos = ("EROFS",) if k.endswith("_create") else ("EROFS", "EACCES")
                if res.get("refused") is not True or ename not in allowed_errnos:
                    failures.append(f"ro_probe_unexpected_errno:{k}={ename}")

    if bootstrap_evidence.get("tmp_writable") is not True:
        failures.append("tmp_not_writable")

    presence = bootstrap_evidence.get("path_presence")
    if not isinstance(presence, dict):
        failures.append("missing_path_presence")
    else:
        for req_p in REQUIRED_ABSENT_PATHS:
            if req_p not in presence:
                failures.append(f"missing_path_presence_key:{req_p}")
            elif presence[req_p] is not False:
                failures.append(f"forbidden_path_visible:{req_p}")

    if bootstrap_evidence.get("stdin_devnull") is not True:
        failures.append("stdin_not_devnull")
    env_got = bootstrap_evidence.get("environ")
    if env_got != expected_env:
        failures.append("unexpected_sandbox_environ")

    ctrl_fd = bootstrap_evidence.get("control_fd")
    gate_fd = bootstrap_evidence.get("gate_fd")
    open_fds = bootstrap_evidence.get("open_fds")
    if not isinstance(ctrl_fd, int) or isinstance(ctrl_fd, bool) or ctrl_fd < 3:
        failures.append("invalid_control_fd")
    elif expected_ctrl_fd is not None and ctrl_fd != expected_ctrl_fd:
        failures.append(f"control_fd_mismatch:{ctrl_fd}!={expected_ctrl_fd}")
    if not isinstance(gate_fd, int) or isinstance(gate_fd, bool) or gate_fd < 3 or gate_fd == ctrl_fd:
        failures.append("invalid_gate_fd")
    elif expected_gate_fd is not None and gate_fd != expected_gate_fd:
        failures.append(f"gate_fd_mismatch:{gate_fd}!={expected_gate_fd}")
    if not isinstance(open_fds, list) or not open_fds or not all(isinstance(fd, int) and not isinstance(fd, bool) for fd in open_fds):
        failures.append("invalid_open_fds")
    else:
        required_base = {0, 1, 2}
        if isinstance(ctrl_fd, int) and not isinstance(ctrl_fd, bool) and ctrl_fd >= 3:
            required_base.add(ctrl_fd)
        if isinstance(gate_fd, int) and not isinstance(gate_fd, bool) and gate_fd >= 3:
            required_base.add(gate_fd)
        missing_fds = sorted(required_base - set(open_fds))
        if missing_fds:
            failures.append(f"missing_required_open_fds:{missing_fds}")
        extra_fds = [fd for fd in open_fds if fd not in required_base]
        if len(extra_fds) > 1:
            failures.append(f"unexpected_open_fds:{open_fds}")

    summary = {
        "bwrap_child_pid": bwrap_info.get("child-pid"),
        "bwrap_verified_namespaces": sorted(bwrap_verified_ns),
        "host_compared_namespaces": ns_diff,
        "inner_pid": child_pid,
        "ro_mounts_observed": ro_mounts_observed,
        "ro_probe_errnos": ro_probe_errnos,
        "tmpfs_super_options": tmpfs_super_opts,
        "absent_paths_checked": len(REQUIRED_ABSENT_PATHS),
        "env_keys": sorted(env_got.keys()) if isinstance(env_got, dict) else [],
        "open_fds": open_fds,
    }
    return len(failures) == 0, failures, summary


def capture_repo_state(repo: Path, *, timeout: float, clock: Callable[[], float] = time.monotonic) -> dict[str, Any]:
    """Capture HEAD, branch, and porcelain status digest via hardened git_ops."""
    if timeout <= 0.1:
        raise CompatibilityError("budget_exhausted", "insufficient wall budget for Git state check")
    dl = clock() + timeout

    def _rem() -> float:
        r = dl - clock()
        if r <= 0.05:
            raise CompatibilityError("budget_exhausted", "Git state check exceeded wall budget")
        return r

    try:
        head = git_head(repo, timeout=_rem())
        branch = git_branch_name(repo, timeout=_rem())
        status_lines = git_status_porcelain(repo, timeout=_rem())
    except Refused as exc:
        raise CompatibilityError("git_state_failed", str(exc)) from exc
    status_blob = "\x00".join(status_lines).encode("utf-8", "surrogateescape")
    return {"head": head, "branch": branch, "status_sha256": sha256_bytes(status_blob)}


def make_compat_scratch(repo: Path | None, scratch_root: Path | None) -> TempDir:
    """Create a mode-0700 dir_fd-anchored scratch directory for one compat check."""
    anchor_repo = repo if repo is not None else Path("/dev/null")
    if scratch_root is None:
        return make_temp_dir(anchor_repo)
    real_root = os.path.realpath(str(scratch_root))
    parent_fd = os.open(real_root, DIR_OPEN_FLAGS)
    fd: int | None = None
    leaf: str | None = None
    try:
        pinfo = os.fstat(parent_fd)
        if pinfo.st_uid != os.getuid() or stat.S_IMODE(pinfo.st_mode) != 0o700:
            raise Refused("compatibility scratch_root must be owned by current user with mode 0700")
        for _ in range(16):
            name = f"compat-{secrets.token_hex(4)}"
            try:
                os.mkdir(name, 0o700, dir_fd=parent_fd)
                leaf = name
                break
            except FileExistsError:
                continue
        if leaf is None:
            raise Refused("could not allocate unique compatibility scratch directory")
        fd = os.open(leaf, DIR_OPEN_FLAGS, dir_fd=parent_fd)
        full_path = os.path.join(real_root, leaf)
        if not os.path.samestat(os.fstat(fd), os.lstat(full_path)):
            raise Refused("compatibility scratch path changed during creation")
        return TempDir(full_path, fd, parent_fd)
    except Exception:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            os.close(parent_fd)
        except OSError:
            pass
        raise


def stage_probe_bytes(scratch_dir: Path, probe_bytes: bytes) -> Path:
    """Write already-verified probe bytes into private scratch with O_CREAT|O_EXCL|O_NOFOLLOW 0400."""
    staged = scratch_dir / "probe_check.py"
    pfd = os.open(str(staged), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o400)
    try:
        view = memoryview(probe_bytes)
        written = 0
        while written < len(probe_bytes):
            n = os.write(pfd, view[written:])
            if n <= 0:
                raise OSError("short write staging probe")
            written += n
    finally:
        os.close(pfd)
    return staged
