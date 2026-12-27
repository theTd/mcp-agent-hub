"""Opaque, durable wait handles for the parent-agent control plane.

The event table remains the audit/console history.  This module is the parent-facing
delivery inbox: it owns the session set, request/result deduplication, leases and the
small state machine returned by ``GET /api/wait/<handle>``.  A caller never sees a
global event sequence or a session id in the wait URL.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import json
import logging
import secrets
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, Iterable, List, Optional

from parent_waiting import escalation_fields

logger = logging.getLogger(__name__)


WAKE_EVENT_TYPES = frozenset({
    "approval_request", "question", "delivery_failed", "turn_completed",
    "session_exited", "exited", "crashed", "hub_shutdown", "restart_resume_failed",
})
ASK_EVENT_TYPES = frozenset({"approval_request", "question"})
TERMINAL_FAILURE_TYPES = frozenset({"crashed", "session_exited", "exited"})
# A session a deliberate restart could not bring back: the parent's handle must not wait forever
# for a worker the hub already gave up on, so this is a terminal failure with its own type.
RESTART_FAILED_EVENT_TYPE = "restart_resume_failed"
SHUTDOWN_EVENT_TYPE = "hub_shutdown"
# A parent's live message the hub could not submit, or could not prove submitted: the worker has not
# read it. Owner decision `hub-friction-1116` (undelivered-wake, 2026-11-16): it wakes the handle with
# state=undelivered and leaves it waiting (the worker is still alive), never failed.
UNDELIVERED_EVENT_TYPE = "delivery_failed"


def undelivered_entry(event: Dict[str, Any]) -> Dict[str, Any]:
    """The parent-facing view of one undelivered message (a delivery_failed event)."""
    data = event.get("data") if isinstance(event.get("data"), dict) else {}
    return {
        "session_id": event.get("session_id"),
        "message_id": data.get("message_id") or event.get("request_id"),
        "reason": data.get("reason") or event.get("content") or "undelivered",
        "confirmed_failure": bool(data.get("confirmed_failure")),
        **{key: data[key] for key in ("delivery_context", "interaction") if key in data},
        "session_status": data.get("session_status"),
        "recovery_hint": data.get("recovery_hint") or "",
        "at": data.get("at") or event.get("timestamp"),
    }


def with_wait_outcome(entry: Dict[str, Any]) -> Dict[str, Any]:
    """One result entry carrying the ended turn's outcome: answered, error or aborted.

    The turn_completed event's ``data`` (record_worker_event copies it) names the outcome; an
    entry without one is an ordinary answer.  An error entry also carries its classified error.
    """
    entry = dict(entry)
    data = entry.get("data") if isinstance(entry.get("data"), dict) else {}
    outcome = str(data.get("outcome") or entry.get("outcome") or "answered")
    if outcome not in ("error", "aborted"):
        outcome = "answered"
    entry["outcome"] = outcome
    if outcome == "error":
        error = entry.get("error") if isinstance(entry.get("error"), dict) else {}
        entry["error"] = {
            "kind": str(error.get("kind") or data.get("error_kind") or "other"),
            "retryable": bool(error.get("retryable", data.get("retryable"))),
            "message": str(error.get("message") or data.get("error") or ""),
        }
    else:
        entry.pop("error", None)
    return entry


def engine_errors_of(results: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The done result's engine errors, one flat entry per session (top-level ``engine_errors``)."""
    errors = []
    for result in results:
        if not isinstance(result, dict) or result.get("outcome") != "error":
            continue
        error = result.get("error") if isinstance(result.get("error"), dict) else {}
        errors.append({
            "session_id": result.get("session_id"),
            "kind": str(error.get("kind") or "other"),
            "retryable": bool(error.get("retryable")),
            "message": str(error.get("message") or ""),
        })
    return errors


class _ClosingConnection(sqlite3.Connection):
    def __exit__(self, exc_type, exc, tb):
        try:
            return super().__exit__(exc_type, exc, tb)
        finally:
            self.close()


class WaitHandleError(ValueError):
    """The opaque handle does not exist or is no longer usable."""


class WaitInbox:
    """Persistent wait inbox with one active long-poll lease per handle."""

    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._condition = asyncio.Condition()
        self._lock = asyncio.Lock()
        self._waiters: Dict[str, tuple[str, asyncio.Future]] = {}
        self._closing_planned = False
        self._state_provider: Optional[Callable[[List[str]], Awaitable[Dict[str, Any]]]] = None
        self._request_check: Optional[Callable[[str, str], bool]] = None
        self._executor_lock = threading.Lock()
        self._db_executor: Optional[concurrent.futures.ThreadPoolExecutor] = (
            concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="wait-inbox-db")
        )
        self._worker_thread_id: Optional[int] = None
        self._init_db()

    def __del__(self) -> None:
        executor = getattr(self, "_db_executor", None)
        if executor is not None:
            try:
                executor.shutdown(wait=False)
            except Exception:
                pass

    def _submit(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> concurrent.futures.Future:
        """Submit one DB task synchronously onto the single FIFO DB worker."""
        def _run() -> Any:
            self._worker_thread_id = threading.get_ident()
            return fn(*args, **kwargs)

        with self._executor_lock:
            executor = self._db_executor
            if executor is None:
                executor = concurrent.futures.ThreadPoolExecutor(
                    max_workers=1, thread_name_prefix="wait-inbox-db"
                )
                self._db_executor = executor
            return executor.submit(_run)

    async def _run_db(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        """Submit synchronously onto the single FIFO DB worker and await on the event loop."""
        loop = asyncio.get_running_loop()
        fut = self._submit(fn, *args, **kwargs)
        return await asyncio.wrap_future(fut, loop=loop)

    def set_state_provider(self, provider: Callable[[List[str]], Awaitable[Dict[str, Any]]]) -> None:
        self._state_provider = provider

    def set_request_check(self, check: Callable[[str, str], bool]) -> None:
        """``check(session_id, request_id)`` is True while that request still awaits the parent.

        The inbox asks it before it hands out an ask, so a request answered by any path
        (respond_to_subagent, send_to_subagent, the console, an automatic rule, the native
        TUI) or gone with its session leaves the wait URL at once.
        """
        self._request_check = check

    def _connect(self):
        conn = sqlite3.connect(str(self.db_path), timeout=5.0, factory=_ClosingConnection)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA synchronous=FULL")
        return conn

    @contextlib.contextmanager
    def _write_tx(self):
        """Run one SQLite write transaction under BEGIN IMMEDIATE."""
        conn = self._connect()
        try:
            conn.isolation_level = None
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            else:
                if conn.in_transaction:
                    conn.execute("COMMIT")
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._connect() as conn:
            # journal_mode is a database property: set WAL once here, not on every connection.
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS wait_handles (
                    handle TEXT PRIMARY KEY,
                    session_ids_json TEXT NOT NULL,
                    turn_ids_json TEXT NOT NULL,
                    mode TEXT NOT NULL DEFAULT 'all_settled',
                    state TEXT NOT NULL DEFAULT 'waiting',
                    result_json TEXT,
                    result_id TEXT,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    closed_reason TEXT
                );
                CREATE TABLE IF NOT EXISTS wait_inbox_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    handle TEXT NOT NULL,
                    event_key TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    request_id TEXT,
                    result_id TEXT,
                    payload_json TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    consumed INTEGER NOT NULL DEFAULT 0,
                    UNIQUE(handle, event_key)
                );
                CREATE INDEX IF NOT EXISTS idx_wait_events_ready
                    ON wait_inbox_events(handle, consumed, id);
                CREATE INDEX IF NOT EXISTS idx_wait_handles_lookup
                    ON wait_handles(state, created_at DESC, handle, session_ids_json, mode);
                """
            )

    @staticmethod
    def _json(value: Any) -> str:
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)

    @staticmethod
    def _load(raw: Optional[str], default: Any) -> Any:
        if not raw:
            return default
        try:
            return json.loads(raw)
        except Exception:
            return default

    @classmethod
    def _row_dict(cls, row: sqlite3.Row) -> Dict[str, Any]:
        item = dict(row)
        item["session_ids"] = cls._load(item.pop("session_ids_json"), [])
        item["turn_ids"] = cls._load(item.pop("turn_ids_json"), {})
        item["result"] = cls._load(item.pop("result_json"), None)
        return item

    def _row_sync(self, handle: str) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM wait_handles WHERE handle=?", (handle,)).fetchone()
        return self._row_dict(row) if row else None

    def _row(self, handle: str) -> Optional[Dict[str, Any]]:
        if threading.get_ident() == self._worker_thread_id:
            return self._row_sync(handle)
        return self._submit(self._row_sync, handle).result()

    def _row_and_turn_stamp(self, handle: str):
        """The full handle row plus its raw ``turn_ids_json`` (the re-arm CAS stamp), one query."""
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM wait_handles WHERE handle=?", (handle,)).fetchone()
        if not row:
            return None, None
        return self._row_dict(row), row["turn_ids_json"]

    def turn_ids_for(self, handle: str) -> Dict[str, str]:
        """Return turn bindings in original membership order without consuming events."""
        row = self._row(str(handle or "").rstrip("/").rsplit("/", 1)[-1])
        if not row:
            raise WaitHandleError("unknown wait handle")
        return {sid: row["turn_ids"].get(sid, "") for sid in row["session_ids"]}

    async def turn_ids_for_async(self, handle: str) -> Dict[str, str]:
        """Async FIFO read of turn bindings in original membership order without consuming events."""
        key = str(handle or "").rstrip("/").rsplit("/", 1)[-1]
        row = await self._run_db(self._row_sync, key)
        if not row:
            raise WaitHandleError("unknown wait handle")
        return {sid: row["turn_ids"].get(sid, "") for sid in row["session_ids"]}

    def session_ids_for(self, handle: str) -> List[str]:
        """Return the sessions bound to a handle or wait URL."""
        key = str(handle or "").rstrip("/").rsplit("/", 1)[-1]
        row = self._row(key)
        if not row:
            raise WaitHandleError("unknown wait handle")
        return [str(item) for item in row.get("session_ids") or []]

    async def session_ids_for_async(self, handle: str) -> List[str]:
        """Async FIFO read of the sessions bound to a handle or wait URL."""
        key = str(handle or "").rstrip("/").rsplit("/", 1)[-1]
        row = await self._run_db(self._row_sync, key)
        if not row:
            raise WaitHandleError("unknown wait handle")
        return [str(item) for item in row.get("session_ids") or []]

    @staticmethod
    def _new_handle() -> str:
        return "wh_" + secrets.token_urlsafe(24)

    async def create(
        self,
        session_ids: Iterable[str],
        turn_ids: Optional[Dict[str, str]] = None,
        *,
        mode: str = "all_settled",
    ) -> Dict[str, Any]:
        ids = list(dict.fromkeys(str(x) for x in session_ids if str(x)))
        if not ids:
            raise ValueError("at least one session is required for a wait handle")
        handle = self._new_handle()
        now = time.time()
        turns = dict(turn_ids or {})
        sessions_json = self._json(ids)
        turns_json = self._json(turns)

        def insert() -> None:
            with self._write_tx() as conn:
                conn.execute(
                    "INSERT INTO wait_handles(handle,session_ids_json,turn_ids_json,mode,state,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                    (handle, sessions_json, turns_json, mode, "waiting", now, now),
                )

        await self._run_db(insert)
        return {"wait_handle": handle, "wait_url": f"/api/wait/{handle}", "session_ids": ids, "mode": mode}

    async def for_sessions(self, session_ids: Iterable[str]) -> Optional[Dict[str, Any]]:
        ids = set(str(x) for x in session_ids)

        def find() -> Optional[Dict[str, Any]]:
            # Covered by idx_wait_handles_lookup: only small columns are read, never result_json.
            with self._connect() as conn:
                rows = conn.execute(
                    "SELECT handle, session_ids_json FROM wait_handles"
                    " WHERE state != 'closed' ORDER BY created_at DESC"
                ).fetchall()
                matched: Optional[str] = None
                for raw in rows:
                    current = set(self._load(raw["session_ids_json"], []))
                    if current == ids:
                        matched = raw["handle"]
                        break
                if matched is None:
                    return None
                row = conn.execute("SELECT * FROM wait_handles WHERE handle=?", (matched,)).fetchone()
            return self._row_dict(row) if row else None

        return await self._run_db(find)

    async def ensure_for_sessions(
        self,
        session_ids: Iterable[str],
        turn_ids: Optional[Dict[str, str]] = None,
        *,
        mode: str = "all_settled",
    ) -> Dict[str, Any]:
        existing = await self.for_sessions(session_ids)
        if existing and existing.get("mode") == mode:
            return {
                "wait_handle": existing["handle"],
                "wait_url": f"/api/wait/{existing['handle']}",
                "session_ids": existing["session_ids"],
                "mode": existing["mode"],
            }
        return await self.create(session_ids, turn_ids, mode=mode)

    async def _notify(self, handle: Optional[str] = None) -> None:
        async with self._condition:
            self._condition.notify_all()
        if handle:
            waiter = self._waiters.get(handle)
            if waiter and not waiter[1].done():
                waiter[1].set_result(True)

    def _wake_handles(self, handles: Iterable[str]) -> None:
        for handle in handles:
            waiter = self._waiters.get(handle)
            if waiter and not waiter[1].done():
                waiter[1].set_result(True)

    def _prepare_publish(
        self, event: Dict[str, Any], *, event_key: Optional[str] = None
    ) -> Optional[tuple[str, str, Any, Any, str, str, str]]:
        event_type = str(event.get("type") or "")
        if event_type not in WAKE_EVENT_TYPES:
            return None
        sid = str(event.get("session_id") or "")
        request_id = event.get("request_id")
        result_id = event.get("result_id")
        event_turn_id = str(event.get("turn_id") or "").strip()
        if event_type == "turn_completed":
            result_id = result_id or f"result:{sid}:{event_turn_id or event.get('seq') or 'current'}"
        key = str(
            event_key or request_id or result_id
            or f"event:{sid}:{event_type}:{event.get('seq') or event.get('timestamp')}"
        )
        payload = dict(event)
        payload["result_id"] = result_id
        payload_json = self._json(payload)
        return event_type, sid, request_id, result_id, event_turn_id, key, payload_json

    def _publish_event_sync(
        self,
        event_type: str,
        sid: str,
        request_id: Any,
        result_id: Any,
        event_turn_id: str,
        key: str,
        payload_json: str,
    ) -> List[str]:
        handles: List[str] = []
        with self._write_tx() as conn:
            rows = conn.execute(
                "SELECT handle,session_ids_json,state,mode FROM wait_handles WHERE state IN ('waiting','ask')"
            ).fetchall()
            for row in rows:
                session_ids = self._load(row["session_ids_json"], [])
                if sid and sid not in session_ids:
                    continue
                if event_type == "turn_completed" and sid and event_turn_id:
                    # B1 defense-in-depth: never insert a stale turn's completion into a handle
                    # that already tracks a different turn for this session.
                    trow = conn.execute(
                        "SELECT turn_ids_json FROM wait_handles WHERE handle=?",
                        (row["handle"],),
                    ).fetchone()
                    turns = self._load(trow["turn_ids_json"], {}) if trow else {}
                    handle_turn_id = str(turns.get(sid) or "").strip()
                    if handle_turn_id and handle_turn_id != event_turn_id:
                        continue
                # A completion is terminal for a single/any-settled handle, but a group
                # handle must remain subscribed until every member has reported.  Marking
                # an all-settled handle done here would exclude later member completions
                # from the durable inbox and make restart recovery depend on the live
                # state provider.
                group_waiting = (
                    event_type == "turn_completed"
                    and row["state"] == "waiting"
                    and row["mode"] == "all_settled"
                    and len(session_ids) > 1
                )
                state = "ask" if event_type in ("approval_request", "question") else (
                    "failed" if event_type in TERMINAL_FAILURE_TYPES
                    or event_type == RESTART_FAILED_EVENT_TYPE else "waiting"
                    if group_waiting else "done" if event_type == "turn_completed" else "waiting"
                )
                conn.execute(
                    "INSERT OR IGNORE INTO wait_inbox_events(handle,event_key,event_type,request_id,result_id,payload_json,created_at) VALUES(?,?,?,?,?,?,?)",
                    (row["handle"], key, event_type, request_id, result_id, payload_json, time.time()),
                )
                if state in ("ask", "failed"):
                    conn.execute(
                        "UPDATE wait_handles SET state=?,updated_at=? WHERE handle=? AND state IN ('waiting','ask')",
                        (state, time.time(), row["handle"]),
                    )
                handles.append(row["handle"])
        return handles

    async def publish_event(self, event: Dict[str, Any], *, event_key: Optional[str] = None) -> None:
        """Add one audit event to each matching parent inbox, with stable dedup keys."""
        loop = asyncio.get_running_loop()
        fut = self.enqueue_publish_event(event, event_key=event_key, loop=loop)
        if fut is None:
            return
        wrapped = asyncio.wrap_future(fut, loop=loop)
        # Retrieve any exception on the shielded inner future if the caller task is cancelled so
        # asyncio never emits "Future exception was never retrieved" while enqueue_publish_event's
        # done callback still handles logging and waking waiters.
        wrapped.add_done_callback(lambda done: None if done.cancelled() else done.exception())
        handles = await asyncio.shield(wrapped)
        for handle in handles:
            await self._notify(handle)

    def enqueue_publish_event(
        self,
        event: Dict[str, Any],
        *,
        event_key: Optional[str] = None,
        loop: Optional[asyncio.AbstractEventLoop] = None,
    ) -> Optional[concurrent.futures.Future]:
        """Synchronously submit `event` onto the FIFO DB worker and wake waiters once committed.

        Called from `db.on_accept` inside enclosing logical writes: synchronous submission
        guarantees strict FIFO ordering ahead of any subsequent `rearm_session_turn` /
        `update_turn` / `wait` without blocking the event loop.
        """
        prepared = self._prepare_publish(event, event_key=event_key)
        if prepared is None:
            return None
        target_loop = loop
        if target_loop is None:
            try:
                target_loop = asyncio.get_running_loop()
            except RuntimeError:
                target_loop = None
        fut = self._submit(self._publish_event_sync, *prepared)

        def _on_done(done_fut: concurrent.futures.Future) -> None:
            if done_fut.cancelled():
                return
            exc = done_fut.exception()
            if exc is not None:
                logger.error("Wait inbox publish failed", exc_info=(type(exc), exc, exc.__traceback__))
                return
            handles = done_fut.result() or []
            if not handles or target_loop is None or target_loop.is_closed():
                return
            try:
                target_loop.call_soon_threadsafe(self._wake_handles, handles)
            except RuntimeError:
                pass

        fut.add_done_callback(_on_done)
        return fut

    async def publish_shutdown(self, *, planned: bool = False,
                               stop_id: Optional[str] = None) -> None:
        """Tell parents the hub is stopping -- unless this stop is a planned restart.

        A planned restart resumes its sessions behind the gate, so a settlement event here would
        make every parent read "failed" for a worker that is about to be alive again.  A real
        stop keeps one durable signal, keyed by ``stop_id`` so two stops never collide in one
        handle's inbox (the old fixed key made the second one a silent no-op).
        """
        if planned:
            return
        stop = str(stop_id or uuid.uuid4().hex[:8])
        await self.publish_event(
            {"type": SHUTDOWN_EVENT_TYPE, "session_id": "", "content": "Hub shutdown",
             "data": {"planned": False, "stop_id": stop}},
            event_key=f"event:shutdown:{stop}",
        )

    async def repair_planned_restart(self) -> int:
        """Drop leftover shutdown events a planned restart wrote before this fix, or by a real stop.

        Only ``hub_shutdown`` rows are touched: every real business event (crashed, session_exited,
        turn_completed, approval_request, ...) stays exactly as it was, so a restart can never hide
        a worker's death or an open approval. Returns how many rows were consumed.
        """
        def repair() -> int:
            with self._write_tx() as conn:
                rows = conn.execute(
                    "SELECT id,payload_json FROM wait_inbox_events"
                    " WHERE consumed=0 AND event_type=?", (SHUTDOWN_EVENT_TYPE,)
                ).fetchall()
                cleared = 0
                for row in rows:
                    payload = self._load(row["payload_json"], {})
                    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
                    # A planned-restart event is pure noise; a real stop's event is stale the moment a
                    # fresh hub took over the inbox (its sessions were resumed or are archived).
                    if data.get("planned") is False or not data:
                        conn.execute("UPDATE wait_inbox_events SET consumed=1 WHERE id=?", (row["id"],))
                        cleared += 1
            return cleared

        return await self._run_db(repair)

    def _request_open(self, event: Dict[str, Any], request_id: Optional[str]) -> bool:
        if self._request_check is None:
            return True
        return bool(self._request_check(str(event.get("session_id") or ""), str(request_id or event.get("request_id") or "")))

    def _rearm_handle(self, conn: sqlite3.Connection, handle: str, session_id: str, turn_id: str) -> None:
        """Point one handle at this session's new turn and drop its uncollected earlier result."""
        row = conn.execute("SELECT turn_ids_json FROM wait_handles WHERE handle=?", (handle,)).fetchone()
        if not row:
            raise WaitHandleError("unknown wait handle")
        turns = self._load(row["turn_ids_json"], {})
        turns[str(session_id)] = str(turn_id)
        # A turn end of this session's earlier turn that nobody collected is superseded: the new
        # message must not be answered with it (a codex deny ends the turn at once, and parents
        # often send new instructions right after the deny without reading the wait URL).
        for event in conn.execute(
            "SELECT id,payload_json FROM wait_inbox_events WHERE handle=? AND consumed=0 AND event_type='turn_completed'",
            (handle,),
        ).fetchall():
            payload = self._load(event["payload_json"], {})
            if str(payload.get("session_id") or "") == str(session_id) and str(payload.get("turn_id") or "") != str(turn_id):
                conn.execute("UPDATE wait_inbox_events SET consumed=1 WHERE id=?", (event["id"],))
        conn.execute(
            "UPDATE wait_handles SET turn_ids_json=?,state='waiting',result_json=NULL,result_id=NULL,updated_at=? WHERE handle=?",
            (self._json(turns), time.time(), handle),
        )

    async def update_turn(self, handle: str, session_id: str, turn_id: str) -> None:
        def apply() -> None:
            with self._write_tx() as conn:
                self._rearm_handle(conn, handle, session_id, turn_id)

        await self._run_db(apply)

    def rearm_session_turn(self, session_id: str, turn_id: str) -> None:
        """Re-arm every open handle that waits on this session for its new turn.

        A turn can begin without any server call: a transcript/telemetry watcher sees a session
        the hub had marked completed working again (omp's own retry after an error stopReason).
        Submitted synchronously onto the single FIFO DB worker without blocking the event loop,
        so it runs strictly behind earlier publishes/re-arms and ahead of later ones.
        """
        sid = str(session_id)
        new_turn = str(turn_id)

        def apply() -> None:
            with self._write_tx() as conn:
                rows = conn.execute(
                    "SELECT handle,session_ids_json FROM wait_handles WHERE state != 'closed'"
                ).fetchall()
                for row in rows:
                    if sid in [str(item) for item in self._load(row["session_ids_json"], [])]:
                        self._rearm_handle(conn, row["handle"], sid, new_turn)

        fut = self._submit(apply)

        def _log_error(done_fut: concurrent.futures.Future) -> None:
            if done_fut.cancelled():
                return
            exc = done_fut.exception()
            if exc is not None:
                logger.error("Wait inbox rearm_session_turn failed", exc_info=(type(exc), exc, exc.__traceback__))

        fut.add_done_callback(_log_error)

    def _unconsumed_events(self, handle: str) -> List[Dict[str, Any]]:
        """Read and decode the handle's unconsumed events in id order (runs in the FIFO DB worker)."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id,event_type,request_id,result_id,payload_json FROM wait_inbox_events"
                " WHERE handle=? AND consumed=0 ORDER BY id", (handle,)
            ).fetchall()
        entries: List[Dict[str, Any]] = []
        for row in rows:
            item = self._load(row["payload_json"], {})
            item["result_id"] = row["result_id"] or item.get("result_id")
            entries.append({
                "id": row["id"],
                "event_type": row["event_type"],
                "request_id": row["request_id"],
                "item": item,
            })
        return entries

    def _consume_events(self, ids: List[int], handle: Optional[str] = None) -> None:
        """Mark events consumed; with a handle, also reset an 'ask' handle back to 'waiting'."""
        with self._write_tx() as conn:
            for event_id in ids:
                conn.execute("UPDATE wait_inbox_events SET consumed=1 WHERE id=?", (event_id,))
            if handle:
                conn.execute(
                    "UPDATE wait_handles SET state='waiting',updated_at=? WHERE handle=? AND state='ask'",
                    (time.time(), handle),
                )

    async def _next_event(
        self, handle: str, *, defer_turn_completed: bool = False
    ) -> Optional[Dict[str, Any]]:
        entries = await self._run_db(self._unconsumed_events, handle)
        stale: List[int] = []
        stale_ask = False
        for entry in entries:
            item = entry["item"]
            if entry["event_type"] in ASK_EVENT_TYPES:
                # An ask is repeated until it is answered, then never again: the inbox
                # checks the live request instead of trusting one answer path to clear it.
                # _request_check inspects live hub objects, so it stays on the event loop.
                if self._request_open(item, entry["request_id"]):
                    if stale:
                        await self._run_db(self._consume_events, stale, handle if stale_ask else None)
                    return item
                stale.append(entry["id"])
                stale_ask = True
                continue
            if defer_turn_completed and entry["event_type"] == "turn_completed":
                # Single-session and any_settled handles consume and persist state='done'
                # atomically in one transaction so a sibling re-arm or mid-flight cancellation
                # can never drop a finished worker's result.
                return {
                    "_deferred_turn_completed": True,
                    "event_id": entry["id"],
                    "stale_ids": stale,
                    "stale_ask": stale_ask,
                    "event": item,
                }
            # At-least-once delivery uses the stable result/request id.  Marking here is safe for
            # retries because a disconnect can replay the persisted result through the handle row.
            stale.append(entry["id"])
            await self._run_db(self._consume_events, stale, handle if stale_ask else None)
            return item
        if stale:
            await self._run_db(self._consume_events, stale, handle if stale_ask else None)
        return None

    @staticmethod
    def _ask_entry(event: Dict[str, Any]) -> Dict[str, Any]:
        """Return the stable parent-facing shape while retaining the raw event fields."""
        entry = dict(event)
        entry.setdefault("session_id", event.get("session_id"))
        entry.setdefault("request_id", event.get("request_id"))
        entry.setdefault("kind", event.get("type"))
        entry.setdefault("prompt", event.get("prompt") or event.get("content") or event.get("question") or event.get("command"))
        entry.setdefault("command", event.get("command"))
        entry.setdefault("decisions", event.get("decisions") or event.get("options"))
        entry.setdefault("options", event.get("options") or event.get("decisions"))
        entry.setdefault("result_id", event.get("result_id") or event.get("request_id"))
        entry.update(escalation_fields(event))
        return entry

    def _turn_ids_json(self, handle: str) -> Optional[str]:
        """The handle's raw turn map: an await-time generation stamp against a re-arm."""
        with self._connect() as conn:
            row = conn.execute("SELECT turn_ids_json FROM wait_handles WHERE handle=?", (handle,)).fetchone()
        return row["turn_ids_json"] if row else None

    def _store_done_result(self, handle: str, result: Dict[str, Any], result_id: Any) -> None:
        with self._write_tx() as conn:
            conn.execute(
                "UPDATE wait_handles SET result_json=?,result_id=?,state='done',updated_at=? WHERE handle=?",
                (self._json(result), result_id, time.time(), handle),
            )

    def _store_done_result_cas(
        self, handle: str, turn_stamp: Optional[str], saved: Dict[str, Any], result_id: Any
    ) -> int:
        with self._write_tx() as conn:
            return conn.execute(
                "UPDATE wait_handles SET result_json=?,result_id=?,state='done',updated_at=?"
                " WHERE handle=? AND turn_ids_json=? AND state != 'closed'",
                (self._json(saved), result_id, time.time(), handle, turn_stamp),
            ).rowcount

    def _consume_and_store_turn_completed(
        self,
        handle: str,
        event_id: int,
        stale_ids: List[int],
        stale_ask: bool,
        event: Dict[str, Any],
    ) -> tuple[str, Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
        """Atomically consume a non-group-waiting turn_completed event and persist state='done'.

        Checks only the finishing session's live turn in `wait_handles.turn_ids_json` so that
        re-arming a sibling worker on an `any_settled` handle never drops this completion, while
        re-arming the finishing session itself (B1/B2) still consumes the stale completion without
        overwriting the handle's waiting state.
        """
        with self._write_tx() as conn:
            now = time.time()
            for stale_id in stale_ids:
                conn.execute("UPDATE wait_inbox_events SET consumed=1 WHERE id=?", (stale_id,))
            hrow = conn.execute("SELECT * FROM wait_handles WHERE handle=?", (handle,)).fetchone()
            if not hrow or hrow["state"] == "closed":
                return "closed", None, None
            erow = conn.execute(
                "SELECT consumed FROM wait_inbox_events WHERE id=? AND handle=?",
                (event_id, handle),
            ).fetchone()
            if not erow or erow["consumed"]:
                if stale_ask and hrow["state"] == "ask":
                    conn.execute(
                        "UPDATE wait_handles SET state='waiting',updated_at=? WHERE handle=? AND state='ask'",
                        (now, handle),
                    )
                    hrow = conn.execute("SELECT * FROM wait_handles WHERE handle=?", (handle,)).fetchone()
                return "already_consumed", None, (self._row_dict(hrow) if hrow else None)
            finishing_sid = str(event.get("session_id") or "")
            event_turn_id = str(event.get("turn_id") or "").strip()
            turns = self._load(hrow["turn_ids_json"], {})
            handle_turn_id = str(turns.get(finishing_sid) or "").strip() if finishing_sid else ""
            if event_turn_id and handle_turn_id and event_turn_id != handle_turn_id:
                # B1/B2: completion belongs to a superseded turn for this session.
                conn.execute("UPDATE wait_inbox_events SET consumed=1 WHERE id=?", (event_id,))
                if stale_ask and hrow["state"] == "ask":
                    conn.execute(
                        "UPDATE wait_handles SET state='waiting',updated_at=? WHERE handle=? AND state='ask'",
                        (now, handle),
                    )
                    hrow = conn.execute("SELECT * FROM wait_handles WHERE handle=?", (handle,)).fetchone()
                return "stale_turn", None, (self._row_dict(hrow) if hrow else None)
            result = with_wait_outcome(dict(event))
            result.setdefault("final_response", event.get("content", ""))
            result_id = (
                event.get("result_id")
                or f"result:{event.get('session_id')}:{event.get('turn_id') or event.get('seq')}"
            )
            conn.execute("UPDATE wait_inbox_events SET consumed=1 WHERE id=?", (event_id,))
            conn.execute(
                "UPDATE wait_handles SET result_json=?,result_id=?,state='done',updated_at=?"
                " WHERE handle=? AND state != 'closed'",
                (self._json(result), result_id, now, handle),
            )
            return "done", self._done_payload(result_id, result.get("final_response", ""), [result]), None

    async def _snapshot(self, handle: str, snapshot_turns: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
        row, turn_stamp = await self._run_db(self._row_and_turn_stamp, handle)
        if not row:
            raise WaitHandleError("unknown wait handle")
        if snapshot_turns is not None:
            snapshot_turns.clear()
            snapshot_turns.update((sid, row["turn_ids"].get(sid, "")) for sid in row["session_ids"])
        # A re-arm (rearm_session_turn, update_turn) that lands while this snapshot is awaiting
        # the state provider or DB reads must win: a "done" computed from the old turn map describes
        # a turn the handle no longer waits on, and writing it would overwrite the waiting state the
        # re-arm just set. Every branch CAS-checks this stamp before storing or returning done.
        # An open parent decision is actionable and must not be hidden behind a queued
        # completion, undelivered message, or a provider snapshot that already says done.
        asks = await self._all_open_asks(handle)
        if asks:
            first = asks[0]
            return {"state": "ask", "requests": asks,
                    "result_id": first.get("result_id") or first.get("request_id")}
        single_or_any = len(row["session_ids"]) == 1 or row.get("mode") != "all_settled"
        while True:
            event = await self._next_event(handle, defer_turn_completed=single_or_any)
            if not event:
                break
            if event.get("_deferred_turn_completed"):
                status, payload, fresh_row = await self._run_db(
                    self._consume_and_store_turn_completed,
                    handle,
                    event["event_id"],
                    event["stale_ids"],
                    event["stale_ask"],
                    event["event"],
                )
                if status == "done" and payload is not None:
                    return payload
                if status == "closed":
                    return {"state": "waiting", "wait_handle": handle}
                if fresh_row is not None:
                    row = fresh_row
                continue
            kind = event.get("type")
            if kind in ("approval_request", "question"):
                asks = await self._all_open_asks(handle)
                if not asks:
                    if not self._request_open(event, event.get("request_id")):
                        continue
                    asks = [self._ask_entry(event)]
                first = asks[0]
                return {"state": "ask", "requests": asks,
                        "result_id": first.get("result_id") or first.get("request_id")}
            if kind == "turn_completed":
                # A group handle is all-settled by default.  A member completion is cached in the
                # inbox, then the state provider decides whether every member has completed.
                if self._state_provider:
                    state = await self._state_provider(list(row["session_ids"]))
                    if state.get("state") == "done":
                        result = with_wait_outcome(dict(event))
                        result.setdefault("final_response", event.get("content", ""))
                        result_id = state.get("result_id") or event.get("result_id") or f"result:{event.get('session_id')}:{event.get('turn_id') or event.get('seq')}"
                        results = [with_wait_outcome(item) for item in (state.get("results") or [result])]
                        saved = {**state, "results": results}
                        written = await self._run_db(
                            self._store_done_result_cas, handle, turn_stamp, saved, result_id
                        )
                        if not written:
                            # The handle was re-armed (or closed) while the provider ran: this done
                            # belongs to the turn it no longer waits on. Leave the new turn waiting.
                            return {"state": "waiting", "wait_handle": handle}
                        return self._done_payload(
                            result_id, state.get("final_response") or result.get("final_response", ""), results
                        )
                # A member completion is only an intermediate event for an all-settled
                # group.  Keep draining the durable inbox so a later ask or failure is
                # visible without requiring another external notification.
                continue
            if kind == UNDELIVERED_EVENT_TYPE:
                # Every undelivered message waiting in the inbox comes back at once; the handle
                # stays waiting, so the next GET waits for the turn's result again.
                events = [event] + await self._take_events(handle, UNDELIVERED_EVENT_TYPE)
                return {"state": "undelivered", "result_id": event.get("result_id"),
                        "messages": [undelivered_entry(item) for item in events]}
            if kind == RESTART_FAILED_EVENT_TYPE:
                # A worker the restart could not bring back: the parent must wake now instead of
                # waiting for a session that will never report a turn.
                data = event.get("data") if isinstance(event.get("data"), dict) else {}
                reason = str(data.get("reason") or event.get("content") or "restart resume failed")
                return {
                    "state": "failed",
                    "result_id": event.get("result_id") or event.get("request_id"),
                    "errors": [{
                        "type": RESTART_FAILED_EVENT_TYPE,
                        "message": reason,
                        "session_id": event.get("session_id") or data.get("session_id"),
                        "reason": reason,
                        "event": event,
                    }],
                }
            if kind == SHUTDOWN_EVENT_TYPE:
                data = event.get("data") if isinstance(event.get("data"), dict) else {}
                if data.get("planned") is True:
                    # A planned restart turns long polls into "keep waiting", never into failure.
                    continue
            if kind in TERMINAL_FAILURE_TYPES or kind == SHUTDOWN_EVENT_TYPE:
                message = event.get("content") or kind
                return {
                    "state": "failed",
                    "result_id": event.get("result_id") or event.get("request_id"),
                    "errors": [{"type": kind, "message": message, "event": event}],
                }
        if row["state"] == "done" and row.get("result") is not None:
            saved = row["result"] or {}
            results = [with_wait_outcome(item) for item in (saved.get("results") or [saved])]
            return self._done_payload(
                row.get("result_id"), saved.get("final_response") or saved.get("content", ""), results
            )
        if row["state"] == "failed":
            return {
                "state": "failed",
                "result_id": row.get("result_id"),
                "errors": [{"message": row.get("closed_reason") or "wait failed"}],
            }
        # P2: the state provider is asked ONCE. It queries the store for every id whose session is
        # not in memory, so calling it twice in one snapshot doubled every slow read of the poll --
        # and the second call's answer could disagree with the first one it was merged with.
        provider_state: Optional[Dict[str, Any]] = None
        if self._state_provider:
            provider_state = await self._state_provider(list(row["session_ids"]))
        if provider_state is not None:
            if provider_state.get("state") == "done" and await self._run_db(self._turn_ids_json, handle) != turn_stamp:
                # A re-arm landed while the provider ran: this done describes the replaced turn.
                return {"state": "waiting", "wait_handle": handle}
            if provider_state.get("state") in ("done", "failed", "ask"):
                state = provider_state
                if state.get("state") == "failed" and not state.get("errors"):
                    state = {**state, "errors": [{"message": state.get("error") or "wait failed"}]}
                if state.get("state") == "done":
                    results = [with_wait_outcome(item) for item in (state.get("results") or [])]
                    # A group has no single answer (the provider's value is None); keep it as the
                    # provider state had it instead of turning it into an empty string.
                    return {**state, **self._done_payload(
                        state.get("result_id"), state.get("final_response"), results
                    )}
                return state
        waiting: Dict[str, Any] = {"state": "waiting", "wait_handle": handle}
        if provider_state is not None:
            # A queued member is still waiting, but it is waiting in a line: carry its ticket
            # ("queue" for one session, "queued" for a group) so the parent can report the place.
            waiting.update({key: provider_state[key] for key in ("queue", "queued", "under_review") if key in provider_state})
        return waiting

    @staticmethod
    def _done_payload(result_id: Any, final_response: Any, results: List[Dict[str, Any]]) -> Dict[str, Any]:
        """A done result keeps its state; every entry names its outcome, errors are listed once."""
        payload = {"state": "done", "result_id": result_id, "final_response": final_response, "results": results}
        errors = engine_errors_of(results)
        if errors:
            payload["engine_errors"] = errors
        return payload

    async def _take_events(self, handle: str, event_type: str) -> List[Dict[str, Any]]:
        """Consume and return every unconsumed event of `event_type` in the handle's inbox, in order."""
        def take() -> List[Dict[str, Any]]:
            with self._write_tx() as conn:
                rows = conn.execute(
                    "SELECT id,event_type,request_id,result_id,payload_json FROM wait_inbox_events"
                    " WHERE handle=? AND consumed=0 AND event_type=? ORDER BY id",
                    (handle, event_type),
                ).fetchall()
                items = []
                for row in rows:
                    conn.execute("UPDATE wait_inbox_events SET consumed=1 WHERE id=?", (row["id"],))
                    item = self._load(row["payload_json"], {})
                    item["result_id"] = row["result_id"] or item.get("result_id")
                    items.append(item)
            return items

        return await self._run_db(take)

    def _open_ask_rows(self, handle: str) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT request_id,result_id,payload_json FROM wait_inbox_events"
                " WHERE handle=? AND consumed=0 AND event_type IN ('approval_request','question') ORDER BY id",
                (handle,),
            ).fetchall()
        entries: List[Dict[str, Any]] = []
        for row in rows:
            item = self._load(row["payload_json"], {})
            item["request_id"] = row["request_id"] or item.get("request_id")
            item["result_id"] = row["result_id"] or item.get("result_id") or item.get("request_id")
            entries.append({"request_id": row["request_id"], "item": item})
        return entries

    async def _all_open_asks(self, handle: str) -> List[Dict[str, Any]]:
        entries = await self._run_db(self._open_ask_rows, handle)
        asks = []
        for entry in entries:
            item = entry["item"]
            if self._request_open(item, entry["request_id"]):
                asks.append(self._ask_entry(item))
        return asks

    async def wait(self, handle: str, timeout: float = 25.0, ask_coalesce_ms: int = 0,
                   *, snapshot_turns: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
        timeout = max(0.1, min(float(timeout), 300.0))
        ask_coalesce_ms = max(0, min(int(ask_coalesce_ms), 5000))
        token = secrets.token_urlsafe(12)
        future = asyncio.get_running_loop().create_future()
        async with self._lock:
            prior = self._waiters.get(handle)
            if prior and not prior[1].done():
                prior[1].set_result({"state": "superseded", "wait_handle": handle})
            self._waiters[handle] = (token, future)
        deadline = time.monotonic() + timeout
        coalesced = False
        try:
            if not await self._run_db(self._row_sync, handle):
                raise WaitHandleError("unknown wait handle")
            if future.done() and isinstance(future.result(), dict):
                return dict(future.result())
            if self._closing_planned:
                return {"state": "waiting", "wait_handle": handle, "hub_restarting": True}
            current_waiter = self._waiters.get(handle)
            if not current_waiter or current_waiter[0] != token:
                return {"state": "superseded", "wait_handle": handle}
            while True:
                current = await self._snapshot(handle, snapshot_turns)
                if current.get("state") != "waiting":
                    if current.get("state") == "ask" and ask_coalesce_ms and not coalesced:
                        coalesced = True
                        remain = max(0.0, deadline - time.monotonic())
                        if remain:
                            await asyncio.sleep(min(ask_coalesce_ms / 1000.0, remain))
                        current_waiter = self._waiters.get(handle)
                        if not current_waiter or current_waiter[0] != token:
                            if future.done() and isinstance(future.result(), dict):
                                return dict(future.result())
                            return {"state": "superseded", "wait_handle": handle}
                        if future.done() and future.result() is not True:
                            return dict(future.result())
                        # Read a fresh snapshot even when the window used up the timeout: an ask
                        # still open must be returned, never hidden behind state=waiting.
                        continue
                    return {"wait_handle": handle, **current}
                if future.done() and isinstance(future.result(), dict):
                    return dict(future.result())
                # A queued member's ticket travels with every waiting answer, so a parent that
                # timed out still learns its place in line (the snapshot may have been computed
                # before the ticket existed, so it is not required to be there).
                queued = {key: current[key] for key in ("queue", "queued", "under_review") if key in current}
                remain = deadline - time.monotonic()
                if remain <= 0:
                    return {"wait_handle": handle, "state": "waiting", **queued}
                try:
                    await asyncio.wait_for(asyncio.shield(future), remain)
                except asyncio.TimeoutError:
                    return {"wait_handle": handle, "state": "waiting", **queued}
                current_waiter = self._waiters.get(handle)
                if not current_waiter or current_waiter[0] != token:
                    if future.done() and isinstance(future.result(), dict):
                        return dict(future.result())
                    return {"state": "superseded", "wait_handle": handle}
                if not future.done() or future.result() is True:
                    future = asyncio.get_running_loop().create_future()
                    self._waiters[handle] = (token, future)
                    continue
                return dict(future.result())
        finally:
            current = self._waiters.get(handle)
            if current and current[0] == token:
                self._waiters.pop(handle, None)

    async def close(self, *, planned: bool = False) -> None:
        """Release every in-flight long poll and drain queued FIFO DB work.

        A planned restart answers "the hub is restarting, keep waiting" instead of `superseded`
        (or `failed`): the handle is still valid after the replacement hub restores the inbox,
        and a parent that settles now would give up on a worker that is coming back.
        """
        if planned:
            self._closing_planned = True
        try:
            for handle, waiter in list(self._waiters.items()):
                if waiter[1].done():
                    continue
                if planned:
                    waiter[1].set_result({"state": "waiting", "wait_handle": handle, "hub_restarting": True})
                else:
                    waiter[1].set_result({"state": "superseded", "wait_handle": handle})
            self._waiters.clear()
            with self._executor_lock:
                has_executor = self._db_executor is not None
            if has_executor:
                try:
                    await self._run_db(lambda: None)
                except Exception:
                    pass
            if not planned:
                with self._executor_lock:
                    executor = self._db_executor
                    self._db_executor = None
                    self._worker_thread_id = None
                if executor is not None:
                    await asyncio.to_thread(executor.shutdown, wait=True)
        finally:
            if planned:
                self._closing_planned = False
