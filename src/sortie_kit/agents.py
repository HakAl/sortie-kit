"""Agent CLI profiles, seat parsing, cross-family reviewer selection, and argv rendering."""
from __future__ import annotations

from importlib.resources import files
import json
import os
from pathlib import Path
import re
import shutil
from typing import Any, Callable

from .models import Refused, Seat
from .usage import NAMED as OUTPUT_FORMS

NAME_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}\Z")
MODEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@-]{0,127}\Z")
FAMILY_RE = re.compile(r"[a-z][a-z0-9_-]{0,31}\Z")

PLACEHOLDERS = ("{prompt}", "{model}", "{cwd}")
REVIEW_ORDER = ("claude", "codex", "agy")
PROFILE_LIMIT = 64 * 1024

ALLOWED_FIELDS = {
    "version", "name", "executable", "interactive_argv", "headless_argv",
    "headless_network_argv", "headless_output", "models", "default_model",
    "unlisted_family", "review_argv", "review_model", "review_output",
    "review_run_argv", "review_run_output",
}


def user_profiles_dir(home: Path | None = None) -> Path:
    base = Path(home) if home is not None else Path.home()
    return base / ".config" / "sortie-kit" / "agents"


def _check_template(argv: Any, field_name: str) -> tuple[str, ...] | None:
    if argv is None:
        return None
    if (
        not isinstance(argv, list)
        or not 2 <= len(argv) <= 64
        or any(not isinstance(a, str) or not a or len(a) > 512 or "\x00" in a for a in argv)
    ):
        raise Refused(f"{field_name} must be a list of 2..64 nonempty strings")
    for item in argv:
        if item not in PLACEHOLDERS and any(p in item for p in PLACEHOLDERS):
            raise Refused(f"{field_name}: placeholder must be a whole argument: {item!r}")
    if argv.count("{prompt}") != 1 or argv.count("{model}") != 1:
        raise Refused(f"{field_name} must contain {{prompt}} and {{model}} exactly once")
    if argv.count("{cwd}") > 1:
        raise Refused(f"{field_name} may contain {{cwd}} at most once")
    return tuple(argv)


def _check_output_form(value: Any, field_name: str) -> str | None:
    if value is None or value == "text":
        return None
    if not isinstance(value, str) or value not in OUTPUT_FORMS:
        raise Refused(f"{field_name}: unsupported output form {value!r}")
    return value


def validate_profile(value: Any, expected_name: str | None = None) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise Refused("agent profile must be a JSON object")
    extra = set(value) - ALLOWED_FIELDS
    if extra:
        raise Refused(f"unsupported agent profile fields: {sorted(extra)}")
    if value.get("version") != 1 or type(value.get("version")) is not int:
        raise Refused("agent profile version must be 1")
    name = value.get("name")
    if not isinstance(name, str) or not NAME_RE.fullmatch(name):
        raise Refused("agent profile name must be a short lowercase token")
    if expected_name is not None and name != expected_name:
        raise Refused(f"agent profile name {name!r} does not match file name {expected_name!r}")
    exe = value.get("executable")
    if (
        not isinstance(exe, str)
        or not exe
        or len(exe) > 1024
        or "\x00" in exe
        or exe.startswith("-")
        or ("/" in exe and not os.path.isabs(exe))
    ):
        raise Refused("agent profile executable must be a command name or absolute path")
    models = value.get("models")
    if not isinstance(models, dict) or len(models) > 256:
        raise Refused("agent profile models must be an object mapping model IDs to families")
    for m, fam in models.items():
        if not isinstance(m, str) or not MODEL_RE.fullmatch(m) or not isinstance(fam, str) or not FAMILY_RE.fullmatch(fam):
            raise Refused(f"invalid model/family entry in profile {name!r}")
    unlisted = value.get("unlisted_family")
    if unlisted is not None and (not isinstance(unlisted, str) or not FAMILY_RE.fullmatch(unlisted)):
        raise Refused(f"invalid unlisted_family in profile {name!r}")
    default_model = value.get("default_model")
    if default_model is not None and (not isinstance(default_model, str) or default_model not in models):
        raise Refused(f"default_model must be listed in models for profile {name!r}")
    headless = _check_template(value.get("headless_argv"), "headless_argv")
    headless_net = _check_template(value.get("headless_network_argv"), "headless_network_argv")
    if headless_net is not None and (headless is None or headless_net == headless):
        raise Refused("headless_network_argv requires a distinct headless_argv")
    review_argv = _check_template(value.get("review_argv"), "review_argv")
    review_model = value.get("review_model")
    if (review_argv is None) != (review_model is None):
        raise Refused("review_argv and review_model must be specified together")
    if review_model is not None:
        if not isinstance(review_model, str) or not MODEL_RE.fullmatch(review_model):
            raise Refused("invalid review_model")
        if review_model not in models and unlisted is None:
            raise Refused("review_model must be in models or profile must set unlisted_family")
    review_run_argv = _check_template(value.get("review_run_argv"), "review_run_argv")
    if review_run_argv is not None and review_model is None:
        raise Refused("review_run_argv requires review_model")
    return {
        "name": name,
        "executable": exe,
        "models": dict(models),
        "default_model": default_model,
        "unlisted_family": unlisted,
        "headless_argv": headless,
        "headless_network_argv": headless_net,
        "headless_output": _check_output_form(value.get("headless_output"), "headless_output"),
        "review_argv": review_argv,
        "review_model": review_model,
        "review_output": _check_output_form(value.get("review_output"), "review_output"),
        "review_run_argv": review_run_argv,
        "review_run_output": _check_output_form(value.get("review_run_output"), "review_run_output"),
    }


def load_profile(name: str, *, user_dir: Path | None = None) -> dict[str, Any]:
    if not isinstance(name, str) or not NAME_RE.fullmatch(name):
        raise Refused(f"invalid agent name: {name!r}")
    builtin_res = files("sortie_kit").joinpath("data", "agents", f"{name}.json")
    try:
        raw = builtin_res.read_bytes()
    except FileNotFoundError:
        raw = None
    if raw is not None:
        return validate_profile(json.loads(raw.decode("utf-8")), expected_name=name)
    udir = user_profiles_dir() if user_dir is None else Path(user_dir)
    path = udir / f"{name}.json"
    if not path.is_file():
        raise Refused(f"unknown agent profile: {name!r}")
    data = path.read_bytes()
    if len(data) > PROFILE_LIMIT:
        raise Refused(f"agent profile too large: {path}")
    return validate_profile(json.loads(data.decode("utf-8")), expected_name=name)


def list_builtin_names() -> tuple[str, ...]:
    return REVIEW_ORDER


def parse_seat_spec(spec: str) -> tuple[str, str | None]:
    if not isinstance(spec, str) or not spec.strip():
        raise Refused("seat spec cannot be empty; use AGENT or AGENT:MODEL")
    agent, sep, model = spec.strip().partition(":")
    agent = agent.strip().lower()
    if not NAME_RE.fullmatch(agent):
        raise Refused(f"invalid agent name in seat spec: {spec!r}")
    if not sep:
        return agent, None
    model = model.strip()
    if not model or not MODEL_RE.fullmatch(model):
        raise Refused(f"invalid model in seat spec: {spec!r}")
    return agent, model


def _resolve_family(profile: dict[str, Any], model: str, override: str | None) -> str:
    if override is not None:
        fam = override.strip().lower()
        if not FAMILY_RE.fullmatch(fam):
            raise Refused(f"invalid family override: {override!r}")
        return fam
    if model in profile["models"]:
        return profile["models"][model]
    if profile["unlisted_family"] is not None:
        return profile["unlisted_family"]
    raise Refused(f"unknown model family for {profile['name']}:{model}; pass --family")


def _find_executable(program: str, which: Callable[[str], str | None]) -> str:
    if os.path.isabs(program):
        if os.path.isfile(program) and os.access(program, os.X_OK):
            return program
        raise Refused(f"executable not found or not runnable: {program}")
    found = which(program)
    if not found:
        raise Refused(f"agent CLI {program!r} not found on PATH")
    return found


def resolve_builder(
    spec: str,
    *,
    network: bool = False,
    family_override: str | None = None,
    which: Callable[[str], str | None] = shutil.which,
    user_dir: Path | None = None,
) -> Seat:
    agent, model = parse_seat_spec(spec)
    profile = load_profile(agent, user_dir=user_dir)
    chosen_model = model or profile["default_model"] or profile["review_model"]
    if not chosen_model:
        raise Refused(f"builder {agent!r} has no default model; specify {agent}:MODEL")
    template = profile["headless_network_argv"] if network else profile["headless_argv"]
    if template is None:
        kind = "headless_network_argv" if network else "headless_argv"
        raise Refused(f"agent profile {agent!r} does not define {kind}")
    exe = _find_executable(profile["executable"], which)
    family = _resolve_family(profile, chosen_model, family_override)
    return Seat(
        role="builder",
        agent=agent,
        model=chosen_model,
        family=family,
        mode="builder",
        executable=exe,
        argv_template=template,
        output_form=profile["headless_output"],
    )


def resolve_reviewer(
    spec: str | None,
    builder: Seat,
    *,
    executable_review: bool = True,
    allow_same_family: bool = False,
    family_override: str | None = None,
    which: Callable[[str], str | None] = shutil.which,
    user_dir: Path | None = None,
) -> tuple[Seat, bool]:
    """Resolve an explicit reviewer spec or auto-pick a cross-family installed CLI.

    Returns (seat, same_family). Fails closed if executable_review=True and the
    chosen profile does not define review_run_argv.
    """
    if spec is not None:
        agent, model = parse_seat_spec(spec)
        profile = load_profile(agent, user_dir=user_dir)
        chosen_model = model or profile["review_model"]
        if not chosen_model:
            raise Refused(f"reviewer {agent!r} has no review_model; specify {agent}:MODEL")
        seat = _seat_for_reviewer_profile(profile, chosen_model, executable_review, family_override, which)
        same = seat.family == builder.family
        if same and not allow_same_family:
            raise Refused(
                f"reviewer {seat.agent}:{seat.model} shares family {seat.family!r} with builder; "
                "pick another family or pass --allow-same-family"
            )
        return seat, same

    # Auto-pick from built-in profiles: prefer other family with requested mode.
    candidates: list[tuple[bool, Seat]] = []
    for name in REVIEW_ORDER:
        profile = load_profile(name, user_dir=user_dir)
        model = profile["review_model"]
        if not model:
            continue
        if executable_review and profile["review_run_argv"] is None:
            continue
        if not executable_review and profile["review_argv"] is None:
            continue
        if not which(profile["executable"]):
            continue
        seat = _seat_for_reviewer_profile(profile, model, executable_review, None, which)
        same = seat.family == builder.family
        candidates.append((same, seat))
    other = [seat for same, seat in candidates if not same]
    if other:
        return other[0], False
    if candidates and allow_same_family:
        return candidates[0][1], True
    mode_label = "executable review (review_run_argv)" if executable_review else "read-only review"
    raise Refused(
        f"no installed cross-family reviewer available for {mode_label}; "
        "install another CLI, specify --reviewer, or pass --allow-same-family"
    )


def _seat_for_reviewer_profile(
    profile: dict[str, Any],
    model: str,
    executable_review: bool,
    family_override: str | None,
    which: Callable[[str], str | None],
) -> Seat:
    if executable_review:
        template = profile["review_run_argv"]
        if template is None:
            raise Refused(
                f"profile {profile['name']!r} has no sandboxed review_run_argv; "
                "use a sandboxed reviewer (claude, codex) or pass --reviewer-reads"
            )
        mode = "review-run"
        output_form = profile["review_run_output"]
    else:
        template = profile["review_argv"]
        if template is None:
            raise Refused(f"profile {profile['name']!r} has no review_argv")
        mode = "review-read"
        output_form = profile["review_output"]
    exe = _find_executable(profile["executable"], which)
    family = _resolve_family(profile, model, family_override)
    return Seat(
        role="reviewer",
        agent=profile["name"],
        model=model,
        family=family,
        mode=mode,
        executable=exe,
        argv_template=template,
        output_form=output_form,
    )


def render_argv(seat: Seat, *, prompt: str, cwd: Path) -> list[str]:
    """Expand whole-argument placeholders into a concrete argv list."""
    mapping = {"{prompt}": prompt, "{model}": seat.model, "{cwd}": str(cwd)}
    return [seat.executable] + [mapping.get(item, item) for item in seat.argv_template]
