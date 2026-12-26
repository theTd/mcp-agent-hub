"""Pre-launch routing audit gate: one synchronous review per spawn, a pass cache, override tokens.

The hub asks this coordinator before an agent spawn takes a slot or starts a process. A
``MATCH`` / ``OVERRIDE`` / ``UNCERTAIN`` verdict lets the launch go on; ``WARNING`` and
``HIGH_RISK`` refuse it, and the refusal mints a one-time ``review_token`` the parent may
spend on the exact same spec with an explicit ``routing_override_reason``. Every fault
(disabled mid-review, timeout, transport, schema, unsafe output, a full critic) fails open:
the review is ``unreviewed`` with a ``reason_code`` and the launch proceeds.
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import dataclass, field
import hashlib
import json
import logging
import re
import secrets
import time
from typing import Any, Awaitable, Callable, Mapping, Sequence

from routing_critic_backend import (
    ALLOWED_BASIS,
    ALLOWED_VERDICTS,
    CriticFailure,
    RoutingCriticBackend,
    RoutingDecision,
    is_plain_single_line,  # noqa: F401 - re-exported: one shared text policy
    is_safe_plain_text,
    is_valid_utf8_text,  # noqa: F401
    looks_unsafe,  # noqa: F401
)
from routing_critic_config import RoutingCriticConfig
from routing_critic_context import (
    InputTooLargeError,
    RoutingContext,
    RoutingPrompt,
    RoutingRequest,
    build_prompt,
)

ReviewKey = tuple[str, str]
ReviewRow = dict[str, Any]
PersistReview = Callable[[ReviewRow], Awaitable[None]]

# Historical rows keep their codes (pending-era codes such as queue_expired stay readable).
ALL_REASON_CODES: frozenset[str] = frozenset({
    "overloaded", "missing_key", "missing_header", "invalid_config",
    "input_too_large", "timeout", "network_error", "auth_error",
    "quota_exhausted", "http_error", "response_too_large",
    "invalid_json", "invalid_schema", "unsafe_output",
    "cancelled", "queue_expired", "launch_failed", "hub_restarted",
    "disabled_during_review", "config_changed", "internal_error",
})
# Historical advisory dispositions stay readable; the gate itself only writes kept_with_reason.
ALLOWED_DISPOSITIONS: frozenset[str] = frozenset({
    "adopted", "kept_with_reason", "extra_verification",
})
PASS_VERDICTS: frozenset[str] = frozenset({"MATCH", "OVERRIDE", "UNCERTAIN"})
BLOCKING_VERDICTS: frozenset[str] = frozenset({"WARNING", "HIGH_RISK"})

PRELAUNCH_REVIEW_PREFIX = "prelaunch-"
PRELAUNCH_TURN_ID = "gate"
MAX_OVERRIDE_REASON_CHARS = 300
PASS_CACHE_TTL_SEC = 300.0
OVERRIDE_TOKEN_TTL_SEC = 15 * 60.0

_MAX_PASS_CACHE = 512
_MAX_OVERRIDE_TOKENS = 2048
_MAX_TERMINAL = 2048
_TERMINAL_TTL_SEC = 15 * 60
_MAX_OUTBOX = 512
_MAX_SAVE_RETRIES = 5
_PERSIST_BACKOFF_START = 0.05
_PERSIST_BACKOFF_CAP = 2.0
_TOKEN_PATTERN = re.compile(r"rtok_[A-Za-z0-9_-]{16,64}")

NEXT_ACTIONS_SINGLE = (
    "Prefer following the recommendation: skip the spawn if the review/companion is "
    "unnecessary, or reroute to the recommended engine/model/thinking_level and call "
    "spawn_subagent again (without review_token). If this is a false positive or must keep "
    "the current route, retry the exact same spec with review_token and a non-empty "
    "single-line routing_override_reason."
)
NEXT_ACTIONS_BATCH = (
    "No subagents in this batch were started. Follow the recommendation on flagged spec(s) "
    "(drop unnecessary review/companion specs, reroute, or add review_token + "
    "routing_override_reason) and resubmit; unchanged passing specs are cached for 5 minutes."
)

# Echo policy: a whole-field copy matters from 12 normalized characters, a verbatim
# slice from 40 ASCII (24 CJK-heavy) characters.
_WHOLE_FIELD_COPY_CHARS = 12
_ASCII_COPY_WINDOW = 40
_CJK_COPY_WINDOW = 24

# Short dispatch vocabulary that legitimately appears in both the prompt and the
# verdict; a field that is exactly one of these terms is not a copy of untrusted text.
_ALLOWED_SHARED_TERMS: frozenset[str] = frozenset({
    "visual design", "视觉设计", "astra/low", "astra", "codex", "claude",
    "gpt-5", "gpt-5-codex", "reasoning", "code review", "reviewer",
    "high", "medium", "low", "minimal",
})

_CONFIG_IDENTITY_FIELDS = (
    "protocol", "base_url", "model", "api_key_env", "extra_headers",
    "reasoning_effort", "use_env_proxy",
)

_LOGGER = logging.getLogger(__name__)


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


def _cjk_heavy(value: str) -> bool:
    if not value:
        return False
    cjk = sum(1 for ch in value if ord(ch) >= 0x2E80)
    return cjk * 2 >= len(value)


def _normalize_for_copy(value: str) -> str:
    return " ".join(value.split()).lower()


def _echoes_raw_fields(decision: RoutingDecision, raw_fields: tuple[str, ...]) -> bool:
    """Reject decisions that copy a verbatim slice of untrusted dispatch text.

    A whole-field copy is caught from 12 normalized characters; a long verbatim slice
    from 40 ASCII / 24 CJK-heavy characters.  Short shared routing vocabulary
    ("Visual Design", "视觉设计", "Astra/low") is explicitly allowed in both directions.
    """
    for decision_value in (decision.reason, decision.recommendation):
        normalized = _normalize_for_copy(decision_value)
        if not normalized or normalized in _ALLOWED_SHARED_TERMS:
            continue
        for raw in raw_fields:
            raw_normalized = _normalize_for_copy(raw)
            if not raw_normalized:
                continue
            if len(raw_normalized) >= _WHOLE_FIELD_COPY_CHARS and normalized == raw_normalized:
                return True
            window = _CJK_COPY_WINDOW if _cjk_heavy(raw_normalized) else _ASCII_COPY_WINDOW
            if len(raw_normalized) < window or len(normalized) < window:
                continue
            for index in range(len(normalized) - window + 1):
                if normalized[index:index + window] in raw_normalized:
                    return True
    return False


# ---------------------------------------------------------------------------- spec identity


def compute_spec_hash(
    *,
    agent_type: object,
    engine: object,
    effective_model: object,
    effective_thinking_level: object,
    task: object,
    brief_markdown: object,
    routing_reason: object,
    user_directive: object,
    cwd: object,
    routing_context_digest: object,
    extra_args: Sequence[object] = (),
) -> str:
    """Canonical SHA-256 of everything the audit judged; an override must match it exactly."""
    canonical = {
        "agent_type": _text(agent_type).strip(),
        "engine": _text(engine).strip().lower(),
        "effective_model": _text(effective_model).strip(),
        "effective_thinking_level": _text(effective_thinking_level).strip(),
        "task": _text(task),
        "brief_markdown": _text(brief_markdown),
        "routing_reason": _text(routing_reason),
        "user_directive": _text(user_directive),
        "cwd": _text(cwd),
        "routing_context_digest": _text(routing_context_digest),
        "extra_args": [str(arg) for arg in (extra_args or ())],
    }
    encoded = json.dumps(canonical, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8", "surrogatepass")).hexdigest()


def request_spec_hash(request: RoutingRequest, *, cwd: str, context: RoutingContext,
                      extra_args: Sequence[object] = ()) -> str:
    return compute_spec_hash(
        agent_type=request.agent_type, engine=request.engine,
        effective_model=request.model, effective_thinking_level=request.thinking_level,
        task=request.task, brief_markdown=request.brief_markdown,
        routing_reason=request.routing_reason, user_directive=request.user_directive,
        cwd=cwd, routing_context_digest=context.digest, extra_args=extra_args,
    )


# ---------------------------------------------------------------------------- override input


def validate_override_reason(reason: object) -> str:
    """Minimal check, by design: non-empty, one line of safe plain text, at most 300 chars."""
    if not isinstance(reason, str):
        raise ValueError("routing_override_reason must be a string")
    trimmed = reason.strip()
    if not trimmed:
        raise ValueError("routing_override_reason must not be empty")
    if not is_safe_plain_text(trimmed):
        raise ValueError(
            "routing_override_reason must be one line of plain text "
            "(no control characters, markup, commands or credentials)")
    if len(trimmed) > MAX_OVERRIDE_REASON_CHARS:
        raise ValueError(
            f"routing_override_reason is too long (at most {MAX_OVERRIDE_REASON_CHARS} characters)")
    return trimmed


def validate_override_pair(review_token: object, reason: object) -> tuple[str | None, str | None]:
    """Anti-bypass pairing: both or neither; an override can never be pre-filled on a first spawn.

    A blank string counts as absent (HTTP clients and form fields send "" for "not set").
    """
    if isinstance(review_token, str) and not review_token.strip():
        review_token = None
    if isinstance(reason, str) and not reason.strip():
        reason = None
    if review_token is None and reason is None:
        return None, None
    if review_token is None:
        raise ValueError(
            "routing_override_reason needs review_token: an override is only accepted as the second "
            "step after a routing_audit_rejected refusal. Spawn without it first.")
    if reason is None:
        raise ValueError(
            "review_token needs a non-empty single-line routing_override_reason explaining why the "
            "refused route must be kept.")
    if not isinstance(review_token, str) or not _TOKEN_PATTERN.fullmatch(review_token):
        raise ValueError(
            "review_token is invalid: pass the review_token from the routing_audit_rejected error "
            "unchanged, or omit it to run a fresh routing audit.")
    return review_token, validate_override_reason(reason)


# ---------------------------------------------------------------------------- refusal shape


class RoutingAuditRejected(Exception):
    """A pre-launch refusal; ``payload`` is the structured, top-ordered body for the parent."""

    def __init__(self, payload: Mapping[str, Any]) -> None:
        self.payload = dict(payload)
        super().__init__(json.dumps(self.payload, ensure_ascii=False))


def _projected_text(value: object) -> str | None:
    """Project one stored string, dropping anything that is not safe plain text."""
    if not isinstance(value, str):
        return None
    return value if is_safe_plain_text(value) else None


def selected_route(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "agent_type": row.get("agent_type"),
        "engine": row.get("engine"),
        "effective_model": row.get("effective_model"),
        "effective_thinking_level": row.get("effective_thinking_level"),
    }


def refusal_entry(row: Mapping[str, Any], token: str) -> dict[str, Any]:
    return {
        "verdict": row.get("verdict"),
        "reason": _projected_text(row.get("reason")),
        "recommendation": _projected_text(row.get("recommendation")),
        "review_id": row.get("session_id"),
        "review_token": token,
        "selected": selected_route(row),
    }


def single_refusal_payload(row: Mapping[str, Any], token: str) -> dict[str, Any]:
    return {"error": "routing_audit_rejected", **refusal_entry(row, token),
            "next_actions": NEXT_ACTIONS_SINGLE}


def batch_refusal_payload(rejected: list[dict[str, Any]], passed_count: int) -> dict[str, Any]:
    return {
        "error": "routing_audit_rejected",
        "rejected_count": len(rejected),
        "passed_count": passed_count,
        "rejected_specs": rejected,
        "next_actions": NEXT_ACTIONS_BATCH,
    }


# ---------------------------------------------------------------------------- projection


def project_review(row: Mapping[str, Any]) -> dict[str, Any]:
    """The canonical wire projection: only the fields a verdict actually carries."""
    status = row.get("status")
    base = {
        "session_id": row.get("session_id"),
        "turn_id": row.get("turn_id"),
        "status": status,
        # Only a complete review may ever project a verdict; a pending or unreviewed
        # row that carries a stale verdict must not look like a decision.
        "verdict": row.get("verdict") if status == "complete" else None,
        "reason_code": row.get("reason_code"),
        "directive_source": row.get("directive_source"),
    }
    if status != "complete":
        return base
    verdict = base["verdict"]
    if verdict == "OVERRIDE":
        basis = row.get("basis")
        base["basis"] = basis if isinstance(basis, str) and basis in ALLOWED_BASIS else None
        base["reason"] = _projected_text(row.get("reason"))
    elif verdict == "UNCERTAIN":
        base["reason"] = _projected_text(row.get("reason"))
    elif verdict in BLOCKING_VERDICTS:
        base["reason"] = _projected_text(row.get("reason"))
        base["recommendation"] = _projected_text(row.get("recommendation"))
        disposition = row.get("disposition")
        if disposition is None:
            base["disposition"] = None
        else:
            base["disposition"] = {
                "value": disposition if isinstance(disposition, str) and disposition in ALLOWED_DISPOSITIONS else None,
                "reason": _projected_text(row.get("disposition_reason")),
                "recorded_at": row.get("disposition_at"),
            }
        launched = row.get("launched_session_id")
        base["overridden"] = bool(launched) and disposition == "kept_with_reason"
        base["review_id"] = row.get("review_id") or row.get("session_id")
    return base


# ---------------------------------------------------------------------------- override tokens


@dataclass
class OverrideGrant:
    token: str
    spec_hash: str
    review_key: ReviewKey
    caller_key: str
    verdict: str
    row: ReviewRow = field(repr=False)
    expires_at: float = 0.0


class OverrideTokens:
    """One-time tokens: TTL-bound, LRU-capped, bound to spec, refused review and caller."""

    def __init__(self, *, ttl_sec: float = OVERRIDE_TOKEN_TTL_SEC,
                 max_entries: int = _MAX_OVERRIDE_TOKENS,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._ttl = float(ttl_sec)
        self._max = int(max_entries)
        self._clock = clock
        self._grants: OrderedDict[str, OverrideGrant] = OrderedDict()
        self._spent: OrderedDict[str, None] = OrderedDict()

    def __len__(self) -> int:
        self._expire()
        return len(self._grants)

    def _expire(self) -> None:
        now = self._clock()
        for token in [t for t, grant in self._grants.items() if grant.expires_at <= now]:
            del self._grants[token]

    def mint(self, *, spec_hash: str, review_key: ReviewKey, caller_key: str,
             row: Mapping[str, Any]) -> str:
        self._expire()
        token = "rtok_" + secrets.token_urlsafe(24)
        self._grants[token] = OverrideGrant(
            token=token, spec_hash=spec_hash, review_key=review_key, caller_key=caller_key,
            verdict=str(row.get("verdict")), row=dict(row),
            expires_at=self._clock() + self._ttl)
        while len(self._grants) > self._max:
            self._grants.popitem(last=False)
        return token

    def check(self, token: str, *, spec_hash: str, caller_key: str) -> OverrideGrant:
        """Validate without spending; raises ValueError naming exactly what is wrong."""
        grant = self._grants.get(token)
        if grant is None:
            if token in self._spent:
                raise ValueError(
                    "review_token was already used: each token allows one launch. Spawn again "
                    "without review_token to run a fresh routing audit.")
            raise ValueError(
                "review_token is unknown or expired (tokens last 15 minutes and do not survive a "
                "hub restart). Spawn again without review_token to run a fresh routing audit.")
        if grant.expires_at <= self._clock():
            del self._grants[token]
            raise ValueError(
                "review_token has expired (tokens last 15 minutes). Spawn again without "
                "review_token to run a fresh routing audit.")
        if grant.caller_key != caller_key:
            raise ValueError(
                "review_token belongs to a different caller: only the parent whose spawn was "
                "refused can override it.")
        if grant.spec_hash != spec_hash:
            raise ValueError(
                "review_token does not match this spawn: agent_type, model, thinking_level, cwd, "
                "extra_args, task, brief_markdown, routing_reason, user_directive or the routing guidance changed "
                "since the refusal. Omit review_token to run a fresh routing audit for the changed spec.")
        return grant

    def consume(self, token: str, *, spec_hash: str, caller_key: str) -> OverrideGrant:
        """Check and spend in one synchronous step, so a replay always fails."""
        grant = self.check(token, spec_hash=spec_hash, caller_key=caller_key)
        del self._grants[token]
        self._spent[token] = None
        while len(self._spent) > self._max:
            self._spent.popitem(last=False)
        return grant

    def restore(self, grant: OverrideGrant) -> None:
        """Give a spent token back when its launch never started (it keeps its expiry)."""
        self._spent.pop(grant.token, None)
        if grant.expires_at > self._clock():
            self._grants[grant.token] = grant
            while len(self._grants) > self._max:
                self._grants.popitem(last=False)


# ---------------------------------------------------------------------------- coordinator


class RoutingCritic:
    def __init__(
        self,
        *,
        persist: PersistReview,
        on_review_activity: Callable[[], None] | None = None,
        forbidden_env_names_provider: Callable[[], frozenset[str]] | None = None,
        backend: RoutingCriticBackend | None = None,
        config: RoutingCriticConfig | None = None,
    ) -> None:
        self._persist = persist
        self._on_review_activity = on_review_activity
        self._forbidden_env_names_provider = forbidden_env_names_provider
        self._backend = backend if backend is not None else RoutingCriticBackend()
        self._config = config if config is not None else RoutingCriticConfig()
        self.tokens = OverrideTokens()
        self._pass_cache: OrderedDict[tuple[str, str, str], tuple[float, dict[str, Any]]] = OrderedDict()
        self._inflight = 0
        self._slot_waiters: list[asyncio.Future] = []
        # Inner backend tasks -> the reason they were aborted (None while still wanted).
        self._review_tasks: dict[asyncio.Task, str | None] = {}
        # Backend tasks cancelled after their review gave up, still unwinding: they keep their
        # slot until they really finish, so a slow cancel can never push past max_concurrency.
        self._cancelling_tasks: set[asyncio.Task] = set()
        self._terminal: OrderedDict[ReviewKey, tuple[float, ReviewRow]] = OrderedDict()
        self._save_retries: OrderedDict[ReviewKey, int] = OrderedDict()
        self._outbox: OrderedDict[ReviewKey, ReviewRow] = OrderedDict()
        self._outbox_inflight_key: ReviewKey | None = None
        self._outbox_inflight_row: ReviewRow | None = None
        self._drain_task: asyncio.Task | None = None
        self._drain_starting = False
        self._closed = False

    @property
    def config(self) -> RoutingCriticConfig:
        return self._config

    @property
    def inflight(self) -> int:
        return self._inflight

    # ------------------------------------------------------------------ probe

    async def probe(self) -> dict[str, Any]:
        cfg = self._config
        result = {"ok": False, "latency_ms": 0, "protocol": cfg.protocol, "model": cfg.model}
        if not cfg.base_url or not cfg.endpoint or not cfg.model.strip():
            return {**result, "error_code": "not_configured"}
        probe = getattr(self._backend, "probe", None)
        if not callable(probe):
            return {**result, "error_code": "unsupported"}
        started = time.monotonic()
        try:
            provider = self._forbidden_env_names_provider
            await probe(cfg, forbidden_env_names=provider() if provider else None)
            error = "ok"
        except CriticFailure as exc:
            error = {
                "missing_key": "missing_credentials", "missing_header": "missing_header",
                "auth_error": "auth_failed", "quota_exhausted": "quota_exhausted",
                "timeout": "timeout", "network_error": "connection_failed",
                "invalid_config": "not_configured",
            }.get(exc.reason_code, "upstream_error")
        except Exception:
            error = "upstream_error"
        return {**result, "ok": error == "ok", "error_code": error,
                "latency_ms": int((time.monotonic() - started) * 1000)}

    # ------------------------------------------------------------------ review

    def _new_row(self, request: RoutingRequest, context: RoutingContext | None,
                 config: RoutingCriticConfig, now: float) -> ReviewRow:
        directive = _text(request.user_directive).strip()
        return {
            "session_id": _text(request.session_id),
            "turn_id": _text(request.turn_id),
            "agent_type": _text(request.agent_type),
            "engine": _text(request.engine),
            "effective_model": _text(request.model),
            "effective_thinking_level": _text(request.thinking_level),
            "critic_model": config.model,
            "routing_context_digest": context.digest if context is not None else None,
            "prompt_version": context.prompt_version if context is not None else "",
            "directive_source": "parent_relayed" if directive else None,
            "status": "pending",
            "verdict": None,
            "reason_code": None,
            "reason": None,
            "recommendation": None,
            "basis": None,
            "truncated_fields_json": "[]",
            "created_at": now,
            "started_at": None,
            "finished_at": None,
            "updated_at": now,
            "disposition": None,
            "disposition_reason": None,
            "disposition_at": None,
        }

    @staticmethod
    def _unreviewed(row: ReviewRow, reason_code: str) -> ReviewRow:
        now = time.time()
        row.update(
            status="unreviewed", verdict=None,
            reason_code=reason_code if reason_code in ALL_REASON_CODES else "internal_error",
            reason=None, recommendation=None, basis=None,
            finished_at=now, updated_at=now)
        return row

    @staticmethod
    def _complete(row: ReviewRow, decision: Mapping[str, Any]) -> ReviewRow:
        now = time.time()
        row.update(
            status="complete", verdict=decision["verdict"],
            reason=decision.get("reason") or None,
            recommendation=decision.get("recommendation") or None,
            basis=decision.get("basis") or None,
            reason_code=None, finished_at=now, updated_at=now)
        return row

    def failed_row(self, request: RoutingRequest, context: RoutingContext | None,
                   reason_code: str) -> ReviewRow:
        """A fail-open row for a fault outside review() (the gate itself could not run)."""
        return self._unreviewed(self._new_row(request, context, self._config, time.time()), reason_code)

    async def review(self, request: RoutingRequest, context: RoutingContext, *,
                     spec_hash: str) -> ReviewRow:
        """One synchronous pre-launch review. Never raises for a critic fault: it fails open.

        The returned row is terminal (``complete`` or ``unreviewed``) and not yet stored; the
        caller keys it to the launched session (or a pre-launch refusal id) and commits it.
        """
        config = self._config
        loop = asyncio.get_running_loop()
        row = self._new_row(request, context, config, time.time())
        if self._closed:
            return self._unreviewed(row, "cancelled")
        if not config.enabled:
            return self._unreviewed(row, "disabled_during_review")
        if self._on_review_activity:
            self._on_review_activity()
        cache_key = (spec_hash, context.digest, context.prompt_version)
        cached = self._cached_pass(cache_key)
        if cached is not None:
            row["truncated_fields_json"] = cached.get("truncated_fields_json", "[]")
            row["started_at"] = time.time()
            return self._complete(row, cached)
        deadline = loop.time() + float(config.timeout_sec)
        try:
            prompt = build_prompt(context, request, max_input_chars=config.max_input_chars)
        except InputTooLargeError:
            return self._unreviewed(row, "input_too_large")
        except Exception:
            return self._unreviewed(row, "internal_error")
        row["truncated_fields_json"] = json.dumps(list(prompt.truncated_fields))
        abort = await self._acquire_slot(deadline, config)
        if abort is not None:
            return self._unreviewed(row, abort)
        row["started_at"] = time.time()
        try:
            decision, failure = await self._infer(config, prompt, request, deadline)
        finally:
            self._release_slot()
        if decision is None:
            return self._unreviewed(row, failure or "internal_error")
        values = {"verdict": decision.verdict, "reason": decision.reason,
                  "recommendation": decision.recommendation, "basis": decision.basis}
        self._complete(row, values)
        if decision.verdict in PASS_VERDICTS and self._config is config:
            self._store_pass(cache_key, {**values, "truncated_fields_json": row["truncated_fields_json"]})
        return row

    async def _infer(self, config: RoutingCriticConfig, prompt: RoutingPrompt,
                     request: RoutingRequest, deadline: float) -> tuple[RoutingDecision | None, str | None]:
        loop = asyncio.get_running_loop()
        remaining = deadline - loop.time()
        if remaining <= 0:
            return None, "timeout"
        options = {}
        if self._forbidden_env_names_provider is not None:
            options["forbidden_env_names"] = self._forbidden_env_names_provider()
        directive_present = bool(_text(request.user_directive).strip())
        try:
            task = loop.create_task(self._backend.review(
                config, prompt, directive_present=directive_present, **options))
        except Exception:
            return None, "internal_error"
        task.add_done_callback(_retrieve_outcome)
        self._review_tasks[task] = None
        try:
            done, _ = await asyncio.wait({task}, timeout=remaining)
        except asyncio.CancelledError:
            self._abandon_task(task)
            raise
        finally:
            aborted = self._review_tasks.pop(task, None)
        if not done:
            self._abandon_task(task)
            return None, "timeout"
        if aborted is not None:
            return None, aborted
        if task.cancelled():
            return None, "cancelled"
        error = task.exception()
        if isinstance(error, CriticFailure):
            return None, error.reason_code
        if error is not None:
            return None, "internal_error"
        decision = task.result()
        raw_fields = tuple(value for value in (
            _text(request.task), _text(request.brief_markdown),
            _text(request.routing_reason), _text(request.user_directive)) if value)
        if _echoes_raw_fields(decision, raw_fields):
            return None, "unsafe_output"
        return decision, None

    # ------------------------------------------------------------------ concurrency

    def _slot_abort_reason(self, config: RoutingCriticConfig) -> str | None:
        """Why a review that started under `config` must no longer reach the backend."""
        if self._closed:
            return "cancelled"
        current = self._config
        if not current.enabled:
            return "disabled_during_review"
        if any(getattr(current, name) != getattr(config, name) for name in _CONFIG_IDENTITY_FIELDS):
            return "config_changed"
        return None

    def _slots_taken(self) -> int:
        return self._inflight + len(self._cancelling_tasks)

    async def _acquire_slot(self, deadline: float, config: RoutingCriticConfig) -> str | None:
        """Wait for a critic slot inside the review budget instead of failing at once.

        Returns None once the slot is held, else the fail-open reason code. The critic's state is
        checked again after every wake-up: a review that waited through a close, a disable or an
        endpoint change never reaches the backend.
        """
        loop = asyncio.get_running_loop()
        while True:
            abort = self._slot_abort_reason(config)
            if abort is not None:
                return abort
            if self._slots_taken() < self._config.max_concurrency:
                break
            remaining = deadline - loop.time()
            if remaining <= 0:
                return "overloaded"
            waiter = loop.create_future()
            self._slot_waiters.append(waiter)
            try:
                await asyncio.wait({waiter}, timeout=remaining)
            finally:
                if waiter in self._slot_waiters:
                    self._slot_waiters.remove(waiter)
                if not waiter.done():
                    waiter.cancel()
        if deadline - loop.time() <= 0:
            return "overloaded"
        self._inflight += 1
        return None

    def _abandon_task(self, task: asyncio.Task) -> None:
        """Cancel a backend task nobody waits for; it holds its slot until it has unwound."""
        if task.done():
            return
        task.cancel()
        self._cancelling_tasks.add(task)
        task.add_done_callback(self._task_unwound)

    def _task_unwound(self, task: asyncio.Task) -> None:
        self._cancelling_tasks.discard(task)
        self._wake_slot_waiters()

    def _release_slot(self) -> None:
        self._inflight = max(0, self._inflight - 1)
        self._wake_slot_waiters()

    def _wake_slot_waiters(self) -> None:
        waiters, self._slot_waiters = self._slot_waiters, []
        for waiter in waiters:
            if not waiter.done():
                waiter.set_result(None)

    # ------------------------------------------------------------------ pass cache

    def _cached_pass(self, key: tuple[str, str, str]) -> dict[str, Any] | None:
        entry = self._pass_cache.get(key)
        if entry is None:
            return None
        stored_at, values = entry
        if time.monotonic() - stored_at > PASS_CACHE_TTL_SEC:
            del self._pass_cache[key]
            return None
        self._pass_cache.move_to_end(key)
        return dict(values)

    def _store_pass(self, key: tuple[str, str, str], values: dict[str, Any]) -> None:
        if values.get("verdict") not in PASS_VERDICTS:
            return
        self._pass_cache[key] = (time.monotonic(), dict(values))
        self._pass_cache.move_to_end(key)
        while len(self._pass_cache) > _MAX_PASS_CACHE:
            self._pass_cache.popitem(last=False)

    def pass_cache_size(self) -> int:
        return len(self._pass_cache)

    # ------------------------------------------------------------------ results

    def commit(self, row: Mapping[str, Any]) -> None:
        """Store a terminal review under its own key and queue it for persistence."""
        session_id, turn_id = row.get("session_id"), row.get("turn_id")
        if not isinstance(session_id, str) or not isinstance(turn_id, str) or not session_id or not turn_id:
            return
        if self._on_review_activity:
            self._on_review_activity()
        key = (session_id, turn_id)
        snapshot = dict(row)
        self._store_terminal(key, snapshot)
        self._enqueue_outbox(key, snapshot)

    def record_override(self, grant: OverrideGrant, reason: str, launched_key: ReviewKey) -> ReviewRow:
        """Mark the refused review as kept with a reason and alias it to the launched session."""
        now = time.time()
        current = self.peek(*grant.review_key) or dict(grant.row)
        updated = dict(
            current, disposition="kept_with_reason", disposition_reason=reason,
            disposition_at=now, updated_at=now,
            launched_session_id=launched_key[0], launched_turn_id=launched_key[1])
        updated.pop("review_id", None)
        self._store_terminal(grant.review_key, updated)
        self._store_terminal(launched_key, dict(
            updated, session_id=launched_key[0], turn_id=launched_key[1],
            review_id=grant.review_key[0]))
        if self._on_review_activity:
            self._on_review_activity()
        return updated

    # ------------------------------------------------------------------ lifecycle

    def configure(self, config: RoutingCriticConfig) -> None:
        previous = self._config
        reason_code: str | None = None
        if previous.enabled and not config.enabled:
            reason_code = "disabled_during_review"
        elif config.enabled and any(
            getattr(previous, name) != getattr(config, name)
            for name in _CONFIG_IDENTITY_FIELDS
        ):
            reason_code = "config_changed"
        self._config = config
        if previous != config:
            self._pass_cache.clear()
        if config.enabled and self._on_review_activity:
            self._on_review_activity()
        self._wake_slot_waiters()  # a larger max_concurrency frees waiters at once
        if reason_code is None:
            return
        for task in list(self._review_tasks):
            if not task.done():
                self._review_tasks[task] = reason_code
                task.cancel()

    def peek(self, session_id: str, turn_id: str) -> ReviewRow | None:
        key = (_text(session_id), _text(turn_id))
        self._expire_terminal()
        entry = self._terminal.get(key)
        if entry is None:
            return None
        _, row = entry
        self._terminal[key] = (time.time(), row)
        self._terminal.move_to_end(key)
        return dict(row)

    def remember(self, row: Mapping[str, Any]) -> None:
        """Rehydrate one persisted row without letting it overwrite newer in-memory state."""
        if not isinstance(row, Mapping):
            return
        session_id = row.get("session_id")
        turn_id = row.get("turn_id")
        if not isinstance(session_id, str) or not isinstance(turn_id, str):
            return
        if not session_id or not turn_id:
            return
        if not _valid_persisted_row(row):
            return
        key = (session_id, turn_id)
        if self._on_review_activity:
            self._on_review_activity()
        incoming = dict(row)
        existing_entry = self._terminal.get(key)
        if existing_entry is not None:
            existing = existing_entry[1]
            if incoming.get("status") != existing.get("status"):
                return
            if (incoming.get("verdict") != existing.get("verdict")
                    or incoming.get("reason_code") != existing.get("reason_code")):
                return
            if (existing.get("status") == "complete"
                    and existing.get("verdict") in BLOCKING_VERDICTS
                    and existing.get("disposition") is None
                    and incoming.get("disposition") is not None):
                for name in ("disposition", "disposition_reason", "disposition_at",
                             "launched_session_id", "launched_turn_id"):
                    existing[name] = incoming.get(name)
                existing["updated_at"] = incoming.get("updated_at", existing.get("updated_at"))
                self._terminal.move_to_end(key)
            return
        self._store_terminal(key, incoming)

    async def close(self, *, timeout_sec: float = 0.25) -> None:
        """Stop accepting work, cancel live reviews and flush what fits in the budget.

        A cancelled drain restores its in-flight snapshot, so nothing is dropped from
        the outbox by closing; a hung persist can no longer exceed the deadline.
        """
        self._closed = True
        self._save_retries.clear()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.0, float(timeout_sec))
        tasks: set[asyncio.Task] = set()
        for task in list(self._review_tasks):
            if not task.done():
                self._review_tasks[task] = "cancelled"
                task.cancel()
                tasks.add(task)
        self._wake_slot_waiters()
        self._ensure_drain()
        drain = self._drain_task
        if drain is not None:
            tasks.add(drain)
        try:
            if tasks:
                await asyncio.wait(tasks, timeout=max(0.0, deadline - loop.time()))
        finally:
            if drain is not None and not drain.done():
                drain.cancel()
                # A persist callback may delay or suppress cancellation.
                self._restore_inflight()
                await asyncio.sleep(0)

    # ------------------------------------------------------------------ outbox

    def _enqueue(self, row: ReviewRow) -> None:
        key = (row["session_id"], row["turn_id"])
        self._enqueue_outbox(key, dict(row))

    def retry_failed_save(self, row: ReviewRow) -> None:
        """A committed batch skipped this row. Never replay over a newer snapshot."""
        if self._closed or not isinstance(row, dict):
            return
        key = (row.get("session_id"), row.get("turn_id"))
        if not all(isinstance(part, str) for part in key):
            return
        if row.get("status") not in ("complete", "unreviewed"):
            return
        if key in self._outbox or key == self._outbox_inflight_key:
            return
        current = self.peek(*key)
        if current is not None and current != row:
            return
        attempts = self._save_retries.get(key, 0)
        if attempts >= _MAX_SAVE_RETRIES:
            return
        self._save_retries[key] = attempts + 1
        self._save_retries.move_to_end(key)
        if len(self._save_retries) > _MAX_TERMINAL:
            self._save_retries.popitem(last=False)
        self._enqueue_outbox(key, row)

    def _outbox_occupancy(self) -> int:
        occupancy = len(self._outbox)
        inflight = self._outbox_inflight_key
        if inflight is not None and inflight not in self._outbox:
            occupancy += 1
        return occupancy

    def _enqueue_outbox(self, key: ReviewKey, row: ReviewRow, *, schedule: bool = True) -> None:
        """The one write path: new writes and restored in-flight snapshots share the cap."""
        snapshot = dict(row)
        if key in self._outbox:
            self._outbox[key] = snapshot
            self._outbox.move_to_end(key)
        else:
            if key != self._outbox_inflight_key and self._outbox_occupancy() >= _MAX_OUTBOX:
                # The evicted row still lives in `_terminal`, so no in-process state is lost.
                oldest = next(iter(self._outbox), None)
                if oldest is None:
                    return
                del self._outbox[oldest]
            self._outbox[key] = snapshot
            self._outbox.move_to_end(key)
        if schedule:
            self._ensure_drain()

    def _restore_inflight(self) -> None:
        key = self._outbox_inflight_key
        row = self._outbox_inflight_row
        self._outbox_inflight_key = None
        self._outbox_inflight_row = None
        if key is not None and row is not None and key not in self._outbox:
            self._enqueue_outbox(key, row, schedule=False)

    def _ensure_drain(self) -> None:
        if not self._outbox:
            return
        if self._drain_task is not None and self._drain_task.done():
            self._drain_task = None
        if self._drain_starting or self._drain_task is not None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._drain_starting = True
        try:
            task = loop.create_task(self._drain_outbox())
        finally:
            self._drain_starting = False
        if task.done():
            # An eager task factory can drain the whole outbox inside create_task;
            # never park a finished task in `_drain_task`.
            if not task.cancelled():
                task.exception()
            return
        self._drain_task = task

    async def _drain_outbox(self) -> None:
        backoff = _PERSIST_BACKOFF_START
        current = asyncio.current_task()
        try:
            while True:
                key = next(iter(self._outbox), None)
                if key is None:
                    return
                row = self._outbox.pop(key)
                self._outbox_inflight_key = key
                self._outbox_inflight_row = row
                try:
                    await self._persist(dict(row))
                except asyncio.CancelledError:
                    self._restore_inflight()
                    raise
                except Exception:
                    self._restore_inflight()
                    if self._closed:
                        return
                    _LOGGER.warning("routing critic review persistence failed; retrying")
                    await asyncio.sleep(backoff)
                    backoff = min(backoff * 2, _PERSIST_BACKOFF_CAP)
                    continue
                if self._outbox_inflight_key is None:
                    # close() already reclaimed the snapshot during cancellation.
                    return
                self._outbox_inflight_key = None
                self._outbox_inflight_row = None
                backoff = _PERSIST_BACKOFF_START
        finally:
            if self._drain_task is current:
                self._drain_task = None

    # ------------------------------------------------------------------ row helpers

    def _store_terminal(self, key: ReviewKey, row: ReviewRow) -> None:
        self._expire_terminal()
        self._terminal[key] = (time.time(), row)
        self._terminal.move_to_end(key)
        while len(self._terminal) > _MAX_TERMINAL:
            self._evict_oldest_terminal()

    def _evict_oldest_terminal(self) -> None:
        key, _ = self._terminal.popitem(last=False)
        self._save_retries.pop(key, None)

    def _expire_terminal(self) -> None:
        now = time.time()
        while self._terminal:
            key = next(iter(self._terminal))
            timestamp = self._terminal[key][0]
            if now - timestamp <= _TERMINAL_TTL_SEC:
                break
            self._evict_oldest_terminal()


def _retrieve_outcome(task: asyncio.Task) -> None:
    """Mark an abandoned backend task's outcome as retrieved (no 'never retrieved' noise)."""
    if not task.cancelled():
        task.exception()


def _valid_persisted_row(row: Mapping[str, Any]) -> bool:
    """Reject a malformed persisted row instead of caching it as a real review."""
    status = row.get("status")
    for name in ("verdict", "reason_code", "basis", "disposition", "directive_source"):
        if row.get(name) is not None and not isinstance(row[name], str):
            return False
    if not isinstance(status, str) or status not in ("complete", "unreviewed"):
        return False
    verdict = row.get("verdict")
    if status == "unreviewed":
        if verdict is not None:
            return False
        code = row.get("reason_code")
        return isinstance(code, str) and code in ALL_REASON_CODES
    if verdict not in ALLOWED_VERDICTS:
        return False
    disposition = row.get("disposition")
    if disposition is not None:
        # A disposition only exists on a WARNING / HIGH_RISK row that actually completed.
        if verdict not in BLOCKING_VERDICTS:
            return False
        if not isinstance(disposition, str) or disposition not in ALLOWED_DISPOSITIONS:
            return False
    return True
