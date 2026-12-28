"""Wave 2b Part 3: Controller orchestration for compatibility preflight and accept gating.

Kept separate from loop.py so compatibility lifecycle, budget clamping, interrupt
handling, and post-compatibility live rechecks remain concise and independently testable.
"""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import secrets
import sys
import time
from typing import Any, Callable, TextIO

from . import restore_guard
from .compat_sandbox import LinuxBwrapCompatRunner
from .compat_spec import (
    CompatibilityError,
    CompatibilityPreflightState,
    CompatibilityRunner,
    DEFAULT_COMPAT_WALL_SECONDS,
    canonical_runtime_identity,
    make_unverified_receipt,
    validate_compatibility_result,
)
from .mask import mask_line
from .models import Refused
from .repair_auth import RepairScope

# Covers post_compat_accept live check (up to 15s) plus commit-restore headroom (5s).
POST_COMPAT_RESERVE_SECONDS = 20.0


def make_default_compat_runner() -> CompatibilityRunner:
    """Return the default Linux Bubblewrap + delegated cgroup v2 compatibility runner."""
    return LinuxBwrapCompatRunner()


def run_cli_compat_preflight(
    *,
    scope: RepairScope | None,
    is_dry: bool,
    duration_seconds: int,
    compat_runner: CompatibilityRunner | None = None,
    clock: Callable[[], float] = time.monotonic,
    utc_now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    nonce_fn: Callable[[], str] = lambda: secrets.token_hex(8),
    stderr: TextIO | None = None,
) -> CompatibilityPreflightState | None:
    """Run compatibility dry-run or live inert-control preflight ONCE before seat probes."""
    if scope is None or scope.compatibility is None:
        return None
    spec = scope.compatibility
    runner = compat_runner or make_default_compat_runner()
    run_id = utc_now().strftime("%Y%m%dT%H%M%SZ") + "-" + nonce_fn()[:8]
    t0 = clock()
    deadline = t0 + min(float(duration_seconds), DEFAULT_COMPAT_WALL_SECONDS)

    if is_dry:
        try:
            dry_res = runner.dry_run(spec, deadline=deadline)
        except KeyboardInterrupt:
            raise
        except Exception as exc:
            raise Refused(f"repair_compatibility_unverified: {mask_line(str(exc), max_len=240)}") from exc
        if not isinstance(dry_res, dict) or dry_res.get("valid") is not True:
            raise Refused("repair_compatibility_unverified: compatibility dry-run returned invalid result")
        return CompatibilityPreflightState(
            spec=spec, run_id=run_id, is_dry=True, ok=True,
            dry_run_result=dict(dry_res), preflight_result=None,
            runtime_identity=dry_res.get("runtime_identity") if isinstance(dry_res.get("runtime_identity"), dict) else None,
            elapsed_seconds=max(0.0, clock() - t0),
        )

    out_err = sys.stderr if stderr is None else stderr
    try:
        raw = runner.preflight(spec, run_id=run_id, deadline=deadline)
        validated = validate_compatibility_result(
            raw, spec=spec, run_id=run_id, round_num=-1, expected_commit=None, inert_control=True,
        )
    except KeyboardInterrupt:
        out_err.write("sortie: warning: compatibility preflight interrupted; sandbox cleanup state unknown\n")
        out_err.flush()
        raise
    except Exception as exc:
        why = exc.reason if isinstance(exc, CompatibilityError) else f"runner_error:{type(exc).__name__}"
        rec = make_unverified_receipt(
            spec, run_id=run_id, round_num=-1, commit=None, inert_control=True,
            reason=why, detail=str(exc), launched=True, restore_vetoed=True,
            elapsed_seconds=clock() - t0,
        )
        return CompatibilityPreflightState(
            spec=spec, run_id=run_id, is_dry=False, ok=False,
            dry_run_result=None, preflight_result=rec, runtime_identity=None,
            elapsed_seconds=max(0.0, clock() - t0),
        )

    if validated["interrupted"]:
        if not validated.get("cleanup_confirmed"):
            detail = f" ({validated['detail']})" if validated.get("detail") else ""
            out_err.write(f"sortie: warning: compatibility preflight interrupted; sandbox cleanup unconfirmed{detail}\n")
            out_err.flush()
        raise KeyboardInterrupt
    rt_id = canonical_runtime_identity(validated.get("runtime_identity"), expected_sha256=spec.runtime_sha256)
    pf_ok = validated["status"] == "pass" and rt_id is not None
    return CompatibilityPreflightState(
        spec=spec, run_id=run_id, is_dry=False, ok=pf_ok,
        dry_run_result=None, preflight_result=validated,
        runtime_identity=rt_id if pf_ok else None,
        elapsed_seconds=max(0.0, clock() - t0),
    )


def run_loop_dry_run_compat(
    *,
    scope: RepairScope | None,
    run_deadline: float,
    compat_runner: CompatibilityRunner | None,
    preloaded_compat_preflight: CompatibilityPreflightState | None,
    clock: Callable[[], float],
) -> dict[str, Any]:
    """Validate compatibility static capabilities on --dry-run (reusing CLI preflight when present)."""
    if scope is None or scope.compatibility is None:
        return {}
    if preloaded_compat_preflight is not None:
        if (
            not preloaded_compat_preflight.is_dry
            or preloaded_compat_preflight.spec != scope.compatibility
            or not preloaded_compat_preflight.ok
        ):
            raise Refused("repair_compatibility_unverified: preloaded compatibility dry-run state mismatch")
        return {"compatibility_dry_run": preloaded_compat_preflight.dry_run_result}
    runner = compat_runner or make_default_compat_runner()
    deadline = min(run_deadline, clock() + DEFAULT_COMPAT_WALL_SECONDS)
    try:
        dry_res = runner.dry_run(scope.compatibility, deadline=deadline)
    except KeyboardInterrupt:
        raise
    except Exception as exc:
        raise Refused(f"repair_compatibility_unverified: {mask_line(str(exc), max_len=240)}") from exc
    if not isinstance(dry_res, dict) or dry_res.get("valid") is not True:
        raise Refused("repair_compatibility_unverified: compatibility dry-run returned invalid result")
    return {"compatibility_dry_run": dict(dry_res)}


def run_loop_live_compat_preflight(
    *,
    scope: RepairScope | None,
    run_id: str,
    run_deadline: float,
    compat_runner: CompatibilityRunner | None,
    preloaded_compat_preflight: CompatibilityPreflightState | None,
    compat_fields: dict[str, Any],
    clock: Callable[[], float],
) -> tuple[CompatibilityPreflightState | None, str | None]:
    """Ensure live inert-control preflight ran cleanly before round 0 (reusing CLI preflight when present)."""
    if scope is None or scope.compatibility is None:
        return None, None
    spec = scope.compatibility
    if preloaded_compat_preflight is not None:
        if (
            preloaded_compat_preflight.is_dry
            or preloaded_compat_preflight.spec != spec
            or preloaded_compat_preflight.run_id != run_id
            or not isinstance(preloaded_compat_preflight.preflight_result, dict)
        ):
            compat_fields["compatibility_preflight"] = make_unverified_receipt(
                spec, run_id=run_id, round_num=-1, commit=None, inert_control=True,
                reason="preflight_state_mismatch", launched=False, restore_vetoed=False,
            )
            return None, "repair_compatibility_unverified"
        reval = validate_compatibility_result(
            preloaded_compat_preflight.preflight_result,
            spec=spec, run_id=run_id, round_num=-1, expected_commit=None, inert_control=True,
        )
        compat_fields["compatibility_preflight"] = reval
        if reval["interrupted"]:
            raise KeyboardInterrupt
        reval_rt_id = canonical_runtime_identity(reval.get("runtime_identity"), expected_sha256=spec.runtime_sha256)
        reval_ok = reval["status"] == "pass" and reval_rt_id is not None
        if not preloaded_compat_preflight.ok:
            if reval["status"] == "pass":
                compat_fields["compatibility_preflight"] = {
                    **reval, "status": "unverified", "reason": "preflight_state_mismatch", "accepted": False,
                }
            return preloaded_compat_preflight, "repair_compatibility_unverified"
        pre_rt_id = canonical_runtime_identity(preloaded_compat_preflight.runtime_identity, expected_sha256=spec.runtime_sha256)
        if (
            not reval_ok
            or pre_rt_id is None
            or pre_rt_id != reval_rt_id
            or set(preloaded_compat_preflight.runtime_identity) != set(reval_rt_id)  # type: ignore[arg-type]
        ):
            if reval["status"] == "pass":
                compat_fields["compatibility_preflight"] = {
                    **reval, "status": "unverified", "reason": "preflight_state_mismatch", "accepted": False,
                }
            return None, "repair_compatibility_unverified"
        verified_state = CompatibilityPreflightState(
            spec=spec, run_id=run_id, is_dry=False, ok=True,
            dry_run_result=None, preflight_result=reval,
            runtime_identity=reval_rt_id,
            elapsed_seconds=preloaded_compat_preflight.elapsed_seconds,
        )
        return verified_state, None

    runner = compat_runner or make_default_compat_runner()
    t0 = clock()
    deadline = min(run_deadline, t0 + DEFAULT_COMPAT_WALL_SECONDS)
    if deadline - t0 <= 0:
        compat_fields["compatibility_preflight"] = make_unverified_receipt(
            spec, run_id=run_id, round_num=-1, commit=None, inert_control=True,
            reason="budget_exhausted_before_preflight", launched=False, restore_vetoed=False, timed_out=True,
        )
        return None, "repair_compatibility_unverified"
    try:
        raw = runner.preflight(spec, run_id=run_id, deadline=deadline)
        validated = validate_compatibility_result(
            raw, spec=spec, run_id=run_id, round_num=-1, expected_commit=None, inert_control=True,
        )
    except KeyboardInterrupt:
        compat_fields["compatibility_preflight"] = make_unverified_receipt(
            spec, run_id=run_id, round_num=-1, commit=None, inert_control=True,
            reason="interrupted", launched=True, restore_vetoed=True, interrupted=True,
            completed=False, elapsed_seconds=clock() - t0,
        )
        raise
    except Exception as exc:
        why = exc.reason if isinstance(exc, CompatibilityError) else f"runner_error:{type(exc).__name__}"
        compat_fields["compatibility_preflight"] = make_unverified_receipt(
            spec, run_id=run_id, round_num=-1, commit=None, inert_control=True,
            reason=why, detail=str(exc), launched=True, restore_vetoed=True,
            elapsed_seconds=clock() - t0,
        )
        return None, "repair_compatibility_unverified"

    compat_fields["compatibility_preflight"] = validated
    if validated["interrupted"]:
        raise KeyboardInterrupt
    rt_id = canonical_runtime_identity(validated.get("runtime_identity"), expected_sha256=spec.runtime_sha256)
    pf_ok = validated["status"] == "pass" and rt_id is not None
    state = CompatibilityPreflightState(
        spec=spec, run_id=run_id, is_dry=False, ok=pf_ok,
        dry_run_result=None, preflight_result=validated,
        runtime_identity=rt_id if pf_ok else None,
        elapsed_seconds=max(0.0, clock() - t0),
    )
    if not state.ok:
        return state, "repair_compatibility_unverified"
    return state, None


def run_compat_accept_gate(
    *,
    scope: RepairScope,
    repo: Path,
    commit: str,
    run_id: str,
    rnd: int,
    rnd_record: dict[str, Any],
    git: Any,
    initial_branch: str,
    run_deadline: float,
    compat_runner: CompatibilityRunner | None,
    preflight_state: CompatibilityPreflightState | None,
    clock: Callable[[], float],
) -> tuple[str | None, bool, bool]:
    """Gate provisional reviewer ACCEPT on independent compatibility check + post-compat live recheck.

    Returns (stop_reason_or_none, had_protected_dirt, had_identity_drift).
    """
    assert scope.compatibility is not None
    spec = scope.compatibility
    runner = compat_runner or make_default_compat_runner()
    slot = make_unverified_receipt(
        spec, run_id=run_id, round_num=rnd, commit=commit, inert_control=False,
        reason="not_completed", launched=False, restore_vetoed=True, completed=False,
    )
    rnd_record["compatibility_check"] = slot

    t0 = clock()
    compat_deadline = min(run_deadline - POST_COMPAT_RESERVE_SECONDS, t0 + DEFAULT_COMPAT_WALL_SECONDS)
    if compat_deadline - t0 <= 0:
        rnd_record["compatibility_check"] = make_unverified_receipt(
            spec, run_id=run_id, round_num=rnd, commit=commit, inert_control=False,
            reason="budget_exhausted_before_compat", launched=False, restore_vetoed=False,
            timed_out=True, completed=True,
        )
        rnd_record["accept_refused_reason"] = "repair_compatibility_unverified"
        return "repair_compatibility_unverified", False, False

    pf_valid = preflight_state is not None and preflight_state.ok and not preflight_state.is_dry
    raw_expected_rt_id = preflight_state.runtime_identity if pf_valid else None
    expected_rt_id = canonical_runtime_identity(raw_expected_rt_id, expected_sha256=spec.runtime_sha256)
    if not pf_valid or expected_rt_id is None:
        rnd_record["compatibility_check"] = make_unverified_receipt(
            spec, run_id=run_id, round_num=rnd, commit=commit, inert_control=False,
            reason="missing_preflight_runtime_identity", launched=False, restore_vetoed=False,
            completed=True,
        )
        rnd_record["accept_refused_reason"] = "repair_compatibility_unverified"
        return "repair_compatibility_unverified", False, False
    try:
        raw = runner.check_commit(
            spec, repo=repo, commit=commit, run_id=run_id, round_num=rnd,
            deadline=compat_deadline, expected_runtime_identity=expected_rt_id,
        )
        validated = validate_compatibility_result(
            raw, spec=spec, run_id=run_id, round_num=rnd, expected_commit=commit,
            inert_control=False, expected_runtime_identity=expected_rt_id,
        )
    except KeyboardInterrupt:
        slot["interrupted"] = True
        slot["reason"] = "interrupted"
        slot["restore_vetoed"] = True
        rnd_record["accept_refused_reason"] = "interrupted"
        raise
    except Exception as exc:
        why = exc.reason if isinstance(exc, CompatibilityError) else f"runner_error:{type(exc).__name__}"
        rnd_record["compatibility_check"] = make_unverified_receipt(
            spec, run_id=run_id, round_num=rnd, commit=commit, inert_control=False,
            reason=why, detail=str(exc), launched=True, restore_vetoed=True,
            completed=True, elapsed_seconds=clock() - t0,
        )
        rnd_record["accept_refused_reason"] = "repair_compatibility_unverified"
        return "repair_compatibility_unverified", False, False

    rnd_record["compatibility_check"] = validated
    if validated["interrupted"]:
        rnd_record["accept_refused_reason"] = "interrupted"
        raise KeyboardInterrupt
    if validated["status"] == "mismatch":
        rnd_record["accept_refused_reason"] = "repair_compatibility_mismatch"
        return "repair_compatibility_mismatch", False, False
    if validated["status"] != "pass":
        rnd_record["accept_refused_reason"] = "repair_compatibility_unverified"
        return "repair_compatibility_unverified", False, False

    try:
        post_stop = restore_guard.run_live_checkpoint(
            repo=repo, commit=commit, scope=scope, git=git, checkpoint="post_compat_accept",
            rnd_record=rnd_record, deadline=min(run_deadline, clock() + 15.0),
            clock=clock, expected_branch=initial_branch,
        )
    except KeyboardInterrupt:
        rnd_record["accept_refused_reason"] = "interrupted"
        raise
    if post_stop is not None:
        rnd_record["accept_refused_reason"] = post_stop
        return post_stop, (post_stop != "repair_auth_stale"), (post_stop == "repair_auth_stale")
    return None, False, False
