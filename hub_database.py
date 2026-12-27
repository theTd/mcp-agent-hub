"""SQLite storage and transactions. Called only off the asyncio event loop."""
import json
import logging
import os
import pickle
import sqlite3
import threading
import time
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any, Dict, List, Optional

import hub_v2_store as v2_store
import hub_v2_events as native
import hub_v2_reads as reads


class _ClosingCursor(sqlite3.Cursor):
    def fetchone(self):
        try:
            return super().fetchone()
        finally:
            self.close()

    def fetchall(self):
        try:
            return super().fetchall()
        finally:
            self.close()


class _ClosingConnection(sqlite3.Connection):
    def execute(self, sql, parameters=()):
        cursor = self.cursor(factory=_ClosingCursor)
        try:
            cursor.execute(sql, parameters)
            if cursor.description is None:
                cursor.close()
            return cursor
        except BaseException:
            cursor.close()
            raise

    def executescript(self, sql):
        cursor = self.cursor(factory=_ClosingCursor)
        try:
            cursor.executescript(sql)
        finally:
            cursor.close()


END_REASON_LABELS = {
    "exited": "已退出",
    "crashed": "异常退出",
    "terminated": "已终止",
    "interrupted": "已中断",
}

ARCHIVE_COLUMNS = (
    "end_reason", "archived_at", "spawned_at", "profile_snapshot", "conversation_ref",
    "scrollback", "last_screen", "parent_messages", "resume_count", "last_resumed_at",
    "resumable", "resume_block_reason", "context_window_json",
)


_ROUTING_REVIEWS_DDL = """
CREATE TABLE IF NOT EXISTS {table} (
    session_id TEXT NOT NULL,
    turn_id TEXT NOT NULL,
    agent_type TEXT NOT NULL,

    engine TEXT NOT NULL,
    effective_model TEXT NOT NULL,
    effective_thinking_level TEXT NOT NULL,

    critic_model TEXT NOT NULL,
    routing_context_digest TEXT,
    prompt_version TEXT NOT NULL,
    directive_source TEXT,

    status TEXT NOT NULL,
    verdict TEXT,
    reason_code TEXT,
    reason TEXT,
    recommendation TEXT,
    basis TEXT,
    truncated_fields_json TEXT NOT NULL DEFAULT '[]',

    created_at REAL NOT NULL,
    started_at REAL,
    finished_at REAL,
    updated_at REAL NOT NULL,

    disposition TEXT,
    disposition_reason TEXT,
    disposition_at REAL,

    -- A refused pre-launch review that the parent overrode points at the session it launched.
    launched_session_id TEXT,
    launched_turn_id TEXT,

    PRIMARY KEY (session_id, turn_id),

    CHECK (length(session_id) > 0),
    CHECK (length(turn_id) > 0),
    CHECK (status IN ('pending', 'complete', 'unreviewed')),
    CHECK (verdict IS NULL OR verdict IN ('MATCH', 'OVERRIDE', 'UNCERTAIN', 'WARNING', 'HIGH_RISK')),
    CHECK (directive_source IS NULL OR directive_source = 'parent_relayed'),
    CHECK (basis IS NULL OR basis IN ('parent_relayed', 'reasonable_exception')),
    CHECK (
        (status = 'pending' AND verdict IS NULL AND reason_code IS NULL AND finished_at IS NULL)
        OR (status = 'complete' AND verdict IS NOT NULL AND reason_code IS NULL AND finished_at IS NOT NULL)
        OR (status = 'unreviewed' AND verdict IS NULL AND reason_code IS NOT NULL AND finished_at IS NOT NULL)
    ),
    CHECK (disposition IS NULL OR disposition IN ('adopted', 'kept_with_reason', 'extra_verification')),
    CHECK (
        (disposition IS NULL AND disposition_at IS NULL AND disposition_reason IS NULL)
        OR (disposition IS NOT NULL AND status = 'complete' AND verdict IN ('WARNING', 'HIGH_RISK')
            AND disposition_at IS NOT NULL)
    ),
    CHECK (launched_session_id IS NULL OR (length(launched_session_id) > 0 AND COALESCE(disposition, '') = 'kept_with_reason')),
    CHECK (
        disposition IS NULL
        OR disposition <> 'kept_with_reason'
        OR length(trim(coalesce(disposition_reason, ''))) > 0
    ),
    CHECK (reason IS NULL OR length(reason) <= 480),
    CHECK (recommendation IS NULL OR length(recommendation) <= 360),
    CHECK (disposition_reason IS NULL OR length(disposition_reason) <= 300)
);
"""

_ROUTING_REVIEW_COLUMNS = """
    session_id, turn_id, agent_type, engine, effective_model,
    effective_thinking_level, critic_model, routing_context_digest, prompt_version, directive_source,
    status, verdict, reason_code, reason, recommendation,
    basis, truncated_fields_json, created_at, started_at, finished_at,
    updated_at, disposition, disposition_reason, disposition_at
"""


class HubDatabase:
    """SQLite persistence layer ensuring Sub-Agent trace, intermediate messages, and final_response survive process exit & hub restarts."""

    def __init__(self, db_path: Path):
        self.db_path = db_path
        self._writer = None
        self._writer_thread = None
        self._init_db()

    @staticmethod
    def _connect(path, *, timeout=0.1):
        conn = sqlite3.connect(str(path), timeout=timeout, factory=_ClosingConnection)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA synchronous=FULL")
        except BaseException:
            conn.close()
            raise
        return conn

    @contextmanager
    def _conn(self):
        if self._writer is not None and threading.get_ident() == self._writer_thread:
            yield self._writer
            return
        conn = self._connect(self.db_path)
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def open_writer(self):
        self._writer_thread = threading.get_ident()
        self._writer = self._connect(self.db_path)

    def close_writer(self):
        if self._writer is not None:
            self._writer.close()
            self._writer = None

    def apply_batch(self, units):
        """One transaction; rollback retains every logical unit for an ordered retry."""
        conn = self._writer
        retry_reviews = []
        try:
            conn.execute("BEGIN IMMEDIATE")
            for operations in units:
                for operation in operations:
                    name, args, kwargs = pickle.loads(operation)
                    if name == "save_routing_review":
                        try:
                            with self._review_savepoint(conn):
                                self.save_routing_review(*args, **kwargs)
                        except Exception as exc:
                            if isinstance(exc, sqlite3.OperationalError):
                                retry_reviews.append(args[0] if args else kwargs.get("record"))
                            logging.getLogger(__name__).warning("Routing review write failed")
                    else:
                        getattr(self, name)(*args, **kwargs)
            conn.commit()
            return retry_reviews
        except BaseException:
            conn.rollback()
            raise

    def _init_db(self):
        conn = self._connect(self.db_path, timeout=2.0)
        try:
            mode = conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]
            if str(mode).lower() != "wal":
                raise RuntimeError("Hub database requires WAL mode")
        finally:
            conn.close()
        self._create_schema()

    def _create_schema(self):
        with self._conn() as conn:
            # DDL on a multi-GB live database can lose the schema lock to the running hub for a
            # moment; a 5 s wait turns the occasional `database is locked` into a short pause.
            conn.execute("PRAGMA busy_timeout = 5000")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS sessions (
                    session_id TEXT PRIMARY KEY,
                    profile_id TEXT,
                    profile_name TEXT,
                    kind TEXT,
                    title TEXT,
                    cwd TEXT,
                    status TEXT,
                    created_at REAL,
                    updated_at REAL,
                    ended_at REAL,
                    exit_code INTEGER,
                    step_count INTEGER DEFAULT 0,
                    current_activity TEXT DEFAULT '',
                    last_task TEXT DEFAULT '',
                    engine TEXT DEFAULT '',
                    effective_model TEXT,
                    effective_thinking_level TEXT,
                    final_response TEXT,
                    final_response_source TEXT,
                    files_changed_json TEXT DEFAULT '[]',
                    scrollback_text TEXT DEFAULT '',
                    transcript_path TEXT DEFAULT ''
                    ,turn_id TEXT DEFAULT ''
                    ,wait_handle TEXT DEFAULT ''
                    ,context_window_json TEXT
                );

                CREATE TABLE IF NOT EXISTS tool_calls (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT,
                    step_num INTEGER,
                    timestamp REAL,
                    tool_name TEXT,
                    input_summary TEXT,
                    output_summary TEXT,
                    status TEXT,
                    source TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_tools_session ON tool_calls(session_id, id);

                CREATE TABLE IF NOT EXISTS intermediate_messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT,
                    step_num INTEGER,
                    timestamp REAL,
                    content TEXT,
                    source TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_msgs_session ON intermediate_messages(session_id, id);

                CREATE TABLE IF NOT EXISTS approval_reviews (
                    review_id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL,
                    turn_id TEXT,
                    request_id TEXT NOT NULL,
                    subject_hash TEXT NOT NULL,
                    state TEXT NOT NULL,
                    decision TEXT,
                    reason_code TEXT,
                    risk_tags_json TEXT NOT NULL,
                    summary TEXT,
                    suggestion TEXT,
                    backend_protocol TEXT,
                    model TEXT,
                    policy_version TEXT,
                    latency_ms INTEGER,
                    created_at REAL NOT NULL,
                    decided_at REAL,
                    executed_state TEXT NOT NULL,
                    actor TEXT NOT NULL,
                    gate_stage TEXT,
                    gate_detail TEXT,
                    subject_kind TEXT,
                    subject_family TEXT,
                    lane TEXT,
                    evidence_level TEXT,
                    subject_json TEXT,
                    principle_id TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_reviews_session
                    ON approval_reviews(session_id, created_at DESC);

                CREATE TABLE IF NOT EXISTS approval_principles (
                    principle_id         TEXT PRIMARY KEY,
                    session_id           TEXT NOT NULL,
                    group_name           TEXT,
                    turn_id              TEXT,
                    review_id            TEXT,
                    request_id           TEXT,
                    decision             TEXT NOT NULL CHECK (decision IN ('permit','forbid')),
                    subject_kind         TEXT NOT NULL,
                    subject_family       TEXT NOT NULL,
                    scope_kind           TEXT NOT NULL DEFAULT 'guidance',
                    scope_json           TEXT NOT NULL DEFAULT '{}',
                    text                 TEXT NOT NULL,
                    one_off              INTEGER NOT NULL DEFAULT 0,
                    allow_sandbox_bypass INTEGER NOT NULL DEFAULT 0,
                    allow_outside_roots  INTEGER NOT NULL DEFAULT 0,
                    group_shared         INTEGER NOT NULL DEFAULT 0,
                    uses_limit           INTEGER,
                    uses_used            INTEGER NOT NULL DEFAULT 0,
                    created_at           REAL NOT NULL,
                    expires_at           REAL,
                    revoked_at           REAL,
                    revoke_reason        TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_approval_principles_session
                    ON approval_principles(session_id, revoked_at, created_at);
                CREATE INDEX IF NOT EXISTS idx_approval_principles_group
                    ON approval_principles(group_name, group_shared, revoked_at, created_at);

                CREATE TABLE IF NOT EXISTS worker_events (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT,
                    timestamp REAL,
                    type TEXT,
                    category TEXT,
                    content TEXT,
                    status TEXT,
                    files_changed_json TEXT,
                    request_id TEXT
                );
                """
            )
            # Serialize the schema check and keep the rebuild and indexes atomic.
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(_ROUTING_REVIEWS_DDL.format(table="routing_reviews"))
                schema = conn.execute(
                    "SELECT sql FROM sqlite_master WHERE type='table' AND name='routing_reviews'"
                ).fetchone()[0]
                # Rebuild an older table (narrower text limits, HIGH_RISK-only dispositions, no
                # launched_session_id) by copying every shared column; no row is dropped.
                if ("length(reason) <= 240" in schema or "length(recommendation) <= 200" in schema
                        or "launched_session_id" not in schema):
                    conn.execute("DROP TABLE IF EXISTS routing_reviews_new")
                    conn.execute(_ROUTING_REVIEWS_DDL.format(table="routing_reviews_new"))
                    columns = _ROUTING_REVIEW_COLUMNS
                    conn.execute(f"INSERT INTO routing_reviews_new ({columns}) SELECT {columns} FROM routing_reviews")
                    conn.execute("DROP TABLE routing_reviews")
                    conn.execute("ALTER TABLE routing_reviews_new RENAME TO routing_reviews")
                conn.execute("""
                    CREATE INDEX IF NOT EXISTS idx_routing_reviews_session_created
                    ON routing_reviews(session_id, created_at DESC, turn_id DESC)
                """)
                conn.execute("""
                    CREATE INDEX IF NOT EXISTS idx_routing_reviews_pending
                    ON routing_reviews(updated_at) WHERE status = 'pending'
                """)
                conn.execute("""
                    CREATE INDEX IF NOT EXISTS idx_routing_reviews_launched_session
                    ON routing_reviews(launched_session_id) WHERE launched_session_id IS NOT NULL
                """)
                conn.execute("""
                    CREATE INDEX IF NOT EXISTS idx_routing_reviews_created_at
                    ON routing_reviews(created_at DESC)
                """)
            # B9: persisted history must say which engine/model really ran, and which process status ended.
            # Archive spec §3: an ended session keeps everything needed to view and revive it. Old rows
            # get NULLs; every ALTER that already ran fails harmlessly, so a second start is a no-op.
            for ddl in (
                "ALTER TABLE sessions ADD COLUMN transcript_path TEXT DEFAULT ''",
                "ALTER TABLE sessions ADD COLUMN engine TEXT DEFAULT ''",
                "ALTER TABLE sessions ADD COLUMN effective_model TEXT",
                "ALTER TABLE sessions ADD COLUMN effective_thinking_level TEXT",
                "ALTER TABLE sessions ADD COLUMN end_reason TEXT",
                "ALTER TABLE sessions ADD COLUMN archived_at REAL",
                "ALTER TABLE sessions ADD COLUMN spawned_at REAL",
                "ALTER TABLE sessions ADD COLUMN profile_snapshot TEXT",
                "ALTER TABLE sessions ADD COLUMN conversation_ref TEXT",
                "ALTER TABLE sessions ADD COLUMN scrollback BLOB",
                "ALTER TABLE sessions ADD COLUMN last_screen TEXT DEFAULT ''",
                "ALTER TABLE sessions ADD COLUMN parent_messages TEXT",
                "ALTER TABLE sessions ADD COLUMN resume_count INTEGER DEFAULT 0",
                "ALTER TABLE sessions ADD COLUMN last_resumed_at REAL",
                "ALTER TABLE sessions ADD COLUMN resumable INTEGER",
                "ALTER TABLE sessions ADD COLUMN resume_block_reason TEXT",
                "ALTER TABLE sessions ADD COLUMN turn_id TEXT DEFAULT ''",
                "ALTER TABLE sessions ADD COLUMN wait_handle TEXT DEFAULT ''",
                "ALTER TABLE sessions ADD COLUMN context_window_json TEXT",
                # Engine-error turns: the current turn's completion evidence and its ended-turn
                # outcome, so a closed member's wait state is read, never inferred from an answer
                # D2 keeps across turns (finding: a member that answered turn 1 and died mid-turn
                # read as done with the old answer).
                "ALTER TABLE sessions ADD COLUMN completion_reported INTEGER",
                "ALTER TABLE sessions ADD COLUMN last_turn_outcome TEXT",
                "ALTER TABLE sessions ADD COLUMN last_turn_error_json TEXT",
                "ALTER TABLE sessions ADD COLUMN previous_turn_answer TEXT",
                "ALTER TABLE sessions ADD COLUMN previous_turn_answer_source TEXT",
                "ALTER TABLE sessions ADD COLUMN previous_turn_id TEXT",
                # Transcript feed: structured tool fields (tool, call id, input, output, ok) of an event.
                "ALTER TABLE worker_events ADD COLUMN data_json TEXT",
                # Layered gate (plan §6.11): which stage refused, what subject it judged, which
                # lane it took and which principle answered. Old rows keep NULLs.
                "ALTER TABLE approval_reviews ADD COLUMN gate_stage TEXT",
                "ALTER TABLE approval_reviews ADD COLUMN gate_detail TEXT",
                "ALTER TABLE approval_reviews ADD COLUMN subject_kind TEXT",
                "ALTER TABLE approval_reviews ADD COLUMN subject_family TEXT",
                "ALTER TABLE approval_reviews ADD COLUMN lane TEXT",
                "ALTER TABLE approval_reviews ADD COLUMN evidence_level TEXT",
                "ALTER TABLE approval_reviews ADD COLUMN subject_json TEXT",
                "ALTER TABLE approval_reviews ADD COLUMN principle_id TEXT",
            ):
                try:
                    conn.execute(ddl)
                except sqlite3.OperationalError as exc:
                    if 'duplicate column name' not in str(exc).lower():
                        raise
            # The console polls `/api/sessions` every 2 s, and each poll reads the newest rows plus the
            # archive count. On the live 5.01 GB state (8,874 session rows) the two reads scanned the
            # whole table (911 ms + 736 ms) and routinely blew the 2.0 s persistence read budget,
            # answering 503. These are additive partial indexes on the exact orderings those queries
            # use, so each one becomes an index walk that stops after `LIMIT` rows.
            #
            # They must come AFTER the ALTERs above: `archived_at` only exists on an old database
            # once that migration has run, and an index naming a missing column would fail.
            for index_ddl in (
                # list_persisted_sessions(include_archived=True): newest rows, queued placeholders out.
                "CREATE INDEX IF NOT EXISTS idx_sessions_recent_nonqueued "
                "ON sessions(COALESCE(ended_at, updated_at, created_at) DESC) "
                "WHERE status <> 'queued'",
                # list_persisted_sessions(include_archived=False): the same walk over unarchived rows.
                "CREATE INDEX IF NOT EXISTS idx_sessions_unarchived_recent "
                "ON sessions(COALESCE(ended_at, updated_at, created_at) DESC) "
                "WHERE archived_at IS NULL AND status <> 'queued'",
                # list_archived() / count_archived(): archive order, and a covering count.
                "CREATE INDEX IF NOT EXISTS idx_sessions_archived_order "
                "ON sessions(COALESCE(ended_at, archived_at, updated_at) DESC, archived_at DESC) "
                "WHERE archived_at IS NOT NULL",
                # list_queued_session_ids(): a covering scan of the handful of queued placeholders.
                "CREATE INDEX IF NOT EXISTS idx_sessions_queued "
                "ON sessions(session_id) WHERE status = 'queued'",
                # list_unnormalized_session_ids(): the start-up archive normalisation used to read
                # every row (8,899 open/close roundtrips on the live 5.27 GB state, 21-65 s) just to
                # skip the rows it had already normalised. This covering partial index holds only the
                # rows that still need work, so that loop is normally empty.
                "CREATE INDEX IF NOT EXISTS idx_sessions_unnormalized "
                "ON sessions(session_id) "
                "WHERE archived_at IS NULL OR archived_at = 0 OR archived_at = '' OR resumable IS NULL",
            ):
                conn.execute(index_ddl)
            # Every worker_events read filters by session. Without this index each one scanned the
            # whole table (66k rows, ~65 ms on the live data of 2026-11-12, three scans per mailbox
            # history); with it a lookup takes well under a millisecond.
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_worker_events_session ON worker_events(session_id, seq)"
            )
            v2_store.initialize(conn)

    def v2_read(self, *args, **kwargs):
        # Never borrow the writer, even for an in-process reader on its thread.
        uri = Path(self.db_path).absolute().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=0.1)) as conn:
            return reads.read(conn, *args, **kwargs)

    def v2_command(self, operation, args):
        from hub_v2_commands import TRANSACTIONS
        with self._conn() as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            return TRANSACTIONS[operation](conn, *args)

    @contextmanager
    def _v2_writer(self):
        # Persistence batches already hold the write lock. Direct producers
        # must take it before observing the task and allocating a sequence.
        with self._conn() as conn:
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
            yield conn

    def v2_record_transition(self, sid, state, **fields):
        with self._v2_writer() as conn:
            return native.transition(conn, sid, state, **fields)

    def v2_request(self, sid, turn_id, context, item, state, answer):
        with self._v2_writer() as conn:
            task = v2_store.task_for(conn, sid)
            if not task or task["payload"]["turn_id"] != turn_id or (
                    state == "open" and (task["payload"]["state"] == "running" or (
                        (context or {}).get("async_question_pending") and task["payload"]["state"] == "completed"))):
                task = native.transition(conn, sid, "waiting", turn_id=turn_id, context=context)
            if task and task["payload"]["state"] not in native.TERMINAL:
                native.request_event(conn, task["payload"], item, state, answer)

    def v2_dequeue(self, sid):
        with self._v2_writer() as conn:
            task = v2_store.task_for(conn, sid)
            if task:
                v2_store.append(conn, dict(task["payload"], dequeued=True))

    @staticmethod
    @contextmanager
    def _review_savepoint(conn):
        conn.execute("SAVEPOINT routing_write")
        try:
            yield
        except BaseException:
            conn.execute("ROLLBACK TO routing_write")
            raise
        finally:
            conn.execute("RELEASE routing_write")

    _ROUTING_FIELDS = (
        "session_id", "turn_id", "agent_type", "engine", "effective_model",
        "effective_thinking_level", "critic_model", "routing_context_digest",
        "prompt_version", "directive_source", "status", "verdict", "reason_code",
        "reason", "recommendation", "basis", "truncated_fields_json", "created_at",
        "started_at", "finished_at", "updated_at",
    )

    def _upsert_routing_review(self, conn, record: dict[str, Any]) -> None:
        fields = self._ROUTING_FIELDS
        updates = ", ".join(f"{key}=excluded.{key}" for key in fields[2:])
        values = dict.fromkeys(fields)
        values["truncated_fields_json"] = "[]"
        values.update(record)
        conn.execute(
            f"INSERT INTO routing_reviews ({','.join(fields)}) VALUES ({','.join('?' for _ in fields)}) "
            f"ON CONFLICT(session_id, turn_id) DO UPDATE SET {updates} "
            "WHERE routing_reviews.status='pending' AND "
            "(excluded.status <> 'pending' OR excluded.updated_at >= routing_reviews.updated_at)",
            tuple(values[k] for k in fields),
        )

    def save_routing_review(self, record: dict[str, Any]) -> None:
        with self._conn() as conn, self._review_savepoint(conn):
            self._upsert_routing_review(conn, record)

    def abandon_routing_reviews(self, reason_code: str, timestamp: float) -> None:
        with self._conn() as conn:
            conn.execute(
                "UPDATE routing_reviews SET status='unreviewed', verdict=NULL, reason_code=?, "
                "finished_at=?, updated_at=? WHERE status='pending'", (reason_code, timestamp, timestamp))

    def persist_routing_review_override(self, record: dict[str, Any], reason: str, timestamp: float,
                                        launched_session_id: str, launched_turn_id: str) -> None:
        """Store a refused pre-launch review (a no-op when already stored) and mark it kept with a
        reason, linked to the session it launched, in one transaction: a launched override can never
        leave its refusal behind as a plain, unoverridden block."""
        session_id, turn_id = record["session_id"], record["turn_id"]
        with self._conn() as conn, self._review_savepoint(conn):
            self._upsert_routing_review(conn, record)
            conn.execute(
                "UPDATE routing_reviews SET disposition='kept_with_reason', disposition_reason=?, "
                "disposition_at=?, updated_at=?, launched_session_id=?, launched_turn_id=? "
                "WHERE session_id=? AND turn_id=? AND status='complete' "
                "AND verdict IN ('WARNING','HIGH_RISK') AND disposition IS NULL",
                (reason, timestamp, timestamp, launched_session_id, launched_turn_id, session_id, turn_id))

    def get_routing_review(self, session_id: str, turn_id: str) -> dict[str, Any] | None:
        rows = self.get_routing_reviews([(session_id, turn_id)])
        return rows[0] if rows else None

    def has_routing_reviews(self) -> bool:
        with self._conn() as conn:
            return conn.execute("SELECT 1 FROM routing_reviews LIMIT 1").fetchone() is not None

    @staticmethod
    def _launched_alias(row) -> dict[str, Any]:
        """An overridden pre-launch review, read under the session it launched."""
        data = dict(row)
        return dict(data, review_id=data["session_id"], session_id=data["launched_session_id"],
                    turn_id=data["launched_turn_id"] or data["turn_id"])

    def get_latest_routing_review(self, session_id: str) -> dict[str, Any] | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM routing_reviews WHERE session_id=? OR launched_session_id=? "
                "ORDER BY created_at DESC, turn_id DESC LIMIT 1",
                (session_id, session_id)).fetchone()
            if row is None:
                return None
            if row["session_id"] != session_id and row["launched_session_id"] == session_id:
                return self._launched_alias(row)
            return dict(row)

    def get_routing_reviews(self, keys: list[tuple[str, str]]) -> list[dict[str, Any]]:
        """Rows by (session_id, turn_id); an overridden pre-launch review also answers for the
        (launched_session_id, launched_turn_id) it launched, keyed under that session."""
        result = []
        with self._conn() as conn:
            for index in range(0, len(keys), 400):
                chunk = keys[index:index + 400]
                markers = ",".join("(?,?)" for _ in chunk)
                values = tuple(value for pair in chunk for value in pair)
                rows = conn.execute(
                    f"SELECT * FROM routing_reviews WHERE (session_id,turn_id) IN (VALUES {markers})",
                    values).fetchall()
                result.extend(map(dict, rows))
                found = {(row["session_id"], row["turn_id"]) for row in rows}
                aliases = conn.execute(
                    "SELECT * FROM routing_reviews WHERE launched_session_id IS NOT NULL AND "
                    f"(launched_session_id,launched_turn_id) IN (VALUES {markers})",
                    values).fetchall()
                for row in aliases:
                    alias = self._launched_alias(row)
                    if (alias["session_id"], alias["turn_id"]) not in found:
                        result.append(alias)
        return result

    def get_routing_review_stats(self, since: float, limit: int) -> dict[str, Any]:
        """Window summary plus the newest refused (WARNING / HIGH_RISK) pre-launch reviews."""
        with self._conn() as conn:
            totals = conn.execute(
                "SELECT COUNT(*) AS total, "
                "SUM(status='complete') AS complete, SUM(status='unreviewed') AS unreviewed, "
                "SUM(status='unreviewed' AND reason_code='timeout') AS timeout_count "
                "FROM routing_reviews WHERE created_at >= ? AND status <> 'pending'", (since,)).fetchone()
            verdicts = {row[0]: row[1] for row in conn.execute(
                "SELECT verdict, COUNT(*) FROM routing_reviews WHERE created_at >= ? AND status='complete' "
                "GROUP BY verdict", (since,)).fetchall()}
            intercepted = conn.execute(
                "SELECT COUNT(*) AS intercepted, SUM(launched_session_id IS NOT NULL) AS overridden "
                "FROM routing_reviews WHERE created_at >= ? AND status='complete' "
                "AND verdict IN ('WARNING','HIGH_RISK') AND session_id LIKE 'prelaunch-%'", (since,)).fetchone()
            items = conn.execute(
                "SELECT session_id, turn_id, created_at, finished_at, agent_type, engine, effective_model, "
                "effective_thinking_level, verdict, reason, recommendation, disposition, disposition_reason, "
                "disposition_at, launched_session_id FROM routing_reviews "
                "WHERE created_at >= ? AND status='complete' AND verdict IN ('WARNING','HIGH_RISK') "
                "AND session_id LIKE 'prelaunch-%' ORDER BY created_at DESC, session_id DESC LIMIT ?", (since, limit)).fetchall()
        return {
            "total": int(totals["total"] or 0),
            "complete": int(totals["complete"] or 0),
            "unreviewed": int(totals["unreviewed"] or 0),
            "timeout_count": int(totals["timeout_count"] or 0),
            "verdicts": {name: int(verdicts.get(name) or 0)
                         for name in ("MATCH", "OVERRIDE", "UNCERTAIN", "WARNING", "HIGH_RISK")},
            "intercepted_count": int(intercepted["intercepted"] or 0),
            "overridden_count": int(intercepted["overridden"] or 0),
            "items": [dict(row) for row in items],
        }

    def get_session_turn_ids(self, session_ids: list[str]) -> dict[str, str]:
        result = {}
        with self._conn() as conn:
            for index in range(0, len(session_ids), 800):
                chunk = session_ids[index:index + 800]
                markers = ",".join("?" for _ in chunk)
                result.update(conn.execute(
                    f"SELECT session_id,turn_id FROM sessions WHERE session_id IN ({markers})", chunk).fetchall())
        return result

    _REVIEW_FIELDS = (
        "review_id", "session_id", "turn_id", "request_id", "subject_hash", "state",
        "decision", "reason_code", "risk_tags_json", "summary", "suggestion",
        "backend_protocol", "model", "policy_version", "latency_ms", "created_at",
        "decided_at", "executed_state", "actor",
        "gate_stage", "gate_detail", "subject_kind", "subject_family", "lane",
        "evidence_level", "subject_json", "principle_id",
    )

    def save_approval_review(self, row):
        fields = ", ".join(self._REVIEW_FIELDS)
        markers = ", ".join("?" for _ in self._REVIEW_FIELDS)
        updates = ", ".join(
            f"{key}=excluded.{key}" for key in self._REVIEW_FIELDS[5:] if key != "executed_state"
        )
        updates += (
            ", executed_state=CASE WHEN approval_reviews.executed_state IN ('confirmed','unknown') "
            "THEN approval_reviews.executed_state ELSE excluded.executed_state END"
        )
        with self._conn() as conn:
            conn.execute(
                f"INSERT INTO approval_reviews ({fields}) VALUES ({markers}) "
                f"ON CONFLICT(review_id) DO UPDATE SET {updates}",
                tuple(row.get(key) for key in self._REVIEW_FIELDS),
            )

    def list_approval_reviews(self, session_id, limit=50):
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM approval_reviews WHERE session_id=? ORDER BY created_at DESC LIMIT ?",
                (session_id, min(1000, max(1, limit))),
            ).fetchall()
        return [dict(row) for row in rows]

    def approval_review_usage(self, session_id, since):
        with self._conn() as conn:
            count = conn.execute(
                "SELECT COUNT(*) FROM approval_reviews WHERE session_id=? AND actor='approval_reviewer' "
                "AND decision='approve_once' AND (state='approving' "
                "OR executed_state IN ('sent','confirmed','unknown'))",
                (session_id,),
            ).fetchone()[0]
            rows = conn.execute(
                "SELECT subject_hash, CASE WHEN state='approving' THEN 'unknown' ELSE executed_state END "
                "AS executed_state, decided_at FROM approval_reviews "
                "WHERE session_id=? AND actor='approval_reviewer' AND decision='approve_once' "
                "AND (state='approving' OR executed_state IN ('sent','unknown') "
                "OR executed_state='confirmed' AND decided_at>=?)",
                (session_id, since),
            ).fetchall()
        return count, [dict(row) for row in rows]

    def mark_approval_execution(self, review_id, state):
        with self._conn() as conn:
            conn.execute(
                "UPDATE approval_reviews SET executed_state=? WHERE review_id=? AND decision='approve_once' "
                "AND executed_state<>'confirmed'",
                (state, review_id),
            )

    def abandon_approval_reviews(self):
        with self._conn() as conn:
            conn.execute(
                "UPDATE approval_reviews SET state='abandoned', "
                "executed_state=CASE WHEN state='approving' THEN 'unknown' ELSE 'abandoned' END "
                "WHERE state IN ('queued','reviewing','approving')"
            )
            conn.execute("UPDATE approval_reviews SET executed_state='unknown' WHERE executed_state='sent'")

    # ---- Approval principles (plan §7.8) ----------------------------------------------------
    _PRINCIPLE_FIELDS = (
        "principle_id", "session_id", "group_name", "turn_id", "review_id", "request_id",
        "decision", "subject_kind", "subject_family", "scope_kind", "scope_json", "text",
        "one_off", "allow_sandbox_bypass", "allow_outside_roots", "group_shared",
        "uses_limit", "uses_used", "created_at", "expires_at", "revoked_at", "revoke_reason",
    )

    @staticmethod
    def _flag(value) -> int:
        return 1 if value else 0

    def _decode_principle(self, row) -> dict:
        item = dict(row)
        for name in ("one_off", "allow_sandbox_bypass", "allow_outside_roots", "group_shared"):
            item[name] = bool(item.get(name))
        scope = self._decode_json_column(item.get("scope_json"), {})
        item["scope"] = scope if isinstance(scope, dict) else {}
        return item

    def save_approval_principle(self, record: dict) -> dict:
        """Insert (or replace) one principle and return the stored, decoded row.

        `decision` must be permit or forbid: a principle that says neither would be a silent
        allow-list, which is the one thing this table must not become.
        """
        record = dict(record or {})
        decision = str(record.get("decision") or "").strip().lower()
        if decision not in ("permit", "forbid"):
            raise ValueError("An approval principle must be permit or forbid")
        session_id = str(record.get("session_id") or "").strip()
        if not session_id:
            raise ValueError("An approval principle must belong to a session")
        principle_id = str(record.get("principle_id") or "").strip() or f"pr_{os.urandom(6).hex()}"
        scope = record.get("scope_json", record.get("scope"))
        if isinstance(scope, dict):
            scope_json = json.dumps(scope, ensure_ascii=False, sort_keys=True)
        else:
            scope_json = str(scope or "{}")
        values = (
            principle_id,
            session_id,
            record.get("group_name"),
            record.get("turn_id"),
            record.get("review_id"),
            record.get("request_id"),
            decision,
            str(record.get("subject_kind") or "unknown"),
            str(record.get("subject_family") or "unknown"),
            str(record.get("scope_kind") or "guidance"),
            scope_json,
            str(record.get("text") or ""),
            self._flag(record.get("one_off")),
            self._flag(record.get("allow_sandbox_bypass")),
            self._flag(record.get("allow_outside_roots")),
            self._flag(record.get("group_shared")),
            record.get("uses_limit"),
            int(record.get("uses_used") or 0),
            float(record.get("created_at") or time.time()),
            record.get("expires_at"),
            record.get("revoked_at"),
            record.get("revoke_reason"),
        )
        updates = ", ".join(f"{key}=excluded.{key}" for key in self._PRINCIPLE_FIELDS[1:])
        with self._conn() as conn:
            conn.execute(
                f"INSERT INTO approval_principles ({', '.join(self._PRINCIPLE_FIELDS)}) "
                f"VALUES ({', '.join('?' for _ in self._PRINCIPLE_FIELDS)}) "
                f"ON CONFLICT(principle_id) DO UPDATE SET {updates}",
                values,
            )
        stored = self.get_approval_principle(principle_id)
        return stored or {}

    def get_approval_principle(self, principle_id: str) -> dict | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM approval_principles WHERE principle_id=?", (str(principle_id),)
            ).fetchone()
        return self._decode_principle(row) if row else None

    def list_approval_principles(self, session_id: str, *, group_name: str | None = None,
                                 active_only: bool = True, now: float | None = None,
                                 limit: int = 100) -> list:
        """This session's principles, newest first; `group_name` also adds the group's shared ones.

        A standing forbid is the one row that must never be lost: it is what stops the next
        identical request, and a page cut short by `limit` used to hide an old forbid behind a pile
        of newer permits. Every active forbid is therefore returned first, in full, and `limit`
        only caps the other rows (P1-3).
        """
        now = time.time() if now is None else float(now)
        limit = max(1, min(int(limit or 100), 500))
        clauses = []
        params: List[Any] = []
        if group_name:
            clauses.append("(session_id=? OR (group_name=? AND group_shared=1))")
            params.extend([str(session_id), str(group_name)])
        else:
            clauses.append("session_id=?")
            params.append(str(session_id))
        if active_only:
            clauses.append(
                "revoked_at IS NULL AND one_off=0 "
                "AND (expires_at IS NULL OR expires_at>?) "
                "AND (uses_limit IS NULL OR uses_used<uses_limit)"
            )
            params.append(now)
        base = "SELECT * FROM approval_principles WHERE " + " AND ".join(clauses)
        with self._conn() as conn:
            forbids = conn.execute(
                base + " AND decision='forbid' ORDER BY created_at DESC, principle_id DESC",
                params,
            ).fetchall()
            others = conn.execute(
                base + " AND decision='permit' ORDER BY created_at DESC, principle_id DESC LIMIT ?",
                (*params, limit),
            ).fetchall()
        return [self._decode_principle(row) for row in list(forbids) + list(others)]

    def count_approval_principles(self, session_id: str, *, group_name: str | None = None,
                                  now: float | None = None) -> int:
        """How many active principles this session (and its group) really has."""
        now = time.time() if now is None else float(now)
        if group_name:
            clause, params = "(session_id=? OR (group_name=? AND group_shared=1))", [
                str(session_id), str(group_name)]
        else:
            clause, params = "session_id=?", [str(session_id)]
        with self._conn() as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM approval_principles WHERE " + clause
                + " AND revoked_at IS NULL AND one_off=0"
                " AND (expires_at IS NULL OR expires_at>?)"
                " AND (uses_limit IS NULL OR uses_used<uses_limit)",
                (*params, now),
            ).fetchone()
        return int(row[0]) if row else 0

    def revoke_approval_principle(self, principle_id: str, reason: str = "revoked") -> bool:
        """Mark one principle revoked; a second revoke is a no-op, not a new timestamp."""
        with self._conn() as conn:
            cur = conn.execute(
                "UPDATE approval_principles SET revoked_at=?, revoke_reason=? "
                "WHERE principle_id=? AND revoked_at IS NULL",
                (time.time(), str(reason or "revoked"), str(principle_id)),
            )
            return cur.rowcount > 0

    def revoke_conflicting_permits(self, session_id: str, subject_family: str,
                                   reason: str = "parent_denied",
                                   group_name: str | None = None) -> int:
        """A parent denied this family: every permit it had granted for it stops applying.

        With `group_name`, the group's shared permits for the same family stop too: a denial from
        one member of a group is a denial for the group, not a rule the other members can ignore
        (P1-11).
        """
        now = time.time()
        with self._conn() as conn:
            cur = conn.execute(
                "UPDATE approval_principles SET revoked_at=?, revoke_reason=? "
                "WHERE session_id=? AND subject_family=? AND decision='permit' "
                "AND revoked_at IS NULL",
                (now, str(reason or "parent_denied"), str(session_id), str(subject_family)),
            )
            revoked = int(cur.rowcount or 0)
            if group_name:
                cur = conn.execute(
                    "UPDATE approval_principles SET revoked_at=?, revoke_reason=? "
                    "WHERE group_name=? AND group_shared=1 AND subject_family=? "
                    "AND decision='permit' AND revoked_at IS NULL",
                    (now, "group_denied", str(group_name), str(subject_family)),
                )
                revoked += int(cur.rowcount or 0)
            return revoked

    def revoke_conflicting_forbids(self, session_id: str, subject_family: str,
                                   reason: str = "parent_approved",
                                   group_name: str | None = None) -> int:
        """A parent approved this family again: the older "no" for it no longer stands.

        Without this, one denial would have blocked the family forever: the forbid stayed active
        while the approving principle could never outrank it (P1-10).
        """
        now = time.time()
        with self._conn() as conn:
            cur = conn.execute(
                "UPDATE approval_principles SET revoked_at=?, revoke_reason=? "
                "WHERE session_id=? AND subject_family=? AND decision='forbid' "
                "AND revoked_at IS NULL",
                (now, str(reason or "parent_approved"), str(session_id), str(subject_family)),
            )
            revoked = int(cur.rowcount or 0)
            if group_name:
                cur = conn.execute(
                    "UPDATE approval_principles SET revoked_at=?, revoke_reason=? "
                    "WHERE group_name=? AND group_shared=1 AND subject_family=? "
                    "AND decision='forbid' AND revoked_at IS NULL",
                    (now, "parent_approved", str(group_name), str(subject_family)),
                )
                revoked += int(cur.rowcount or 0)
            return revoked

    def increment_principle_use(self, principle_id: str) -> bool:
        """Reserve capacity for one live approval if the permit is still active."""
        with self._conn() as conn:
            return conn.execute(
                "UPDATE approval_principles SET uses_used=uses_used+1 WHERE principle_id=? "
                "AND decision='permit' AND revoked_at IS NULL AND one_off=0 "
                "AND (expires_at IS NULL OR expires_at>?) "
                "AND (uses_limit IS NULL OR uses_used<uses_limit) RETURNING principle_id",
                (str(principle_id), time.time()),
            ).fetchone() is not None

    def release_principle_use(self, principle_id: str) -> None:
        """Return a reservation when the terminal key was never sent."""
        with self._conn() as conn:
            conn.execute(
                "UPDATE approval_principles SET uses_used=uses_used-1 "
                "WHERE principle_id=? AND decision='permit' AND uses_used>0",
                (str(principle_id),),
            )

    def get_max_seq(self) -> int:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT MAX(\n"
                "  COALESCE((SELECT MAX(seq) FROM worker_events), 0),\n"
                "  COALESCE((SELECT seq FROM sqlite_sequence WHERE name='worker_events'), 0)\n"
                ") AS m"
            ).fetchone()
            return int(row["m"]) if row else 0

    def upsert_session(
        self,
        s_dict: Dict[str, Any],
        scrollback_text: str = "",
        archive: Optional[Dict[str, Any]] = None,
        timestamp: Optional[float] = None,
        v2_context=None,
    ):
        """Inserts or refreshes one session row; `archive` carries the archive-spec columns (§3).

        Every archive column is COALESCEd, so a plain telemetry persist never erases what the final
        record already wrote. `resumable` is written whenever it is not None (0 must beat a stale 1),
        and its block reason is replaced in the same step so it can be cleared again.
        """
        arc = archive or {}
        values: Dict[str, Any] = {
            "session_id": s_dict["session_id"],
            "profile_id": s_dict["profile_id"],
            "profile_name": s_dict["profile_name"],
            "kind": s_dict["kind"],
            "title": s_dict["title"],
            "cwd": s_dict["cwd"],
            "status": s_dict["status"],
            "created_at": s_dict["created_at"],
            "updated_at": time.time() if timestamp is None else timestamp,
            "ended_at": s_dict.get("ended_at"),
            "exit_code": s_dict.get("exit_code"),
            "step_count": s_dict.get("step_count", 0),
            "current_activity": s_dict.get("current_activity", ""),
            "last_task": s_dict.get("last_task", ""),
            "engine": s_dict.get("engine") or "",
            "effective_model": s_dict.get("effective_model"),
            "effective_thinking_level": s_dict.get("effective_thinking_level"),
            "final_response": s_dict.get("final_response"),
            "final_response_source": s_dict.get("final_response_source"),
            "previous_turn_answer": s_dict.get("previous_turn_answer"),
            "previous_turn_answer_source": s_dict.get("previous_turn_answer_source"),
            "previous_turn_id": s_dict.get("previous_turn_id"),
            "files_changed_json": json.dumps(s_dict.get("files_changed", []), ensure_ascii=False),
            "scrollback_text": scrollback_text,
            "transcript_path": s_dict.get("transcript_path") or "",
            "turn_id": s_dict.get("turn_id") or "",
            "wait_handle": s_dict.get("wait_handle") or "",
            "end_reason": arc.get("end_reason"),
            "archived_at": arc.get("archived_at"),
            "spawned_at": arc.get("spawned_at"),
            "profile_snapshot": arc.get("profile_snapshot") or "",
            "conversation_ref": arc.get("conversation_ref") or "",
            "scrollback": arc.get("scrollback"),
            "last_screen": arc.get("last_screen") or "",
            "parent_messages": arc.get("parent_messages") or "",
            "resume_count": int(arc.get("resume_count") or 0),
            "last_resumed_at": arc.get("last_resumed_at"),
            "resumable": arc.get("resumable"),
            "resume_block_reason": arc.get("resume_block_reason"),
            "context_window_json": arc.get("context_window_json"),
            # Per-turn state is always known by the live record (`to_dict`), so a plain overwrite
            # is right: begin_new_turn clearing the field must beat the previous turn's row.
            "completion_reported": (
                None if s_dict.get("completion_reported") is None
                else (1 if s_dict.get("completion_reported") else 0)
            ),
            "last_turn_outcome": s_dict.get("last_turn_outcome") or "",
            "last_turn_error_json": (
                json.dumps(s_dict["last_turn_error"], ensure_ascii=False)
                if isinstance(s_dict.get("last_turn_error"), dict) else ""
            ),
        }
        columns = list(values.keys())
        placeholders = ", ".join(f":{c}" for c in columns)
        updates = []
        for col in columns:
            if col == "session_id":
                continue
            # An explicit NULL is a turn reset. A sparse same-turn telemetry write
            # can omit the answer, but must never carry it into another turn.
            if col in ("final_response", "final_response_source", "previous_turn_answer",
                       "previous_turn_answer_source", "previous_turn_id") and col not in s_dict:
                updates.append(f"{col}=CASE WHEN COALESCE(excluded.turn_id,'')=COALESCE(sessions.turn_id,'') "
                               f"THEN sessions.{col} END")
            elif col in ("ended_at", "exit_code", "archived_at", "spawned_at",
                       "profile_snapshot", "conversation_ref", "parent_messages",
                       "last_resumed_at", "end_reason", "context_window_json"):
                updates.append(f"{col}=COALESCE(NULLIF(excluded.{col}, ''), sessions.{col})")
            elif col == "scrollback_text":
                updates.append(
                    "scrollback_text=CASE WHEN length(excluded.scrollback_text) > 0 "
                    "THEN excluded.scrollback_text ELSE sessions.scrollback_text END"
                )
            elif col == "scrollback":
                updates.append(
                    "scrollback=CASE WHEN excluded.scrollback IS NOT NULL "
                    "AND length(excluded.scrollback) > 0 THEN excluded.scrollback ELSE sessions.scrollback END"
                )
            elif col == "last_screen":
                updates.append(
                    "last_screen=CASE WHEN length(excluded.last_screen) > 0 "
                    "THEN excluded.last_screen ELSE sessions.last_screen END"
                )
            elif col == "transcript_path":
                updates.append(
                    "transcript_path=CASE WHEN length(excluded.transcript_path) > 0 "
                    "THEN excluded.transcript_path ELSE sessions.transcript_path END"
                )
            elif col == "engine":
                updates.append("engine=COALESCE(NULLIF(excluded.engine, ''), sessions.engine)")
            elif col == "resume_block_reason":
                updates.append(
                    "resume_block_reason=CASE WHEN excluded.resumable IS NOT NULL "
                    "THEN excluded.resume_block_reason "
                    "ELSE COALESCE(excluded.resume_block_reason, sessions.resume_block_reason) END"
                )
            elif col == "resumable":
                updates.append("resumable=COALESCE(excluded.resumable, sessions.resumable)")
            else:
                updates.append(f"{col}=excluded.{col}")
        with self._conn() as conn:
            conn.execute(
                f"INSERT INTO sessions ({', '.join(columns)}) VALUES ({placeholders}) "
                f"ON CONFLICT(session_id) DO UPDATE SET {', '.join(updates)}",
                values,
            )
            if v2_context:
                native.observe(conn, s_dict, v2_context)

    def add_tool_call(
        self,
        session_id: str,
        step_num: int,
        tool_name: str,
        input_summary: str,
        output_summary: str = "",
        status: str = "running",
        source: str = "hook",
        timestamp: Optional[float] = None,
    ):
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO tool_calls (session_id, step_num, timestamp, tool_name, input_summary, output_summary, status, source)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (session_id, step_num, round(time.time() if timestamp is None else timestamp, 3), tool_name, input_summary[:1000], output_summary[:1000], status, source),
            )

    def complete_latest_tool_call(self, session_id: str, tool_name: Optional[str], output_summary: str,
                                  *, step_num: Optional[int] = None):
        with self._conn() as conn:
            if step_num is not None:
                row = conn.execute(
                    "SELECT id FROM tool_calls WHERE session_id=? AND step_num=? AND status='running'"
                    " ORDER BY id DESC LIMIT 1", (session_id, step_num),
                ).fetchone()
            elif tool_name:
                row = conn.execute(
                    "SELECT id FROM tool_calls WHERE session_id=? AND tool_name=? ORDER BY id DESC LIMIT 1",
                    (session_id, tool_name),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT id FROM tool_calls WHERE session_id=? ORDER BY id DESC LIMIT 1",
                    (session_id,),
                ).fetchone()
            if row:
                conn.execute(
                    "UPDATE tool_calls SET status='completed', output_summary=? WHERE id=?",
                    (output_summary[:1000], row["id"]),
                )

    def add_intermediate_message(self, session_id: str, step_num: int, content: str, source: str = "agent", timestamp: Optional[float] = None):
        content = (content or "").strip()
        if not content:
            return
        with self._conn() as conn:
            last = conn.execute(
                "SELECT content FROM intermediate_messages WHERE session_id=? ORDER BY id DESC LIMIT 1",
                (session_id,),
            ).fetchone()
            if last and last["content"] == content:
                return
            conn.execute(
                """
                INSERT INTO intermediate_messages (session_id, step_num, timestamp, content, source)
                VALUES (?, ?, ?, ?, ?)
                """,
                (session_id, step_num, round(time.time() if timestamp is None else timestamp, 3), content[:4000], source),
            )

    def insert_worker_event(self, rec: Dict[str, Any]) -> int:
        with self._conn() as conn:
            cur = conn.execute(
                """
                INSERT INTO worker_events (seq, session_id, timestamp, type, category, content, status, files_changed_json, request_id, data_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    rec["seq"],
                    rec["session_id"],
                    rec["timestamp"],
                    rec["type"],
                    rec["category"],
                    rec["content"],
                    rec["status"],
                    json.dumps(rec.get("files_changed", []), ensure_ascii=False),
                    rec.get("request_id"),
                    json.dumps(rec["data"], ensure_ascii=False) if rec.get("data") else None,
                ),
            )
            return int(cur.lastrowid)

    @staticmethod
    def _decode_json_column(raw: Any, default: Any) -> Any:
        if raw is None or raw == "":
            return default
        try:
            return json.loads(raw)
        except Exception:
            return default

    def get_session_record(self, session_id: str) -> Optional[Dict[str, Any]]:
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM sessions WHERE session_id=?", (session_id,)).fetchone()
            if not row:
                return None
            d = dict(row)
            d["files_changed"] = self._decode_json_column(d.pop("files_changed_json", None), [])
            # Archive spec §3: the JSON columns come back parsed; the compressed scrollback stays out
            # of the record (the scrollback endpoint reads it through get_scrollback_blob).
            d["profile_snapshot"] = self._decode_json_column(d.pop("profile_snapshot", None), None)
            d["conversation_ref"] = self._decode_json_column(d.pop("conversation_ref", None), None)
            d["parent_messages"] = self._decode_json_column(d.pop("parent_messages", None), [])
            d["context_window"] = self._decode_json_column(d.pop("context_window_json", None), None)
            d["last_turn_error"] = self._decode_json_column(d.pop("last_turn_error_json", None), None)
            raw_reported = d.pop("completion_reported", None)
            d["completion_reported"] = None if raw_reported is None else bool(raw_reported)
            # Older builds retained a previous answer without recording ownership.
            # Quarantine it on read, without a full rewrite of the archive on startup.
            if d.get("final_response") and (
                (not d["completion_reported"] and d["status"] in ("crashed", "terminated", "interrupted", "failed", "cancelled"))
                or (d["status"] == "exited" and d["completion_reported"] is False)
            ):
                if not d.get("previous_turn_answer"):
                    d["previous_turn_answer"] = d["final_response"]
                    d["previous_turn_answer_source"] = d["final_response_source"]
                d["previous_turn_id"] = None
                d["final_response"] = d["final_response_source"] = None
            d.pop("scrollback", None)
            d["archived"] = bool(d.get("archived_at"))
            return d

    def get_recent_tool_calls(self, session_id: str, limit: int = 20) -> List[Dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT step_num, timestamp, tool_name, input_summary, output_summary, status, source FROM tool_calls WHERE session_id=? ORDER BY id DESC LIMIT ?",
                (session_id, limit),
            ).fetchall()
            return [dict(r) for r in reversed(rows)]

    def get_recent_intermediate_messages(self, session_id: str, limit: int = 15) -> List[Dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT step_num, timestamp, content, source FROM intermediate_messages WHERE session_id=? ORDER BY id DESC LIMIT ?",
                (session_id, limit),
            ).fetchall()
            return [dict(r) for r in reversed(rows)]

    def get_recent_worker_events(self, session_id: str, limit: int = 80) -> List[Dict[str, Any]]:
        """Return the newest persisted mailbox events in chronological order.

        The in-memory event ring is intentionally bounded and is not restored on Hub startup.
        Transcript consumers therefore need a small persisted tail as a fallback for archived
        sessions and for a page opened immediately after a restart.
        """
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT seq, session_id, timestamp, type, category, content, status,
                       files_changed_json, request_id, data_json
                FROM worker_events
                WHERE session_id=?
                ORDER BY seq DESC LIMIT ?
                """,
                (session_id, limit),
            ).fetchall()
            result = []
            for row in reversed(rows):
                item = dict(row)
                item["files_changed"] = self._decode_json_column(item.pop("files_changed_json", None), [])
                item["data"] = self._decode_json_column(item.pop("data_json", None), None)
                item["interaction"] = None
                result.append(item)
            return result

    def list_queued_session_ids(self) -> List[str]:
        """Ids of the rows still marked "queued": a queued launch does not survive a hub restart."""
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT session_id FROM sessions WHERE status = 'queued'"
            ).fetchall()
            return [str(row["session_id"]) for row in rows]

    def list_persisted_sessions(self, limit: int = 30, include_archived: bool = True,
                                include_queued: bool = False) -> List[Dict[str, Any]]:
        """Session summary rows; `include_archived=False` is "live + ended-in-memory" (spec §6).

        Queued launches are placeholders, not sessions: a list of sessions leaves them out unless
        `include_queued` asks for them (the console reads the queue itself).
        """
        where = "WHERE archived_at IS NULL" if not include_archived else ""
        if not include_queued:
            where = f"{where} {'AND' if where else 'WHERE'} status <> 'queued'"
        with self._conn() as conn:
            rows = conn.execute(
                f"""
                SELECT session_id, profile_id, profile_name, kind, title, cwd, status,
                       created_at, updated_at, ended_at, exit_code, step_count,
                       current_activity, last_task, engine, effective_model, effective_thinking_level,
                       {self.HAS_FINAL_RESPONSE_SQL} AS has_final_response,
                       final_response_source, completion_reported, last_turn_outcome,
                       last_turn_error_json, profile_snapshot
                FROM sessions
                {where}
                ORDER BY COALESCE(ended_at, updated_at, created_at) DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            result = []
            for row in rows:
                item = dict(row)
                if not item["has_final_response"]:
                    item["final_response_source"] = None
                # Same decoding as get_session_record: compact rows name an ended turn's error
                # with its stored kind, not a kind inferred from the answer text.
                item["last_turn_error"] = self._decode_json_column(
                    item.pop("last_turn_error_json", None), None)
                item["completion_reported"] = (
                    None if item.get("completion_reported") is None
                    else bool(item["completion_reported"])
                )
                # Only the spawner leaves the launch snapshot: list_active_sessions shows it and
                # filters mine=true on it; the rest of the snapshot stays out of summary rows.
                snapshot = self._decode_json_column(item.pop("profile_snapshot", None), None)
                spawned_by = snapshot.get("spawned_by") if isinstance(snapshot, dict) else None
                item["spawned_by_caller"] = spawned_by if isinstance(spawned_by, dict) else None
                result.append(item)
            return result

    # ---- Archive & resume storage (spec archive-spec.md §3, §6) ----------------------------

    # NULL predates per-turn reporting. A clean exit with an answer used to
    # mean completion; an explicit 0 says this turn exited without answering.
    HAS_FINAL_RESPONSE_SQL = """
        CASE WHEN status IN ('crashed','terminated','interrupted','failed','cancelled')
                  AND NOT COALESCE(completion_reported,0) THEN 0
             WHEN status='exited' AND completion_reported=0 THEN 0
             WHEN length(final_response) > 0 THEN 1 ELSE 0 END
    """
    ARCHIVE_SUMMARY_COLUMNS = f"""
        session_id, profile_id, profile_name, kind, title, cwd, status, engine,
        created_at, updated_at, ended_at, exit_code, step_count, last_task,
        effective_model, effective_thinking_level, end_reason, archived_at,
        resume_count, last_resumed_at, resumable, resume_block_reason,
        profile_snapshot, conversation_ref,
        {HAS_FINAL_RESPONSE_SQL} AS has_final_response
    """

    def list_archived(self, limit: int = 50, offset: int = 0, query: str = "") -> List[Dict[str, Any]]:
        """Archive rows, newest first; `query` matches session id, task, cwd and profile (§6)."""
        limit = max(1, min(int(limit or 50), 200))
        offset = max(0, int(offset or 0))
        clauses = ["archived_at IS NOT NULL"]
        params: List[Any] = []
        q = (query or "").strip()
        if q:
            like = f"%{q}%"
            clauses.append(
                "(session_id LIKE ? OR last_task LIKE ? OR cwd LIKE ? "
                "OR profile_id LIKE ? OR profile_name LIKE ?)"
            )
            params.extend([like, like, like, like, like])
        sql = (
            f"SELECT {self.ARCHIVE_SUMMARY_COLUMNS} FROM sessions WHERE {' AND '.join(clauses)} "
            "ORDER BY COALESCE(ended_at, archived_at, updated_at) DESC, archived_at DESC LIMIT ? OFFSET ?"
        )
        params.extend([limit, offset])
        with self._conn() as conn:
            rows = conn.execute(sql, params).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d["resumable"] = bool(d.get("resumable"))
                d["archived"] = True
                d["end_reason_label"] = END_REASON_LABELS.get(str(d.get("end_reason") or ""), "")
                # W1: the list row must carry the same inputs the single-record path has, or
                # compute_resumable sees no snapshot / a JSON string and condemns every record.
                d["profile_snapshot"] = self._decode_json_column(d.get("profile_snapshot"), None)
                d["conversation_ref"] = self._decode_json_column(d.get("conversation_ref"), {})
                out.append(d)
            return out

    def count_archived(self, query: str = "") -> int:
        clauses = ["archived_at IS NOT NULL"]
        params: List[Any] = []
        q = (query or "").strip()
        if q:
            like = f"%{q}%"
            clauses.append(
                "(session_id LIKE ? OR last_task LIKE ? OR cwd LIKE ? "
                "OR profile_id LIKE ? OR profile_name LIKE ?)"
            )
            params.extend([like, like, like, like, like])
        with self._conn() as conn:
            row = conn.execute(
                f"SELECT COUNT(*) AS n FROM sessions WHERE {' AND '.join(clauses)}", params
            ).fetchone()
            return int(row["n"]) if row else 0

    def get_scrollback_blob(self, session_id: str) -> Optional[bytes]:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT scrollback FROM sessions WHERE session_id=?", (session_id,)
            ).fetchone()
            if not row or row["scrollback"] is None:
                return None
            raw = row["scrollback"]
            return bytes(raw) if not isinstance(raw, bytes) else raw

    def delete_session_record(self, session_id: str) -> bool:
        """Deletes the hub's row only; the CLI's own conversation files are never touched."""
        with self._conn() as conn:
            cur = conn.execute("DELETE FROM sessions WHERE session_id=?", (session_id,))
            native.owner_lost(conn, session_id)
            return cur.rowcount > 0

    def update_archive_fields(self, session_id: str, **fields: Any) -> None:
        """Writes a few session columns directly (startup normalisation, resume blocks)."""
        # The startup normalisation also rewrites the live status it found in the row, and the
        # resume-block updates rewrite nothing else; both sets must be allowed here.
        allowed = set(ARCHIVE_COLUMNS) | {"status", "ended_at", "current_activity",
                                          "wait_handle", "turn_id"}
        sets = []
        params: List[Any] = []
        for key, value in fields.items():
            if key not in allowed:
                continue
            sets.append(f"{key}=?")
            params.append(value)
        if not sets:
            return
        params.append(session_id)
        with self._conn() as conn:
            conn.execute(f"UPDATE sessions SET {', '.join(sets)} WHERE session_id=?", params)
            native.archive(conn, session_id, fields)

    def update_archive_fields_bulk(self, updates: List[tuple]) -> None:
        """R8: writes many rows' archive fields in ONE transaction (one commit per archive page)."""
        if not updates:
            return
        allowed = set(ARCHIVE_COLUMNS) | {"status", "ended_at", "current_activity"}
        with self._conn() as conn:
            for session_id, fields in updates:
                sets: List[str] = []
                params: List[Any] = []
                for key, value in (fields or {}).items():
                    if key not in allowed:
                        continue
                    sets.append(f"{key}=?")
                    params.append(value)
                if not sets:
                    continue
                params.append(session_id)
                conn.execute(f"UPDATE sessions SET {', '.join(sets)} WHERE session_id=?", params)
                native.archive(conn, session_id, fields)

    def reset_session_after_resume(self, session_id: str) -> None:
        """A revived session is live again: it leaves the archive and its end state (§5.3).

        This step alone does not open a turn. The first persist after begin_new_turn
        writes the new turn id, history and cleared answer together.
        """
        with self._conn() as conn:
            conn.execute(
                """
                UPDATE sessions
                SET archived_at=NULL, end_reason=NULL, ended_at=NULL, exit_code=NULL,
                    resumable=NULL, resume_block_reason=NULL, status='starting'
                WHERE session_id=?
                """,
                (session_id,),
            )

    def list_session_ids(self) -> List[str]:
        with self._conn() as conn:
            return [str(r["session_id"]) for r in conn.execute("SELECT session_id FROM sessions").fetchall()]

    def list_unnormalized_session_ids(self) -> List[str]:
        """The rows the start-up archive normalisation still has to touch (spec §1.5/§5).

        Answered by the partial index `idx_sessions_unnormalized`, so a store whose rows are all
        archived + resumable costs one empty index walk instead of one connection and one
        `SELECT *` + six `json.loads` per historical session.
        """
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT session_id FROM sessions "
                "WHERE archived_at IS NULL OR archived_at = 0 OR archived_at = '' OR resumable IS NULL"
            ).fetchall()
            return [str(r["session_id"]) for r in rows]
