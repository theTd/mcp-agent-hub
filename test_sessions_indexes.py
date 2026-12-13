"""The session-list indexes the 2 s console poll depends on (hub_database `_init_db`).

`/api/sessions` re-reads the newest rows and the archive count on every poll. On the live 5.01 GB
state (8,874 session rows) both were full table scans - 911 ms for `list_persisted_sessions(50)` and
736 ms for `count_archived()` - which blew the 2.0 s persistence read budget and answered 503.

These tests pin the fix at the plan level: the four partial indexes exist, an old database gets them
(after the `archived_at` migration, never before), and each hot query is answered by an index walk
with no `USE TEMP B-TREE FOR ORDER BY`.

The fifth index, `idx_sessions_unnormalized`, backs the other start-up cost: the archive
normalisation used to read all 8,899 live rows (a connection, `SELECT *` and six `json.loads` each)
just to skip the ones it had already normalised. It now asks only for the unnormalised rows, and the
tests below pin both that narrowing and the loop that consumes it.
"""
import asyncio
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from hub_database import HubDatabase
from hub_persistence import HubPersistence
from session_manager import HubSessionManager

SESSION_INDEXES = (
    "idx_sessions_recent_nonqueued",
    "idx_sessions_unarchived_recent",
    "idx_sessions_archived_order",
    "idx_sessions_queued",
    "idx_sessions_unnormalized",
)

# A database from before the archive work: no `archived_at`, none of the later columns. The indexes
# may only be created once the ALTERs above them have run, so this fixture is the ordering proof.
_LEGACY_SESSIONS_DDL = """
CREATE TABLE sessions (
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
    final_response TEXT,
    final_response_source TEXT,
    files_changed_json TEXT DEFAULT '[]',
    scrollback_text TEXT DEFAULT ''
);
"""


class TracedHubDatabase(HubDatabase):
    """A real `HubDatabase` that records the SQL it ran, so a plan test cannot drift from the query."""

    def __init__(self, db_path):
        self.statements = []
        super().__init__(db_path)

    def _connect(self, path, *, timeout=0.1):
        conn = super()._connect(path, timeout=timeout)
        conn.set_trace_callback(self.statements.append)
        return conn

    def last_select(self):
        for sql in reversed(self.statements):
            if sql.lstrip().upper().startswith("SELECT"):
                return sql
        raise AssertionError("the method ran no SELECT")


class PlanAssertionMixin:
    """`EXPLAIN QUERY PLAN` assertions shared by the index tests."""

    def plan(self, sql):
        with closing(sqlite3.connect(self.path)) as conn:
            return [row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + sql)]

    def assert_reads_through(self, method, index):
        self.db.statements.clear()
        method()
        sql = self.db.last_select()
        plan = self.plan(sql)
        joined = " | ".join(plan)
        self.assertIn(index, joined, f"expected {index} for: {joined}")
        self.assertNotIn("TEMP B-TREE", joined.upper(), f"sort fell back to a temp b-tree: {joined}")
        for step in plan:
            step = step.strip()
            # `SCAN sessions USING [COVERING] INDEX ...` is the index walk we want; a bare
            # `SCAN sessions` is the 911 ms regression this test exists to catch.
            if step.startswith("SCAN sessions"):
                self.assertIn("USING", step, f"full table scan: {step}")


class SessionIndexPlanTests(PlanAssertionMixin, unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="session-indexes-", ignore_cleanup_errors=True)
        self.path = Path(self.temp.name) / "state.db"
        self.db = TracedHubDatabase(self.path)
        with closing(sqlite3.connect(self.path)) as conn, conn:
            # A realistic mix: live rows, queued placeholders (excluded from the list) and archived
            # history, spread over a few years so the ordering columns actually differ.
            rows = [(f"live-{i}", "running", 1_000.0 + i, 1_000.5 + i, None) for i in range(20)]
            rows += [(f"done-{i}", "completed", 2_000.0 + i, 2_400.0 + i, 2_500.0 + i) for i in range(20)]
            rows += [(f"queued-{i}", "queued", 3_000.0 + i, None, None) for i in range(5)]
            rows += [(f"old-{i}", "exited", 500.0 + i, 600.0 + i, 700.0 + i) for i in range(15)]
            conn.executemany(
                "INSERT INTO sessions (session_id, status, created_at, updated_at, ended_at, archived_at) "
                "VALUES (?, ?, ?, ?, ?, NULL)",
                rows,
            )
            conn.execute(
                "UPDATE sessions SET archived_at = ended_at + 1 WHERE session_id LIKE 'old-%'"
            )

    def tearDown(self):
        self.temp.cleanup()

    # -- assertions ---------------------------------------------------------------------------

    # -- tests --------------------------------------------------------------------------------

    def test_a_fresh_database_carries_every_session_index(self):
        with closing(sqlite3.connect(self.path)) as conn:
            indexes = {row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index'").fetchall()}
        self.assertTrue(set(SESSION_INDEXES) <= indexes, indexes)

    def test_an_old_database_gains_the_indexes_after_the_archived_at_migration(self):
        temp = tempfile.TemporaryDirectory(prefix="session-indexes-legacy-", ignore_cleanup_errors=True)
        self.addCleanup(temp.cleanup)
        legacy = Path(temp.name) / "state.db"
        with closing(sqlite3.connect(legacy)) as conn:
            conn.executescript(_LEGACY_SESSIONS_DDL)
            conn.execute(
                "INSERT INTO sessions (session_id, status, created_at, updated_at, ended_at) "
                "VALUES ('old-row', 'exited', 1.0, 2.0, 3.0)"
            )
            conn.commit()

        HubDatabase(legacy)

        with closing(sqlite3.connect(legacy)) as conn:
            columns = {row[1] for row in conn.execute("PRAGMA table_info(sessions)").fetchall()}
            indexes = {row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index'").fetchall()}
            kept = conn.execute("SELECT session_id, status FROM sessions").fetchall()
        self.assertIn("archived_at", columns)
        self.assertTrue(set(SESSION_INDEXES) <= indexes, indexes)
        self.assertEqual(kept, [("old-row", "exited")])

    def test_a_second_start_is_a_no_op(self):
        HubDatabase(self.path)
        HubDatabase(self.path)
        with closing(sqlite3.connect(self.path)) as conn:
            indexes = {row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index'").fetchall()}
        self.assertTrue(set(SESSION_INDEXES) <= indexes, indexes)

    def test_list_persisted_sessions_reads_the_recent_index(self):
        self.assert_reads_through(
            lambda: self.db.list_persisted_sessions(limit=50, include_archived=True),
            "idx_sessions_recent_nonqueued",
        )

    def test_list_persisted_sessions_without_archive_reads_the_unarchived_index(self):
        self.assert_reads_through(
            lambda: self.db.list_persisted_sessions(limit=50, include_archived=False),
            "idx_sessions_unarchived_recent",
        )

    def test_count_archived_reads_the_archived_index(self):
        self.assert_reads_through(self.db.count_archived, "idx_sessions_archived_order")
        self.assertEqual(self.db.count_archived(), 15)

    def test_list_archived_reads_the_archived_order_index(self):
        self.assert_reads_through(lambda: self.db.list_archived(limit=50), "idx_sessions_archived_order")

    def test_list_queued_session_ids_reads_the_queued_index(self):
        self.assert_reads_through(self.db.list_queued_session_ids, "idx_sessions_queued")
        self.assertEqual(len(self.db.list_queued_session_ids()), 5)

    def test_the_listed_rows_are_still_the_right_ones(self):
        listed = {row["session_id"] for row in self.db.list_persisted_sessions(limit=100)}
        self.assertIn("live-0", listed)
        self.assertIn("done-0", listed)
        self.assertIn("old-0", listed)
        self.assertFalse({f"queued-{i}" for i in range(5)} & listed)

        live_only = {row["session_id"] for row in self.db.list_persisted_sessions(
            limit=100, include_archived=False)}
        self.assertIn("live-0", live_only)
        self.assertFalse({'old-0'} & live_only)

        newest_first = self.db.list_persisted_sessions(limit=3)
        self.assertEqual([row["session_id"] for row in newest_first], ["done-19", "done-18", "done-17"])


def _needs_normalisation(record):
    """The row shape `list_unnormalized_session_ids()` must return, in Python.

    `archived_at` NULL / 0 / '' and a still-undecided `resumable` are the only states the start-up
    normalisation can act on; a row that is archived and resumable-decided has nothing to do.
    """
    return not record.get("archived_at") or record.get("resumable") is None


class _RecordingHubDb:
    """A persistence double: records which rows the start-up normalisation reads and writes.

    The real `HubPersistence` proxies the same method names, so the call counts here are the
    connection/`SELECT *`/`json.loads` roundtrips the live hub used to spend on this loop.
    """

    def __init__(self, records):
        self.records = {sid: dict(rec) for sid, rec in records.items()}
        self.listed_with = None
        self.record_reads = []
        self.updates = {}

    async def list_session_ids(self):
        self.listed_with = "list_session_ids"
        return list(self.records)

    async def get_session_record(self, session_id):
        self.record_reads.append(session_id)
        return dict(self.records[session_id])

    async def update_archive_fields(self, session_id, **fields):
        self.updates[session_id] = fields
        self.records[session_id].update(fields)


class _NarrowedRecordingHubDb(_RecordingHubDb):
    """The same double with the narrowed reader, which every real `HubPersistence` has."""

    async def list_unnormalized_session_ids(self):
        self.listed_with = "list_unnormalized_session_ids"
        return [sid for sid, rec in self.records.items() if _needs_normalisation(rec)]


class UnnormalizedSessionIdTests(PlanAssertionMixin, unittest.TestCase):
    """`list_unnormalized_session_ids()` is the narrowed read the start-up normalisation needs.

    The old loop called `list_session_ids()` and then `get_session_record()` for every row. On the
    live 5.27 GB state (8,899 sessions) that is 8,899 open/pragma/`SELECT *`/six-`json.loads`/close
    roundtrips to skip rows that were already normalised - 21-65 s inside `/api/hub/info`'s 60 s
    budget at replace-exe. The narrowed read must return exactly the actionable rows.
    """

    NORMALISED = 25

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="session-normalise-", ignore_cleanup_errors=True)
        self.path = Path(self.temp.name) / "state.db"
        self.db = TracedHubDatabase(self.path)
        rows = [
            # Nothing decided yet: a session that was live when the hub stopped.
            ("live-0", "running", None, None),
            # Archived "at 0" / with an empty stamp: the old database's way of saying "not archived".
            ("archived-zero", "exited", 0, 1),
            ("archived-empty", "exited", "", 0),
            # Archived, but `resumable` was never written: still needs its decision.
            ("archived-no-resumable", "exited", 1_700_000_000.0, None),
        ]
        # The bulk of a real store: archived and decided, alternating 0/1 so both values are pinned.
        rows += [(f"done-{i}", "exited", 1_600_000_000.0 + i, i % 2) for i in range(self.NORMALISED)]
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.executemany(
                "INSERT INTO sessions (session_id, status, archived_at, resumable) VALUES (?, ?, ?, ?)",
                rows,
            )

    def tearDown(self):
        self.temp.cleanup()

    def raw_rows(self):
        with closing(sqlite3.connect(self.path)) as conn:
            conn.row_factory = sqlite3.Row
            return {row["session_id"]: dict(row) for row in conn.execute(
                "SELECT session_id, status, archived_at, resumable FROM sessions")}

    # -- the database side ---------------------------------------------------------------------

    def test_the_index_exists_and_answers_the_startup_query(self):
        with closing(sqlite3.connect(self.path)) as conn:
            indexes = {row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index'").fetchall()}
        self.assertIn("idx_sessions_unnormalized", indexes, indexes)
        self.assert_reads_through(self.db.list_unnormalized_session_ids, "idx_sessions_unnormalized")

    def test_only_the_unnormalised_rows_are_listed(self):
        listed = self.db.list_unnormalized_session_ids()
        self.assertEqual(
            sorted(listed),
            ["archived-empty", "archived-no-resumable", "archived-zero", "live-0"],
        )
        self.assertFalse([sid for sid in listed if sid.startswith("done-")])
        # The expectation above is the predicate's definition, not a hand-copied list.
        expected = sorted(sid for sid, rec in self.raw_rows().items() if _needs_normalisation(rec))
        self.assertEqual(sorted(listed), expected)

    def test_an_all_normalised_store_answers_nothing(self):
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute(
                "UPDATE sessions SET archived_at = 1.0 "
                "WHERE archived_at IS NULL OR archived_at = 0 OR archived_at = ''"
            )
            conn.execute("UPDATE sessions SET resumable = 0 WHERE resumable IS NULL")
        self.assertEqual(self.db.list_unnormalized_session_ids(), [])

    def test_the_persistence_read_passthrough_carries_the_new_query(self):
        # `HubPersistence` refuses any read that is not in READS; missing it would break start-up.
        self.assertIn("list_unnormalized_session_ids", HubPersistence.READS)

    # -- the manager side ----------------------------------------------------------------------

    def manager(self, records):
        hub = object.__new__(HubSessionManager)
        hub.db = records
        return hub

    def run_normalisation(self, db, *, resumable=(False, "未记录启动参数，无法恢复")):
        hub = self.manager(db)
        with patch.object(HubSessionManager, "compute_resumable",
                          lambda self, record, context=None: resumable):
            return asyncio.run(hub._normalize_archive_on_startup())

    def mixed_records(self):
        """25 already-normalised archived rows plus 2 that still need work."""
        records = {
            f"done-{i}": {
                "session_id": f"done-{i}", "status": "exited", "engine": "codex",
                "archived_at": 1_600_000_000.0 + i, "resumable": i % 2,
                "end_reason": "exited",
            }
            for i in range(self.NORMALISED)
        }
        records["live-1"] = {
            "session_id": "live-1", "status": "running", "engine": "codex",
            "archived_at": None, "resumable": None, "ended_at": None, "end_reason": None,
            "last_screen": "",
        }
        records["stale-1"] = {
            "session_id": "stale-1", "status": "exited", "engine": "codex",
            "archived_at": 1_700_000_000.0, "resumable": None, "end_reason": None,
        }
        return records

    def test_normalisation_reads_only_the_unnormalised_rows(self):
        db = _NarrowedRecordingHubDb(self.mixed_records())
        self.run_normalisation(db)

        self.assertEqual(db.listed_with, "list_unnormalized_session_ids")
        # The regression this pins: 27 per-row reads (a connection, `SELECT *` and six json.loads
        # each) collapse to the 2 rows that can still change.
        self.assertEqual(sorted(db.record_reads), ["live-1", "stale-1"])
        self.assertEqual(sorted(db.updates), ["live-1", "stale-1"])

    def test_a_double_without_the_narrowed_reader_still_normalises_everything(self):
        db = _RecordingHubDb(self.mixed_records())
        self.run_normalisation(db)

        # No `list_unnormalized_session_ids` on the double: the old read is the fallback...
        self.assertEqual(db.listed_with, "list_session_ids")
        self.assertEqual(len(db.record_reads), self.NORMALISED + 2)
        # ...and the in-loop guard still keeps an already-normalised row untouched.
        self.assertEqual(sorted(db.updates), ["live-1", "stale-1"])

    def test_an_already_normalised_archived_row_is_never_rewritten(self):
        db = _NarrowedRecordingHubDb(self.mixed_records())
        before = dict(db.records["done-0"])
        self.run_normalisation(db)
        self.assertEqual(db.records["done-0"], before)

    def test_the_unnormalised_rows_are_normalised_exactly_as_before(self):
        db = _NarrowedRecordingHubDb(self.mixed_records())
        live_at_stop = self.run_normalisation(db, resumable=(False, "未记录启动参数，无法恢复"))

        live = db.records["live-1"]
        self.assertTrue(live["archived_at"])
        self.assertEqual(live["ended_at"], live["archived_at"])
        self.assertEqual((live["status"], live["end_reason"]), ("interrupted", "interrupted"))
        self.assertEqual(live["resumable"], 0)
        self.assertEqual(live["resume_block_reason"], "未记录启动参数，无法恢复")
        # A session that was live when the hub stopped is reported to the resume-on-start path.
        self.assertEqual(live_at_stop, {"live-1": {"engine": "codex", "status": "running"}})

        stale = db.records["stale-1"]
        # Already archived, so only the resumable decision is written; its stamp and end reason stand.
        self.assertEqual(stale["archived_at"], 1_700_000_000.0)
        self.assertIsNone(stale["end_reason"])
        self.assertEqual(stale["resumable"], 0)
        self.assertEqual(set(db.updates["stale-1"]),
                         {"resumable", "resume_block_reason"})

    def test_a_resumable_row_is_marked_resumable_one(self):
        db = _NarrowedRecordingHubDb(self.mixed_records())
        self.run_normalisation(db, resumable=(True, None))
        self.assertEqual(db.records["live-1"]["resumable"], 1)
        self.assertIsNone(db.records["live-1"]["resume_block_reason"])
