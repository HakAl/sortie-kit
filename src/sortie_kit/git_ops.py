"""Hardened host Git queries with repo-local hook, fsmonitor, diff, and filter execution disabled."""
from __future__ import annotations

import os
from pathlib import Path
import re
import shutil
import time
from typing import Any

from .models import Refused
from .runner import run_command

COMMIT_RE = re.compile(r"[0-9a-f]{40}\Z")
MAX_DIFF_BYTES = 8 * 1024 * 1024

SAFE_GIT_PAIRS: tuple[tuple[str, str], ...] = (
    ("core.fsmonitor", "false"),
    ("core.hooksPath", "/dev/null"),
    ("diff.external", ""),
    ("diff.relative", "false"),
    ("core.autocrlf", "false"),
    ("log.showSignature", "false"),
    ("advice.graftFileDeprecated", "false"),
    ("submodule.recurse", "false"),
)


def git_env(extra_pairs: tuple[tuple[str, str], ...] = ()) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    pairs = SAFE_GIT_PAIRS + extra_pairs
    env.update(
        GIT_TERMINAL_PROMPT="0", GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="", GIT_NO_REPLACE_OBJECTS="1",
        GIT_GRAFT_FILE="/dev/null", GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_COUNT=str(len(pairs)),
    )
    for idx, (key, val) in enumerate(pairs):
        env[f"GIT_CONFIG_KEY_{idx}"] = key
        env[f"GIT_CONFIG_VALUE_{idx}"] = val
    return env


def git_run(
    repo: Path, args: list[str], *, extra_pairs: tuple[tuple[str, str], ...] = (),
    timeout: float = 30.0, max_bytes: int = 1 * 1024 * 1024, allow_truncated: bool = False,
) -> tuple[bytes, bool]:
    res = run_command(
        ["git", "-C", str(repo), *args], cwd=repo, timeout_seconds=timeout,
        env=git_env(extra_pairs), max_stdout_bytes=max_bytes, max_stderr_bytes=64 * 1024,
    )
    if res.error:
        raise Refused(f"git {args[0]} failed: {res.error}")
    if res.timed_out:
        raise Refused(f"git {args[0]} timed out")
    if not res.cleanup_confirmed:
        raise Refused(f"git {args[0]} process cleanup not confirmed")
    if not res.pipe_drained:
        raise Refused(f"git {args[0]} output pipe not drained")
    if res.exit_code != 0:
        err = res.stderr.decode("utf-8", "replace").strip()[:200]
        raise Refused(f"git {args[0]} exited {res.exit_code}: {err}")
    if res.stdout_truncated and not allow_truncated:
        raise Refused(f"git {args[0]} output exceeded {max_bytes} byte bound")
    return res.stdout, res.stdout_truncated


def _filter_disable_pairs(repo: Path, *, timeout: float = 10.0) -> tuple[tuple[str, str], ...]:
    """Scan filter.<name>.* keys with -z and neutralize via GIT_CONFIG_KEY/VALUE (safe for '=' in names)."""
    if timeout <= 0:
        raise Refused("failed to inspect repository git filter configuration")
    res = run_command(
        ["git", "-C", str(repo), "config", "--includes", "-z", "--name-only", "--get-regexp", r"^filter\."],
        cwd=repo,
        timeout_seconds=min(10.0, timeout),
        env=git_env(),
        max_stdout_bytes=256 * 1024,
    )
    if res.error or res.timed_out or not res.cleanup_confirmed or not res.pipe_drained:
        raise Refused("failed to inspect repository git filter configuration")
    if res.exit_code not in (0, 1):
        raise Refused(f"git config filter scan exited {res.exit_code}")
    if res.stdout_truncated:
        raise Refused("repository git filter configuration exceeded scan bound")
    names: set[str] = set()
    for item in res.stdout.split(b"\x00"):
        if not item:
            continue
        key = item.split(b"\n", 1)[0].decode("utf-8", "surrogateescape")
        parts = key.split(".")
        if len(parts) >= 3 and parts[0].lower() == "filter":
            names.add(".".join(parts[1:-1]))
    pairs: list[tuple[str, str]] = []
    for name in sorted(names):
        pairs.extend([
            (f"filter.{name}.clean", ""),
            (f"filter.{name}.smudge", ""),
            (f"filter.{name}.process", ""),
            (f"filter.{name}.required", "false"),
        ])
    return tuple(pairs)


def git_head(repo: Path, *, timeout: float = 30.0) -> str:
    raw, _ = git_run(repo, ["rev-parse", "--verify", "HEAD"], timeout=timeout)
    sha = raw.decode("ascii", "replace").strip()
    if not COMMIT_RE.fullmatch(sha):
        raise Refused(f"repository HEAD is not a 40-char commit SHA: {sha!r}")
    return sha


def git_branch_name(repo: Path, *, timeout: float = 10.0) -> str:
    """Return the current branch name, or empty string when HEAD is detached."""
    raw, _ = git_run(repo, ["branch", "--show-current"], timeout=timeout)
    try:
        return raw.decode("utf-8").rstrip("\r\n")
    except UnicodeDecodeError as exc:
        raise Refused("current branch name is not valid UTF-8") from exc


def git_toplevel(repo: Path, *, timeout: float = 10.0) -> Path:
    """Return the canonical Git working-tree root directory for repo."""
    raw, _ = git_run(repo, ["rev-parse", "--show-toplevel"], timeout=timeout)
    text = raw.removesuffix(b"\n").decode("utf-8", "surrogateescape")
    if not text:
        raise Refused("could not determine git repository root")
    return Path(text)


def _is_clean_committed_obstruction(
    repo: Path, rel: str, *, deadline: float, extra_pairs: tuple[tuple[str, str], ...],
) -> bool:
    """Return True iff rel is literally tracked at HEAD with zero uncommitted, untracked, or ignored entries under it."""
    rem1 = deadline - time.monotonic()
    if rem1 <= 0:
        raise Refused("restore commit timed out")
    raw_tree, _ = git_run(
        repo, ["--literal-pathspecs", "ls-tree", "-r", "-z", "--name-only", "HEAD", "--", rel],
        extra_pairs=extra_pairs, timeout=min(10.0, rem1),
    )
    if not raw_tree:
        return False
    tree_paths = [p.decode("utf-8", "surrogateescape") for p in raw_tree.split(b"\x00") if p]
    if not tree_paths or not any(tp == rel or tp.startswith(rel + "/") for tp in tree_paths):
        return False
    rem2 = deadline - time.monotonic()
    if rem2 <= 0:
        raise Refused("restore commit timed out")
    raw_st, _ = git_run(
        repo,
        ["--literal-pathspecs", "status", "--porcelain=v1", "-uall", "--ignored", "--ignore-submodules=dirty", "-z", "--", rel],
        extra_pairs=extra_pairs, timeout=min(10.0, rem2),
    )
    return raw_st == b""


def _check_restore_collisions(
    repo: Path, target_commit: str, *, deadline: float, extra_pairs: tuple[tuple[str, str], ...],
) -> None:
    """Refuse if any path restored from target_commit collides with an untracked/ignored file on disk."""
    rem = deadline - time.monotonic()
    if rem <= 0:
        raise Refused("restore commit timed out")
    root = git_toplevel(repo, timeout=min(10.0, rem))
    rem = deadline - time.monotonic()
    if rem <= 0:
        raise Refused("restore commit timed out")
    raw, _ = git_run(repo, ["diff", "--no-renames", "--diff-filter=A", "--name-only", "-z", "HEAD", target_commit], timeout=rem)
    if not raw:
        return
    clean_cache: set[str] = set()
    for item in raw.split(b"\x00"):
        if not item:
            continue
        if deadline - time.monotonic() <= 0:
            raise Refused("restore commit timed out")
        rel = item.decode("utf-8", "surrogateescape")
        parts = rel.split("/")
        cur = root
        for idx, part in enumerate(parts):
            cur = cur / part
            if os.path.lexists(cur):
                if idx == len(parts) - 1 or not os.path.isdir(cur) or os.path.islink(cur):
                    sub_rel = "/".join(parts[: idx + 1])
                    if sub_rel in clean_cache:
                        continue
                    if _is_clean_committed_obstruction(repo, sub_rel, deadline=deadline, extra_pairs=extra_pairs):
                        clean_cache.add(sub_rel)
                        continue
                    raise Refused("refusing to restore commit: untracked or ignored path collides with restored tree")


def git_restore_commit(
    repo: Path, commit: str, *, expected_branch: str, expected_head: str | None = None, timeout: float = 30.0,
) -> str:
    """Safely restore HEAD and tracked files to commit without touching untracked files or submodules."""
    if not COMMIT_RE.fullmatch(commit):
        raise Refused("restore requires a full 40-char commit SHA")
    if float(timeout) <= 0:
        raise Refused("restore commit timed out")
    deadline = time.monotonic() + float(timeout)

    def _rem() -> float:
        r = deadline - time.monotonic()
        if r <= 0:
            raise Refused("restore commit timed out")
        return r

    cur_branch = git_branch_name(repo, timeout=min(10.0, _rem()))
    if cur_branch != expected_branch:
        was = expected_branch or "detached HEAD"
        now = cur_branch or "detached HEAD"
        raise Refused(f"refusing to restore commit: branch changed from {was!r} to {now!r}")
    if expected_head is not None:
        cur_head = git_head(repo, timeout=min(10.0, _rem()))
        if cur_head != expected_head:
            raise Refused(f"refusing to restore commit: HEAD moved from {expected_head[:12]} to {cur_head[:12]}")
    status_lines = git_status_porcelain(repo, timeout=min(10.0, _rem()))
    if any(not line.startswith("?? ") for line in status_lines):
        raise Refused("refusing to restore commit: working tree or index has uncommitted tracked or staged changes")
    extra = _filter_disable_pairs(repo, timeout=min(10.0, _rem()))
    _check_restore_collisions(repo, commit, deadline=deadline, extra_pairs=extra)
    git_run(repo, ["reset", "--hard", commit], extra_pairs=extra, timeout=_rem())
    head_after = git_head(repo, timeout=min(10.0, _rem()))
    if head_after != commit:
        raise Refused(f"restore did not land on expected commit {commit[:12]} (HEAD is {head_after[:12]})")
    return head_after


def git_resolve_commit(repo: Path, ref: str, *, timeout: float = 30.0) -> str:
    """Resolve a user-supplied Git ref to a canonical 40-char commit SHA."""
    if not isinstance(ref, str) or not ref or ref.startswith("-") or any(c.isspace() or ord(c) < 32 for c in ref):
        raise Refused(f"invalid commit reference for --review-existing: {ref!r}")
    try:
        raw, _ = git_run(repo, ["rev-parse", "--verify", f"{ref}^{{commit}}"], timeout=timeout)
    except Refused as exc:
        raise Refused(f"could not resolve --review-existing base {ref!r}: {exc}") from exc
    sha = raw.decode("ascii", "replace").strip()
    if not COMMIT_RE.fullmatch(sha):
        raise Refused(f"could not resolve --review-existing base {ref!r} to a 40-char SHA")
    return sha


def git_is_ancestor(repo: Path, ancestor: str, descendant: str, *, timeout: float = 30.0) -> bool:
    """Return True if ancestor is an ancestor commit of descendant."""
    if not COMMIT_RE.fullmatch(ancestor) or not COMMIT_RE.fullmatch(descendant):
        raise Refused("ancestry check requires full 40-char commit SHAs")
    res = run_command(
        ["git", "-C", str(repo), "merge-base", "--is-ancestor", ancestor, descendant],
        cwd=repo, timeout_seconds=timeout, env=git_env(), max_stdout_bytes=64 * 1024, max_stderr_bytes=64 * 1024,
    )
    if res.error:
        raise Refused(f"git merge-base failed: {res.error}")
    if res.timed_out:
        raise Refused("git merge-base timed out")
    if res.exit_code == 0:
        return True
    if res.exit_code == 1:
        return False
    err = res.stderr.decode("utf-8", "replace").strip()[:200]
    raise Refused(f"git merge-base exited {res.exit_code}: {err}")


def git_common_dir(repo: Path) -> Path:
    raw, _ = git_run(repo, ["rev-parse", "--path-format=absolute", "--git-common-dir"])
    text = raw.removesuffix(b"\n").decode("utf-8", "surrogateescape")
    if not text:
        raise Refused("could not determine git common directory")
    return Path(text)


def _quote_arrow(path: str) -> str:
    if " " in path or path.startswith('"'):
        return '"' + path.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return path


def _parse_porcelain_z(raw: bytes) -> list[str]:
    if not raw:
        return []
    parts = raw.decode("utf-8", "surrogateescape").split("\x00")
    out: list[str] = []
    i = 0
    n = len(parts)
    while i < n:
        entry = parts[i]
        i += 1
        if not entry:
            continue
        if len(entry) >= 3 and entry[2] == " " and (entry[0] in ("R", "C") or entry[1] in ("R", "C")):
            xy, new_path = entry[:2], entry[3:]
            if i < n and parts[i]:
                orig_path = parts[i]
                i += 1
                out.append(f"{xy} {_quote_arrow(orig_path)} -> {_quote_arrow(new_path)}")
                continue
        out.append(entry)
    return out


def git_status_porcelain(repo: Path, *, timeout: float = 30.0) -> list[str]:
    extra = _filter_disable_pairs(repo, timeout=min(10.0, timeout))
    raw, _ = git_run(
        repo, ["status", "--porcelain=v1", "-z", "-uall", "--ignore-submodules=dirty"],
        extra_pairs=extra, timeout=timeout, max_bytes=4 * 1024 * 1024, allow_truncated=False,
    )
    return _parse_porcelain_z(raw)


def git_diff_patch(repo: Path, base: str, candidate: str, *, timeout: float = 60.0) -> bytes:
    if not COMMIT_RE.fullmatch(base) or not COMMIT_RE.fullmatch(candidate):
        raise Refused("diff requires full 40-char commit SHAs")
    data, trunc = git_run(
        repo, ["diff", "--no-ext-diff", "--no-textconv", "--binary", base, candidate],
        timeout=timeout, max_bytes=MAX_DIFF_BYTES, allow_truncated=True,
    )
    return data + b"\n# [diff truncated by sortie-kit]\n" if trunc else data


def git_diff_numstat(repo: Path, base: str, candidate: str) -> dict[str, int]:
    raw, _ = git_run(
        repo, ["diff", "--no-ext-diff", "--no-textconv", "--numstat", base, candidate],
        max_bytes=4 * 1024 * 1024, allow_truncated=True,
    )
    added = deleted = files = 0
    for line in raw.decode("utf-8", "replace").splitlines():
        parts = line.split("\t", 2)
        if len(parts) < 3:
            continue
        files += 1
        if parts[0].isdigit():
            added += int(parts[0])
        if parts[1].isdigit():
            deleted += int(parts[1])
    return {"files_touched": files, "lines_added": added, "lines_deleted": deleted}


def git_diff_name_status(repo: Path, base: str, candidate: str, *, timeout: float = 30.0) -> list[tuple[str, str]]:
    """Return [(status, path), ...] for base..candidate with rename detection disabled."""
    if not COMMIT_RE.fullmatch(base) or not COMMIT_RE.fullmatch(candidate):
        raise Refused("diff name-status requires full 40-char commit SHAs")
    raw, _ = git_run(
        repo, ["diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--name-status", "-z", base, candidate],
        timeout=timeout, max_bytes=4 * 1024 * 1024, allow_truncated=False,
    )
    if not raw:
        return []
    if not raw.endswith(b"\x00"):
        raise Refused("malformed git diff --name-status -z output")
    parts = raw.removesuffix(b"\x00").split(b"\x00")
    if len(parts) % 2 != 0:
        raise Refused("malformed git diff --name-status -z output")
    return [
        (parts[i].decode("ascii", "replace"), parts[i + 1].decode("utf-8", "surrogateescape"))
        for i in range(0, len(parts), 2)
    ]


def git_diff_gate_raw(
    repo: Path,
    base: str,
    candidate: str,
    *,
    max_patch_bytes: int,
    include_patch: bool = True,
    timeout: float = 30.0,
) -> dict[str, Any]:
    """Run hardened base..candidate diffs for review gating under one shared timeout."""
    if not COMMIT_RE.fullmatch(base) or not COMMIT_RE.fullmatch(candidate):
        raise Refused("review gate diff requires full 40-char commit SHAs")
    if isinstance(max_patch_bytes, bool) or not isinstance(max_patch_bytes, int) or max_patch_bytes < 0 or max_patch_bytes > MAX_DIFF_BYTES:
        raise Refused(f"invalid max_patch_bytes: {max_patch_bytes!r}")
    deadline = time.monotonic() + float(timeout)
    common = ["diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--ignore-submodules=none"]

    def _rem() -> float:
        r = deadline - time.monotonic()
        if r <= 0:
            raise Refused("review gate git inspection timed out")
        return r

    numstat_raw, _ = git_run(
        repo, [*common, "--numstat", "-z", base, candidate],
        timeout=_rem(), max_bytes=4 * 1024 * 1024, allow_truncated=False,
    )
    raw_meta, _ = git_run(
        repo, [*common, "--raw", "-z", "--no-abbrev", base, candidate],
        timeout=_rem(), max_bytes=4 * 1024 * 1024, allow_truncated=False,
    )
    out: dict[str, Any] = {"numstat_raw": numstat_raw, "raw_meta": raw_meta}
    if include_patch:
        patch_data, patch_trunc = git_run(
            repo,
            [*common, "--unified=3", "--inter-hunk-context=0", "--no-color", "--src-prefix=a/", "--dst-prefix=b/", "--binary", base, candidate],
            timeout=_rem(), max_bytes=max(1, max_patch_bytes), allow_truncated=True,
        )
        out["patch_bytes"] = len(patch_data)
        out["patch_truncated"] = patch_trunc
        out["patch_has_nul"] = b"\x00" in patch_data
        out["patch_data"] = patch_data
    return out


def git_ls_files_index(
    repo: Path, *, timeout: float = 15.0, max_bytes: int = 8 * 1024 * 1024,
) -> list[tuple[str, str, str, int, str]]:
    """Return [(tag, mode, oid, stage, path), ...] from bounded git ls-files --stage -v -z."""
    raw, _ = git_run(
        repo, ["ls-files", "--stage", "-v", "-z"],
        timeout=timeout, max_bytes=max_bytes, allow_truncated=False,
    )
    if not raw:
        return []
    if not raw.endswith(b"\x00"):
        raise Refused("malformed git ls-files --stage -v -z output")
    out: list[tuple[str, str, str, int, str]] = []
    for entry in raw.removesuffix(b"\x00").split(b"\x00"):
        if not entry:
            continue
        meta, sep, path_b = entry.partition(b"\t")
        fields = meta.decode("ascii", "replace").split() if sep else []
        if len(fields) != 4 or len(fields[0]) != 1 or not COMMIT_RE.fullmatch(fields[2]) or fields[3] not in ("0", "1", "2", "3"):
            raise Refused("malformed git ls-files --stage -v -z entry")
        out.append((fields[0], fields[1], fields[2], int(fields[3]), path_b.decode("utf-8", "surrogateescape")))
    return out


def git_read_blob(repo: Path, oid: str, *, timeout: float = 15.0, max_bytes: int = 8 * 1024 * 1024) -> bytes:
    """Read exact raw bytes of a committed Git blob object within max_bytes."""
    if not COMMIT_RE.fullmatch(oid):
        raise Refused("git_read_blob requires a full 40-char object SHA")
    raw, _ = git_run(
        repo, ["cat-file", "blob", oid],
        timeout=timeout, max_bytes=max_bytes, allow_truncated=False,
    )
    return raw


def git_branch_and_commits(
    repo: Path, base: str, candidate: str, *, timeout: float = 5.0,
) -> tuple[str | None, list[tuple[str, str]] | None]:
    deadline = time.monotonic() + timeout
    branch: str | None = None
    commits: list[tuple[str, str]] | None = None
    if (rem := deadline - time.monotonic()) > 0:
        try:
            branch = git_branch_name(repo, timeout=rem) or "detached"
        except Refused:
            pass
    if (rem := deadline - time.monotonic()) > 0 and COMMIT_RE.fullmatch(base) and COMMIT_RE.fullmatch(candidate):
        try:
            raw_c, _ = git_run(repo, ["log", "--reverse", "--format=%H%x1f%s", "-z", f"{base}..{candidate}"], timeout=rem)
            parsed = [r.decode("utf-8", "replace").partition("\x1f") for r in (raw_c.removesuffix(b"\x00").split(b"\x00") if raw_c else [])]
            if (not raw_c or raw_c.endswith(b"\x00")) and all(sep and COMMIT_RE.fullmatch(sha) for sha, sep, _ in parsed):
                commits = [(sha, subj) for sha, _, subj in parsed]
        except Refused:
            pass
    return branch, commits


THROWAWAY_CONFIG = b"[core]\n\thooksPath = /dev/null\n[user]\n\tname = sortie-review\n\temail = sortie@localhost\n[commit]\n\tgpgsign = false\n[tag]\n\tgpgSign = false\n"


def init_throwaway_repos(root: Path, *, timeout: float = 5.0) -> bool:
    deadline, repos_dir = time.monotonic() + timeout, root / "repos"
    try:
        repos_dir.mkdir(mode=0o700)
        for name in ("r1", "r2", "r3"):
            if (rem := deadline - time.monotonic()) <= 0:
                raise Refused("throwaway repo budget exhausted")
            rdir = repos_dir / name
            rdir.mkdir(mode=0o700)
            git_run(rdir, ["init", "-q", "--template=", "-b", "main"], timeout=rem)
            with os.fdopen(os.open(rdir / ".git" / "config", os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW), "ab") as fh:
                fh.write(THROWAWAY_CONFIG)
        return True
    except (Refused, OSError):
        shutil.rmtree(repos_dir, ignore_errors=True)
        return False
