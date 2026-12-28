"""Per-seat environment allowlists and profile env validation for credential isolation."""
from __future__ import annotations

import os
from pathlib import Path
import re
from typing import Any, Mapping
from urllib.parse import urlsplit

from .models import Refused

ENV_KEY_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}\Z")
MAX_PROFILE_ENV_ITEMS = 32
MAX_PASS_ENV_ITEMS = 64
MAX_PROFILE_ENV_VAL = 2048

PROVIDER_PREFIXES: dict[str, tuple[str, ...]] = {
    "claude": ("ANTHROPIC_", "CLAUDE_"),
    "codex": ("OPENAI_", "CODEX_"),
    "agy": ("AGY_", "GEMINI_"),
}
PROVIDER_EXACT: dict[str, frozenset[str]] = {
    "agy": frozenset({"GOOGLE_API_KEY"}),
}
# Cloud-hosted provider selectors excluded from default allowlist so providers are never half-passed;
# callers opt in with --pass-env naming the full selector + companion set.
PROVIDER_CLOUD_SELECTORS: frozenset[str] = frozenset({
    "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY",
    "ANTHROPIC_VERTEX_PROJECT_ID", "ANTHROPIC_BEDROCK_BASE_URL",
    "ANTHROPIC_FOUNDRY_BASE_URL", "ANTHROPIC_FOUNDRY_RESOURCE", "ANTHROPIC_FOUNDRY_API_KEY",
    "CLAUDE_CODE_SKIP_BEDROCK_AUTH", "CLAUDE_CODE_SKIP_VERTEX_AUTH", "CLAUDE_CODE_SKIP_FOUNDRY_AUTH",
})
PROXY_URL_KEYS: frozenset[str] = frozenset({"HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"})

COMMON_EXACT: frozenset[str] = frozenset({
    "PATH", "HOME", "USER", "LOGNAME", "SHELL", "LANG", "TERM", "COLORTERM",
    "LC_ALL", "LC_CTYPE", "LC_MESSAGES", "LC_COLLATE", "LC_MONETARY", "LC_NUMERIC", "LC_TIME",
    "TZ", "TMPDIR", "TMP", "TEMP", "PWD", "SHLVL", "NO_COLOR", "FORCE_COLOR", "CI",
    "EDITOR", "VISUAL", "PAGER",
    "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_RUNTIME_DIR",
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "NODE_EXTRA_CA_CERTS", "CURL_CA_BUNDLE",
    "GOPATH", "GOMODCACHE", "GOCACHE", "GOTOOLCHAIN", "GOROOT", "GOBIN", "CGO_ENABLED",
    "CARGO_HOME", "RUSTUP_HOME",
    "VIRTUAL_ENV", "PYTHONPATH", "PYTHONUTF8", "PYTHONDONTWRITEBYTECODE", "PYTHONIOENCODING", "UV_CACHE_DIR",
    "NPM_CONFIG_CACHE", "NODE_PATH", "NVM_DIR",
    "MANPATH", "INFOPATH", "DISPLAY", "WAYLAND_DISPLAY",
})
BUILDER_GIT_IDENTITY: frozenset[str] = frozenset({
    "GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL",
})

# Controller-owned keys that a profile's optional "env" map may never override.
RESERVED_PROFILE_ENV_EXACT: frozenset[str] = frozenset({
    "PATH", "HOME", "USER", "LOGNAME", "SHELL", "TMPDIR", "TMP", "TEMP", "PWD",
    "PYTHONPATH", "NODE_PATH", "NODE_OPTIONS", "PYTHONSTARTUP", "BASH_ENV", "ENV",
    "CODEX_HOME", "CLAUDE_CONFIG_DIR", "SORTIE_TEMP_DIR",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "NODE_EXTRA_CA_CERTS", "CURL_CA_BUNDLE",
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY",
})
RESERVED_PROFILE_ENV_PREFIXES: tuple[str, ...] = ("GIT_", "LD_", "DYLD_", "XDG_")

KNOWN_DROPPED_EXACT: frozenset[str] = frozenset({
    "SETUPTOOLS_SCM_PRETEND_VERSION", "COMPOSER_ROOT_VERSION",
    "AWS_REGION", "AWS_DEFAULT_REGION", "AWS_PROFILE", "AWS_BEARER_TOKEN_BEDROCK",
    "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN",
    "CLOUD_ML_REGION", "GOOGLE_GENAI_USE_VERTEXAI", "GOOGLE_APPLICATION_CREDENTIALS",
    "JAVA_HOME", "CC", "CXX", "PKG_CONFIG_PATH", "SDKROOT", "DEVELOPER_DIR",
    "HOMEBREW_PREFIX", "NPM_CONFIG_REGISTRY", "NODE_OPTIONS", "GIT_CONFIG_GLOBAL",
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
}) | PROVIDER_CLOUD_SELECTORS
KNOWN_DROPPED_PREFIXES: tuple[str, ...] = ("PIP_", "GOOGLE_CLOUD_", "AZURE_OPENAI_")


def bucket_for(executable: str, family: str | None = None) -> str | None:
    """Resolve credential bucket: CLI executable owns auth; custom wrappers fall back to family."""
    exe = Path(executable).name.lower()
    if exe in PROVIDER_PREFIXES:
        return exe
    fam = (family or "").strip().lower()
    if fam == "claude":
        return "claude"
    if fam == "gpt":
        return "codex"
    if fam == "gemini":
        return "agy"
    return None


def seat_bucket(seat: Any) -> str | None:
    return bucket_for(seat.executable, getattr(seat, "family", None))


def _is_common_allowed(key_up: str, *, allow_builder_git: bool = False) -> bool:
    if key_up in COMMON_EXACT:
        return True
    return allow_builder_git and key_up in BUILDER_GIT_IDENTITY


def _is_provider_allowed(key_up: str, bucket: str | None) -> bool:
    if bucket not in PROVIDER_PREFIXES or key_up in PROVIDER_CLOUD_SELECTORS:
        return False
    return key_up.startswith(PROVIDER_PREFIXES[bucket]) or key_up in PROVIDER_EXACT.get(bucket, frozenset())


def _has_proxy_credentials(val: str) -> bool:
    if "@" in val or "?" in val or "#" in val:
        return True
    try:
        u = urlsplit(val)
    except ValueError:
        return True
    return u.username is not None or u.password is not None or bool(u.query) or bool(u.fragment)


def is_reserved_env_key(key_up: str) -> bool:
    return key_up in RESERVED_PROFILE_ENV_EXACT or key_up.startswith(RESERVED_PROFILE_ENV_PREFIXES) or key_up == "CLAUDE_CODE_SUBPROCESS_ENV_SCRUB"


def _is_reserved_profile_key(key_up: str) -> bool:
    return key_up in RESERVED_PROFILE_ENV_EXACT or key_up.startswith(RESERVED_PROFILE_ENV_PREFIXES)


def validate_pass_env(names: Any, *, base_env: Mapping[str, str] | None = None) -> tuple[str, ...]:
    """Validate repeatable --pass-env NAME list: exact POSIX names (case kept), no patterns, no reserved keys."""
    if not names:
        return ()
    src = os.environ if base_env is None else base_env
    out: list[str] = []
    for raw in names:
        if not isinstance(raw, str) or not ENV_KEY_RE.fullmatch(raw):
            raise Refused(f"invalid --pass-env name {raw!r}; pass exact variable names (no patterns or prefixes)")
        ku = raw.upper()
        if is_reserved_env_key(ku):
            raise Refused(f"--pass-env cannot pass reserved variable {raw!r}")
        if "PROXY" in ku and raw in src and _has_proxy_credentials(src[raw]):
            raise Refused(f"--pass-env {raw!r} has a proxy value with credentials, query, or fragment")
        if raw not in out:
            out.append(raw)
    if len(out) > MAX_PASS_ENV_ITEMS:
        raise Refused(f"at most {MAX_PASS_ENV_ITEMS} --pass-env names are allowed")
    return tuple(out)


def validate_pass_env_against_seats(pass_env: tuple[str, ...], seats: tuple[Any, ...]) -> None:
    """Refuse any --pass-env name colliding (case-insensitively) with a seat's pinned profile env."""
    if not pass_env:
        return
    for seat in seats:
        pinned = {k.upper(): k for k, _ in tuple(getattr(seat, "env", ()) or ())}
        if not pinned:
            continue
        prof = getattr(seat, "agent", "profile")
        for name in pass_env:
            nu = name.upper()
            if nu in pinned:
                raise Refused(
                    f"--pass-env {name!r} collides with profile {prof!r} pinned env variable {pinned[nu]!r}"
                )


def _validate_override_item(k: Any, v: Any, bucket: str | None) -> str:
    if not isinstance(k, str) or not ENV_KEY_RE.fullmatch(k) or not isinstance(v, str) or "\x00" in v:
        raise Refused(f"invalid seat env override {k!r}")
    ku = k.upper()
    if _is_reserved_profile_key(ku):
        raise Refused(f"seat env override {k!r} cannot override controller-owned variable")
    if "PROXY" in ku and _has_proxy_credentials(v):
        raise Refused(f"seat env override {k!r} has a proxy value with credentials, query, or fragment")
    if ku == "CLAUDE_CODE_SUBPROCESS_ENV_SCRUB" and v != "1":
        raise Refused("seat env override cannot disable CLAUDE_CODE_SUBPROCESS_ENV_SCRUB")
    if not (_is_common_allowed(ku) or _is_provider_allowed(ku, bucket)):
        raise Refused(f"seat env override {k!r} is not permitted for bucket {bucket!r}")
    return ku


def validate_seat_env(seat: Any) -> None:
    """Validate seat.env overrides against the resolved seat's actual provider bucket."""
    bucket = seat_bucket(seat)
    for k, v in tuple(getattr(seat, "env", ()) or ()):
        _validate_override_item(k, v, bucket)


def dropped_known_env(
    seats: tuple[Any, ...], *, pass_env: tuple[str, ...] = (),
    base_env: Mapping[str, str] | None = None,
) -> tuple[list[str], list[str], int]:
    """Return (passable_names, reserved_names, other_dropped_count) for caller env vars not passed."""
    src = os.environ if base_env is None else base_env
    passed = set(pass_env)
    buckets = [seat_bucket(s) for s in seats]
    has_builder = any(getattr(s, "mode", None) == "builder" for s in seats)
    passable: list[str] = []
    reserved: list[str] = []
    other_count = 0
    for k, v in sorted(src.items()):
        ku = k.upper()
        if ku in PROXY_URL_KEYS:
            if _has_proxy_credentials(v):
                reserved.append(k)
            continue
        if k in passed:
            continue
        if _is_common_allowed(ku, allow_builder_git=has_builder) or any(_is_provider_allowed(ku, b) for b in buckets):
            continue
        if ku in KNOWN_DROPPED_EXACT or ku.startswith(KNOWN_DROPPED_PREFIXES):
            if is_reserved_env_key(ku):
                reserved.append(k)
            else:
                passable.append(k)
        else:
            other_count += 1
    return passable, reserved, other_count


def validate_profile_env(
    raw: Any, *, executable: str, allowed_families: set[str] | None = None,
) -> tuple[tuple[str, str], ...]:
    """Validate optional profile 'env' mapping against strict allowlist and reserved-key rules."""
    if raw is None:
        return ()
    if not isinstance(raw, dict) or len(raw) > MAX_PROFILE_ENV_ITEMS:
        raise Refused(f"profile env must be an object with at most {MAX_PROFILE_ENV_ITEMS} entries")
    exe_bucket = bucket_for(executable, None)
    fam_buckets = {bucket_for("", f) for f in (allowed_families or set())} - {None}
    if exe_bucket is not None:
        buckets: set[str | None] = {exe_bucket}
    elif len(fam_buckets) == 1:
        buckets = set(fam_buckets)
    else:
        buckets = {None}
    seen_upper: set[str] = set()
    items: list[tuple[str, str]] = []
    for k, v in raw.items():
        if not isinstance(k, str) or not ENV_KEY_RE.fullmatch(k):
            raise Refused(f"invalid environment variable name in profile env: {k!r}")
        if not isinstance(v, str) or len(v) > MAX_PROFILE_ENV_VAL or "\x00" in v:
            raise Refused(f"invalid environment variable value for {k!r} in profile env")
        ku = k.upper()
        if ku in seen_upper:
            raise Refused(f"duplicate environment variable {k!r} in profile env")
        seen_upper.add(ku)
        if _is_reserved_profile_key(ku):
            raise Refused(f"profile env cannot override controller-owned variable {k!r}")
        if "PROXY" in ku and _has_proxy_credentials(v):
            raise Refused(f"profile env variable {k!r} has a proxy value with credentials, query, or fragment")
        if ku == "CLAUDE_CODE_SUBPROCESS_ENV_SCRUB" and v != "1":
            raise Refused("profile env cannot disable CLAUDE_CODE_SUBPROCESS_ENV_SCRUB")
        if not all(_is_common_allowed(ku) or _is_provider_allowed(ku, b) for b in buckets):
            raise Refused(f"profile env variable {k!r} is not allowed for this profile's provider bucket")
        items.append((k, v))
    return tuple(items)


def build_bucket_env(
    bucket: str | None,
    *,
    base_env: Mapping[str, str] | None = None,
    review_tmp: str | None = None,
    allow_builder_git: bool = False,
    overrides: tuple[tuple[str, str], ...] = (),
    pass_env: tuple[str, ...] = (),
) -> dict[str, str]:
    """Build a strict allowlisted environment dict for one provider bucket or setup_cmd."""
    src = os.environ if base_env is None else base_env
    clean_pass = validate_pass_env(pass_env, base_env=src)
    override_upper = {k.upper(): k for k, _ in overrides}
    for name in clean_pass:
        nu = name.upper()
        if nu in override_upper:
            raise Refused(f"--pass-env {name!r} collides with pinned env variable {override_upper[nu]!r}")
    out: dict[str, str] = {}
    for k, v in src.items():
        ku = k.upper()
        if review_tmp is not None and ku.startswith("GIT_"):
            continue
        if ku in PROXY_URL_KEYS and _has_proxy_credentials(v):
            continue
        if _is_common_allowed(ku, allow_builder_git=allow_builder_git and review_tmp is None) or _is_provider_allowed(ku, bucket):
            out[k] = v
    for name in clean_pass:
        if name in src:
            nu = name.upper()
            for existing in [ek for ek in out if ek.upper() == nu]:
                del out[existing]
            out[name] = src[name]
    for k, v in overrides:
        ku = _validate_override_item(k, v, bucket)
        for existing in [ek for ek in out if ek.upper() == ku]:
            del out[existing]
        out[k] = v
    if bucket == "claude":
        for existing in [ek for ek in out if ek.upper() == "CLAUDE_CODE_SUBPROCESS_ENV_SCRUB"]:
            del out[existing]
        out["CLAUDE_CODE_SUBPROCESS_ENV_SCRUB"] = "1"
    if review_tmp is not None:
        for existing in [ek for ek in out if ek.upper() in ("GIT_TERMINAL_PROMPT", "TMPDIR", "TMP", "TEMP")]:
            del out[existing]
        out.update(GIT_TERMINAL_PROMPT="0", TMPDIR=review_tmp, TMP=review_tmp, TEMP=review_tmp)
    return out


def build_seat_env(
    seat: Any, *, base_env: Mapping[str, str] | None = None, review_tmp: str | None = None,
    pass_env: tuple[str, ...] = (),
) -> dict[str, str]:
    """Build the isolated environment for a builder, repair, reviewer, or probe seat."""
    clean_pass = validate_pass_env(pass_env, base_env=base_env)
    validate_pass_env_against_seats(clean_pass, (seat,))
    return build_bucket_env(
        seat_bucket(seat),
        base_env=base_env,
        review_tmp=review_tmp,
        allow_builder_git=(review_tmp is None and getattr(seat, "mode", None) == "builder"),
        overrides=tuple(getattr(seat, "env", ()) or ()),
        pass_env=clean_pass,
    )


def build_setup_cmd_env(
    tmp_path: str, *, base_env: Mapping[str, str] | None = None, pass_env: tuple[str, ...] = (),
) -> dict[str, str]:
    """Build an isolated environment for setup_cmd with zero provider or host credentials."""
    return build_bucket_env(None, base_env=base_env, review_tmp=tmp_path, allow_builder_git=False, pass_env=pass_env)
