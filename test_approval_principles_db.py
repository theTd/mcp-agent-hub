"""The gate's audit columns and the approval-principle store (plan §6.11, §7.8, §8.7).

`approval_reviews` gains eight columns for the layered gate; an existing Hub database must get
them without losing a row, and a second start must be a no-op. `approval_principles` is the table
a parent's standing decision lives in - bounded by session, family, uses and TTL, and revocable.
"""
import sqlite3
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Barrier

from hub_database import HubDatabase

_LEGACY_REVIEWS_DDL = """
CREATE TABLE approval_reviews (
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
    actor TEXT NOT NULL
);
"""

GATE_COLUMNS = ("gate_stage", "gate_detail", "subject_kind", "subject_family", "lane",
                "evidence_level", "subject_json", "principle_id")


def review_row(review_id, session_id="s1", **extra):
    row = {
        "review_id": review_id, "session_id": session_id, "turn_id": "t1",
        "request_id": "int-" + review_id, "subject_hash": "h-" + review_id,
        "state": "queued", "decision": None, "reason_code": None, "risk_tags_json": "[]",
        "summary": None, "suggestion": None, "backend_protocol": "chat_completions",
        "model": "m", "policy_version": "v1", "latency_ms": None,
        "created_at": time.time(), "decided_at": None, "executed_state": "decided",
        "actor": "approval_reviewer",
    }
    row.update(extra)
    return row


class ReviewColumnMigrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="approval-db-", ignore_cleanup_errors=True)
        self.path = Path(self.temp.name) / "state.db"

    def tearDown(self):
        self.temp.cleanup()

    def columns(self, table):
        with closing(sqlite3.connect(self.path)) as conn:
            return {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}

    def test_an_old_database_gains_the_gate_columns_and_keeps_its_rows(self):
        with closing(sqlite3.connect(self.path)) as conn:
            conn.executescript(_LEGACY_REVIEWS_DDL)
            conn.execute(
                "INSERT INTO approval_reviews (review_id, session_id, request_id, subject_hash, "
                "state, risk_tags_json, created_at, executed_state, actor) "
                "VALUES ('rv_old', 's1', 'int-1', 'h1', 'answered', '[]', 1.0, 'sent', 'parent')"
            )
            conn.commit()
        db = HubDatabase(self.path)
        self.assertTrue(set(GATE_COLUMNS) <= self.columns("approval_reviews"))
        rows = db.list_approval_reviews("s1")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["review_id"], "rv_old")
        for column in GATE_COLUMNS:
            self.assertIsNone(rows[0][column])

    def test_a_second_start_does_not_fail_on_the_duplicate_columns(self):
        HubDatabase(self.path)
        HubDatabase(self.path)
        self.assertTrue(set(GATE_COLUMNS) <= self.columns("approval_reviews"))
        with closing(sqlite3.connect(self.path)) as conn:
            tables = {row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        self.assertIn("approval_principles", tables)

    def test_a_fresh_database_has_both_tables_and_the_indexes(self):
        HubDatabase(self.path)
        with closing(sqlite3.connect(self.path)) as conn:
            indexes = {row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index'").fetchall()}
        self.assertIn("idx_approval_principles_session", indexes)
        self.assertIn("idx_approval_principles_group", indexes)


class ReviewGateFieldTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="approval-db-", ignore_cleanup_errors=True)
        self.db = HubDatabase(Path(self.temp.name) / "state.db")

    def tearDown(self):
        self.temp.cleanup()

    def test_the_gate_fields_round_trip(self):
        payload = {"kind": "file_write", "targets": [{"value": "E:/w/a.py"}]}
        self.db.save_approval_review(review_row(
            "rv_gate", gate_stage="L2", gate_detail="subject_kind=file_write",
            subject_kind="file_write", subject_family="file_write|workspace|e:/w/a.py",
            lane="auto", evidence_level="E3", subject_json=__import__("json").dumps(payload),
            principle_id="pr_1"))
        rows = self.db.list_approval_reviews("s1")
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["gate_stage"], "L2")
        self.assertEqual(row["gate_detail"], "subject_kind=file_write")
        self.assertEqual(row["subject_kind"], "file_write")
        self.assertEqual(row["subject_family"], "file_write|workspace|e:/w/a.py")
        self.assertEqual(row["lane"], "auto")
        self.assertEqual(row["evidence_level"], "E3")
        self.assertEqual(row["subject_json"], __import__("json").dumps(payload))
        self.assertEqual(row["principle_id"], "pr_1")

    def test_a_legacy_caller_that_knows_none_of_the_new_fields_still_saves(self):
        self.db.save_approval_review(review_row("rv_plain"))
        row = self.db.list_approval_reviews("s1")[0]
        self.assertEqual(row["review_id"], "rv_plain")
        for column in GATE_COLUMNS:
            self.assertIsNone(row[column])

    def test_the_usage_and_execution_paths_still_work(self):
        self.db.save_approval_review(review_row(
            "rv_use", state="answered", decision="approve_once", subject_family="exec|x",
            lane="model", executed_state="decided"))
        self.db.mark_approval_execution("rv_use", "sent")
        count, repeats = self.db.approval_review_usage("s1", time.time() - 60)
        self.assertEqual(count, 1)
        self.assertEqual(repeats[0]["executed_state"], "sent")


class PrincipleStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="approval-principle-", ignore_cleanup_errors=True)
        self.db = HubDatabase(Path(self.temp.name) / "state.db")
        self.now = time.time()

    def tearDown(self):
        self.temp.cleanup()

    def permit(self, principle_id, session_id="s1", **extra):
        record = {
            "principle_id": principle_id, "session_id": session_id, "decision": "permit",
            "subject_kind": "file_write",
            "subject_family": "file_write|workspace|e:/w/scratch/a.py",
            "scope_kind": "same_dir", "scope_json": {"dir": "e:/w/scratch"},
            "text": "this session may create debug scripts under scratch", "uses_limit": 5,
            "created_at": self.now,
        }
        record.update(extra)
        return self.db.save_approval_principle(record)

    def test_a_principle_round_trips_with_its_scope_and_flags(self):
        stored = self.permit("pr_1", turn_id="t1", review_id="rv_1", request_id="int-1",
                             group_name="g1", allow_sandbox_bypass=True)
        self.assertEqual(stored["principle_id"], "pr_1")
        self.assertEqual(stored["decision"], "permit")
        self.assertEqual(stored["scope"], {"dir": "e:/w/scratch"})
        self.assertTrue(stored["allow_sandbox_bypass"])
        self.assertFalse(stored["one_off"])
        self.assertEqual(stored["uses_used"], 0)
        self.assertEqual(stored["uses_limit"], 5)
        self.assertEqual(stored["text"], "this session may create debug scripts under scratch")
        listed = self.db.list_approval_principles("s1", now=self.now)
        self.assertEqual([item["principle_id"] for item in listed], ["pr_1"])

    def test_a_principle_is_bound_to_its_session(self):
        self.permit("pr_1", "s1")
        self.permit("pr_2", "s2")
        self.assertEqual([item["principle_id"] for item in
                          self.db.list_approval_principles("s1", now=self.now)], ["pr_1"])
        self.assertEqual([item["principle_id"] for item in
                          self.db.list_approval_principles("s2", now=self.now)], ["pr_2"])

    def test_a_group_shared_principle_is_only_seen_when_the_group_is_named(self):
        self.permit("pr_mine", "s1", group_name="g1")
        self.permit("pr_group", "s2", group_name="g1", group_shared=True)
        self.permit("pr_other_group", "s2", group_name="g2", group_shared=True)
        self.assertEqual([item["principle_id"] for item in
                          self.db.list_approval_principles("s1", now=self.now)], ["pr_mine"])
        shared = self.db.list_approval_principles("s1", group_name="g1", now=self.now)
        self.assertEqual({item["principle_id"] for item in shared}, {"pr_mine", "pr_group"})

    def test_an_expired_principle_is_filtered_only_when_active(self):
        self.permit("pr_old", expires_at=self.now - 60)
        self.permit("pr_new", expires_at=self.now + 60)
        self.assertEqual([item["principle_id"] for item in
                          self.db.list_approval_principles("s1", now=self.now)], ["pr_new"])
        everything = self.db.list_approval_principles("s1", active_only=False, now=self.now)
        self.assertEqual({item["principle_id"] for item in everything}, {"pr_old", "pr_new"})

    def test_a_one_off_principle_never_comes_back(self):
        self.permit("pr_once", one_off=True)
        self.assertEqual(self.db.list_approval_principles("s1", now=self.now), [])
        self.assertEqual(len(self.db.list_approval_principles("s1", active_only=False,
                                                              now=self.now)), 1)

    def test_a_used_up_principle_stops_applying(self):
        self.permit("pr_short", uses_limit=2)
        self.db.increment_principle_use("pr_short")
        self.assertEqual(len(self.db.list_approval_principles("s1", now=self.now)), 1)
        self.db.increment_principle_use("pr_short")
        self.assertEqual(self.db.list_approval_principles("s1", now=self.now), [])
        self.assertEqual(self.db.get_approval_principle("pr_short")["uses_used"], 2)

    def test_only_one_concurrent_reservation_can_take_the_last_use(self):
        self.permit("pr_last", uses_limit=1)
        barrier = Barrier(2)

        def reserve():
            barrier.wait()
            return self.db.increment_principle_use("pr_last")

        with ThreadPoolExecutor(max_workers=2) as workers:
            results = [workers.submit(reserve) for _ in range(2)]
            self.assertEqual(sorted(result.result(timeout=5) for result in results), [False, True])
        self.assertEqual(self.db.get_approval_principle("pr_last")["uses_used"], 1)
        self.db.release_principle_use("pr_last")
        self.assertTrue(self.db.increment_principle_use("pr_last"))

    def test_a_revoked_principle_stops_applying_and_revoking_twice_reports_nothing(self):
        self.permit("pr_1")
        self.assertTrue(self.db.revoke_approval_principle("pr_1", "console"))
        stored = self.db.get_approval_principle("pr_1")
        self.assertEqual(stored["revoke_reason"], "console")
        self.assertIsNotNone(stored["revoked_at"])
        self.assertEqual(self.db.list_approval_principles("s1", now=self.now), [])
        self.assertFalse(self.db.revoke_approval_principle("pr_1"))

    def test_a_parent_denial_revokes_the_permits_of_that_family_only(self):
        family = "file_write|workspace|e:/w/scratch/a.py"
        self.permit("pr_a", subject_family=family)
        self.permit("pr_b", subject_family=family)
        self.permit("pr_c", subject_family="exec|python|run.py")
        self.permit("pr_f", subject_family=family, decision="forbid")
        self.permit("pr_other_session", "s2", subject_family=family)
        revoked = self.db.revoke_conflicting_permits("s1", family, "parent_denied")
        self.assertEqual(revoked, 2)
        remaining = {item["principle_id"] for item in
                     self.db.list_approval_principles("s1", now=self.now)}
        self.assertEqual(remaining, {"pr_c", "pr_f"})
        self.assertIn("pr_f", remaining)
        other = self.db.list_approval_principles("s2", now=self.now)
        self.assertEqual([item["principle_id"] for item in other], ["pr_other_session"])

    def test_a_decision_outside_permit_and_forbid_is_refused(self):
        with self.assertRaises(ValueError):
            self.db.save_approval_principle({
                "principle_id": "pr_bad", "session_id": "s1", "decision": "allow",
                "subject_kind": "exec", "subject_family": "exec|python",
                "scope_kind": "argv_prefix", "scope_json": {}, "text": "all of it"})

    def test_a_principle_without_a_session_is_refused(self):
        with self.assertRaises(ValueError):
            self.db.save_approval_principle({
                "principle_id": "pr_bad", "session_id": "", "decision": "permit",
                "subject_kind": "exec", "subject_family": "exec|python",
                "scope_kind": "argv_prefix", "scope_json": {}, "text": "x"})

    def test_a_dict_scope_is_stored_as_canonical_json(self):
        stored = self.permit("pr_1", scope_json={"b": 1, "a": 2})
        self.assertEqual(stored["scope_json"], '{"a": 2, "b": 1}')
        self.assertEqual(stored["scope"], {"a": 2, "b": 1})

    def test_the_limit_returns_the_newest_principles_first(self):
        for index in range(5):
            self.permit(f"pr_{index}", created_at=self.now + index)
        newest = self.db.list_approval_principles("s1", limit=2, now=self.now + 10)
        self.assertEqual([item["principle_id"] for item in newest], ["pr_4", "pr_3"])

    # ---- audit P1-3 / P1-10 / P1-11 ------------------------------------------------------
    def test_every_standing_ban_survives_a_page_of_newer_permits(self):
        # A page cut at `limit` used to hide the oldest ban behind a pile of newer permits, and a
        # lost ban is the one row that must never be lost (P1-3).
        self.permit("pr_ban", decision="forbid", created_at=self.now - 900)
        for index in range(30):
            self.permit(f"pr_ok_{index}", created_at=self.now + index)
        listed = self.db.list_approval_principles("s1", limit=20, now=self.now + 60)
        self.assertIn("pr_ban", {item["principle_id"] for item in listed})
        # A single ban is returned even when the limit is one.
        one = self.db.list_approval_principles("s1", limit=1, now=self.now + 60)
        self.assertIn("pr_ban", {item["principle_id"] for item in one})
        # The default page is large enough for an ordinary session (20 was too small).
        self.assertEqual(len(self.db.list_approval_principles("s1", now=self.now + 60)), 31)

    def test_the_active_count_is_the_real_number_not_the_page_length(self):
        for index in range(35):
            self.permit(f"pr_{index}", created_at=self.now + index)
        self.permit("pr_ban", decision="forbid")
        self.permit("pr_gone")
        self.db.revoke_approval_principle("pr_gone", "console")
        self.assertEqual(self.db.count_approval_principles("s1", now=self.now + 60), 36)
        self.assertEqual(self.db.count_approval_principles("s1", group_name="g1",
                                                           now=self.now + 60), 36)

    def test_a_denial_also_revokes_the_permits_its_group_shared(self):
        family = "file_write|workspace|e:/w/scratch/a.py"
        self.permit("pr_mine", subject_family=family)
        self.permit("pr_shared", "s2", group_name="g1", group_shared=True, subject_family=family)
        self.permit("pr_elsewhere", "s3", group_name="g2", group_shared=True,
                    subject_family=family)
        revoked = self.db.revoke_conflicting_permits("s1", family, "parent_denied",
                                                     group_name="g1")
        self.assertEqual(revoked, 2)
        self.assertEqual(self.db.get_approval_principle("pr_shared")["revoke_reason"],
                         "group_denied")
        self.assertIsNone(self.db.get_approval_principle("pr_elsewhere")["revoked_at"])

    def test_a_new_approval_replaces_the_ban_for_the_same_family(self):
        # Without this a single "no" blocked the family forever: the ban stayed active while a
        # later approving principle could never outrank it (P1-10).
        family = "exec|python|run.py"
        self.permit("pr_ban", decision="forbid", subject_family=family)
        self.permit("pr_ban_other", decision="forbid", subject_family="exec|rm")
        revoked = self.db.revoke_conflicting_forbids("s1", family, reason="parent_approved")
        self.assertEqual(revoked, 1)
        self.assertEqual(self.db.get_approval_principle("pr_ban")["revoke_reason"],
                         "parent_approved")
        self.assertIsNone(self.db.get_approval_principle("pr_ban_other")["revoked_at"])
        # The newest answer now stands alone for that family.
        listed = self.db.list_approval_principles("s1", now=self.now)
        self.assertEqual([item["principle_id"] for item in listed], ["pr_ban_other"])
if __name__ == "__main__":
    unittest.main()
