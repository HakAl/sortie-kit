"""Wave 2b Part 2: Live checkpoint sequencing and independent restore decision."""
from __future__ import annotations

from pathlib import Path
import time
from typing import Any

from .mask import mask_line
from .models import Refused
from .protected_live import verify_live_protected_paths
from .protected_paths import TreeSnapshot
from .repair_auth import RepairScope


def run_live_checkpoint(
    *,
    repo: Path,
    commit: str,
    scope: RepairScope | None,
    git: Any,
    checkpoint: str,
    rnd_record: dict[str, Any],
    tree: TreeSnapshot | None = None,
    deadline: float | None = None,
    clock: Any = time.monotonic,
    expected_branch: str | None = None,
    timeout: float = 15.0,
) -> str | None:
    """Run one live protected-path check, rechecking branch/HEAD before and after verification (B1)."""
    if scope is None:
        return None
    abs_deadline = deadline if deadline is not None else (clock() + float(timeout))

    def _pin_status() -> str:
        rem = abs_deadline - clock()
        if rem <= 0:
            return "unverified"
        try:
            cur_br = git.branch_name(repo, timeout=min(10.0, rem)) if hasattr(git, "branch_name") else expected_branch
            rem2 = abs_deadline - clock()
            if rem2 <= 0:
                return "unverified"
            cur_hd = git.head(repo, timeout=min(10.0, rem2))
            if abs_deadline - clock() <= 0:
                return "unverified"
        except (Refused, OSError):
            return "unverified"
        if (expected_branch is not None and cur_br != expected_branch) or cur_hd != commit:
            return "stale"
        return "ok"

    if expected_branch is not None:
        ps0 = _pin_status()
        if ps0 == "stale":
            return "repair_auth_stale"
        if ps0 == "unverified":
            return "repair_protected_path_unverified"
    if not scope.protected_paths:
        return None
    checks = rnd_record.setdefault("protected_path_checks", [])
    slot: dict[str, Any] = {
        "checkpoint": checkpoint, "commit": commit, "started": True,
        "completed": False, "ok": False, "stop_reason": "repair_protected_path_unverified", "findings": [],
    }
    checks.append(slot)
    res = verify_live_protected_paths(
        repo, commit=commit, protected_paths=scope.protected_paths, git=git,
        checkpoint=checkpoint, tree=tree, deadline=abs_deadline, clock=clock,
    )
    slot.update(res.to_report_dict())
    slot["completed"] = True
    if not res.ok:
        return res.stop_reason or "repair_protected_path_unverified"
    if expected_branch is not None:
        ps1 = _pin_status()
        if ps1 != "ok":
            reason = "repair_auth_stale" if ps1 == "stale" else "repair_protected_path_unverified"
            slot["ok"] = False
            slot["stop_reason"] = reason
            return reason
    return None


def _compat_record_allows_restore(rec: Any) -> bool:
    if rec is None:
        return True
    if not isinstance(rec, dict):
        return False
    if rec.get("completed") is not True or rec.get("interrupted") is True:
        return False
    if rec.get("restore_vetoed") is True or rec.get("pre_kill_pop_unverified") is True:
        return False
    if (rec.get("launched") is True or rec.get("leaf_created") is True) and rec.get("cleanup_confirmed") is not True:
        return False
    if rec.get("scratch_created") is True and rec.get("scratch_removed") is not True:
        return False
    return True


def _verify_record_allows_restore(rec: Any) -> bool:
    if rec is None:
        return True
    if not isinstance(rec, dict):
        return False
    if rec.get("completed") is not True or rec.get("interrupted") is True or rec.get("mutated_live_repo") is True:
        return False
    if rec.get("launched") is True and (rec.get("cleanup_confirmed") is not True or rec.get("mutation_checked") is not True):
        return False
    if rec.get("scratch_created") is True and rec.get("scratch_removed") is not True:
        return False
    return True


def restore_initial_commit_if_safe(
    *,
    repo: Path, git: Any, candidate_head: str, final_commit: str, initial_branch: str,
    rounds: list[dict[str, Any]], interrupted: bool, host_error: str | None, stop_reason: str,
    run_deadline: float, clock: Any, scope: RepairScope | None = None,
    had_protected_dirt: bool = False, had_identity_drift: bool = False,
    compat_preflight: dict[str, Any] | None = None,
    started_dirty: bool = False, out_in_working_tree: bool = False,
) -> tuple[str, dict[str, Any]]:
    """Independently decide whether restoring candidate_head after unaccepted repair rounds is safe."""
    preserve_fields: dict[str, Any] = {"initial_commit": candidate_head}
    if not any(not r.get("supplied") for r in rounds):
        return final_commit, preserve_fields
    if final_commit != candidate_head:
        preserve_fields["unaccepted_commit"] = final_commit
    checks_clean = all(
        all(isinstance(c, dict) and c.get("completed") is True and c.get("ok") is True for c in (r.get("protected_path_checks") or []))
        for r in rounds
    )
    reviews_clean = all(
        (not isinstance(r.get("review"), dict))
        or (
            r["review"].get("cleanup_confirmed") is True
            and r["review"].get("mutated_live_repo") is False
            and r["review"].get("scratch_removed", True) is True
            and (r["review"].get("launched") is not True or r["review"].get("mutation_checked") is True)
        )
        for r in rounds
    )
    compat_clean = _compat_record_allows_restore(compat_preflight) and all(
        _compat_record_allows_restore(r.get("compatibility_check")) for r in rounds
    )
    verify_clean = all(_verify_record_allows_restore(r.get("verify_gate")) for r in rounds)
    all_clean = (
        not interrupted and host_error is None and not had_protected_dirt and not had_identity_drift
        and checks_clean and reviews_clean and compat_clean and verify_clean
        and stop_reason not in ("repo_mutated", "repair_auth_stale", "repair_protected_path_dirty", "repair_protected_path_unverified")
        and all(r.get("builder_cleanup_confirmed") is True for r in rounds if not r.get("supplied"))
    )
    if not (all_clean and hasattr(git, "restore_commit")):
        preserve_fields["preserved_initial_commit"] = False
        preserve_fields["preserve_skipped_reason"] = "process cleanup, check completion, or protected-path state unconfirmed, repo mutated, host error, or interrupted"
        if not interrupted:
            try:
                final_commit = git.head(repo)
            except (Refused, OSError):
                pass
            except KeyboardInterrupt:
                preserve_fields["restore_interrupted"] = True
        return final_commit, preserve_fields

    if started_dirty:
        preserve_fields["preserved_initial_commit"] = False
        preserve_fields["preserve_skipped_reason"] = "repository had uncommitted or untracked changes before run started"
        return final_commit, preserve_fields
    if out_in_working_tree:
        preserve_fields["preserved_initial_commit"] = False
        preserve_fields["preserve_skipped_reason"] = "output directory is inside the repository working tree; skipping commit restoration"
        return final_commit, preserve_fields

    reset_started = False
    cur_commit = final_commit
    try:
        rem_now = run_deadline - clock()
        if rem_now <= 0:
            preserve_fields["preserved_initial_commit"] = False
            preserve_fields["preserve_skipped_reason"] = "deadline exhausted before restoration"
            return final_commit, preserve_fields
        try:
            live_branch = git.branch_name(repo, timeout=min(10.0, rem_now)) if hasattr(git, "branch_name") else initial_branch
            rem_hd = run_deadline - clock()
            if rem_hd <= 0:
                preserve_fields["preserved_initial_commit"] = False
                preserve_fields["preserve_skipped_reason"] = "deadline exhausted before restoration"
                return final_commit, preserve_fields
            live_head = git.head(repo, timeout=min(10.0, rem_hd))
            if run_deadline - clock() <= 0:
                preserve_fields["preserved_initial_commit"] = False
                preserve_fields["preserve_skipped_reason"] = "deadline exhausted before restoration"
                return live_head, preserve_fields
        except (Refused, OSError) as exc:
            preserve_fields["preserved_initial_commit"] = False
            preserve_fields["preserve_error"] = mask_line(str(exc), max_len=300)
            return final_commit, preserve_fields
        cur_commit = live_head

        if live_branch != initial_branch or live_head != final_commit:
            preserve_fields["preserved_initial_commit"] = False
            preserve_fields["preserve_skipped_reason"] = "branch or HEAD changed before restoration"
            return live_head, preserve_fields

        if scope is not None and scope.protected_paths:
            slot: dict[str, Any] = {
                "checkpoint": "pre_restore", "commit": live_head, "started": True,
                "completed": False, "ok": False, "stop_reason": "repair_protected_path_unverified", "findings": [],
            }
            preserve_fields["restore_protected_check"] = slot
            pre_res = verify_live_protected_paths(
                repo, commit=live_head, protected_paths=scope.protected_paths, git=git,
                checkpoint="pre_restore", deadline=min(run_deadline, clock() + 15.0), clock=clock,
            )
            slot.update(pre_res.to_report_dict())
            slot["completed"] = True
            if not pre_res.ok:
                preserve_fields["preserved_initial_commit"] = False
                preserve_fields["preserve_skipped_reason"] = f"pre-restore protected path check failed ({pre_res.stop_reason})"
                return live_head, preserve_fields

        if final_commit == candidate_head and live_head == candidate_head:
            if run_deadline - clock() <= 0:
                preserve_fields["preserved_initial_commit"] = False
                preserve_fields["preserve_skipped_reason"] = "deadline exhausted before restoration"
                return candidate_head, preserve_fields
            try:
                st_lines = git.status(repo)
            except (Refused, OSError) as exc:
                preserve_fields["preserved_initial_commit"] = False
                preserve_fields["preserve_error"] = mask_line(str(exc), max_len=300)
                return candidate_head, preserve_fields
            if any(not line.startswith("?? ") for line in st_lines):
                preserve_fields["preserved_initial_commit"] = False
                preserve_fields["preserve_skipped_reason"] = "tracked or staged edits left in working tree; commit not preserved cleanly"
                return candidate_head, preserve_fields
            if st_lines:
                preserve_fields["leftover_untracked_paths"] = [mask_line(p, max_len=200) for p in st_lines[:32]]
            preserve_fields["preserved_initial_commit"] = True
            return candidate_head, preserve_fields

        rem_rst = run_deadline - clock()
        if rem_rst <= 0:
            preserve_fields["preserved_initial_commit"] = False
            preserve_fields["preserve_skipped_reason"] = "deadline exhausted before restoration"
            return live_head, preserve_fields
        try:
            reset_started = True
            final_commit = git.restore_commit(
                repo, candidate_head, expected_branch=initial_branch,
                expected_head=final_commit, timeout=min(30.0, rem_rst),
            )
            preserve_fields["preserved_initial_commit"] = True
            try:
                post_dirty = git.status(repo)
                if post_dirty:
                    preserve_fields["leftover_untracked_paths"] = [mask_line(p, max_len=200) for p in post_dirty[:32]]
            except (Refused, OSError):
                pass
        except (Refused, OSError) as exc:
            preserve_fields["preserved_initial_commit"] = False
            preserve_fields["preserve_error"] = mask_line(str(exc), max_len=300)
            try:
                final_commit = git.head(repo)
            except (Refused, OSError):
                pass
        return final_commit, preserve_fields
    except KeyboardInterrupt:
        preserve_fields["preserved_initial_commit"] = False
        preserve_fields["restore_interrupted"] = True
        if reset_started:
            preserve_fields["restore_state_uncertain"] = True
            preserve_fields["preserve_skipped_reason"] = "restore interrupted during git reset; repository state uncertain"
        else:
            preserve_fields["preserve_skipped_reason"] = "restore interrupted before git reset"
        return cur_commit, preserve_fields
