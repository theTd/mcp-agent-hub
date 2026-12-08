"""The read-only approval replay: it never writes, and it says where the two gates disagree."""
import csv
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

TOOLS_DIR = Path(__file__).resolve().parent / "tools"
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import approval_replay as replay  # noqa: E402  (the script lives beside the hub)
from approval_review_policy import Gate, check_request  # noqa: E402

SCHEMA = """
CREATE TABLE approval_reviews (
    review_id TEXT PRIMARY KEY, session_id TEXT, turn_id TEXT, request_id TEXT,
    subject_hash TEXT, state TEXT, decision TEXT, reason_code TEXT, risk_tags_json TEXT,
    summary TEXT, created_at REAL, gate_stage TEXT, gate_detail TEXT, subject_kind TEXT,
    subject_family TEXT, lane TEXT, evidence_level TEXT, subject_json TEXT, principle_id TEXT,
    actor TEXT
);
CREATE TABLE sessions (session_id TEXT PRIMARY KEY, cwd TEXT, profile_snapshot TEXT);
"""


def subject(kind, engine, *, cwd="C:/work", source="transcript", content=None, targets=(),
            tool=""):
    return json.dumps({"kind": kind, "engine": engine, "cwd": cwd, "source": source,
                       "tool": tool, "content": content or {}, "targets": list(targets)})


class ReplayToolTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="replay-test-")
        self.dir = Path(self.temp.name)
        self.db = self.dir / "hub_state.db"
        with closing(sqlite3.connect(self.db)) as conn:
            conn.executescript(SCHEMA)

    def tearDown(self):
        self.temp.cleanup()

    def add(self, **row):
        base = {"review_id": "rv_1", "session_id": "s1", "created_at": 1700000000.0,
                "decision": "approve_once", "reason_code": "", "gate_stage": "L2",
                "lane": "model", "subject_kind": "exec", "subject_family": "exec",
                "evidence_level": "E3", "actor": "approval_reviewer", "request_id": "int-1"}
        base.update(row)
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute(
                "INSERT INTO approval_reviews (review_id, session_id, created_at, decision,"
                " reason_code, gate_stage, lane, subject_kind, subject_family, evidence_level,"
                " subject_json, actor, request_id)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (base["review_id"], base["session_id"], base["created_at"], base["decision"],
                 base["reason_code"], base["gate_stage"], base["lane"], base["subject_kind"],
                 base["subject_family"], base["evidence_level"], base.get("subject_json"),
                 base["actor"], base["request_id"]),
            )
            conn.commit()

    def add_session(self, session_id, cwd, extra_roots=()):
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute(
                "INSERT INTO sessions VALUES (?,?,?)",
                (session_id, cwd, json.dumps({"extra_roots": list(extra_roots)})),
            )
            conn.commit()

    def add_inbox_interaction(self, request_id, session_id, command, *, engine="omp",
                              tool="bash", status="waiting_parent"):
        interaction = {
            "request_id": request_id, "session_id": session_id, "engine": engine,
            "kind": "approval_request", "title": "approval", "prompt": command,
            "options": ["Approve once", "Deny"], "source": "omp_tui_screen_detector",
            "metadata": {"omp_prompt": "tool", "command": command, "tool": tool,
                         "command_source": "transcript", "command_truncated": False,
                         "call_id": request_id, "screen_matched": True,
                         "option_actions": ["approve_once", "deny"]},
        }
        payload = {"session_id": session_id, "request_id": request_id,
                   "type": "approval_request", "status": status, "interaction": interaction}
        with closing(sqlite3.connect(self.dir / "wait_inbox.db")) as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS wait_inbox_events ("
                         "id INTEGER PRIMARY KEY, handle TEXT, event_type TEXT, request_id TEXT,"
                         " payload_json TEXT)")
            conn.execute(
                "INSERT INTO wait_inbox_events (event_type, request_id, payload_json)"
                " VALUES ('approval_request', ?, ?)",
                (request_id, json.dumps(payload)),
            )
            conn.commit()

    def make_inbox(self, *event_types):
        with closing(sqlite3.connect(self.dir / "wait_inbox.db")) as conn:
            conn.execute("CREATE TABLE wait_inbox_events (handle TEXT, event_type TEXT)")
            for event_type in event_types:
                conn.execute("INSERT INTO wait_inbox_events VALUES ('h1', ?)", (event_type,))
            conn.commit()

    # -- the lanes as pure functions ------------------------------------------------------

    def test_a_refusal_suggests_a_deny_and_a_clear_request_is_the_models(self):
        self.assertEqual(replay.legacy_lane(Gate(reason="high_risk")), "deny_suggest")
        self.assertEqual(replay.legacy_lane(Gate(reason="prompt_injection")), "deny_suggest")
        self.assertEqual(replay.legacy_lane(Gate(reason="unsupported_command")), "parent")
        self.assertEqual(replay.legacy_lane(Gate(reason=None)), "model")

    def test_the_gap_bucket_names_the_one_stricter_fact(self):
        cases = (
            (Gate(reason="high_risk", stage="L0", lane="deny_suggest"), "l0_red_line"),
            (Gate(reason="sandbox_bypass", stage="L3", lane="parent",
                  risk_tags=("sandbox_bypass",)), "sandbox_bypass_no_principle"),
            (Gate(reason="path_boundary", stage="L3", lane="parent",
                  risk_tags=("outside_roots",)), "path_boundary"),
            (Gate(reason="special_prompt", stage="L2", lane="parent"), "special_prompt"),
            (Gate(reason="subject_unknown", stage="L1", lane="parent"), "structure"),
            (Gate(reason="incomplete_command", stage="L1", lane="parent",
                  evidence_level="E1"), "evidence_insufficient"),
            (Gate(reason="", stage="L4", lane="parent"), "no_principle"),
            (Gate(reason="", stage="L2", lane="parent", evidence_level="E2"),
             "evidence_insufficient"),
            (Gate(reason="other_reason", stage="L2", lane="parent", evidence_level="E3"), "other"),
        )
        for gate, bucket in cases:
            with self.subTest(gate=(gate.reason, gate.stage, gate.evidence_level)):
                self.assertEqual(replay.gap_bucket(gate, gate), bucket)

    def test_the_recorded_lane_follows_what_really_happened(self):
        self.assertEqual(replay.recorded_lane({"decision": "deny", "lane": "parent"}), "deny_suggest")
        self.assertEqual(replay.recorded_lane({"decision": "approve_once", "lane": "auto"}), "auto")
        self.assertEqual(replay.recorded_lane({"decision": "approve_once", "lane": "model"}), "model")
        self.assertEqual(replay.recorded_lane({"decision": "approve_once", "lane": "parent"}), "parent")
        # A row written before lanes were stored: only the reason and the actor tell.
        self.assertEqual(replay.recorded_lane({"decision": "deny", "reason_code": "high_risk"}),
                         "deny_suggest")
        self.assertEqual(replay.recorded_lane(
            {"decision": "approve_once", "actor": "approval_reviewer"}), "model")
        self.assertEqual(replay.recorded_lane(
            {"decision": "approve_once", "actor": "parent"}), "parent")

    # -- reconstruction -------------------------------------------------------------------

    def test_an_exec_row_is_rebuilt_with_the_options_every_prompt_has(self):
        interaction, state = replay.reconstruct({"subject_json": subject(
            "exec", "omp", tool="bash", content={"raw": "git status --short"})})
        self.assertEqual(state, "replayed")
        self.assertEqual(interaction["engine"], "omp")
        self.assertEqual(interaction["metadata"]["command"], "git status --short")
        self.assertEqual(interaction["metadata"]["omp_prompt"], "tool")
        self.assertTrue(interaction["metadata"]["screen_matched"])
        self.assertEqual(interaction["options"], ["Approve once", "Deny"])
        self.assertEqual(interaction["metadata"]["option_actions"], ["approve_once", "deny"])

    def test_a_cut_command_is_marked_approximate_and_never_bound(self):
        interaction, state = replay.reconstruct({"subject_json": subject(
            "exec", "omp", tool="bash", content={"raw": "git status --short \u2026"})})
        self.assertEqual(state, "approximate")
        self.assertTrue(interaction["metadata"]["command_truncated"])
        self.assertFalse(interaction["metadata"]["screen_matched"])

    def test_a_file_prompt_is_skipped_when_its_engine_reason_was_not_stored(self):
        # The snapshot never kept agy's own reason, and inventing "outside workspace" would invent
        # the very fact that makes the prompt answerable: such a row is skipped, never guessed.
        interaction, state = replay.reconstruct({"subject_json": subject(
            "file_edit", "agy", targets=[{"kind": "path", "value": "C:/work/src/a.fsh"}])})
        self.assertEqual(state, "skipped:no_reason")
        self.assertIsNone(interaction)

    def test_rows_that_cannot_be_rebuilt_are_skipped_by_reason(self):
        cases = (
            ({"subject_json": None}, "skipped:no_subject"),
            ({"subject_json": subject("other", "omp")}, "skipped:other"),
            ({"subject_json": json.dumps({"kind": "exec", "engine": "omp", "content": {}})},
             "skipped:no_command"),
            ({"subject_json": subject("exec", "omp", content={"raw": "git status"})},
             "skipped:no_tool"),
            ({"subject_json": subject("exec", "claude", tool="Bash", content={"raw": "git status"})},
             "skipped:needs_native_record"),
        )
        for row, state in cases:
            with self.subTest(state=state):
                self.assertEqual(replay.reconstruct(row), (None, state))

    # -- the whole run --------------------------------------------------------------------

    # A replay cwd has to be a session folder the gate would accept: the test's own temp folder
    # sits under the user's private AppData tree, which the hub refuses by design.
    CWD = str(Path.cwd())

    def test_the_report_counts_both_funnels_and_the_inbox(self):
        self.add(subject_json=subject("exec", "omp", tool="bash", cwd=self.CWD,
                                      content={"raw": "git status --short"}))
        self.add(review_id="rv_2", subject_json=subject(
            "file_edit", "agy", content={"raw": ""},
            targets=[{"kind": "path", "value": "C:/work/src/a.fsh"}]))
        self.add(review_id="rv_3", decision="deny", reason_code="high_risk", lane="deny_suggest",
                 subject_json=subject("exec", "claude", tool="Bash", content={"raw": "rm -rf /"}))
        self.make_inbox("approval_request", "approval_request", "question")

        summary = replay.run(self.dir, None, None)
        self.assertEqual(summary["rows"], 3)
        self.assertEqual(len(summary["records"]), 3)
        self.assertEqual(summary["inbox"]["events"], {"approval_request": 2, "question": 1})
        # Every row was recorded under the layered gate here, so it is one channel.
        self.assertEqual(summary["recorded"]["layered"].total, 3)
        self.assertNotIn("legacy", summary["recorded"])
        self.assertEqual(summary["states"].get("skipped"), 2)
        self.assertEqual(summary["states"].get("replayed"), 1)
        self.assertNotIn("approximate", summary["states"])
        # The omp exec row was clear enough for the model channel in both gates: no gap.
        omp_row = next(row for row in summary["records"] if row["review_id"] == "rv_1")
        self.assertEqual(omp_row["legacy_lane"], "model", omp_row)
        self.assertIn(omp_row["layered_lane"], ("auto", "model"), omp_row)
        self.assertEqual(omp_row["gap_bucket"], "")

        text = replay.report(summary)
        self.assertIn("漏斗 A", text)
        self.assertIn("落差", text)
        self.assertIn("只读", text)

    def test_a_legacy_row_is_counted_in_its_own_channel(self):
        self.add(gate_stage="legacy",
                 subject_json=subject("exec", "omp", tool="bash", cwd=self.CWD,
                                      content={"raw": "git status"}))
        summary = replay.run(self.dir, None, None)
        self.assertEqual(summary["recorded"]["legacy"].total, 1)
        self.assertNotIn("layered", summary["recorded"])
        self.assertIn("legacy（1 条）", replay.report(summary))

    def test_an_empty_table_says_so_instead_of_printing_a_fake_funnel(self):
        text = replay.report(replay.run(self.dir, None, None))
        self.assertIn("approval_reviews 表为空", text)
        self.assertIn("（无记录）", text)

    def test_the_csv_carries_every_column_of_the_contract(self):
        self.add(subject_json=subject("exec", "omp", tool="bash", content={"raw": "git status"}))
        self.add(review_id="rv_2", subject_json=None)
        out = self.dir / "replay.csv"
        summary = replay.run(self.dir, None, None)
        self.assertEqual(replay.write_csv(out, summary["records"]), 2)
        with out.open(encoding="utf-8", newline="") as handle:
            rows = list(csv.DictReader(handle))
        self.assertEqual(tuple(rows[0].keys()), replay.CSV_FIELDS)
        self.assertEqual(len(replay.CSV_FIELDS), 21)
        self.assertEqual(rows[1]["replay"], "skipped")

    def test_the_live_databases_are_only_ever_opened_read_only(self):
        self.add(subject_json=subject("exec", "omp", tool="bash", content={"raw": "git status"}))
        self.make_inbox("approval_request")
        before = {path.name: (path.read_bytes(), path.stat().st_mtime_ns)
                  for path in self.dir.iterdir()}
        replay.run(self.dir, None, None)
        after = {path.name: (path.read_bytes(), path.stat().st_mtime_ns)
                 for path in self.dir.iterdir() if path.suffix != ".csv"}
        self.assertEqual(after, before)

    def test_an_inbox_interaction_rebuilds_a_row_with_no_subject_snapshot(self):
        self.add_session("s1", self.CWD)
        self.add(request_id="int-1", subject_json=None, gate_stage=None)
        self.add_inbox_interaction("int-1", "s1", "git status --short")
        summary = replay.run(self.dir, None, None)
        self.assertEqual(summary["sources"].get("inbox"), 1)
        self.assertEqual(summary["states"].get("replayed:inbox"), 1)
        record = summary["records"][0]
        self.assertEqual(record["replay"], "replayed:inbox")
        # The gate ran on the session's real cwd: an empty cwd would have refused on path boundary.
        self.assertEqual(record["legacy_lane"], "model", record)
        self.assertNotIn("skipped", record["replay"])

    def test_the_session_extra_roots_travel_with_the_rebuilt_request(self):
        extra = self.dir / "extra_root"
        extra.mkdir()
        (extra / "notes.txt").write_text("x", encoding="utf-8")
        self.add_session("s1", self.CWD, extra_roots=[str(extra)])
        self.add(request_id="int-1", subject_json=None, gate_stage=None)
        self.add_inbox_interaction("int-1", "s1", "cat " + str(extra / "notes.txt"))
        summary = replay.run(self.dir, None, None)
        record = summary["records"][0]
        self.assertIn(record["replay"], ("replayed:inbox", "replayed"), record)
        # Without the session's extra_roots this read is outside every root and would be a parent
        # boundary. (The command's own read-only nature still leaves it with the model.)
        self.assertNotEqual(record["layered_reason"], "path_boundary", record)

    def test_the_hub_data_folder_is_a_forbidden_root_in_the_replay(self):
        (self.dir / "worker.log").write_text("x", encoding="utf-8")
        self.add_session("s1", self.CWD)
        self.add(request_id="int-1", subject_json=None, gate_stage=None)
        self.add_inbox_interaction("int-1", "s1", "cat " + str(self.dir / "worker.log"))
        summary = replay.run(self.dir, None, None)
        record = summary["records"][0]
        # A command reading a file in the hub's own data folder is refused by the gate because the
        # replay passes that folder as forbidden, exactly as the hub does.
        self.assertEqual(record["layered_reason"], "protected_path", record)
        self.assertEqual(record["layered_lane"], "deny_suggest", record)

    def test_parent_rows_are_counted_apart_and_never_replayed(self):
        self.add(review_id="rv_p", actor="parent", subject_json=None, lane=None)
        self.add(review_id="rv_r", actor="approval_reviewer",
                 subject_json=subject("exec", "omp", tool="bash", cwd=self.CWD,
                                      content={"raw": "git status"}))
        summary = replay.run(self.dir, None, None)
        self.assertEqual(summary["parent_rows"], 1)
        self.assertEqual(summary["reviewer_rows"], 1)
        self.assertEqual(summary["recorded"]["layered"].total, 1)
        self.assertEqual(summary["parent_outcomes"].get("parent"), 1)
        text = replay.report(summary)
        self.assertIn("父级直接回答（1 条）", text)
        self.assertIn("审批代理（approval_reviewer）1 条", text)

    def test_a_row_without_a_stage_is_the_legacy_channel(self):
        for stage, channel in ((None, "legacy"), ("", "legacy"), ("legacy", "legacy"),
                               ("L0", "layered"), ("L2", "layered")):
            with self.subTest(stage=stage):
                self.assertEqual(replay.channel_of({"gate_stage": stage}), channel)

    def test_a_missing_folder_is_a_clear_refusal_not_an_empty_report(self):
        with self.assertRaises(SystemExit):
            replay.run(self.dir / "nope", None, None)

    def test_the_data_dir_defaults_to_the_environment_then_the_checkout(self):
        with patch.dict(os.environ, {"HUB_DATA_DIR": str(self.dir)}):
            self.assertEqual(replay.default_data_dir(), self.dir)
        with patch.dict(os.environ, {"HUB_DATA_DIR": ""}):
            self.assertEqual(replay.default_data_dir(), replay.HUB_ROOT)


class ReplayGateTests(unittest.TestCase):
    """The gate the tool calls is the hub's own, not a copy that could drift."""

    def test_the_tool_imports_the_real_layered_gate(self):
        self.assertIs(replay.check_request, check_request)
