"""Wave 2b Part 3: Compatibility specification loading, runner protocol, and strict result validation."""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import math
from pathlib import Path
import posixpath
from typing import Any, Protocol

from .compat_runtime import HEX64_RE, RuntimePinError, validate_hex64
from .external_file import ExternalFileError, read_bounded_outside_repo
from .mask import mask_line
from .models import Refused

COMPAT_KEYS = frozenset({"probe_path", "probe_sha256", "expected_stdout_sha256", "runtime_sha256"})
MAX_PROBE_BYTES = 64 * 1024
DEFAULT_COMPAT_WALL_SECONDS = 20.0
VALID_COMPAT_STATUSES = frozenset({"pass", "mismatch", "unverified"})
REQUIRED_BOOL_FLAGS = (
    "completed",
    "launched",
    "leaf_created",
    "scratch_created",
    "scratch_removed",
    "isolation_confirmed",
    "gate_approved",
    "cleanup_confirmed",
    "removal_confirmed",
    "restore_vetoed",
    "timed_out",
    "interrupted",
    "overflow",
    "leftover_before_kill",
    "pre_kill_pop_unverified",
    "checkout_dirty_during_run",
)

# Trusted inert control probe for live preflight (matches qualified inert_control_probe.py SHA-256).
INERT_CONTROL_PROBE_BYTES = (
    b'"""Trusted inert control probe for live preflight (never imports candidate code)."""\n'
    b"from __future__ import annotations\n\n"
    b"import json\n"
    b"import sys\n\n\n"
    b"def main() -> None:\n"
    b'    sys.stdout.write(json.dumps({"control": "ok", "schema": "sortie.compat.control.v1"}, sort_keys=True, separators=(",", ":")) + "\\n")\n'
    b"    sys.stdout.flush()\n\n\n"
    b'if __name__ == "__main__":\n'
    b"    main()\n"
)
INERT_CONTROL_PROBE_SHA256 = hashlib.sha256(INERT_CONTROL_PROBE_BYTES).hexdigest()
INERT_CONTROL_EXPECTED_STDOUT_SHA256 = hashlib.sha256(
    b'{"control":"ok","schema":"sortie.compat.control.v1"}\n'
).hexdigest()


class CompatibilityError(Refused):
    """Fail-closed compatibility error carrying a machine-readable reason code."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


@dataclass(frozen=True)
class CompatibilitySpec:
    """Immutable, read-once verified compatibility probe specification."""

    probe_path: str
    probe_sha256: str
    probe_bytes: bytes = field(repr=False)
    expected_stdout_sha256: str
    runtime_sha256: str

    def to_report_dict(self) -> dict[str, Any]:
        return {
            "probe_path": mask_line(self.probe_path, max_len=240),
            "probe_sha256": self.probe_sha256,
            "probe_bytes_len": len(self.probe_bytes),
            "expected_stdout_sha256": self.expected_stdout_sha256,
            "runtime_sha256": self.runtime_sha256,
        }


@dataclass(frozen=True)
class CompatibilityPreflightState:
    """Python-only handoff record from CLI dry-run or live preflight to run_loop."""

    spec: CompatibilitySpec
    run_id: str
    is_dry: bool
    ok: bool
    dry_run_result: dict[str, Any] | None = None
    preflight_result: dict[str, Any] | None = None
    runtime_identity: dict[str, Any] | None = None
    elapsed_seconds: float = 0.0


class CompatibilityRunner(Protocol):
    """Pluggable compatibility checker (Python-only test double; never exposed via CLI, scope, or env)."""

    def dry_run(self, spec: CompatibilitySpec, *, deadline: float | None = None) -> dict[str, Any]: ...

    def preflight(self, spec: CompatibilitySpec, *, run_id: str, deadline: float | None = None) -> dict[str, Any]: ...

    def check_commit(
        self,
        spec: CompatibilitySpec,
        *,
        repo: Path,
        commit: str,
        run_id: str,
        round_num: int,
        deadline: float | None = None,
        expected_runtime_identity: dict[str, Any] | None = None,
    ) -> dict[str, Any]: ...


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def load_compatibility_spec(
    compat_obj: Any,
    *,
    repo_root: Path,
    extra_forbidden_roots: tuple[Path, ...] = (),
    reviewer_reads: bool = False,
) -> CompatibilitySpec:
    """Validate compatibility object and read + verify probe bytes exactly once."""
    if reviewer_reads:
        raise CompatibilityError("incompatible_reviewer_reads", "compatibility check is incompatible with --reviewer-reads")
    if not isinstance(compat_obj, dict):
        raise CompatibilityError("invalid_compat_object", "compatibility must be a JSON object")
    keys = set(compat_obj.keys())
    extra = sorted(keys - COMPAT_KEYS)
    missing = sorted(COMPAT_KEYS - keys)
    if extra:
        raise CompatibilityError("extra_compat_keys", f"unexpected compatibility keys: {extra}")
    if missing:
        raise CompatibilityError("missing_compat_keys", f"missing compatibility keys: {missing}")

    probe_path = compat_obj["probe_path"]
    if not isinstance(probe_path, str) or not probe_path.startswith("/") or "\x00" in probe_path:
        raise CompatibilityError("invalid_probe_path", "probe_path must be an absolute path without NUL")
    if posixpath.normpath(probe_path) != probe_path or probe_path == "/":
        raise CompatibilityError("invalid_probe_path", "probe_path must be a normalized absolute file path")
    try:
        probe_sha256 = validate_hex64(compat_obj["probe_sha256"], "probe_sha256")
        expected_stdout_sha256 = validate_hex64(compat_obj["expected_stdout_sha256"], "expected_stdout_sha256")
        runtime_sha256 = validate_hex64(compat_obj["runtime_sha256"], "runtime_sha256")
    except RuntimePinError as exc:
        raise CompatibilityError(exc.reason, str(exc)) from exc

    try:
        probe_bytes, _ = read_bounded_outside_repo(
            Path(probe_path),
            repo_root,
            max_bytes=MAX_PROBE_BYTES,
            label="compatibility probe",
            extra_forbidden_roots=extra_forbidden_roots,
            require_nonempty=True,
        )
    except ExternalFileError as exc:
        raise CompatibilityError(f"probe_{exc.reason}", str(exc)) from exc

    actual_sha = sha256_bytes(probe_bytes)
    if actual_sha != probe_sha256:
        raise CompatibilityError("probe_pin_mismatch", f"probe digest mismatch: expected {probe_sha256}, got {actual_sha}")
    return CompatibilitySpec(
        probe_path=probe_path,
        probe_sha256=probe_sha256,
        probe_bytes=probe_bytes,
        expected_stdout_sha256=expected_stdout_sha256,
        runtime_sha256=runtime_sha256,
    )


def verify_preloaded_compatibility(spec: CompatibilitySpec, *, reviewer_reads: bool = False) -> None:
    """Re-verify an in-memory CompatibilitySpec passed directly via RunConfig.repair_scope."""
    if reviewer_reads:
        raise CompatibilityError("incompatible_reviewer_reads", "compatibility check is incompatible with --reviewer-reads")
    if not isinstance(spec, CompatibilitySpec):
        raise CompatibilityError("invalid_compat_object", "invalid preloaded compatibility spec")
    try:
        validate_hex64(spec.probe_sha256, "probe_sha256")
        validate_hex64(spec.expected_stdout_sha256, "expected_stdout_sha256")
        validate_hex64(spec.runtime_sha256, "runtime_sha256")
    except RuntimePinError as exc:
        raise CompatibilityError(exc.reason, str(exc)) from exc
    if not isinstance(spec.probe_bytes, bytes) or not 0 < len(spec.probe_bytes) <= MAX_PROBE_BYTES:
        raise CompatibilityError("probe_invalid_bytes", "preloaded compatibility probe bytes are empty or exceed size limit")
    if sha256_bytes(spec.probe_bytes) != spec.probe_sha256:
        raise CompatibilityError("probe_pin_mismatch", "preloaded compatibility probe bytes do not match probe_sha256")


def _is_strict_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def _is_hex64_or_none(val: Any) -> bool:
    return val is None or (isinstance(val, str) and bool(HEX64_RE.fullmatch(val)))


def _sanitize_runtime_identity(raw_id: Any) -> tuple[dict[str, Any] | None, bool]:
    """Validate runtime_identity strictly (hex64 + strict ints only; omits path to avoid masking drift)."""
    if raw_id is None:
        return None, True
    if not isinstance(raw_id, dict):
        return None, False
    out: dict[str, Any] = {}
    if "runtime_sha256" in raw_id:
        rs = raw_id["runtime_sha256"]
        if not isinstance(rs, str) or not HEX64_RE.fullmatch(rs):
            return None, False
        out["runtime_sha256"] = rs
    for int_key in ("st_dev", "st_ino"):
        if int_key in raw_id:
            v = raw_id[int_key]
            if not _is_strict_int(v):
                return None, False
            out[int_key] = v
    if "mount_id" in raw_id:
        mid = raw_id["mount_id"]
        if mid is not None and not _is_strict_int(mid):
            return None, False
        if mid is not None:
            out["mount_id"] = mid
    elif isinstance(raw_id.get("mount"), dict) and "mount_id" in raw_id["mount"]:
        mid = raw_id["mount"]["mount_id"]
        if mid is not None and not _is_strict_int(mid):
            return None, False
        if mid is not None:
            out["mount_id"] = mid
    return (out if out else None), True


def canonical_runtime_identity(rt_id: Any, *, expected_sha256: str) -> dict[str, Any] | None:
    """Return canonical 4-field runtime_identity dict iff complete, typed, and bound to expected_sha256."""
    if not isinstance(rt_id, dict):
        return None
    if rt_id.get("runtime_sha256") != expected_sha256 or not HEX64_RE.fullmatch(expected_sha256):
        return None
    st_dev = rt_id.get("st_dev")
    st_ino = rt_id.get("st_ino")
    mount_id = rt_id["mount"]["mount_id"] if ("mount_id" not in rt_id and isinstance(rt_id.get("mount"), dict) and "mount_id" in rt_id["mount"]) else rt_id.get("mount_id")
    if not (_is_strict_int(st_dev) and _is_strict_int(st_ino) and _is_strict_int(mount_id)):
        return None
    return {"runtime_sha256": expected_sha256, "st_dev": st_dev, "st_ino": st_ino, "mount_id": mount_id}


def _runtime_identity_matches(
    raw_id: dict[str, Any] | None, expected_id: dict[str, Any] | None, *, expected_sha256: str,
) -> bool:
    got = canonical_runtime_identity(raw_id, expected_sha256=expected_sha256)
    if got is None:
        return False
    if expected_id is None:
        return True
    exp = canonical_runtime_identity(expected_id, expected_sha256=expected_sha256)
    return exp is not None and got == exp


def make_unverified_receipt(
    spec: CompatibilitySpec,
    *,
    run_id: str,
    round_num: int,
    commit: str | None,
    inert_control: bool,
    reason: str = "not_completed",
    detail: str | None = None,
    launched: bool = False,
    leaf_created: bool = False,
    scratch_created: bool = False,
    scratch_removed: bool = False,
    restore_vetoed: bool = True,
    timed_out: bool = False,
    interrupted: bool = False,
    completed: bool = True,
    elapsed_seconds: float = 0.0,
) -> dict[str, Any]:
    """Single source of truth for constructing a fail-closed compatibility receipt."""
    exp_probe = INERT_CONTROL_PROBE_SHA256 if inert_control else spec.probe_sha256
    exp_stdout = INERT_CONTROL_EXPECTED_STDOUT_SHA256 if inert_control else spec.expected_stdout_sha256
    clean_ok = not restore_vetoed and not launched and not leaf_created and (scratch_removed or not scratch_created)
    rec: dict[str, Any] = {
        "started": True,
        "completed": completed,
        "run_id": run_id,
        "round": round_num,
        "commit": commit,
        "inert_control": inert_control,
        "runtime_sha256": spec.runtime_sha256,
        "probe_sha256": exp_probe,
        "expected_stdout_sha256": exp_stdout,
        "status": "unverified",
        "reason": mask_line(reason, max_len=160),
        "accepted": False,
        "launched": launched,
        "leaf_created": leaf_created,
        "scratch_created": scratch_created,
        "scratch_removed": scratch_removed,
        "isolation_confirmed": False,
        "gate_approved": False,
        "cleanup_confirmed": clean_ok,
        "removal_confirmed": clean_ok,
        "restore_vetoed": restore_vetoed,
        "timed_out": timed_out,
        "interrupted": interrupted,
        "overflow": False,
        "stream_read_error": None,
        "leftover_before_kill": False,
        "pre_kill_pop_unverified": False,
        "checkout_dirty_during_run": False,
        "exit_code": None,
        "stdout_bytes": 0,
        "stderr_bytes": 0,
        "observed_stdout_sha256": None,
        "stderr_sha256": None,
        "elapsed_seconds": round(max(0.0, elapsed_seconds), 4) if math.isfinite(elapsed_seconds) else 0.0,
    }
    if detail:
        rec["detail"] = mask_line(detail, max_len=240)
    return rec


def validate_compatibility_result(
    raw: Any,
    *,
    spec: CompatibilitySpec,
    run_id: str,
    round_num: int,
    expected_commit: str | None,
    inert_control: bool = False,
    expected_runtime_identity: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a strict, allowlisted, request-bound digest-only compatibility record.

    Enforces ALL operational invariants and strict boolean types for BOTH 'pass' and
    'mismatch' (including explicit 'stream_read_error' key presence).
    """
    exp_probe = INERT_CONTROL_PROBE_SHA256 if inert_control else spec.probe_sha256
    exp_stdout = INERT_CONTROL_EXPECTED_STDOUT_SHA256 if inert_control else spec.expected_stdout_sha256

    def _malformed(reason: str, *, interrupted: bool = False) -> dict[str, Any]:
        return make_unverified_receipt(
            spec, run_id=run_id, round_num=round_num, commit=expected_commit, inert_control=inert_control,
            reason=reason, launched=True, leaf_created=True, scratch_created=True,
            scratch_removed=False, restore_vetoed=True, interrupted=interrupted, completed=True,
        )

    if not isinstance(raw, dict):
        return _malformed("malformed_compat_result")
    raw_interrupted = raw.get("interrupted") is True
    if "stream_read_error" not in raw:
        return _malformed("missing_stream_read_error_field", interrupted=raw_interrupted)

    sre = raw["stream_read_error"]
    if sre is not None and not isinstance(sre, str):
        return _malformed("invalid_stream_read_error_field", interrupted=raw_interrupted)

    status_in = raw.get("status")
    if not isinstance(status_in, str) or status_in not in VALID_COMPAT_STATUSES:
        return _malformed("invalid_compat_status", interrupted=raw_interrupted)

    for bkey in REQUIRED_BOOL_FLAGS:
        if bkey not in raw or type(raw[bkey]) is not bool:
            return _malformed(f"invalid_compat_bool_field:{bkey}", interrupted=raw_interrupted)

    completed = raw["completed"]
    launched = raw["launched"]
    leaf_created = raw["leaf_created"]
    scratch_created = raw["scratch_created"]
    scratch_removed = raw["scratch_removed"]
    isolation_confirmed = raw["isolation_confirmed"]
    gate_approved = raw["gate_approved"]
    cleanup_confirmed = raw["cleanup_confirmed"]
    removal_confirmed = raw["removal_confirmed"]
    timed_out = raw["timed_out"]
    interrupted = raw["interrupted"]
    overflow = raw["overflow"]
    leftover_before_kill = raw["leftover_before_kill"]
    pre_kill_pop_unverified = raw["pre_kill_pop_unverified"]
    checkout_dirty = raw["checkout_dirty_during_run"]
    raw_vetoed = raw["restore_vetoed"]

    exit_code = raw.get("exit_code")
    if exit_code is not None and not _is_strict_int(exit_code):
        return _malformed("invalid_exit_code", interrupted=interrupted)
    stdout_bytes = raw.get("stdout_bytes")
    stderr_bytes = raw.get("stderr_bytes")
    if not (_is_strict_int(stdout_bytes) and stdout_bytes >= 0 and _is_strict_int(stderr_bytes) and stderr_bytes >= 0):
        return _malformed("invalid_stream_byte_counts", interrupted=interrupted)
    obs_stdout = raw.get("observed_stdout_sha256")
    obs_stderr = raw.get("stderr_sha256")
    if not (_is_hex64_or_none(obs_stdout) and _is_hex64_or_none(obs_stderr)):
        return _malformed("invalid_stream_digest", interrupted=interrupted)

    elapsed_s = 0.0
    elapsed_raw = raw.get("elapsed_seconds", 0.0)
    if isinstance(elapsed_raw, (int, float)) and not isinstance(elapsed_raw, bool):
        try:
            f_el = float(elapsed_raw)
            if math.isfinite(f_el) and f_el >= 0:
                elapsed_s = round(f_el, 4)
        except (OverflowError, ValueError):
            elapsed_s = 0.0

    san_rt_id, rt_id_ok = _sanitize_runtime_identity(raw.get("runtime_identity"))
    if not rt_id_ok:
        return _malformed("invalid_runtime_identity", interrupted=interrupted)

    derived_veto = (
        raw_vetoed
        or interrupted
        or not completed
        or pre_kill_pop_unverified
        or (launched and not cleanup_confirmed)
        or (leaf_created and not cleanup_confirmed)
        or (scratch_created and not scratch_removed)
    )

    binding_ok = (
        raw.get("run_id") == run_id
        and _is_strict_int(raw.get("round"))
        and raw.get("round") == round_num
        and raw.get("commit") == expected_commit
        and (raw.get("inert_control") is inert_control)
        and raw.get("runtime_sha256") == spec.runtime_sha256
        and raw.get("probe_sha256") == exp_probe
        and raw.get("expected_stdout_sha256") == exp_stdout
        and _runtime_identity_matches(san_rt_id, expected_runtime_identity, expected_sha256=spec.runtime_sha256)
    )

    ops_ok = (
        binding_ok
        and completed
        and launched
        and leaf_created
        and scratch_created
        and scratch_removed
        and isolation_confirmed
        and gate_approved
        and cleanup_confirmed
        and removal_confirmed
        and not derived_veto
        and not timed_out
        and not interrupted
        and not overflow
        and sre is None
        and not leftover_before_kill
        and not pre_kill_pop_unverified
        and not checkout_dirty
        and exit_code == 0
        and stdout_bytes > 0
        and isinstance(obs_stdout, str)
    )

    reason_in = mask_line(str(raw.get("reason") or "unverified"), max_len=160)
    if status_in == "pass":
        if ops_ok and obs_stdout == exp_stdout:
            final_status, final_reason, final_accepted = "pass", "digest_match", True
        else:
            final_status, final_reason, final_accepted = "unverified", ("binding_or_invariant_mismatch" if not ops_ok else "digest_mismatch_in_pass"), False
    elif status_in == "mismatch":
        if ops_ok and obs_stdout != exp_stdout:
            final_status, final_reason, final_accepted = "mismatch", "digest_mismatch", False
        else:
            final_status, final_reason, final_accepted = "unverified", ("binding_or_invariant_mismatch" if not ops_ok else "digest_match_in_mismatch"), False
    else:
        final_status, final_reason, final_accepted = "unverified", reason_in, False

    out = make_unverified_receipt(
        spec, run_id=run_id, round_num=round_num, commit=expected_commit, inert_control=inert_control,
        reason=final_reason, launched=launched, leaf_created=leaf_created, scratch_created=scratch_created,
        scratch_removed=scratch_removed, restore_vetoed=derived_veto, timed_out=timed_out,
        interrupted=interrupted, completed=completed, elapsed_seconds=elapsed_s,
    )
    out.update(
        status=final_status, accepted=final_accepted, isolation_confirmed=isolation_confirmed,
        gate_approved=gate_approved, cleanup_confirmed=cleanup_confirmed, removal_confirmed=removal_confirmed,
        overflow=overflow, stream_read_error=mask_line(sre, max_len=120) if sre is not None else None,
        leftover_before_kill=leftover_before_kill, pre_kill_pop_unverified=pre_kill_pop_unverified,
        checkout_dirty_during_run=checkout_dirty, exit_code=exit_code,
        stdout_bytes=stdout_bytes, stderr_bytes=stderr_bytes,
        observed_stdout_sha256=obs_stdout, stderr_sha256=obs_stderr,
    )
    if san_rt_id is not None:
        out["runtime_identity"] = san_rt_id
    if isinstance(raw.get("isolation_failures"), list):
        iso_f = [mask_line(str(x), max_len=120) for x in raw["isolation_failures"][:16] if isinstance(x, str) and x.strip()]
        if iso_f:
            out["isolation_failures"] = iso_f
    if isinstance(raw.get("detail"), str) and raw["detail"].strip():
        out["detail"] = mask_line(raw["detail"], max_len=240)
    return out
