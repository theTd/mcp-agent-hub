"""Configuration for the independent approval reviewer upstream."""
from dataclasses import asdict, dataclass, field
import re
from urllib.parse import urlsplit, urlunsplit

PROTOCOL_PATHS = {"chat_completions": "/chat/completions", "responses": "/responses"}
SUPPORTED_ENGINES = ("omp", "agy", "doubao", "claude", "codex", "qoder", "kimi")
ENGINES = frozenset(SUPPORTED_ENGINES)
NATIVE_AUTO_ENGINES = frozenset({"claude", "codex", "qoder"})
DEFAULT_ENGINES = {engine: True for engine in SUPPORTED_ENGINES}


@dataclass(frozen=True)
class BackendConfig:
    protocol: str = "chat_completions"
    base_url: str = ""
    model: str = ""
    api_key_env: str = "HUB_REVIEWER_API_KEY"
    extra_headers: dict = field(default_factory=dict, repr=False)
    reasoning_effort: str | None = None
    use_env_proxy: bool = True

    @property
    def protected_env_names(self):
        return frozenset({self.api_key_env.upper(), "HUB_REVIEWER_API_KEY"} | {
            value["env"].upper() for value in self.extra_headers.values()
            if isinstance(value, dict) and isinstance(value.get("env"), str)
        })

    @property
    def endpoint(self):
        url = urlsplit(self.base_url)
        path = url.path.rstrip("/")
        suffix = PROTOCOL_PATHS[self.protocol]
        for existing in PROTOCOL_PATHS.values():
            if path.endswith(existing):
                path = path[:-len(existing)]
                break
        return urlunsplit((url.scheme, url.netloc, path + suffix, url.query, ""))


@dataclass(frozen=True)
class ReviewerConfig:
    enabled: bool = False
    default_enabled: bool = False
    engines: dict = field(default_factory=lambda: dict(DEFAULT_ENGINES))
    backend: BackendConfig = field(default_factory=BackendConfig)
    review_timeout_sec: float = 45
    queue_wait_sec: float = 20
    max_inflight_total: int = 4
    max_auto_approvals_per_session: int = 30
    min_confidence: float = 0.8
    # Layered gate (plan §6.11): `legacy` keeps the old behaviour, `shadow` runs the new gate but
    # never presses a key, `layered` lets the lanes decide. Old configs load with the default.
    gate_mode: str = "layered"
    # Whether an escalation answered by the parent must carry a principle to be reusable.
    require_parent_principle: bool = True
    # Low-risk (deterministic) auto approvals are capped apart from the model's own quota.
    max_low_risk_auto_per_session: int = 120


@dataclass(frozen=True)
class ReviewerOptIn:
    enabled: bool = False
    notes: str = ""
    max_auto_approvals: int | None = None


def _fields(raw, cls):
    if not isinstance(raw, dict) or set(raw) - set(cls.__dataclass_fields__):
        raise ValueError("Invalid approval_reviewer fields")
    return raw


def _number(value, lo, hi, *, integer=False):
    return type(value) in ((int,) if integer else (int, float)) and lo <= value <= hi


def normalize_opt_in(raw):
    if raw is None or type(raw) is bool:
        return asdict(ReviewerOptIn(enabled=raw is True))
    if not isinstance(raw, dict) or "enabled" not in raw:
        raise ValueError("approval_reviewer must be a boolean or an object with enabled")
    opt = ReviewerOptIn(**_fields(raw, ReviewerOptIn))
    if (type(opt.enabled) is not bool or not isinstance(opt.notes, str) or len(opt.notes) > 2000
            or opt.max_auto_approvals is not None
            and not _number(opt.max_auto_approvals, 0, 1000, integer=True)):
        raise ValueError("Invalid approval_reviewer options")
    return asdict(opt)


def canonical_base_url(value):
    """The endpoint a saved credential is bound to: scheme, host, port and path only."""
    url = urlsplit(str(value or "").strip())
    if url.scheme not in ("http", "https") or not url.hostname:
        return ""
    scheme = url.scheme.lower()
    host = url.hostname.lower()
    port = url.port
    default_port = (scheme == "https" and port == 443) or (scheme == "http" and port == 80)
    netloc = host if port is None or default_port else f"{host}:{port}"
    if ":" in host:
        netloc = f"[{host}]" if port is None or default_port else f"[{host}]:{port}"
    return urlunsplit((scheme, netloc, url.path.rstrip("/"), "", ""))


def _validate_engines(raw):
    if not isinstance(raw, dict):
        raise ValueError("approval_reviewer.engines must be an object")
    engines = {}
    for engine, enabled in raw.items():
        name = str(engine).strip().lower()
        if name in engines:
            raise ValueError("Duplicate approval reviewer engine")
        if name in ENGINES:
            if type(enabled) is not bool:
                raise ValueError(f"approval_reviewer.engines.{name} must be a boolean")
            engines[name] = enabled
        else:
            raise ValueError("Unknown approval reviewer engine")
    for engine in ("claude", "codex", "qoder", "kimi"):
        engines.setdefault(engine, True)
    for engine in SUPPORTED_ENGINES:
        engines.setdefault(engine, False)
    return engines


GATE_MODES = ("legacy", "shadow", "layered")


def validate_config(raw, *, strict_headers=False):
    """Validate the saved section. `strict_headers` is the PUT contract: env references only."""
    fields = dict(_fields(raw, ReviewerConfig))
    engines = _validate_engines(fields.pop("engines", DEFAULT_ENGINES))
    backend = BackendConfig(**_fields(fields.pop("backend", {}), BackendConfig))
    cfg = ReviewerConfig(engines=engines, backend=backend, **fields)
    if type(cfg.enabled) is not bool:
        raise ValueError("approval_reviewer.enabled must be a boolean")
    if type(cfg.default_enabled) is not bool:
        raise ValueError("approval_reviewer.default_enabled must be a boolean")
    if not all((
        _number(cfg.review_timeout_sec, 0.01, 300),
        _number(cfg.queue_wait_sec, 0.01, 300),
        _number(cfg.max_inflight_total, 1, 32, integer=True),
        _number(cfg.max_auto_approvals_per_session, 0, 1000, integer=True),
        _number(cfg.min_confidence, 0, 1),
    )):
        raise ValueError("Invalid approval reviewer limits")
    if not isinstance(cfg.gate_mode, str) or cfg.gate_mode not in GATE_MODES:
        raise ValueError("approval_reviewer.gate_mode must be legacy, shadow or layered")
    if type(cfg.require_parent_principle) is not bool:
        raise ValueError("approval_reviewer.require_parent_principle must be a boolean")
    if not _number(cfg.max_low_risk_auto_per_session, 0, 1000, integer=True):
        raise ValueError(
            "approval_reviewer.max_low_risk_auto_per_session must be an integer between 0 and 1000")
    if (not isinstance(backend.protocol, str) or backend.protocol not in PROTOCOL_PATHS
            or not all(isinstance(value, str) for value in (backend.base_url, backend.model, backend.api_key_env))
            or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", backend.api_key_env)
            or backend.reasoning_effort not in (None, "none", "minimal", "low", "medium", "high", "xhigh")
            or type(backend.use_env_proxy) is not bool
            or not isinstance(backend.extra_headers, dict)):
        raise ValueError("Invalid approval reviewer backend")
    try:
        url = urlsplit(backend.base_url)
        port = url.port
    except ValueError:
        raise ValueError("Invalid approval reviewer endpoint") from None
    if backend.base_url and (
        url.scheme not in ("http", "https") or not url.hostname or port == 0
        or url.username is not None or url.password is not None
        or any(ch in backend.base_url for ch in ("?", "#", chr(92)))
        or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in backend.base_url)
    ):
        raise ValueError("Invalid approval reviewer endpoint")
    if cfg.enabled and (not backend.base_url or not backend.model.strip()):
        raise ValueError("Enabled approval reviewer requires an endpoint and model")
    header_names = set()
    for name, value in backend.extra_headers.items():
        env_value = isinstance(value, dict) and set(value) == {"env"} and isinstance(value["env"], str)
        if (not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", name)
                or name.lower() in header_names
                or name.lower() in {"authorization", "host", "content-length", "transfer-encoding",
                                    "proxy-authorization", "connection", "upgrade"}
                or not (not strict_headers and isinstance(value, str)
                        and not any(ord(ch) < 32 or ord(ch) == 127 for ch in value)
                        or env_value and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", value["env"]))):
            raise ValueError("Invalid approval reviewer request header")
        header_names.add(name.lower())
    return cfg


def load_config(raw_profiles):
    """A malformed section disables reviews while preserving ordinary Hub startup."""
    try:
        value = raw_profiles.get("approval_reviewer", {})
        return validate_config(value)
    except (AttributeError, TypeError, ValueError):
        return ReviewerConfig()


def serialize_config(cfg, *, redact_headers=True):
    """The console's copy: static legacy headers are never echoed, only marked as redacted."""
    data = asdict(cfg)
    headers = {}
    for name, value in cfg.backend.extra_headers.items():
        headers[name] = {"redacted": True} if redact_headers and isinstance(value, str) else value
    data["backend"]["extra_headers"] = headers
    return data


def engine_meta(cfg):
    return [
        {"engine": engine, "supported": True, "enabled": bool(cfg.engines.get(engine)),
         **({"reason": "仅显式 approval_mode=ask 生效；默认原生 auto 的升级请求仍交回主 Agent"}
            if engine in NATIVE_AUTO_ENGINES else {})}
        for engine in SUPPORTED_ENGINES
    ]
