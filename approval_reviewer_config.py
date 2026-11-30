"""Configuration for the independent approval reviewer upstream."""
from dataclasses import asdict, dataclass, field
import re
from urllib.parse import urlsplit, urlunsplit

PROTOCOL_PATHS = {"chat_completions": "/chat/completions", "responses": "/responses"}
ENGINES = frozenset({"omp", "agy", "doubao"})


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
            value["env"].upper() for value in self.extra_headers.values() if isinstance(value, dict)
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
    backend: BackendConfig = field(default_factory=BackendConfig)
    review_timeout_sec: float = 45
    queue_wait_sec: float = 20
    max_inflight_total: int = 4
    max_auto_approvals_per_session: int = 30
    min_confidence: float = 0.8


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


def validate_config(raw):
    fields = dict(_fields(raw, ReviewerConfig))
    backend = BackendConfig(**_fields(fields.pop("backend", {}), BackendConfig))
    cfg = ReviewerConfig(backend=backend, **fields)
    if type(cfg.enabled) is not bool or not all((
        _number(cfg.review_timeout_sec, 0.01, 300),
        _number(cfg.queue_wait_sec, 0.01, 300),
        _number(cfg.max_inflight_total, 1, 32, integer=True),
        _number(cfg.max_auto_approvals_per_session, 0, 1000, integer=True),
        _number(cfg.min_confidence, 0, 1),
    )):
        raise ValueError("Invalid approval reviewer limits")
    if (not isinstance(backend.protocol, str) or backend.protocol not in PROTOCOL_PATHS
            or not all(isinstance(value, str) for value in (backend.base_url, backend.model, backend.api_key_env))
            or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", backend.api_key_env)
            or backend.reasoning_effort not in (None, "none", "minimal", "low", "medium", "high", "xhigh")
            or type(backend.use_env_proxy) is not bool
            or not isinstance(backend.extra_headers, dict)):
        raise ValueError("Invalid approval reviewer backend")
    url = urlsplit(backend.base_url)
    try:
        url.port
    except ValueError:
        raise ValueError("Invalid approval reviewer endpoint port") from None
    if backend.base_url and (
        url.scheme not in ("http", "https") or not url.hostname or url.username or url.password
        or url.query or url.fragment or any(ch.isspace() for ch in backend.base_url)
    ):
        raise ValueError("Invalid approval reviewer endpoint")
    if cfg.enabled and (not backend.base_url or not backend.model.strip()):
        raise ValueError("Enabled approval reviewer requires an endpoint and model")
    for name, value in backend.extra_headers.items():
        env_value = isinstance(value, dict) and set(value) == {"env"} and isinstance(value["env"], str)
        if (not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", name)
                or name.lower() in {"authorization", "host", "content-length", "transfer-encoding"}
                or not (isinstance(value, str) and not any(ord(ch) < 32 or ord(ch) == 127 for ch in value)
                        or env_value and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", value["env"]))):
            raise ValueError("Invalid approval reviewer request header")
    return cfg


def load_config(raw_profiles):
    """A malformed section disables reviews while preserving ordinary Hub startup."""
    try:
        value = raw_profiles.get("approval_reviewer", {})
        return validate_config(value)
    except (AttributeError, TypeError, ValueError):
        return ReviewerConfig()
