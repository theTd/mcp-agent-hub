"""Offline negative controls for the legacy cutover evidence."""
import json
import os
import sqlite3
import subprocess
import tempfile
import unittest
from contextlib import closing, nullcontext
from pathlib import Path
from unittest.mock import patch

from tools.legacy_rehearsal import SCRATCH, environment, fixture, reconcile
from tools.runtime_contract import run_child


class RehearsalTests(unittest.TestCase):
    def test_environment_is_allowlisted(self):
        work = Path("isolated")
        with patch.dict(os.environ, dict(SystemRoot="system", WINDIR="system", COMSPEC="cmd",
                                         HUB_PORT="4444", HUB_API_URL="live", HUB_DATA_DIR="live",
                                         USERPROFILE="live", PYTHONPATH="live"), clear=True):
            env = environment(work)
        self.assertTrue(env.keys().isdisjoint({"HUB_PORT", "HUB_API_URL", "PYTHONPATH"}))
        self.assertNotIn("live", env.values())
        self.assertEqual(Path(env["HUB_PROFILES_PATH"]), work / "data/agent_profiles.json")

    def setUp(self):
        db = self.db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.executescript("""
            CREATE TABLE sessions(session_id, final_response, archived_at);
            CREATE TABLE wait_handles(handle, turn_ids_json, result_id, state);
            CREATE TABLE wait_inbox_events(id INTEGER PRIMARY KEY, handle, event_type,
                                           request_id, result_id, consumed);
            INSERT INTO wait_inbox_events VALUES (1,'hA','approval_request','ask',NULL,1);
        """)
        self.rows = []
        for sid in "AB":
            handle, result, content = "h" + sid, "r" + sid, "done-" + sid
            self.rows.append(dict(sid=sid, turn="1", handle=handle, result=result, content=content))
            db.execute("INSERT INTO sessions VALUES (?,?,1)", (sid, content))
            db.execute("INSERT INTO wait_handles VALUES (?,?,?,'done')", (handle, json.dumps({sid: "1"}), result))
            db.execute("INSERT INTO wait_inbox_events VALUES (NULL,?,'turn_completed',NULL,?,1)", (handle, result))
        self.rows[0]["request"] = "ask"

    def test_consumed_without_parent_receipt(self):
        reconcile(self.rows, self.db, self.db)
        with self.assertRaisesRegex(RuntimeError, "parent receipts"):
            reconcile(self.rows[:1], self.db, self.db)

    def test_frozen_data_checked_before_restart(self):
        self.db.commit()

        def boot(script, args, *, cwd, **kwargs):
            if args[0] == "drain":
                (cwd / "parent.json").write_text(json.dumps(self.rows))
                for name in ("hub_state.db", "wait_inbox.db"):
                    with closing(sqlite3.connect(cwd / "data" / name)) as db:
                        self.db.backup(db)

        for change in ("none", "other_table", "sidecar"):
            with (self.subTest(change=change), patch("tools.legacy_rehearsal.stage"),
                  patch("tools.runtime_contract.run_child", side_effect=boot) as launch,
                  patch.dict(os.environ, dict(SystemRoot="system", WINDIR="system", COMSPEC="cmd"))):
                expected = nullcontext() if change == "none" else self.assertRaisesRegex(RuntimeError, "frozen")
                with expected, fixture(Path.cwd(), Path.cwd()) as work:
                    data = work / "data"
                    if change == "other_table":
                        with closing(sqlite3.connect(data / "hub_state.db")) as db:
                            db.execute("CREATE TABLE unrelated(value)")
                    if change == "sidecar":
                        (data / "extra.db-wal").write_bytes(b"unexpected")
                self.assertEqual(launch.call_count, 2 if change == "none" else 1)
                self.assertFalse(work.exists())

    @unittest.skipUnless(os.name == "nt", "Windows Job Object")
    def test_timeout_reaps_grandchild_before_cleanup(self):
        from tools.load_terminal_core import kernel32, SYNCHRONIZE, WAIT_TIMEOUT

        SCRATCH.mkdir(exist_ok=True, parents=True)
        with tempfile.TemporaryDirectory(dir=SCRATCH) as directory:
            work = Path(directory)
            self.assertEqual(work.resolve(), work)
            script = work / "sleep.py"
            script.write_text("""
import subprocess, sys, time
child = "import os,time; f=open('lock','w'); f.write(str(os.getpid())); f.flush(); time.sleep(30)"
subprocess.Popen([sys.executable, '-I', '-B', '-S', '-c', child])
time.sleep(30)
""", encoding="utf-8")
            with self.assertRaises(subprocess.TimeoutExpired):
                run_child(script, [], cwd=work, env=environment(work), timeout=2)
            pid = int((work / "lock").read_text())
            handle = kernel32.OpenProcess(SYNCHRONIZE, False, pid)
            try:
                (work / "lock").unlink()
                if handle:
                    self.assertNotEqual(kernel32.WaitForSingleObject(handle, 0), WAIT_TIMEOUT)
            finally:
                if handle:
                    kernel32.WaitForSingleObject(handle, 35000)  # let a leaked sleeper exit on regression
                    kernel32.CloseHandle(handle)
        self.assertFalse(work.exists())

    def test_reject_drift_on_restart(self):
        for sql, error in [
            ("UPDATE sessions SET archived_at=NULL", "archive"),
            ("UPDATE wait_handles SET turn_ids_json='{}'", "binding"),
            ("UPDATE wait_handles SET result_id='other'", "binding"),
            ("UPDATE wait_inbox_events SET consumed=0", "events"),
            ("UPDATE wait_inbox_events SET request_id='wrong' WHERE id=1", "events"),
            ("INSERT INTO sessions VALUES ('C','done-C',1)", "archive"),
        ]:
            with self.subTest(sql=sql):
                self.db.execute("SAVEPOINT before_change")
                self.db.execute(sql)
                with self.assertRaisesRegex(RuntimeError, error):
                    reconcile(self.rows, self.db, self.db)
                self.db.execute("ROLLBACK TO before_change")
                self.db.execute("RELEASE before_change")
