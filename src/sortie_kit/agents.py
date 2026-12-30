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
from .sandbox_probe import validate_sandbox_local_sockets
from .seat_env import validate_profile_env, validate_seat_env
from .usage import NAMED as OUTPUT_FORMS

NAME_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}\Z")
MODEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@-]{0,127}\Z")
FAMILY_RE = re.compile(r"[a-z][a-z0-9_-]{0,31}\Z")

PLACEHOLDERS = ("{prompt}", "{model}", "{cwd}")
REVIEW_ORDER = ("claude", "agy", "codex")
BUILDER_ORDER = ("claude", "codex", "agy")
PROFILE_LIMIT = 64 * 1024

ALLOWED_FIELDS = {
    "version", "name", "executable", "interactive_argv", "headless_argv",
    "headless_network_argv", "headless_output", "models", "default_model",
    "unlisted_family", "review_argv", "review_model", "review_model_resolution",
    "review_output", "review_run_argv", "review_run_output", "effort_in_model_name",
    "sandbox_local_sockets", "env",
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


def _check_aliases(raw: Any, primary: str | None = None) -> tuple[str, ...]:
    items: list[str] = []
    if raw is not None:
        if not isinstance(raw, list) or not 1 <= len(raw) <= 32:
            raise Refused("review_model_resolution aliases must be a list of 1..32 valid model tokens")
        for a in raw:
            if not isinstance(a, str) or not MODEL_RE.fullmatch(a):
                raise Refused(f"invalid alias in review_model_resolution aliases: {a!r}")
            if a not in items:
                items.append(a)
    if primary is not None and primary not in items:
        items.insert(0, primary)
    return tuple(items)


def _check_review_resolution(value: Any, review_model: str | None) -> dict[str, Any] | None:
    if review_model is None:
        if value is not None:
            raise Refused("review_model_resolution requires review_model")
        return None
    if value is None:
        return {"method": "pin", "aliases": ()}
    if not isinstance(value, dict):
        raise Refused("review_model_resolution must be a JSON object")
    method = value.get("method")
    if method == "pin":
        if set(value) - {"method", "aliases"}:
            raise Refused("review_model_resolution pin takes no extra fields")
        return {"method": "pin", "aliases": _check_aliases(value.get("aliases"))}
    if method == "alias":
        extra = set(value) - {"method", "alias", "aliases", "family"}
        if extra:
            raise Refused(f"unsupported review_model_resolution fields: {sorted(extra)}")
        alias = value.get("alias")
        if not isinstance(alias, str) or not MODEL_RE.fullmatch(alias):
            raise Refused("review_model_resolution alias must be a valid model token")
        fam = value.get("family")
        if fam is not None and (not isinstance(fam, str) or not FAMILY_RE.fullmatch(fam)):
            raise Refused("invalid family in review_model_resolution")
        return {"method": "alias", "alias": alias, "aliases": _check_aliases(value.get("aliases"), primary=alias), "family": fam}
    raise Refused(f"unsupported review_model_resolution method: {method!r}")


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
    review_resolution = _check_review_resolution(value.get("review_model_resolution"), review_model)
    if review_resolution is not None:
        res_fam = review_resolution.get("family")
        if res_fam is not None and unlisted is not None and res_fam != unlisted:
            raise Refused(f"review_model_resolution family {res_fam!r} conflicts with unlisted_family {unlisted!r}")
        if review_resolution.get("method") == "alias" and res_fam is not None:
            for al in review_resolution["aliases"]:
                if al in models and models[al] != res_fam:
                    raise Refused(f"review_model_resolution alias {al!r} family {res_fam!r} conflicts with models entry {models[al]!r}")
    eimn = value.get("effort_in_model_name", False)
    if type(eimn) is not bool:
        raise Refused("effort_in_model_name must be a boolean")
    local_sockets = validate_sandbox_local_sockets(value.get("sandbox_local_sockets"))
    fams = set(models.values()) | ({unlisted} if unlisted else set()) | ({review_resolution["family"]} if review_resolution and review_resolution.get("family") else set())
    prof_env = validate_profile_env(value.get("env"), executable=exe, allowed_families=fams)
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
        "review_model_resolution": review_resolution,
        "review_output": _check_output_form(value.get("review_output"), "review_output"),
        "review_run_argv": review_run_argv,
        "review_run_output": _check_output_form(value.get("review_run_output"), "review_run_output"),
        "effort_in_model_name": eimn,
        "sandbox_local_sockets": local_sockets,
        "env": prof_env,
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


def _resolve_family(
    profile: dict[str, Any], model: str, override: str | None, *, resolution_family: str | None = None,
) -> str:
    known = profile["models"].get(model) or resolution_family or profile["unlisted_family"]
    if override is not None:
        fam = override.strip().lower()
        if not FAMILY_RE.fullmatch(fam):
            raise Refused(f"invalid family override: {override!r}")
        if known is not None and fam != known:
            raise Refused(f"family override {fam!r} conflicts with known family {known!r} for {profile['name']}:{model}")
        return fam
    if known is not None:
        return known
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
    res_cfg = profile.get("review_model_resolution") or {}
    aliases = tuple(res_cfg.get("aliases") or ())
    res_fam = res_cfg.get("family") if res_cfg.get("method") == "alias" and chosen_model in aliases else None
    family = _resolve_family(profile, chosen_model, family_override, resolution_family=res_fam)
    local_cfg = profile.get("sandbox_local_sockets")
    default_local_on = bool(local_cfg and local_cfg["kind"] == "claude-settings" and not network)
    seat = Seat(
        role="builder",
        agent=agent,
        model=chosen_model,
        family=family,
        mode="builder",
        executable=exe,
        argv_template=template,
        output_form=profile["headless_output"],
        model_is_alias=chosen_model in aliases,
        known_aliases=aliases,
        effort_in_model_name=profile["effort_in_model_name"],
        sandbox_local_sockets=local_cfg,
        local_sockets_enabled=default_local_on,
        network_enabled=bool(network),
        env=profile["env"],
    )
    validate_seat_env(seat)
    return seat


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
        agent, explicit_model = parse_seat_spec(spec)
        profile = load_profile(agent, user_dir=user_dir)
        seat = _seat_for_reviewer_profile(profile, explicit_model, executable_review, family_override, which)
        same = seat.family == builder.family
        if same and not allow_same_family:
            raise Refused(
                f"reviewer {seat.agent}:{seat.model} shares family {seat.family!r} with builder; "
                "pick another family or pass --allow-same-family"
            )
        return seat, same

    if family_override is not None:
        raise Refused("--family reviewer=FAMILY requires an explicit --reviewer")
    # Auto-pick from built-in profiles: prefer first cross-family match with requested mode.
    same_candidate: Seat | None = None
    for name in REVIEW_ORDER:
        profile = load_profile(name, user_dir=user_dir)
        if executable_review and profile["review_run_argv"] is None:
            continue
        if not executable_review and profile["review_argv"] is None:
            continue
        if not which(profile["executable"]):
            continue
        seat = _seat_for_reviewer_profile(profile, None, executable_review, None, which)
        if seat.family != builder.family:
            return seat, False
        if same_candidate is None:
            same_candidate = seat
    if same_candidate is not None and allow_same_family:
        return same_candidate, True
    mode_label = "executable review (review_run_argv)" if executable_review else "read-only review"
    raise Refused(
        f"no installed cross-family reviewer available for {mode_label}; "
        "install another CLI, specify --reviewer, or pass --allow-same-family"
    )


def resolve_standalone_reviewer(
    spec: str | None,
    *,
    executable_review: bool = True,
    family_override: str | None = None,
    which: Callable[[str], str | None] = shutil.which,
    user_dir: Path | None = None,
) -> Seat:
    """Resolve an explicit or auto-picked reviewer seat when no builder runs (review-only mode)."""
    if spec is not None:
        agent, explicit_model = parse_seat_spec(spec)
        profile = load_profile(agent, user_dir=user_dir)
        return _seat_for_reviewer_profile(profile, explicit_model, executable_review, family_override, which)
    if family_override is not None:
        raise Refused("--family reviewer=FAMILY requires an explicit --reviewer")
    for name in REVIEW_ORDER:
        profile = load_profile(name, user_dir=user_dir)
        if executable_review and profile["review_run_argv"] is None:
            continue
        if not executable_review and profile["review_argv"] is None:
            continue
        if not which(profile["executable"]):
            continue
        return _seat_for_reviewer_profile(profile, None, executable_review, None, which)
    mode_label = "executable review (review_run_argv)" if executable_review else "read-only review"
    raise Refused(f"no installed reviewer CLI available for {mode_label}; install claude, agy, or codex, or specify --reviewer")


def resolve_auto_builder(
    *,
    exclude_family: str | None = None,
    network: bool = False,
    allow_same_family: bool = False,
    which: Callable[[str], str | None] = shutil.which,
    user_dir: Path | None = None,
) -> tuple[Seat, bool]:
    """Auto-pick an installed builder CLI (preferring a different family than exclude_family)."""
    same_candidate: Seat | None = None
    last_err: Refused | None = None
    for name in BUILDER_ORDER:
        profile = load_profile(name, user_dir=user_dir)
        if not which(profile["executable"]):
            continue
        try:
            seat = resolve_builder(name, network=network, which=which, user_dir=user_dir)
        except Refused as exc:
            last_err = exc
            continue
        if exclude_family is None or seat.family != exclude_family:
            return seat, False
        if same_candidate is None:
            same_candidate = seat
    if same_candidate is not None:
        if allow_same_family:
            return same_candidate, True
        raise Refused(
            f"only {same_candidate.agent} ({same_candidate.family}) is installed for both review and repair; "
            f"re-run with --allow-same-family to repair with {same_candidate.agent}, or install another CLI"
        )
    if last_err is not None:
        raise last_err
    raise Refused("no installed builder CLI available for --fix; install claude, codex, or agy, or pass --builder")


def _seat_for_reviewer_profile(
    profile: dict[str, Any],
    explicit_model: str | None,
    executable_review: bool,
    family_override: str | None,
    which: Callable[[str], str | None],
) -> Seat:
    if executable_review:
        template = profile["review_run_argv"]
        if template is None:
            raise Refused(
                f"profile {profile['name']!r} has no sandboxed review_run_argv; "
                "use a sandboxed reviewer (claude, codex, agy) or pass --reviewer-reads"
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
    res_cfg = profile["review_model_resolution"]
    aliases = tuple(res_cfg.get("aliases") or ())
    if explicit_model is not None:
        model, method = explicit_model, "explicit"
        res_family = res_cfg.get("family") if res_cfg.get("method") == "alias" and model in aliases else None
    elif res_cfg.get("method") == "alias":
        model, method, res_family = res_cfg["alias"], "alias", res_cfg.get("family")
    else:
        model, method, res_family = profile["review_model"], "pin", None
    family = _resolve_family(profile, model, family_override, resolution_family=res_family)
    local_cfg = profile.get("sandbox_local_sockets") if executable_review else None
    default_local_on = bool(local_cfg and local_cfg["kind"] == "claude-settings")
    seat = Seat(
        role="reviewer",
        agent=profile["name"],
        model=model,
        family=family,
        mode=mode,
        executable=exe,
        argv_template=template,
        output_form=output_form,
        model_resolution=method,
        model_is_alias=(method == "alias") or (model in aliases),
        known_aliases=aliases,
        effort_in_model_name=profile["effort_in_model_name"],
        sandbox_local_sockets=local_cfg,
        local_sockets_enabled=default_local_on,
        env=profile["env"],
    )
    validate_seat_env(seat)
    return seat


def render_argv(seat: Seat, *, prompt: str, cwd: Path) -> list[str]:
    """Expand whole-argument placeholders and runtime local-socket settings into a concrete argv list."""
    mapping = {"{prompt}": prompt, "{model}": seat.model, "{cwd}": str(cwd)}
    return [seat.executable] + [mapping.get(item, item) for item in seat.effective_template(cwd=cwd)]
