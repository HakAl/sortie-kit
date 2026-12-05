"""Hardened host Git queries with repo-local hook, fsmonitor, diff, and filter execution disabled."""
from __future__ import annotations

import os
from pathlib import Path
import re
import shutil
import time

from .models import Refused
from .runner import run_command

COMMIT_RE = re.compile(r"[0-9a-f]{40}\Z")
MAX_DIFF_BYTES = 8 * 1024 * 1024

SAFE_GIT_PAIRS: tuple[tuple[str, str], ...] = (
    ("core.fsmonitor", "false"),
    ("core.hooksPath", "/dev/null"),
    ("diff.external", ""),
    ("core.autocrlf", "false"),
    ("log.showSignature", "false"),
    ("advice.graftFileDeprecated", "false"),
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
    if res.exit_code != 0:
        err = res.stderr.decode("utf-8", "replace").strip()[:200]
        raise Refused(f"git {args[0]} exited {res.exit_code}: {err}")
    if res.stdout_truncated and not allow_truncated:
        raise Refused(f"git {args[0]} output exceeded {max_bytes} byte bound")
    return res.stdout, res.stdout_truncated


def _filter_disable_pairs(repo: Path) -> tuple[tuple[str, str], ...]:
    """Scan filter.<name>.* keys with -z and neutralize via GIT_CONFIG_KEY/VALUE (safe for '=' in names)."""
    res = run_command(
        ["git", "-C", str(repo), "config", "--includes", "-z", "--name-only", "--get-regexp", r"^filter\."],
        cwd=repo,
        timeout_seconds=10.0,
        env=git_env(),
        max_stdout_bytes=256 * 1024,
    )
    if res.error or res.timed_out:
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


def git_common_dir(repo: Path) -> Path:
    raw, _ = git_run(repo, ["rev-parse", "--path-format=absolute", "--git-common-dir"])
    text = raw.decode("utf-8", "replace").strip()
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


def git_status_porcelain(repo: Path) -> list[str]:
    extra = _filter_disable_pairs(repo)
    raw, _ = git_run(
        repo, ["status", "--porcelain=v1", "-z", "-uall", "--ignore-submodules=dirty"],
        extra_pairs=extra, max_bytes=4 * 1024 * 1024, allow_truncated=False,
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


def git_branch_and_commits(
    repo: Path, base: str, candidate: str, *, timeout: float = 5.0,
) -> tuple[str | None, list[tuple[str, str]] | None]:
    deadline = time.monotonic() + timeout
    branch: str | None = None
    commits: list[tuple[str, str]] | None = None
    if (rem := deadline - time.monotonic()) > 0:
        try:
            raw_b, _ = git_run(repo, ["branch", "--show-current"], timeout=rem)
            branch = raw_b.decode("utf-8", "replace").rstrip("\r\n") or "detached"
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
