"""The session-list indexes the 2 s console poll depends on (hub_database `_init_db`).

`/api/sessions` re-reads the newest rows and the archive count on every poll. On the live 5.01 GB
state (8,874 session rows) both were full table scans - 911 ms for `list_persisted_sessions(50)` and
736 ms for `count_archived()` - which blew the 2.0 s persistence read budget and answered 503.

These tests pin the fix at the plan level: the four partial indexes exist, an old database gets them
(after the `archived_at` migration, never before), and each hot query is answered by an index walk
with no `USE TEMP B-TREE FOR ORDER BY`.
"""
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from hub_database import HubDatabase

SESSION_INDEXES = (
    "idx_sessions_recent_nonqueued",
    "idx_sessions_unarchived_recent",
    "idx_sessions_archived_order",
    "idx_sessions_queued",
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


class SessionIndexPlanTests(unittest.TestCase):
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
