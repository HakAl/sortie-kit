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


def validate_test_cmd(value: str | None) -> str | None:
    if value is None:
        return None
    if len(value) > MAX_TEST_CMD_LEN:
        raise Refused(f"--test-cmd must be at most {MAX_TEST_CMD_LEN} characters")
    if "`" in value:
        raise Refused("--test-cmd must not contain backticks")
    from .mask import NO_TEXT, UNSEEN
    if not value.isprintable() or NO_TEXT in value or UNSEEN.search(value):
        raise Refused("--test-cmd must contain only printable characters and plain spaces")
    return value if value.strip() else None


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

    @property
    def effort(self) -> str:
        return extract_effort(self.argv_template, self.model if self.effort_in_model_name else "")

    @property
    def is_alias(self) -> bool:
        return self.model_is_alias or self.model_resolution == "alias"

    @property
    def skip_model_names(self) -> tuple[str, ...]:
        return self.known_aliases or ((self.model,) if self.is_alias else ())

    def display_argv(self) -> str:
        """Human-readable command line with placeholders left intact (no prompt secrets)."""
        return shlex.join([self.executable, *self.argv_template])

    def to_dict(self) -> dict[str, Any]:
        from .mask import FLAG_SECRET, LEFT_OUT, mask_line
        masked_argv: list[str] = []
        mask_next = False
        for item in self.argv_template:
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
        r_effort = config.reviewer.effort
        lines = [
            "sortie-kit v2 (local unsigned admission)",
            f"  repo:      {config.repo}",
            f"  direction: {config.direction_path}",
            f"  builder:   {config.builder.agent}:{config.builder.model} ({config.builder.family})",
            f"             {b_cmd}",
            f"  reviewer:  provider={config.reviewer.agent}, model={config.reviewer.model}, "
            f"effort={r_effort}, resolution={res_label} ({config.reviewer.family}, {config.reviewer.mode})",
            f"             {r_cmd}",
            f"  budget:    {format_duration(config.duration_seconds)} total, "
            f"{format_duration(config.review_limit_seconds)}/review, max_repairs={config.max_repairs}",
        ]
        if config.same_family_review:
            lines.append("  warning:   same-family review (builder and reviewer share model family)")
        is_exec = config.reviewer.mode == "review-run"
        if is_exec:
            lines.append("  isolation: reviewer runs inside a disposable scratch copy under its CLI sandbox")
        if config.reviewer.agent == "agy":
            lines.append("  note:      agy built-in web search runs outside the sandbox; reviewed text can leave the machine in a query")
        setup_masked = mask_line(config.setup_cmd) if config.setup_cmd else None
        if setup_masked:
            setup_note = ("would run on host in candidate/" if config.dry_run else "runs on host in candidate/") if is_exec else "ignored in read-only review"
            lines.append(f"  setup_cmd: /bin/sh -c {shlex.quote(setup_masked)} ({setup_note})")
        test_masked = mask_line(config.test_cmd) if config.test_cmd and config.test_cmd.strip() else None
        if test_masked:
            test_note = ("would be stated in REVIEW.md; not run by host" if config.dry_run else "stated in REVIEW.md; not run by host") if is_exec else "ignored in read-only review"
            lines.append(f"  test_cmd:  {test_masked} ({test_note})")
        self.stream.write("\n".join(lines) + "\n")
        self.stream.flush()
        out: dict[str, Any] = {
            "kind": "local-unsigned", "builder_cmd": b_cmd, "reviewer_cmd": r_cmd,
            "reviewer_provider": config.reviewer.agent, "reviewer_model": config.reviewer.model,
            "reviewer_effort": r_effort,
        }
        if res_method is not None:
            out["reviewer_model_resolution"] = res_method
        if setup_masked and is_exec:
            out["setup_cmd"] = setup_masked
        if test_masked and is_exec:
            out["test_cmd"] = test_masked
        return out
