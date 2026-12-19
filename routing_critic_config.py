"""Configuration for the pre-launch routing critic (audit gate) upstream."""
from __future__ import annotations

from dataclasses import dataclass, field
import math
import os
import re
import types
from typing import Any, Mapping
from urllib.parse import urlsplit, urlunsplit

DEFAULT_API_KEY_ENV = "HUB_ROUTING_CRITIC_API_KEY"
PROTOCOL_PATHS: dict[str, str] = {
    "chat_completions": "/chat/completions",
    "responses": "/responses",
}
ALLOWED_REASONING_EFFORTS: frozenset[str] = frozenset({"none", "minimal", "low", "medium", "high"})

FIELD_NAMES: tuple[str, ...] = (
    "enabled",
    "protocol",
    "base_url",
    "model",
    "api_key_env",
    "extra_headers",
    "reasoning_effort",
    "use_env_proxy",
    "timeout_sec",
    "max_concurrency",
    "max_input_chars",
    "max_output_tokens",
)

_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})

_RESERVED_HEADERS: frozenset[str] = frozenset({
    "authorization",
    "proxy-authorization",
    "host",
    "cookie",
    "content-length",
    "content-type",
    "connection",
    "transfer-encoding",
    "te",
    "trailer",
    "upgrade",
    "keep-alive",
    "expect",
    "accept-encoding",
})

# Process-control, interpreter and Hub location variables are never valid
# credential references: a profile must not be able to read or rewrite them.
FORBIDDEN_ENV_NAMES: frozenset[str] = frozenset({
    "PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "COMSPEC",
    "HOME", "HOMEPATH", "HOMEDRIVE", "USERPROFILE", "USERNAME",
    "APPDATA", "LOCALAPPDATA", "PROGRAMFILES", "PROGRAMDATA",
    "TEMP", "TMP", "TMPDIR", "SHELL", "TERM", "LANG", "LC_ALL",
    "PWD", "OLDPWD", "PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP",
    "VIRTUAL_ENV", "NODE_OPTIONS", "LD_PRELOAD", "LD_LIBRARY_PATH",
    "DYLD_INSERT_LIBRARIES", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
    "NO_PROXY", "HUB_DATA_DIR", "HUB_PROFILES_PATH", "HUB_DESKTOP_APP_DIR",
    "HUB_DESKTOP_APP_BRIDGE_ID",
})

_ENV_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_HEADER_RE = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")

# The subset above that names process, interpreter or Hub location state rather
# than a credential.  Scanning an invalid saved section must never widen the
# scrub registry with one of these: registering PATH would strip the child PATH.
FORBIDDEN_PROCESS_ENV_NAMES: frozenset[str] = FORBIDDEN_ENV_NAMES


def _clean_headers(value: Mapping[str, Any] | object) -> dict[str, dict[str, str]]:
    """A fresh, plain and mutable copy of the header map, environment names only."""
    cleaned: dict[str, dict[str, str]] = {}
    if not isinstance(value, Mapping):
        return cleaned
    for name, spec in value.items():
        if isinstance(name, str) and isinstance(spec, Mapping) and isinstance(spec.get("env"), str):
            cleaned[name] = {"env": spec["env"]}
    return cleaned


def _freeze_headers(value: object) -> Mapping[str, Mapping[str, str]]:
    """Deep-freeze the header map so a frozen config cannot be mutated through it."""
    return types.MappingProxyType({
        name: types.MappingProxyType({"env": spec["env"]})
        for name, spec in _clean_headers(value).items()
    })


def _is_plain_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _valid_env_identifier(value: object) -> bool:
    return (isinstance(value, str) and len(value) <= 128
            and _ENV_RE.fullmatch(value) is not None)


def _valid_header_value(value: object) -> bool:
    """A value that can be sent as an HTTP header without smuggling controls."""
    if not isinstance(value, str) or not value.strip():
        return False
    return not any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def _forbidden_envs(extra: frozenset[str]) -> frozenset[str]:
    names = {name.upper() for name in FORBIDDEN_ENV_NAMES}
    names.add("HUB_REVIEWER_API_KEY")
    for name in extra:
        if isinstance(name, str) and name.strip():
            names.add(name.strip().upper())
    return frozenset(names)


@dataclass(frozen=True)
class RoutingCriticConfig:
    enabled: bool = False
    protocol: str = "chat_completions"
    base_url: str = ""
    model: str = ""
    api_key_env: str = DEFAULT_API_KEY_ENV
    _malformed_extra_headers: bool = field(default=False, init=False, repr=False)
    extra_headers: Mapping[str, Mapping[str, str]] = field(default_factory=dict, repr=False)
    reasoning_effort: str | None = None
    use_env_proxy: bool = False
    timeout_sec: float = 15.0
    max_concurrency: int = 6
    max_input_chars: int = 24000
    max_output_tokens: int = 2048

    def __post_init__(self) -> None:
        # A frozen dataclass is only shallowly immutable: the header map would still be
        # writable through the attribute.  Freeze it once, here, for every construction
        # path (validate_config, load_config and a caller's direct construction).
        try:
            _validate_extra_headers(self.extra_headers)
        except ValueError:
            object.__setattr__(self, "_malformed_extra_headers", True)
        object.__setattr__(self, "extra_headers", _freeze_headers(self.extra_headers))

    @property
    def endpoint(self) -> str:
        base = self.base_url.strip() if isinstance(self.base_url, str) else ""
        if not base:
            return ""
        try:
            url = urlsplit(base)
            url.port  # noqa: B018 - validates an explicitly configured port
        except ValueError:
            return ""
        if url.scheme not in ("http", "https") or not url.hostname:
            return ""
        suffix = PROTOCOL_PATHS.get(self.protocol)
        if suffix is None:
            return ""
        path = url.path.rstrip("/")
        for existing in PROTOCOL_PATHS.values():
            if path.endswith(existing):
                path = path[:-len(existing)]
                break
        return urlunsplit((url.scheme, url.netloc, path + suffix, "", ""))

    @property
    def protected_env_names(self) -> frozenset[str]:
        names = {DEFAULT_API_KEY_ENV}
        if isinstance(self.api_key_env, str) and self.api_key_env.strip():
            names.add(self.api_key_env.strip().upper())
        for spec in self.extra_headers.values():
            if isinstance(spec, Mapping) and isinstance(spec.get("env"), str):
                env_name = spec["env"].strip()
                if env_name:
                    names.add(env_name.upper())
        return frozenset(names)


def _validate_base_url(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("routing_critic.base_url must be a string")
    base = value.strip()
    if len(base) > 512:
        raise ValueError("routing_critic.base_url is too long")
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 or ch == "\\" for ch in base):
        raise ValueError("routing_critic.base_url contains forbidden characters")
    if not base:
        return ""
    if "?" in base or "#" in base:
        raise ValueError("routing_critic.base_url must not carry a query or fragment")
    try:
        url = urlsplit(base)
        port = url.port
    except ValueError:
        raise ValueError("routing_critic.base_url is invalid") from None
    if url.scheme not in ("http", "https") or not url.hostname:
        raise ValueError("routing_critic.base_url must be absolute")
    if url.username is not None or url.password is not None:
        raise ValueError("routing_critic.base_url must not carry user information")
    if port == 0:
        raise ValueError("routing_critic.base_url has an invalid port")
    if url.scheme == "http" and url.hostname.lower() not in _LOOPBACK_HOSTS:
        raise ValueError("routing_critic.base_url must use https outside loopback")
    return base


def canonical_base_url(value: object) -> str:
    try:
        url = urlsplit(_validate_base_url(value))
    except ValueError:
        return ""
    if not url.hostname:
        return ""
    host = url.hostname.lower()
    if ":" in host:
        host = f"[{host}]"
    if url.port and url.port != (443 if url.scheme == "https" else 80):
        host += f":{url.port}"
    return urlunsplit((url.scheme, host, url.path.rstrip("/"), "", ""))


def _validate_model(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("routing_critic.model must be a string")
    model = value.strip()
    if len(model) > 160:
        raise ValueError("routing_critic.model is too long")
    if _has_control_chars(model):
        raise ValueError("routing_critic.model contains control characters")
    return model


def _validate_extra_headers(value: object) -> dict[str, dict[str, str]]:
    if not isinstance(value, Mapping):
        raise ValueError("routing_critic.extra_headers must be an object")
    if len(value) > 8:
        raise ValueError("routing_critic.extra_headers has too many entries")
    headers: dict[str, dict[str, str]] = {}
    seen: set[str] = set()
    for name, spec in value.items():
        if (not isinstance(name, str) or len(name) > 128
                or _HEADER_RE.fullmatch(name) is None):
            raise ValueError("routing_critic.extra_headers has an invalid name")
        if name.lower() in seen:
            raise ValueError("routing_critic.extra_headers has duplicate names")
        if name.lower() in _RESERVED_HEADERS:
            raise ValueError("routing_critic.extra_headers uses a reserved header")
        if not isinstance(spec, Mapping) or set(spec) != {"env"}:
            raise ValueError("routing_critic.extra_headers values must reference an environment variable")
        env_name = spec["env"]
        if not _valid_env_identifier(env_name):
            raise ValueError("routing_critic.extra_headers references an invalid environment variable")
        seen.add(name.lower())
        headers[name] = {"env": env_name}
    return headers


def validate_config(
    raw: Mapping[str, Any],
    *,
    forbidden_env_names: frozenset[str] = frozenset(),
) -> RoutingCriticConfig:
    """Validate one saved routing_critic section. Messages never echo values."""
    if not isinstance(raw, Mapping):
        raise ValueError("routing_critic must be an object")
    if set(raw) - set(FIELD_NAMES):
        raise ValueError("routing_critic contains unknown fields")

    enabled = raw.get("enabled", False)
    if not isinstance(enabled, bool):
        raise ValueError("routing_critic.enabled must be a boolean")

    protocol = raw.get("protocol", "chat_completions")
    if not isinstance(protocol, str) or protocol not in PROTOCOL_PATHS:
        raise ValueError("routing_critic.protocol must be chat_completions or responses")

    base_url = _validate_base_url(raw.get("base_url", ""))
    model = _validate_model(raw.get("model", ""))

    api_key_env = raw.get("api_key_env", DEFAULT_API_KEY_ENV)
    if not _valid_env_identifier(api_key_env):
        raise ValueError("routing_critic.api_key_env must be an environment variable name")

    extra_headers = _validate_extra_headers(raw.get("extra_headers", {}))

    reasoning_effort = raw.get("reasoning_effort", None)
    if reasoning_effort is not None and (
        not isinstance(reasoning_effort, str) or reasoning_effort not in ALLOWED_REASONING_EFFORTS
    ):
        raise ValueError("routing_critic.reasoning_effort is invalid")

    use_env_proxy = raw.get("use_env_proxy", False)
    if not isinstance(use_env_proxy, bool):
        raise ValueError("routing_critic.use_env_proxy must be a boolean")

    timeout_sec = raw.get("timeout_sec", 15.0)
    if not _is_number(timeout_sec) or not math.isfinite(timeout_sec) or not 0.5 <= timeout_sec <= 30.0:
        raise ValueError("routing_critic.timeout_sec must be between 0.5 and 30")

    max_concurrency = raw.get("max_concurrency", 6)
    if not _is_plain_int(max_concurrency) or not 1 <= max_concurrency <= 16:
        raise ValueError("routing_critic.max_concurrency must be an integer between 1 and 16")

    max_input_chars = raw.get("max_input_chars", 24000)
    if not _is_plain_int(max_input_chars) or not 4096 <= max_input_chars <= 65536:
        raise ValueError("routing_critic.max_input_chars must be an integer between 4096 and 65536")

    max_output_tokens = raw.get("max_output_tokens", 2048)
    if not _is_plain_int(max_output_tokens) or not 128 <= max_output_tokens <= 8192:
        raise ValueError("routing_critic.max_output_tokens must be an integer between 128 and 8192")

    blocked = _forbidden_envs(forbidden_env_names)
    if api_key_env.upper() in blocked:
        raise ValueError("routing_critic.api_key_env is a protected variable")
    for spec in extra_headers.values():
        if spec["env"].upper() in blocked:
            raise ValueError("routing_critic.extra_headers references a protected variable")

    config = RoutingCriticConfig(
        enabled=enabled,
        protocol=protocol,
        base_url=base_url,
        model=model,
        api_key_env=api_key_env,
        extra_headers=extra_headers,
        reasoning_effort=reasoning_effort,
        use_env_proxy=use_env_proxy,
        timeout_sec=float(timeout_sec),
        max_concurrency=max_concurrency,
        max_input_chars=max_input_chars,
        max_output_tokens=max_output_tokens,
    )
    if config.enabled and (not config.base_url or not config.endpoint or not config.model):
        raise ValueError("Enabled routing_critic requires a valid endpoint and model")
    return config


def load_config(
    raw_profiles: Mapping[str, Any],
    *,
    forbidden_env_names: frozenset[str] = frozenset(),
) -> RoutingCriticConfig:
    """A malformed section disables the critic while preserving ordinary startup."""
    try:
        if not isinstance(raw_profiles, Mapping):
            return RoutingCriticConfig()
        raw = raw_profiles.get("routing_critic")
        if raw is None:
            return RoutingCriticConfig()
        return validate_config(raw, forbidden_env_names=forbidden_env_names)
    except Exception:
        return RoutingCriticConfig()


def serialize_config(config: RoutingCriticConfig) -> dict[str, Any]:
    """The console's copy: exact field set, environment names only, never values."""
    return {
        "enabled": config.enabled,
        "protocol": config.protocol,
        "base_url": config.base_url,
        "model": config.model,
        "api_key_env": config.api_key_env,
        "extra_headers": _clean_headers(config.extra_headers),
        "reasoning_effort": config.reasoning_effort,
        "use_env_proxy": config.use_env_proxy,
        "timeout_sec": float(config.timeout_sec),
        "max_concurrency": config.max_concurrency,
        "max_input_chars": config.max_input_chars,
        "max_output_tokens": config.max_output_tokens,
    }


def referenced_env_names(raw: object) -> frozenset[str]:
    """Every environment name a saved section could read, even if it is otherwise invalid.

    Process and interpreter variables are filtered out: a section like
    ``{"api_key_env": "PATH"}`` is invalid and must never register ``PATH`` in the
    monotonic scrub registry (that would strip a child's own PATH).  ``HUB_REVIEWER_API_KEY``
    stays in the result because the name itself is a secret reference.
    """
    names: set[str] = {DEFAULT_API_KEY_ENV}
    try:
        if isinstance(raw, RoutingCriticConfig):
            return raw.protected_env_names - FORBIDDEN_PROCESS_ENV_NAMES
        candidate = raw
        if isinstance(raw, Mapping):
            inner = raw.get("routing_critic")
            if isinstance(inner, Mapping):
                candidate = inner
        if isinstance(candidate, Mapping):
            for env_name in _candidate_env_names(candidate):
                names.add(env_name)
    except Exception:
        pass
    return frozenset(names)


def _candidate_env_names(raw: Mapping[str, Any]) -> set[str]:
    names: set[str] = set()
    api_key_env = raw.get("api_key_env")
    if isinstance(api_key_env, str):
        candidate = api_key_env.strip().upper()
        if len(candidate) <= 128 and _ENV_RE.fullmatch(candidate):
            names.add(candidate)
    headers = raw.get("extra_headers")
    if isinstance(headers, Mapping):
        for spec in headers.values():
            if not isinstance(spec, Mapping):
                continue
            env_name = spec.get("env")
            if isinstance(env_name, str):
                candidate = env_name.strip().upper()
                if len(candidate) <= 128 and _ENV_RE.fullmatch(candidate):
                    names.add(candidate)
    return {name for name in names if name not in FORBIDDEN_PROCESS_ENV_NAMES}


def credentials_available(
    config: RoutingCriticConfig,
    environ: Mapping[str, str] | None = None,
    *, secrets: Any = None,
) -> bool:
    """Whether every referenced credential exists, without exposing any of them."""
    env = os.environ if environ is None else environ
    try:
        if secrets is not None and environ is None:
            if not _valid_header_value(secrets.resolve_key(config)[0]):
                return False
        elif config.api_key_env and not _valid_header_value(env.get(config.api_key_env, "")):
            return False
        for spec in config.extra_headers.values():
            if not _valid_header_value(env.get(spec["env"], "")):
                return False
    except Exception:
        return False
    return True


def is_configured(config: RoutingCriticConfig) -> bool:
    return bool(config.endpoint) and isinstance(config.model, str) and bool(config.model.strip())
