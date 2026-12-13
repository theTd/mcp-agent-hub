"""Advisory routing critic coordinator: admission, one-shot inference, bounded outbox."""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import dataclass
import json
import logging
import time
from typing import Any, Awaitable, Callable, Mapping

from routing_critic_backend import (
    ALLOWED_BASIS,
    ALLOWED_VERDICTS,
    CriticFailure,
    RoutingCriticBackend,
    RoutingDecision,
    is_plain_single_line,
    is_safe_plain_text,
    is_valid_utf8_text,
    looks_unsafe,
)
from routing_critic_config import RoutingCriticConfig
from routing_critic_context import (
    PROMPT_VERSION,
    InputTooLargeError,
    RoutingContext,
    RoutingPrompt,
    RoutingRequest,
    build_prompt,
)

ReviewKey = tuple[str, str]
ReviewRow = dict[str, Any]
PersistReview = Callable[[ReviewRow], Awaitable[None]]

ALL_REASON_CODES: frozenset[str] = frozenset({
    "overloaded", "missing_key", "missing_header", "invalid_config",
    "input_too_large", "timeout", "network_error", "auth_error",
    "quota_exhausted", "http_error", "response_too_large",
    "invalid_json", "invalid_schema", "unsafe_output",
    "cancelled", "queue_expired", "launch_failed", "hub_restarted",
    "disabled_during_review", "config_changed", "internal_error",
})
ALLOWED_DISPOSITIONS: frozenset[str] = frozenset({
    "adopted", "kept_with_reason", "extra_verification",
})

_MAX_TERMINAL = 2048
_TERMINAL_TTL_SEC = 15 * 60
_MAX_OUTBOX = 512
_MAX_SAVE_RETRIES = 5
_MAX_CLAIMED = 8192
_PERSIST_BACKOFF_START = 0.05
_PERSIST_BACKOFF_CAP = 2.0
_MAX_REASON_CHARS = 300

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


@dataclass(frozen=True)
class RoutingAdmission:
    session_id: str
    turn_id: str
    agent_type: str
    engine: str
    model: str
    thinking_level: str
    directive_source: str | None  # "parent_relayed" or None (also tolerate "" -> None)
    created_at: float


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


def _timestamp(value: object, fallback: float) -> float:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        candidate = float(value)
        if candidate == candidate and candidate not in (float("inf"), float("-inf")):
            return candidate
    return fallback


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


def validate_disposition(disposition: object, reason: object = None) -> tuple[str, str | None]:
    if not isinstance(disposition, str) or disposition not in ALLOWED_DISPOSITIONS:
        raise ValueError("disposition must be adopted, kept_with_reason or extra_verification")
    normalized_reason: str | None = None
    if reason is not None:
        if not isinstance(reason, str):
            raise ValueError("disposition reason must be a string")
        if not is_valid_utf8_text(reason):
            raise ValueError("disposition reason is not valid text")
        if not is_plain_single_line(reason):
            raise ValueError("disposition reason contains control characters")
        if looks_unsafe(reason):
            raise ValueError("disposition reason contains unsafe text")
        trimmed = reason.strip()
        if len(trimmed) > _MAX_REASON_CHARS:
            raise ValueError("disposition reason is too long")
        normalized_reason = trimmed or None
    if disposition == "kept_with_reason" and normalized_reason is None:
        raise ValueError("reason is required for kept_with_reason")
    return disposition, normalized_reason


def _projected_text(value: object) -> str | None:
    """Project one stored string, dropping anything that is not safe plain text."""
    if not isinstance(value, str):
        return None
    return value if is_safe_plain_text(value) else None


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
    elif verdict in ("WARNING", "HIGH_RISK"):
        base["reason"] = _projected_text(row.get("reason"))
        base["recommendation"] = _projected_text(row.get("recommendation"))
        if verdict == "HIGH_RISK":
            if row.get("disposition") is None:
                base["disposition"] = None
            else:
                disposition = row.get("disposition")
                base["disposition"] = {
                    "value": disposition if isinstance(disposition, str) and disposition in ALLOWED_DISPOSITIONS else None,
                    "reason": _projected_text(row.get("disposition_reason")),
                    "recorded_at": row.get("disposition_at"),
                }
    return base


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
        self._starting_slots = 0
        self._drain_starting = False
        self._backend = backend if backend is not None else RoutingCriticBackend()
        self._config = config if config is not None else RoutingCriticConfig()
        self._pending: dict[ReviewKey, ReviewRow] = {}
        self._active: dict[ReviewKey, asyncio.Task] = {}
        self._active_tokens: dict[ReviewKey, int] = {}
        self._cancelling_tasks: set[asyncio.Task] = set()
        self._claimed: OrderedDict[ReviewKey, None] = OrderedDict()
        self._terminal: OrderedDict[ReviewKey, tuple[float, ReviewRow]] = OrderedDict()
        self._save_retries: OrderedDict[ReviewKey, int] = OrderedDict()
        self._outbox: OrderedDict[ReviewKey, ReviewRow] = OrderedDict()
        self._outbox_inflight_key: ReviewKey | None = None
        self._outbox_inflight_row: ReviewRow | None = None
        self._drain_task: asyncio.Task | None = None
        self._next_attempt = 0
        self._closed = False

    @property
    def config(self) -> RoutingCriticConfig:
        return self._config

    # ------------------------------------------------------------------ admission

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

    def admit(self, admission: RoutingAdmission, *, queued: bool) -> None:
        """Record an intended dispatch synchronously; `queued` only affects write coalescing."""
        del queued  # pending and immediate admissions share the same coalescing outbox
        if self._closed or not self._config.enabled:
            return
        session_id = _text(admission.session_id)
        turn_id = _text(admission.turn_id)
        if not session_id or not turn_id:
            return
        key = (session_id, turn_id)
        if (key in self._pending or key in self._active or key in self._claimed
                or key in self._terminal):
            return
        created_at = _timestamp(admission.created_at, time.time())
        if self._on_review_activity:
            self._on_review_activity()
        directive_source = "parent_relayed" if admission.directive_source == "parent_relayed" else None
        row: ReviewRow = {
            "session_id": session_id,
            "turn_id": turn_id,
            "agent_type": _text(admission.agent_type),
            "engine": _text(admission.engine),
            "effective_model": _text(admission.model),
            "effective_thinking_level": _text(admission.thinking_level),
            "critic_model": self._config.model,
            "routing_context_digest": None,
            "prompt_version": PROMPT_VERSION,
            "directive_source": directive_source,
            "status": "pending",
            "verdict": None,
            "reason_code": None,
            "reason": None,
            "recommendation": None,
            "basis": None,
            "truncated_fields_json": "[]",
            "created_at": created_at,
            "started_at": None,
            "finished_at": None,
            "updated_at": created_at,
            "disposition": None,
            "disposition_reason": None,
            "disposition_at": None,
        }
        self._pending[key] = row
        self._enqueue(row)

    # ------------------------------------------------------------------ inference

    def start(self, request: RoutingRequest, context: RoutingContext) -> None:
        """One-shot launch; the second call for a turn is always a no-op."""
        key = (_text(request.session_id), _text(request.turn_id))
        if self._closed or key not in self._pending or key in self._claimed:
            return
        self._claim(key)
        row = self._pending[key]
        now = time.time()
        row.update(
            agent_type=_text(request.agent_type),
            engine=_text(request.engine),
            effective_model=_text(request.model),
            effective_thinking_level=_text(request.thinking_level),
            critic_model=self._config.model,
            routing_context_digest=context.digest,
            prompt_version=context.prompt_version,
            started_at=now,
            updated_at=now,
        )
        if not self._config.enabled:
            self._finalize_unreviewed(key, "disabled_during_review")
            return
        if self._occupancy() >= self._config.max_concurrency:
            self._finalize_unreviewed(key, "overloaded")
            return
        try:
            prompt = build_prompt(
                context, request, max_input_chars=self._config.max_input_chars)
        except InputTooLargeError:
            self._finalize_unreviewed(key, "input_too_large")
            return
        except Exception:
            self._finalize_unreviewed(key, "internal_error")
            return

        row["truncated_fields_json"] = json.dumps(list(prompt.truncated_fields))
        self._enqueue(row)  # the enriched pending row is what crash recovery should see
        config_snapshot = self._config
        directive_present = bool(_text(request.user_directive).strip())
        raw_fields = tuple(
            value for value in (
                _text(request.task),
                _text(request.brief_markdown),
                _text(request.routing_reason),
                _text(request.user_directive),
            ) if value
        )
        self._next_attempt += 1
        attempt_token = self._next_attempt

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self._finalize_unreviewed(key, "internal_error")
            return
        # The token exists before the task, so a task factory that runs the coroutine
        # eagerly (Python 3.12 eager_task_factory) still sees a consistent attempt.
        self._active_tokens[key] = attempt_token
        self._starting_slots += 1
        try:
            try:
                task = loop.create_task(self._run_inference(
                    key, attempt_token, config_snapshot, prompt, directive_present, raw_fields))
            except Exception:
                self._active_tokens.pop(key, None)
                self._finalize_unreviewed(key, "internal_error")
                return
            if task.done():
                # An eager task factory already ran the review inside create_task: it must
                # not occupy a concurrency slot or linger in `_active`.
                self._release_slot(key, attempt_token)
                if task.cancelled():
                    pass
                else:
                    task.exception()  # mark the outcome retrieved
                if key in self._pending:
                    self._finalize_unreviewed(key, "internal_error")
                return
            self._active[key] = task
        finally:
            self._starting_slots -= 1

    def _release_slot(self, key: ReviewKey, attempt_token: int) -> None:
        if self._active_tokens.get(key) == attempt_token:
            self._active.pop(key, None)
            self._active_tokens.pop(key, None)

    def _occupancy(self) -> int:
        """Concurrency slots in use, including tasks that are still unwinding."""
        return self._starting_slots + len(self._active) + sum(1 for task in self._cancelling_tasks if not task.done())

    def _cancel_task(self, task: asyncio.Task) -> None:
        if task.done():
            return
        self._cancelling_tasks.add(task)
        task.add_done_callback(self._cancelling_tasks.discard)
        task.cancel()

    async def _run_inference(
        self,
        key: ReviewKey,
        attempt_token: int,
        config_snapshot: RoutingCriticConfig,
        prompt: RoutingPrompt,
        directive_present: bool,
        raw_fields: tuple[str, ...],
    ) -> None:
        decision: RoutingDecision | None = None
        failure: str | None = None
        try:
            try:
                options = {}
                if self._forbidden_env_names_provider is not None:
                    options["forbidden_env_names"] = self._forbidden_env_names_provider()
                decision = await self._backend.review(
                    config_snapshot, prompt, directive_present=directive_present, **options)
            except CriticFailure as exc:
                failure = exc.reason_code
            except asyncio.CancelledError:
                raise
            except Exception:
                failure = "internal_error"
            else:
                if _echoes_raw_fields(decision, raw_fields):
                    decision = None
                    failure = "unsafe_output"

            if self._active_tokens.get(key) != attempt_token or key not in self._pending:
                return
            if decision is not None:
                self._publish_decision(key, decision)
            else:
                self._finalize_unreviewed(key, failure or "internal_error")
        except asyncio.CancelledError:
            if self._active_tokens.get(key) == attempt_token and key in self._pending:
                self._finalize_unreviewed(key, "cancelled")
            raise
        finally:
            raw_fields = ()  # noqa: F841 - release verbatim inputs with the task
            self._release_slot(key, attempt_token)

    # ------------------------------------------------------------------ lifecycle

    def abandon(self, session_id: str, turn_id: str, *, reason_code: str = "cancelled") -> None:
        code = reason_code if reason_code in ALL_REASON_CODES else "cancelled"
        key = (_text(session_id), _text(turn_id))
        task = self._active.pop(key, None)
        self._active_tokens.pop(key, None)
        if task is not None and not task.done() and task is not self._current_task():
            # Keep the cancelled task counted until it actually finishes unwinding.
            self._cancel_task(task)
        if key in self._pending:
            self._finalize_unreviewed(key, code)

    def configure(self, config: RoutingCriticConfig) -> None:
        previous = self._config
        reason_code: str | None = None
        if previous.enabled and not config.enabled:
            reason_code = "disabled_during_review"
        elif config.enabled and any(
            getattr(previous, field) != getattr(config, field)
            for field in _CONFIG_IDENTITY_FIELDS
        ):
            reason_code = "config_changed"
        self._config = config
        if config.enabled and self._on_review_activity:
            self._on_review_activity()
        if reason_code is None:
            return
        for key in set(self._pending) | set(self._active):
            self.abandon(key[0], key[1], reason_code=reason_code)

    def peek(self, session_id: str, turn_id: str) -> ReviewRow | None:
        key = (_text(session_id), _text(turn_id))
        row = self._pending.get(key)
        if row is not None:
            return dict(row)
        self._expire_terminal()
        entry = self._terminal.get(key)
        if entry is None:
            return None
        timestamp, row = entry
        self._terminal[key] = (time.time(), row)
        self._terminal.move_to_end(key)
        return dict(row)

    def remember(self, row: Mapping[str, Any]) -> None:
        """Rehydrate one persisted row without letting it overwrite live state."""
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
        if key in self._pending:
            return
        existing_entry = self._terminal.get(key)
        if existing_entry is not None:
            existing = existing_entry[1]
            if incoming.get("status") != existing.get("status"):
                return
            if (incoming.get("verdict") != existing.get("verdict")
                    or incoming.get("reason_code") != existing.get("reason_code")):
                return
            if (existing.get("status") == "complete"
                    and existing.get("verdict") == "HIGH_RISK"
                    and existing.get("disposition") is None
                    and incoming.get("disposition") is not None):
                existing["disposition"] = incoming.get("disposition")
                existing["disposition_reason"] = incoming.get("disposition_reason")
                existing["disposition_at"] = incoming.get("disposition_at")
                existing["updated_at"] = incoming.get("updated_at", existing.get("updated_at"))
                self._terminal.move_to_end(key)
            return
        self._claim(key)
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
        tasks = set(self._active.values()) | self._cancelling_tasks
        for task in tasks:
            if not task.done():
                self._cancel_task(task)
        self._active.clear()
        self._active_tokens.clear()
        for key in list(self._pending):
            self._finalize_unreviewed(key, "cancelled")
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
        if key in self._outbox or key == self._outbox_inflight_key:
            return
        current = self.peek(*key)
        if current is not None and current != row:
            return
        # Count only actual batch retries, across pending and terminal snapshots.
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
        existing = self._outbox.get(key)
        if existing is not None:
            if existing.get("status") != "pending" and snapshot.get("status") == "pending":
                return
            self._outbox[key] = snapshot
            self._outbox.move_to_end(key)
            if schedule:
                self._ensure_drain()
            return
        if key != self._outbox_inflight_key:
            if self._outbox_occupancy() >= _MAX_OUTBOX and not self._make_room(snapshot):
                # A pending row is never worth evicting a terminal row for, and the cap
                # is hard: the snapshot is dropped instead of growing the outbox.
                return
        self._outbox[key] = snapshot
        self._outbox.move_to_end(key)
        if schedule:
            self._ensure_drain()

    def _make_room(self, incoming: ReviewRow) -> bool:
        victim = next(
            (item for item, row in self._outbox.items() if row.get("status") == "pending"),
            None,
        )
        if victim is not None:
            del self._outbox[victim]
            return True
        if incoming.get("status") == "pending":
            return False
        oldest = next(iter(self._outbox), None)
        if oldest is None:
            return False
        # The evicted row still lives in `_terminal`, so no in-process state is lost.
        del self._outbox[oldest]
        return True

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

    def _next_outbox_key(self) -> ReviewKey | None:
        for key, row in self._outbox.items():
            if row.get("status") != "pending":
                return key
        if self._outbox:
            return next(iter(self._outbox))
        return None

    async def _drain_outbox(self) -> None:
        backoff = _PERSIST_BACKOFF_START
        current = asyncio.current_task()
        try:
            while True:
                key = self._next_outbox_key()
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

    def _current_task(self) -> asyncio.Task | None:
        try:
            return asyncio.current_task()
        except RuntimeError:
            return None

    def _claim(self, key: ReviewKey) -> None:
        """Remember a turn forever, but keep the memory bounded (oldest idle first)."""
        self._claimed[key] = None
        self._claimed.move_to_end(key)
        if len(self._claimed) <= _MAX_CLAIMED:
            return
        for existing in list(self._claimed):
            if len(self._claimed) <= _MAX_CLAIMED:
                break
            if existing in self._pending or existing in self._active:
                continue
            del self._claimed[existing]

    def _publish_decision(self, key: ReviewKey, decision: RoutingDecision) -> None:
        row = self._pending.pop(key, None)
        if row is None:
            return
        now = time.time()
        row.update(
            status="complete",
            verdict=decision.verdict,
            reason=decision.reason or None,
            recommendation=decision.recommendation or None,
            basis=decision.basis or None,
            reason_code=None,
            finished_at=now,
            updated_at=now,
        )
        self._claim(key)
        self._store_terminal(key, row)
        self._enqueue(row)

    def _finalize_unreviewed(self, key: ReviewKey, reason_code: str) -> None:
        row = self._pending.pop(key, None)
        if row is None:
            return
        code = reason_code if reason_code in ALL_REASON_CODES else "internal_error"
        now = time.time()
        row.update(
            status="unreviewed",
            verdict=None,
            reason_code=code,
            reason=None,
            recommendation=None,
            basis=None,
            finished_at=now,
            updated_at=now,
        )
        self._claim(key)
        self._store_terminal(key, row)
        self._enqueue(row)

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
            if key in self._pending or key in self._active:
                break
            self._evict_oldest_terminal()


def _valid_persisted_row(row: Mapping[str, Any]) -> bool:
    """Reject a malformed persisted row instead of caching it as a real review."""
    status = row.get("status")
    for field in ("verdict", "reason_code", "basis", "disposition", "directive_source"):
        if row.get(field) is not None and not isinstance(row[field], str):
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
        # A disposition only exists on a HIGH_RISK row that actually completed.
        if verdict != "HIGH_RISK":
            return False
        if not isinstance(disposition, str) or disposition not in ALLOWED_DISPOSITIONS:
            return False
    return True
