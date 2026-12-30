"""Git backend protocol, real Git adapter, and loop builder/root helpers."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Protocol

from . import export, git_ops, mask, temp_dir, usage
from .models import Refused


class GitOps(Protocol):
    def head(self, repo: Path, *, timeout: float = 30.0) -> str: ...
    def resolve_commit(self, repo: Path, ref: str, *, timeout: float = 30.0) -> str: ...
    def is_ancestor(self, repo: Path, ancestor: str, descendant: str, *, timeout: float = 30.0) -> bool: ...
    def check_export_bounds(self, repo: Path, commit: str, *, timeout: float = 15.0, label: str = "baseline commit") -> tuple[int, int]: ...
    def list_tree(self, repo: Path, commit: str, *, timeout: float = 15.0, label: str = "commit") -> list[tuple[str, str, int | None, tuple[str, ...]]]: ...
    def ls_files_index(self, repo: Path, *, timeout: float = 15.0) -> list[tuple[str, str, str, int, str]]: ...
    def read_blob(self, repo: Path, oid: str, *, timeout: float = 15.0, max_bytes: int = 8 * 1024 * 1024) -> bytes: ...
    def common_dir(self, repo: Path) -> Path: ...
    def toplevel(self, repo: Path, *, timeout: float = 10.0) -> Path: ...
    def status(self, repo: Path, *, timeout: float = 30.0) -> list[str]: ...
    def diff_numstat(self, repo: Path, base: str, candidate: str) -> dict[str, int]: ...
    def diff_name_status(self, repo: Path, base: str, candidate: str, *, timeout: float = 30.0) -> list[tuple[str, str]]: ...
    def diff_gate_raw(self, repo: Path, base: str, candidate: str, *, max_patch_bytes: int, include_patch: bool = True, timeout: float = 30.0) -> dict[str, Any]: ...
    def branch_and_commits(self, repo: Path, base: str, candidate: str, *, timeout: float = 5.0) -> tuple[str | None, list[tuple[str, str]] | None]: ...
    def branch_name(self, repo: Path, *, timeout: float = 10.0) -> str: ...
    def restore_commit(self, repo: Path, commit: str, *, expected_branch: str, expected_head: str | None = None, timeout: float = 30.0) -> str: ...
    def init_throwaway_repos(self, handle: Any, *, timeout: float = 5.0) -> bool: ...
    def make_temp(self, repo: Path) -> Any: ...
    def stage_review(self, handle: Any, **kwargs: Any) -> dict[str, Any]: ...
    def export_candidate(self, handle: Any, *, repo: Path, commit: str, seconds: float = 60.0) -> dict[str, Any]: ...


class RealGitOps:
    def head(self, repo: Path, *, timeout: float = 30.0) -> str: return export.git_head(repo, timeout=timeout)
    def resolve_commit(self, repo: Path, ref: str, *, timeout: float = 30.0) -> str: return git_ops.git_resolve_commit(repo, ref, timeout=timeout)
    def is_ancestor(self, repo: Path, ancestor: str, descendant: str, *, timeout: float = 30.0) -> bool: return git_ops.git_is_ancestor(repo, ancestor, descendant, timeout=timeout)
    def check_export_bounds(self, repo: Path, commit: str, *, timeout: float = 15.0, label: str = "baseline commit") -> tuple[int, int]: return export.check_export_bounds(repo, commit, timeout=timeout, label=label)
    def list_tree(self, repo: Path, commit: str, *, timeout: float = 15.0, label: str = "commit") -> list[tuple[str, str, int | None, tuple[str, ...]]]: return export.list_commit_tree(repo, commit, timeout=timeout, label=label)
    def ls_files_index(self, repo: Path, *, timeout: float = 15.0) -> list[tuple[str, str, str, int, str]]: return git_ops.git_ls_files_index(repo, timeout=timeout)
    def read_blob(self, repo: Path, oid: str, *, timeout: float = 15.0, max_bytes: int = 8 * 1024 * 1024) -> bytes: return git_ops.git_read_blob(repo, oid, timeout=timeout, max_bytes=max_bytes)
    def common_dir(self, repo: Path) -> Path: return export.git_common_dir(repo)
    def toplevel(self, repo: Path, *, timeout: float = 10.0) -> Path: return git_ops.git_toplevel(repo, timeout=timeout)
    def status(self, repo: Path, *, timeout: float = 30.0) -> list[str]: return export.git_status_porcelain(repo, timeout=timeout)
    def diff_numstat(self, repo: Path, base: str, candidate: str) -> dict[str, int]: return export.git_diff_numstat(repo, base, candidate)
    def diff_name_status(self, repo: Path, base: str, candidate: str, *, timeout: float = 30.0) -> list[tuple[str, str]]: return git_ops.git_diff_name_status(repo, base, candidate, timeout=timeout)
    def diff_gate_raw(self, repo: Path, base: str, candidate: str, *, max_patch_bytes: int, include_patch: bool = True, timeout: float = 30.0) -> dict[str, Any]: return git_ops.git_diff_gate_raw(repo, base, candidate, max_patch_bytes=max_patch_bytes, include_patch=include_patch, timeout=timeout)
    def branch_and_commits(self, repo: Path, base: str, candidate: str, *, timeout: float = 5.0) -> tuple[str | None, list[tuple[str, str]] | None]: return git_ops.git_branch_and_commits(repo, base, candidate, timeout=timeout)
    def branch_name(self, repo: Path, *, timeout: float = 10.0) -> str: return git_ops.git_branch_name(repo, timeout=timeout)
    def restore_commit(self, repo: Path, commit: str, *, expected_branch: str, expected_head: str | None = None, timeout: float = 30.0) -> str: return git_ops.git_restore_commit(repo, commit, expected_branch=expected_branch, expected_head=expected_head, timeout=timeout)
    def init_throwaway_repos(self, handle: Any, *, timeout: float = 5.0) -> bool: return git_ops.init_throwaway_repos(Path(handle.path), timeout=timeout)
    def make_temp(self, repo: Path) -> temp_dir.TempDir: return temp_dir.make_temp_dir(repo)
    def stage_review(self, handle: Any, **kwargs: Any) -> dict[str, Any]: return export.stage_review_copy(handle, **kwargs)
    def export_candidate(self, handle: Any, *, repo: Path, commit: str, seconds: float = 60.0) -> dict[str, Any]:
        handle.unreplaced()
        assert handle.fd is not None
        cand_path = os.path.join(handle.path, "candidate")
        skipped = export.export_commit(repo, commit, "candidate", into_fd=handle.fd, dest_path=cand_path, seconds=seconds)
        if skipped > 0:
            raise Refused(f"refusing incomplete export for repair verification ({skipped} path(s) skipped)")
        os.close(export.mkdir_fd(handle.fd, "tmp", 0o700))
        handle.unreplaced()
        return {"path": handle.path, "candidate_path": cand_path, "tmp_path": os.path.join(handle.path, "tmp"), "skipped": 0}


def readable_builder_tail(output_form: str | None, b_res: Any, b_unwrapped: usage.Unwrapped) -> list[str]:
    if not (b_res.timed_out or b_res.exit_code != 0 or b_res.error):
        return []
    if b_unwrapped.words:
        line = mask.mask_line(b_unwrapped.words, max_len=200)
        if line:
            return [line]
    if b_unwrapped.answer:
        ans = mask.mask_lines(b_unwrapped.answer, max_lines=4, max_line=200, max_total=None)
        if ans:
            return ans
    err_lines = mask.mask_tail(b_res.stderr)
    if output_form is not None:
        err_lines = [line for line in err_lines if not line.startswith("{")]
        return err_lines if any(line != mask.LEFT_OUT for line in err_lines) else []
    if any(line != mask.LEFT_OUT for line in err_lines):
        return err_lines
    out_lines = mask.mask_tail(b_res.stdout)
    if any(line != mask.LEFT_OUT for line in out_lines):
        return out_lines
    return [mask.LEFT_OUT] if (out_lines or err_lines) else []


def builder_stop_reason(
    rnd: int, b_res: Any, head_cur: str, base_head: str, prior_commit: str,
    *, allow_committed_timeout: bool = False,
) -> str | None:
    if not b_res.cleanup_confirmed:
        return "builder_cleanup_failed"
    if b_res.error:
        return "builder_failed"
    if b_res.timed_out:
        if allow_committed_timeout and rnd == 0 and head_cur != base_head:
            return None
        return "builder_timeout"
    if head_cur == base_head:
        return "builder_failed" if b_res.exit_code != 0 else "no_commit"
    if rnd > 0 and head_cur == prior_commit:
        return "builder_failed" if b_res.exit_code != 0 else "no_new_commit"
    return None


def require_repo_root(git: Any, repo: Path, *, timeout: float = 10.0) -> tuple[Path, ...]:
    """Verify repo is the Git working-tree root (when git.toplevel exists) and return forbidden scope roots."""
    roots: list[Path] = []
    if hasattr(git, "toplevel"):
        top = Path(git.toplevel(repo, timeout=timeout))
        try:
            same = os.path.samefile(repo, top)
        except OSError as exc:
            raise Refused(f"cannot verify repository root: {exc}") from exc
        if not same:
            raise Refused(f"repository path must be the Git working-tree root (got {repo}, root is {top})")
        roots.append(top)
    if hasattr(git, "common_dir"):
        roots.append(Path(git.common_dir(repo)))
    return tuple(roots)


def out_dir_in_working_tree(out_path: Path, repo: Path, git_common: Path | None) -> bool:
    """Return True if out_path resolves inside repo's working tree (excluding git_common)."""
    try:
        out_real = Path(os.path.realpath(out_path))
        repo_real = Path(os.path.realpath(repo))
    except OSError:
        return True
    if not out_real.is_relative_to(repo_real):
        return False
    if git_common is not None:
        try:
            if out_real.is_relative_to(Path(os.path.realpath(git_common))):
                return False
        except OSError:
            return True
    return True


def open_run_out_dir(
    out_dir: Path | None, *, repo: Path, git: Any, run_id: str, forbidden_roots: tuple[Path, ...],
) -> tuple[Any, Path, bool]:
    """Open the run OutDir and report (out, out_path, out_in_working_tree)."""
    from .out_dir import OutDir
    if out_dir is not None:
        out = OutDir(out_dir)
        out_path = out_dir if out_dir.is_absolute() else (Path.cwd() / out_dir)
        git_common = forbidden_roots[-1] if hasattr(git, "common_dir") and forbidden_roots else None
        return out, out_path, out_dir_in_working_tree(out_path, repo, git_common)
    common = git.common_dir(repo)
    out_path = common / "sortie" / "runs" / run_id
    return OutDir(out_path, anchor=common), out_path, False


def resolve_round0_commit(
    git: Any, repo: Path, *, head_cur: str, initial_branch: str, timeout: float,
) -> str | None:
    """Return head_cur if round 0 remained on initial_branch (or branch_name is unavailable), else None."""
    if not hasattr(git, "branch_name"):
        return head_cur
    try:
        r0_branch = git.branch_name(repo, timeout=timeout)
    except (Refused, OSError):
        return None
    return head_cur if r0_branch == initial_branch else None
