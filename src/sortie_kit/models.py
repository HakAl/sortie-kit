"""Core data types, single schema identifiers, duration parsing, and admission hook."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import re
import shlex
import sys
from typing import Any, Protocol, TextIO

REVIEW_SCHEMA = "sortie.review.v1"
REPORT_SCHEMA = "sortie.report.v1"
REPAIR_SCOPE_SCHEMA = "sortie.repair_scope.v1"
REPAIR_AUTH_STOP_REASONS: tuple[str, ...] = (
    "repair_auth_missing",
    "repair_auth_stale",
    "repair_auth_contradictory",
    "repair_scope_unresolvable",
    "repair_test_boundary_violation",
    "repair_protected_path_dirty",
    "repair_protected_path_unverified",
    "repair_compatibility_mismatch",
    "repair_compatibility_unverified",
    "repair_gate_regressed",
    "repair_gate_unverified",
)

MAX_DURATION_SECONDS = 24 * 3600
DEFAULT_REVIEW_LIMIT = "15m"
MAX_TEST_CMD_LEN = 500
_DURATION_PART = re.compile(r"([0-9]+)\s*([hms])", re.IGNORECASE)
_DURATION_PLAIN = re.compile(r"[0-9]+\Z")
_UNITS = {"h": 3600, "m": 60, "s": 1}


class SortieError(Exception):
    """Base error for sortie-kit."""


class Refused(SortieError):
    """Explicit refusal due to invalid input, failed safety check, or missing capability."""


def safe_os_error(exc: BaseException) -> str:
    """Format an OSError (or other exception) with errno/strerror or type name, never repr(filename)."""
    if isinstance(exc, OSError):
        if exc.errno is not None and exc.strerror:
            return f"[Errno {exc.errno}] {exc.strerror}"
        if exc.strerror:
            return exc.strerror
    return type(exc).__name__


def parse_duration(value: str | int) -> int:
    """Parse a finite positive duration like '30m', '1h30m', '600', or '90s' into seconds."""
    if isinstance(value, bool):
        raise Refused("duration must be a positive number of seconds or e.g. 30m")
    if isinstance(value, int):
        seconds = value
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            raise Refused("duration cannot be empty")
        if _DURATION_PLAIN.fullmatch(text):
            seconds = int(text)
        else:
            pos = 0
            seconds = 0
            for match in _DURATION_PART.finditer(text):
                if match.start() != pos:
                    raise Refused(f"invalid duration: {value!r}")
                seconds += int(match.group(1)) * _UNITS[match.group(2).lower()]
                pos = match.end()
            if pos != len(text) or seconds <= 0:
                raise Refused(f"invalid duration: {value!r}")
    else:
        raise Refused(f"invalid duration: {value!r}")
    if seconds <= 0 or seconds > MAX_DURATION_SECONDS:
        raise Refused(f"duration must be between 1s and {MAX_DURATION_SECONDS}s, got {seconds}s")
    return seconds


def validate_test_cmd(value: str | None, *, flag: str = "--test-cmd", allow_blank: bool = True) -> str | None:
    if value is None:
        return None
    if len(value) > MAX_TEST_CMD_LEN:
        raise Refused(f"{flag} must be at most {MAX_TEST_CMD_LEN} characters")
    if "`" in value:
        raise Refused(f"{flag} must not contain backticks")
    from .mask import NO_TEXT, UNSEEN
    if not value.isprintable() or NO_TEXT in value or UNSEEN.search(value):
        raise Refused(f"{flag} must contain only printable characters and plain spaces")
    if not value.strip():
        if allow_blank:
            return None
        raise Refused(f"{flag} cannot be empty or whitespace")
    return value


def format_duration(seconds: float) -> str:
    """Format elapsed seconds compactly for summaries."""
    whole = max(0, int(round(seconds)))
    hours, rem = divmod(whole, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}h {minutes}m {secs}s"
    if minutes:
        return f"{minutes}m {secs}s"
    return f"{seconds:.1f}s" if seconds < 10 else f"{secs}s"


EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")


def extract_effort(argv_template: tuple[str, ...], model: str = "") -> str:
    """Return the last reasoning effort passed in argv_template, a model-name suffix, or 'not set'."""
    from .mask import mask_line
    found = ""
    idx = 0
    while idx < len(argv_template):
        item = argv_template[idx]
        if item == "--":
            break
        val = ""
        if item == "--effort" and idx + 1 < len(argv_template) and not argv_template[idx + 1].startswith("-"):
            val = argv_template[idx + 1].strip()
            idx += 2
        elif item.startswith("--effort="):
            val = item.split("=", 1)[1].strip()
            idx += 1
        elif item in ("-c", "--config") and idx + 1 < len(argv_template):
            k, sep, v = argv_template[idx + 1].partition("=")
            if sep and k.strip() == "model_reasoning_effort":
                val = v.strip().strip("\"'")
            idx += 2
        elif item.startswith("--config="):
            k, sep, v = item.split("=", 1)[1].partition("=")
            if sep and k.strip() == "model_reasoning_effort":
                val = v.strip().strip("\"'")
            idx += 1
        else:
            idx += 1
        if val:
            found = val
    if found:
        return mask_line(found, max_len=64)
    if model:
        _, sep, tail = model.strip().rpartition("-")
        if sep and tail.lower() in EFFORT_LEVELS:
            return tail.lower()
    return "not set"


@dataclass(frozen=True)
class Seat:
    """Resolved CLI configuration for a builder or reviewer seat."""
    role: str
    agent: str
    model: str
    family: str
    mode: str  # "builder", "review-run", or "review-read"
    executable: str
    argv_template: tuple[str, ...]
    output_form: str | None = None
    model_resolution: str | None = None
    model_is_alias: bool = False
    known_aliases: tuple[str, ...] = ()
    effort_in_model_name: bool = False
    sandbox_local_sockets: dict[str, Any] | None = None
    local_sockets_enabled: bool = False
    local_sockets_note: str | None = None
    network_enabled: bool = False
    force_closed_network: bool = False
    env: tuple[tuple[str, str], ...] = ()

    @property
    def effort(self) -> str:
        return extract_effort(self.argv_template, self.model if self.effort_in_model_name else "")

    @property
    def is_alias(self) -> bool:
        return self.model_is_alias or self.model_resolution == "alias"

    @property
    def skip_model_names(self) -> tuple[str, ...]:
        return self.known_aliases or ((self.model,) if self.is_alias else ())

    def effective_template(self, cwd: Path | None = None) -> list[str]:
        from .sandbox_probe import apply_local_sockets_argv
        return apply_local_sockets_argv(
            list(self.argv_template),
            cfg=self.sandbox_local_sockets, cwd=cwd, mode=self.mode,
            enabled=self.local_sockets_enabled, network_enabled=self.network_enabled,
            force_closed=self.force_closed_network,
        )

    def display_argv(self, cwd: Path | None = None) -> str:
        """Human-readable command line with placeholders left intact (no prompt secrets)."""
        return shlex.join([self.executable, *self.effective_template(cwd=cwd)])

    def to_dict(self) -> dict[str, Any]:
        from .mask import FLAG_SECRET, LEFT_OUT, mask_line
        masked_argv: list[str] = []
        mask_next = False
        for item in self.effective_template():
            if mask_next:
                masked_argv.append(LEFT_OUT)
                mask_next = False
            else:
                masked_argv.append(mask_line(item))
                mask_next = bool(FLAG_SECRET.fullmatch(f"{item} "))
        out: dict[str, Any] = {
            "role": self.role, "provider": self.agent, "agent": self.agent,
            "model": self.model, "effort": self.effort, "family": self.family,
            "mode": self.mode, "executable": self.executable,
            "argv_template": masked_argv, "output_form": self.output_form,
        }
        if self.model_resolution is not None:
            out["model_resolution"] = mask_line(self.model_resolution, max_len=160)
        if self.sandbox_local_sockets is not None or self.local_sockets_note is not None:
            out["local_sockets_enabled"] = self.local_sockets_enabled
        if self.local_sockets_note is not None:
            out["local_sockets_note"] = mask_line(self.local_sockets_note, max_len=360)
        if self.env:
            out["env_keys"] = [k for k, _ in self.env]
        return out


@dataclass(frozen=True)
class ExecResult:
    """Bounded outcome of one subprocess execution."""
    exit_code: int | None
    timed_out: bool
    elapsed_seconds: float
    stdout: bytes
    stderr: bytes
    stdout_truncated: bool = False
    stderr_truncated: bool = False
    pipe_drained: bool = True
    cleanup_confirmed: bool = True
    error: str | None = None


@dataclass(frozen=True)
class RunConfig:
    """Validated inputs for one build -> review -> repair run."""
    repo: Path
    direction_path: Path
    builder: Seat
    reviewer: Seat
    duration_seconds: int = 1800
    review_limit_seconds: int = parse_duration(DEFAULT_REVIEW_LIMIT)
    max_repairs: int = 2
    setup_cmd: str | None = None
    test_cmd: str | None = None
    out_dir: Path | None = None
    dry_run: bool = False
    same_family_review: bool = False
    review_existing_base: str | None = None
    pass_env: tuple[str, ...] = ()
    repair_scope_path: Path | None = None
    repair_scope: Any = None
    verify_repair_cmd: str | None = None
    verify_timeout_seconds: int | None = None
    review_when: str = "always"
    review_min_lines: int | None = None
    review_min_bytes: int | None = None
    review_max_skip_files: int | None = None


class Admission(Protocol):
    """Pluggable authorization hook before starting any agent CLI.

    LocalAdmission prints exact command templates to stderr without signing.
    A signed/grant-backed implementation can plug in here later without changing
    the build-review loop or report schemas.
    """
    def authorize(self, config: RunConfig) -> dict[str, Any]:
        ...


@dataclass
class LocalAdmission:
    """Default local admission: prints exact command lines before execution."""
    stream: TextIO = field(default_factory=lambda: sys.stderr)

    def authorize(self, config: RunConfig) -> dict[str, Any]:
        from .mask import mask_line
        b_cmd = mask_line(config.builder.display_argv())
        r_cmd = mask_line(config.reviewer.display_argv())
        res_method = mask_line(config.reviewer.model_resolution, max_len=160) if config.reviewer.model_resolution else None
        res_label = res_method or "not recorded"
        b_effort = config.builder.effort
        r_effort = config.reviewer.effort
        lines = [
            "sortie-kit v2 (local unsigned admission)",
            f"  repo:      {config.repo}",
            f"  direction: {config.direction_path}",
            f"  builder:   {config.builder.agent}:{config.builder.model}, effort={b_effort} ({config.builder.family})",
            f"             {b_cmd}",
            f"  reviewer:  provider={config.reviewer.agent}, model={config.reviewer.model}, "
            f"effort={r_effort}, resolution={res_label} ({config.reviewer.family}, {config.reviewer.mode})",
            f"             {r_cmd}",
            f"  budget:    {format_duration(config.duration_seconds)} total, "
            f"{format_duration(config.review_limit_seconds)}/review, max_repairs={config.max_repairs}",
        ]
        if config.review_existing_base is not None:
            raw_b = config.review_existing_base
            base_disp = raw_b[:12] if (len(raw_b) == 40 and all(c in "0123456789abcdef" for c in raw_b)) else mask_line(raw_b, max_len=120)
            lines.append(f"  mode:      review-existing (base={base_disp}, candidate=HEAD; round 0 supplied, builder runs only on repair)")
        if config.review_when != "always":
            from . import review_gate as review_gate_mod
            rw_mode, rw_lines, rw_bytes, rw_files = review_gate_mod.validate_review_policy(config)
            if rw_mode == "auto":
                v_req = "; skip requires verify_repair_cmd pass on C0" if config.verify_repair_cmd else ""
                lines.append(f"  review_when: auto (min_lines={rw_lines}, min_bytes={rw_bytes}, max_skip_files={rw_files}{v_req})")
            else:
                lines.append("  review_when: never (review and repair skipped after round 0 build)")
        scope_obj = config.repair_scope
        scope_masked = mask_line(str(config.repair_scope_path), max_len=240) if config.repair_scope_path is not None else None
        if scope_obj is not None:
            s_path = mask_line(str(scope_obj.path), max_len=240)
            statuses = getattr(scope_obj, "path_classifications", ()) or ()
            res_n = sum(1 for item in statuses if item.get("status") in ("reserved_future", "provisional_absent"))
            res_part = f", reserved_or_provisional={res_n}" if res_n else ""
            lines.append(
                f"  repair_scope: {s_path} (sha256={scope_obj.scope_sha256[:12]}, "
                f"protected_behaviors={len(scope_obj.protected_behaviors)}, protected_paths={len(scope_obj.protected_paths)}{res_part})"
            )
            for item in statuses:
                if isinstance(item, dict):
                    lines.append(f"  protected_path: {mask_line(str(item.get('path') or ''), max_len=200)} ({mask_line(str(item.get('status') or ''), max_len=40)})")
            compat_obj = getattr(scope_obj, "compatibility", None)
            if compat_obj is not None:
                iso_note = ", live_isolation=untested" if config.dry_run else ""
                lines.append(
                    f"  compat:    probe={mask_line(str(compat_obj.probe_path), max_len=160)} "
                    f"(probe_sha256={compat_obj.probe_sha256[:12]}, expected_stdout={compat_obj.expected_stdout_sha256[:12]}, "
                    f"runtime={compat_obj.runtime_sha256[:12]}{iso_note})"
                )
        elif scope_masked:
            lines.append(f"  repair_scope: {scope_masked}")
        for label, seat in (("builder", config.builder), ("reviewer", config.reviewer)):
            if seat.local_sockets_note:
                lines.append(f"  sandbox:   {label} ({seat.agent}): {mask_line(seat.local_sockets_note, max_len=360)}")
            if seat.env:
                lines.append(f"  env_keys:  {label} ({seat.agent}): {', '.join(k for k, _ in seat.env)}")
        from . import seat_env as seat_env_mod
        clean_pass = seat_env_mod.validate_pass_env(config.pass_env)
        seat_env_mod.validate_pass_env_against_seats(clean_pass, (config.builder, config.reviewer))
        if clean_pass:
            lines.append(f"  pass_env:  {', '.join(clean_pass)}")
        is_exec = config.reviewer.mode == "review-run"
        drop_passable, drop_reserved, drop_other = seat_env_mod.dropped_known_env(
            (config.builder, config.reviewer), pass_env=clean_pass,
        )
        if drop_passable:
            drop_targets = "seats/setup_cmd/verify_repair_cmd" if config.verify_repair_cmd else "seats/setup_cmd"
            lines.append(f"  env_drop:  {', '.join(drop_passable)} (not passed to {drop_targets})")
            lines.append("             pass explicit names with --pass-env NAME")
        if drop_reserved:
            lines.append(f"  env_drop:  {', '.join(drop_reserved)} (reserved or credential-bearing proxy; cannot be passed via --pass-env)")
        if drop_other:
            lines.append(f"  env_drop:  {drop_other} other caller variable(s) not passed (names omitted)")
        if config.same_family_review:
            lines.append("  warning:   same-family review (builder and reviewer share model family)")
        if is_exec:
            lines.append("  isolation: reviewer runs inside a disposable scratch copy under its CLI sandbox")
        if config.reviewer.agent == "agy":
            lines.append("  note:      agy built-in web search runs outside the sandbox; reviewed text can leave the machine in a query")
        setup_masked = mask_line(config.setup_cmd) if config.setup_cmd else None
        verify_masked = mask_line(config.verify_repair_cmd) if config.verify_repair_cmd else None
        review_active = config.review_when != "never"
        if setup_masked:
            if not review_active:
                setup_note = "ignored (--review-when never)"
            elif is_exec:
                setup_note = "would run on host in candidate/" if config.dry_run else "runs on host in candidate/"
            elif verify_masked:
                setup_note = (
                    "would run on host in candidate/ for --verify-repair-cmd only; ignored in read-only review"
                    if config.dry_run
                    else "runs on host in candidate/ for --verify-repair-cmd only; ignored in read-only review"
                )
            else:
                setup_note = "ignored in read-only review"
            lines.append(f"  setup_cmd: /bin/sh -c {shlex.quote(setup_masked)} ({setup_note})")
        test_masked = mask_line(config.test_cmd) if config.test_cmd and config.test_cmd.strip() else None
        if test_masked:
            if not review_active:
                test_note = "ignored (--review-when never)"
            elif is_exec:
                test_note = "would be stated in REVIEW.md; not run by host" if config.dry_run else "stated in REVIEW.md; not run by host"
            else:
                test_note = "ignored in read-only review"
            lines.append(f"  test_cmd:  {test_masked} ({test_note})")
        if verify_masked:
            v_timeout = 300 if config.verify_timeout_seconds is None else int(config.verify_timeout_seconds)
            v_verb = "would run" if config.dry_run else "runs"
            lines.append(f"  verify_cmd: /bin/sh -c {shlex.quote(verify_masked)} ({v_verb} on host in disposable candidate/, timeout={format_duration(v_timeout)})")
        self.stream.write("\n".join(lines) + "\n")
        self.stream.flush()
        out: dict[str, Any] = {
            "kind": "local-unsigned", "builder_cmd": b_cmd, "reviewer_cmd": r_cmd,
            "builder_effort": b_effort,
            "reviewer_provider": config.reviewer.agent, "reviewer_model": config.reviewer.model,
            "reviewer_effort": r_effort,
        }
        if res_method is not None:
            out["reviewer_model_resolution"] = res_method
        if config.review_existing_base is not None:
            raw_b = config.review_existing_base
            out["review_existing_base"] = raw_b if (len(raw_b) == 40 and all(c in "0123456789abcdef" for c in raw_b)) else mask_line(raw_b, max_len=120)
        if setup_masked and review_active and (is_exec or verify_masked):
            out["setup_cmd"] = setup_masked
        if test_masked and is_exec and review_active:
            out["test_cmd"] = test_masked
        if verify_masked:
            out["verify_repair_cmd"] = verify_masked
            out["verify_timeout_seconds"] = 300 if config.verify_timeout_seconds is None else int(config.verify_timeout_seconds)
        if config.builder.env:
            out["builder_env_keys"] = [k for k, _ in config.builder.env]
        if config.reviewer.env:
            out["reviewer_env_keys"] = [k for k, _ in config.reviewer.env]
        if clean_pass:
            out["pass_env"] = list(clean_pass)
        if scope_obj is not None:
            out["repair_scope"] = scope_obj.to_report_dict()
        elif scope_masked:
            out["repair_scope_path"] = scope_masked
        if config.review_when != "always":
            from . import review_gate as review_gate_mod
            rw_mode, rw_lines, rw_bytes, rw_files = review_gate_mod.validate_review_policy(config)
            out["review_when"] = rw_mode
            if rw_mode == "auto":
                out["review_min_lines"] = rw_lines
                out["review_min_bytes"] = rw_bytes
                out["review_max_skip_files"] = rw_files
        return out
