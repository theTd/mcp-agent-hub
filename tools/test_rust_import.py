"""Check `hub import` with synthetic data written by the old Hub's own storage classes.

python -B -X utf8 tools/test_rust_import.py [--hub PATH] [--rehearsal RESOURCES PACKAGES] [unittest options]
No engine, account or real data. Files go to .local-build/rust-import-<pid>.
--rehearsal also imports what an isolated old Hub wrote. See docs/rust-cutover.md for its interpreter,
its -I -B -S flags and the two paths.
"""
import asyncio
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
import unittest
import zlib
from contextlib import closing, contextmanager
from http.client import HTTPConnection
from pathlib import Path
from queue import Queue
from threading import Thread

ROOT = Path(__file__).resolve().parents[1]
WORK = ROOT / ".local-build" / f"rust-import-{os.getpid()}"
HUB = ROOT / "terminal-core/target/debug/hub.exe"
REHEARSAL = []
LEGACY_COMMIT = "01e4e76"
LEGACY_STORAGE_MODULES = (
    "account_usage", "hub_database", "hub_v2_events", "hub_v2_reads",
    "hub_v2_schema", "hub_v2_store", "parent_waiting", "wait_inbox",
)
sys.path.insert(0, str(ROOT))
from tools.subprocess_no_window import hidden_window_kwargs as _hidden_window_kwargs  # noqa: E402

_LEGACY_DIR = None
hub_v2_events = None
AccountUsageStore = None
HubDatabase = None
WaitInbox = None


def stage_legacy_modules(dest: Path, *, commit: str = LEGACY_COMMIT,
                         modules: tuple[str, ...] = LEGACY_STORAGE_MODULES) -> Path:
    """Extract frozen 1.3.7 storage blobs into `dest`; cleans up partial output on failure."""
    dest = dest.resolve()
    dest.mkdir(parents=True, exist_ok=False)
    try:
        for mod in modules:
            proc = subprocess.run(
                ["git", "cat-file", "blob", f"{commit}:{mod}.py"],
                cwd=ROOT,
                capture_output=True,
                check=False,
                **_hidden_window_kwargs(),
            )
            if proc.returncode != 0:
                err = proc.stderr.decode("utf-8", "replace").strip()
                raise RuntimeError(f"missing git blob {commit}:{mod}.py: {err}")
            (dest / f"{mod}.py").write_bytes(proc.stdout)
    except BaseException:
        shutil.rmtree(dest)
        raise
    return dest


def _load_legacy_modules(base: Path) -> Path:
    global _LEGACY_DIR, hub_v2_events, AccountUsageStore, HubDatabase, WaitInbox
    if _LEGACY_DIR is not None:
        return _LEGACY_DIR
    staged = stage_legacy_modules(base / "legacy-01e4e76")
    sys.path.insert(0, str(staged))
    try:
        import hub_v2_events as _events
        from account_usage import AccountUsageStore as _usage
        from hub_database import HubDatabase as _db
        from wait_inbox import WaitInbox as _wait
    except BaseException:
        if str(staged) in sys.path:
            sys.path.remove(str(staged))
        shutil.rmtree(staged)
        raise
    _LEGACY_DIR = staged
    hub_v2_events = _events
    AccountUsageStore = _usage
    HubDatabase = _db
    WaitInbox = _wait
    return staged


def _unload_legacy_modules() -> None:
    global _LEGACY_DIR, hub_v2_events, AccountUsageStore, HubDatabase, WaitInbox
    staged = _LEGACY_DIR
    if staged is None:
        return
    for mod in LEGACY_STORAGE_MODULES:
        sys.modules.pop(mod, None)
    if str(staged) in sys.path:
        sys.path.remove(str(staged))
    _LEGACY_DIR = None
    hub_v2_events = None
    AccountUsageStore = None
    HubDatabase = None
    WaitInbox = None
    if staged.exists():
        shutil.rmtree(staged)


_OWNED_WORK = False


def setUpModule():
    global _OWNED_WORK
    if not WORK.exists():
        WORK.mkdir(parents=True)
        _OWNED_WORK = True
    _load_legacy_modules(WORK)


def tearDownModule():
    global _OWNED_WORK
    try:
        _unload_legacy_modules()
    finally:
        if _OWNED_WORK and WORK.exists():
            _OWNED_WORK = False
            shutil.rmtree(WORK)

T0 = 1_790_000_000.0
SECRET = "synthetic-secret"
TABLES = """tool_calls intermediate_messages worker_events approval_reviews approval_principles
    routing_reviews hub_v2_objects hub_v2_events hub_v2_command_receipts hub_v2_command_events
    hub_v2_command_audit hub_v2_dispatch_pauses hub_v2_answer_claims""".split()
SCREEN = "第一行\r\n\x1b[31mred\x1b[0m\r\n" * 2000

PROFILES = {
    "profiles": {
        "codex": {"id": "codex", "engine": "codex", "command": "C:/tools/codex.exe", "kind": "tui",
                  "args": ["--search"], "env": {"OPENAI_API_KEY": SECRET + "-env"},
                  "default_model": "gpt-x", "default_thinking_level": "high", "enabled": True,
                  "bypass_approvals": False, "when_to_use": "难题"},
        "kimi-fast": {"command": "kimi", "default_model": "", "args": ["--api-key", SECRET + "-arg"], "enabled": False},
        "old": {"engine": "dsh", "command": "dsh"},
    },
    "deleted_profiles": ["agy"],
    "engine_policies": {"codex": {"enabled": True, "disabled_models": ["m1"], "surprise": 1},
                        "dsh": {"enabled": True}},
    "routing_presets": {
        "version": 1, "revision": 3, "active": "p1", "previous": "p0", "failovers": {},
        "items": [{"id": i, "name": n, "description": "", "version": 1, "instructions": t}
                  for i, n, t in (("p0", "备用", "先用 kimi"), ("p1", "日常", "先用 codex"))],
        "policy": {"projects": {"w:\\synthetic": "p0", "/srv/x": "p0"}, "fallbacks": {"p1": "p0"}, "fallback_minutes": 5},
        "temporary": {"id": "p0", "until": T0}},
    "global_routing_instructions": "先用 codex",
    "subagent_idle_timeout_minutes": 30,
    "approval_reviewer": {"enabled": True, "gate_mode": "layered", "backend": {
        "base_url": "https://review.invalid/v1", "model": "r", "api_key_env": "HUB_REVIEWER_API_KEY",
        "extra_headers": {"X-Static": SECRET + "-header", "X-Ref": {"env": "REVIEW_REF"}}}},
    "concurrency": {"default": 0, "engines": {"codex": 100, "kimi": 2, "dsh": 9},
                    "model_groups": {"codex": {"openai": 3, "free": 0}}, "max_queue": 50},
    "mystery": {"a": 1},
}
ACCOUNTS = {
    "version": 1, "cursors": {"codex": {"index": 4, "last": ""}}, "weights": {"codex": {"a" * 20: 2}},
    "accounts": {"a" * 20: {"engine": "codex", "name": "主号", "enabled": True, "verified": True},
                 "b" * 20: {"engine": "agy", "name": "", "enabled": False, "verified": False, "failed": True}},
    "bindings": {"codex": {"gpt-x": "a" * 20}, "agy": {}}, "pools": {"codex": ["default", "a" * 20], "agy": []},
    "policies": {"codex": {"gpt-y": "weighted_random"}},
}


def session(sid, status="exited", **extra):
    engine = sid.split("-")[0]
    row = dict(session_id=sid, profile_id=engine, profile_name=engine, kind="tui", title="任务 " + sid,
               cwd="W:/synthetic", status=status, created_at=T0, ended_at=T0 + 60, exit_code=0, engine=engine,
               last_task="do " + sid, turn_id="turn-" + sid, completion_reported=True,
               last_turn_outcome="answered", files_changed=["a.py"], step_count=2)
    return row | extra


def snapshot(**extra):
    parent = {"pid": 1, "process": "fake", "hub_session_id": None}
    return json.dumps({"profile_id": "x", "launch_source": "agent", "spawned_by": parent, "command": "x.exe",
                       "args": ["--token", SECRET + "-launch"], "env": {"K": SECRET + "-launch-env"},
                       "mcp_servers": {"m": {"headers": {"Authorization": SECRET + "-mcp"}}}} | extra)


def finish(db, row, n=0, context=None):
    """Archive a session as its exit does."""
    parent, old = row["session_id"] not in ("pwsh-d", "agy-deleted"), row["session_id"] == "pwsh-d"
    archive = dict(archived_at=T0 + 60, end_reason="closed", resumable=1, spawned_at=T0,
                   conversation_ref=json.dumps({"session": "native-" + row["session_id"]}),
                   parent_messages=json.dumps([{"text": "继续"}]), context_window_json='{"used":5}',
                   profile_snapshot=snapshot() if parent else snapshot(launch_source="user", spawned_by=None),
                   scrollback=None if old else zlib.compress(SCREEN.encode()))
    db.upsert_session(row | dict(ended_at=T0 + 60 + n), "plain 文本" if old else "", archive, T0 + 61, context)


def stopped(data):
    for path in data.glob("*.db"):  # what the last closed connection of a clean stop does
        with closing(sqlite3.connect(path)) as conn:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        assert not path.with_name(path.name + "-wal").exists(), "the sample is still open"


def completed(sid, turn, content):
    return dict(type="turn_completed", session_id=sid, turn_id=turn, content=content or "", seq=2)


async def collect(inbox, handle, state="done"):
    """Poll as a parent does and write down what came back."""
    got = await inbox.wait(handle, 1)
    assert got["state"] == state, got
    return [dict(sid=e["session_id"], turn=e["turn_id"], handle=handle, result=got.get("result_id"),
                 content=e["final_response"] or None) for e in got.get("results", [])]


def provider(answers):
    """The settled shape of `_wait_state_snapshot`. A session without an entry crashed in its turn."""
    async def state(ids):
        entries = [dict(session_id=s, turn_id="turn-" + s, final_response=answers.get(s) or "",
                        **({"outcome": "answered"} if answers.get(s) else {"outcome": "error", "error": {"kind": "quota"}}))
                   for s in ids]
        if not set(ids) <= set(answers):
            return {"state": "failed", "error": "one or more sessions failed", "results": entries}
        return {"state": "done", "results": entries, "final_response": entries[0]["final_response"] if len(ids) == 1 else None,
                "result_id": "group:" + ":".join(f"{s}:turn-{s}" for s in ids)}
    return state


async def build(root):
    """A cleanly stopped old Hub, and the receipts its parents wrote down."""
    data = root / "data"
    data.mkdir(parents=True)
    db, inbox = HubDatabase(data / "hub_state.db"), WaitInbox(data / "wait_inbox.db")
    answers = {"codex-a": "done-A 完成", "kimi-b": "done-B", "claude-c": None}
    inbox.set_state_provider(provider(answers))
    handles = {ids: (await inbox.create(ids, {s: "turn-" + s for s in ids}))["wait_handle"]
               for ids in (("codex-a",), ("kimi-b", "claude-c"), ("omp-e",))}
    owner = {sid: handle for ids, handle in handles.items() for sid in ids}
    live = {sid: session(sid, wait_handle=owner[sid], final_response=answers.get(sid)) for sid in owner}
    live["claude-c"] |= dict(status="crashed", exit_code=3, last_turn_outcome="error",
                             last_turn_error={"kind": "quota", "message": "quota"})
    # An older build left the answer of an earlier turn on a session that then crashed.
    live["omp-e"] |= dict(status="crashed", completion_reported=None, final_response="answer of an earlier turn",
                          final_response_source="native", last_turn_outcome=None)
    live["pwsh-d"] = session("pwsh-d", completion_reported=None, last_turn_outcome=None, last_task="")
    live["agy-deleted"] = session("agy-deleted", final_response="gone")
    context = dict(hub_v2_events.dispatch(None, None, None, None, None, True), session_instance="inst-a",
                   turn_id="turn-codex-a", parent_session_id=None)
    db.upsert_session(live["codex-a"] | dict(status="running", final_response=None), timestamp=T0, v2_context=context)

    for n, sid in enumerate(live):
        for step in (1, 2):
            db.add_tool_call(sid, step, "bash", f"echo {step} 中文", "ok", "completed", "native")
        db.add_intermediate_message(sid, 1, "message of " + sid, timestamp=T0 + 1)
        db.insert_worker_event(dict(seq=n * 10 + 1, session_id=sid, timestamp=T0 + 2.5, type="approval_request",
                                    category="ask", content="rm x", status="open", request_id="req-" + sid,
                                    data={"tool": "bash", "input": {"command": "rm x"}}))
    db.save_approval_review(dict(
        review_id="rev-1", session_id="codex-a", turn_id="turn-codex-a", request_id="req-codex-a", subject_hash="h",
        state="decided", decision="approve_once", risk_tags_json='["low"]', created_at=T0, decided_at=T0 + 1,
        executed_state="confirmed", actor="approval_reviewer"))
    db.save_approval_principle(dict(principle_id="pr-1", session_id="codex-a", group_name="g", decision="permit",
                                    subject_kind="shell", subject_family="git", text="只读", group_shared=True,
                                    created_at=T0, scope={"cwd": "W:/synthetic"}))
    db.save_routing_review(dict(
        session_id="codex-a", turn_id="turn-codex-a", agent_type="codex", engine="codex", effective_model="gpt-x",
        effective_thinking_level="high", critic_model="c", prompt_version="1", status="complete", verdict="MATCH",
        created_at=T0, finished_at=T0 + 1, updated_at=T0 + 1))

    ask = dict(type="approval_request", session_id="codex-a", turn_id="turn-codex-a", request_id="req-codex-a",
               content="rm x", seq=1)
    await inbox.publish_event(ask)
    asked = await inbox.wait(owner["codex-a"], 1)
    assert asked["state"] == "ask", asked
    inbox.set_request_check(lambda *_: False)
    for sid, content in answers.items():
        await inbox.publish_event(completed(sid, "turn-" + sid, content))
    await inbox.publish_event(dict(type="crashed", session_id="omp-e", turn_id="turn-omp-e", content="exit 1", seq=3))
    receipts = await collect(inbox, owner["codex-a"]) + await collect(inbox, owner["kimi-b"])
    receipts[0]["request"] = "req-codex-a"
    await collect(inbox, owner["omp-e"], "failed")
    receipts.append(dict(sid="omp-e", turn="turn-omp-e", handle=owner["omp-e"], result=None, content=None))
    await inbox.publish_event(dict(type="hub_shutdown", session_id="", content="stop"), event_key="stop")
    await inbox.close()

    for n, (sid, row) in enumerate(live.items()):
        finish(db, row, n, context if sid == "codex-a" else None)
    db.v2_record_transition("codex-a", "completed", turn_id="turn-codex-a")
    db.delete_session_record("agy-deleted")
    with closing(sqlite3.connect(data / "hub_state.db")) as conn, conn:
        task = conn.execute("SELECT object_id FROM hub_v2_objects WHERE kind='task'").fetchone()[0]
        # The bearer API names a session, a command to the scheduler names a task.
        for n, action, target in ((1, "steer", task), (2, "send_message", "codex-a")):
            conn.execute("INSERT INTO hub_v2_command_receipts VALUES('p',?,'d',?,1,200,'succeeded','{\"v\":2}','t',?,'[]')",
                         (f"c{n}", target, action))
            conn.execute("INSERT INTO hub_v2_command_events VALUES(?,'p',?,?,?,'succeeded','t','{\"v\":2}')",
                         (n, f"c{n}", action, target))
            conn.execute("INSERT INTO hub_v2_command_audit VALUES(?,'d',200)", (n,))
        conn.execute("INSERT INTO hub_v2_dispatch_pauses VALUES('hub','all',1,1,'t','p','drain')")
        conn.execute("INSERT INTO hub_v2_answer_claims VALUES('codex-a','inst-a','req-codex-a','n','p','{}')")
    usage, until = AccountUsageStore(data), time.time() + 86400
    usage.record_cooldown("codex", "a" * 20, until_ts=until)
    usage.record_cooldown("agy", "default", until_ts=until, model="gemini-x-high")
    usage.record_passive_quota_snapshot("codex", "default", primary_used_pct=40, primary_resets_at=until)
    tokens = {"input_tokens": 100, "cached_input_tokens": 20, "output_tokens": 5, "total_tokens": 105}
    assert usage.observe_record("codex", "a" * 20, "gpt-x", "codex-a", {
        "type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": tokens}}})
    with closing(sqlite3.connect(usage.path)) as conn, conn:
        conn.execute("INSERT INTO account_cooldowns VALUES('codex','default',1,'quota','x',1)")
    save(data / "agent_profiles.json", PROFILES)
    save(data / "engine_accounts.json", ACCOUNTS)
    stopped(data)
    save(root / "receipts.json", receipts)


def save(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def hashes(root):
    return {p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in root.rglob("*") if p.is_file()}


def sql(path, statement, *args):
    with closing(sqlite3.connect(path)) as conn, conn:
        # Keep the file the only copy, as after a clean stop.
        conn.execute("PRAGMA journal_mode=DELETE")
        return conn.execute(statement, args).fetchall()


def handle_of(sid):
    return f"session_ids_json LIKE '%{sid}%'"


class ImportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sample = WORK / "sample"
        asyncio.run(build(cls.sample))

    def setUp(self):
        self.dir = WORK / self._testMethodName
        shutil.copytree(self.sample, self.dir)
        self.data, self.new = self.dir / "data", self.dir / "new"

    def command(self, *args):
        return [str(HUB), "import", *map(str, args)]

    def hub(self, *args):
        out = subprocess.run(self.command(*args), capture_output=True, encoding="utf-8", timeout=60,
                             cwd=self.dir, creationflags=subprocess.CREATE_NO_WINDOW)
        self.assertIn(out.returncode, (0, 3), out.stderr)
        self.assertEqual(out.returncode == 0, not out.stderr, out.stderr)
        return json.loads(out.stdout) if out.returncode == 0 else out.stderr

    def sources(self):
        return "--source", self.data, "--receipts", self.dir / "receipts.json", "--data-dir", self.new

    def originals(self):
        receipts = (self.dir / "receipts.json").read_bytes()
        return hashes(self.data) | {"receipts": hashlib.sha256(receipts).hexdigest()}

    def run_import(self):
        """Import, and prove that the originals were not touched."""
        before = self.originals()
        result = self.hub(*self.sources())
        self.assertEqual(before, self.originals())
        return result

    def show(self, *args):
        return self.hub("--show", "--data-dir", self.new, *args)

    def refused(self, *reasons):
        error = self.run_import()
        self.assertIsInstance(error, str, "the import was accepted")
        for reason in reasons:
            self.assertIn(reason, error)
        self.assertNotIn("panicked", error)
        return error

    @contextmanager
    def trial(self, name):
        """One change to the sample, taken back afterwards."""
        before = set(self.data.iterdir())
        good = {p: p.read_bytes() for p in [*before, self.dir / "receipts.json"] if p.is_file()}
        with self.subTest(name):
            try:
                yield
            finally:
                for path in set(self.data.iterdir()) - before:
                    path.unlink()
                for path, content in good.items():
                    path.write_bytes(content)
                if self.new.exists():
                    shutil.rmtree(self.new)

    def refusals(self, *cases):
        for reason, change in cases:
            with self.trial(reason):
                change()
                self.refused(reason)
                self.assertIsInstance(self.show(), str)

    def accepted(self, name, change):
        with self.trial(name):
            change()
            report = self.run_import()
            self.assertIsInstance(report, dict, report)

    def receipts(self, change):
        rows = load(self.dir / "receipts.json")
        change(rows)
        save(self.dir / "receipts.json", rows)

    def old_hub(self, work):
        """Let the sample's old Hub do some more work and stop again."""
        async def run():
            inbox = WaitInbox(self.data / "wait_inbox.db")
            try:
                return await work(HubDatabase(self.data / "hub_state.db"), inbox)
            finally:
                await inbox.close()
        rows = asyncio.run(run())
        stopped(self.data)
        self.receipts(lambda receipts: receipts.extend(rows))

    def test_everything_is_there_once(self):
        state = self.data / "hub_state.db"
        counts = {t: sql(state, f"SELECT count(*) FROM {t}")[0][0] for t in ["sessions", *TABLES]}
        report = self.run_import()
        self.assertEqual(report["state"], "ready", report)
        self.assertEqual({k: v["sha256"] for k, v in report["files"].items()}, self.originals())
        self.assertEqual(report["counts"].pop("deliveries"), {"imported": 4, "without_session": 0})
        self.assertEqual({k: v["imported"] for k, v in report["counts"].items()}, counts)
        self.assertTrue(all(counts.values()), counts)
        loose = {k: v["without_session"] for k, v in report["counts"].items() if v["without_session"]}
        self.assertEqual(loose, {"tool_calls": 2, "intermediate_messages": 1, "worker_events": 1,  # the deleted session
                                 "hub_v2_dispatch_pauses": 1})
        first = hashes(self.new)
        again = self.hub(*self.sources())
        self.assertTrue(again.pop("already_imported"))
        self.assertEqual(again["counts"].pop("deliveries")["imported"], 4)
        self.assertEqual(again, report)
        self.assertEqual(hashes(self.new), first)
        self.assertEqual(set(first), {"legacy.db", "hub.lock"})

    def test_history_matches_the_old_hub(self):
        self.run_import()
        old = HubDatabase(self.data / "hub_state.db")
        shown = self.show()["sessions"]
        self.assertEqual([s["legacy_session_id"] for s in shown], [r["session_id"] for r in old.list_archived()])
        self.assertEqual({s["legacy_session_id"]: s["status"] for s in shown},
                         {"codex-a": "done", "kimi-b": "done", "claude-c": "failed", "omp-e": "failed", "pwsh-d": "done"})
        page = self.show("--offset", 1, "--limit", 2)["sessions"]
        self.assertEqual(page, shown[1:3])
        for summary in shown:
            sid = summary["legacy_session_id"]
            detail, record = self.show("--session", summary["session_id"]), old.get_session_record(sid)
            self.assertEqual(detail | summary, detail)
            self.assertEqual((detail["session_id"], detail["read_only"], detail["archived"], detail["resumable"]),
                             ("legacy_" + sid, True, True, False))
            for name in ("title", "cwd", "final_response", "previous_turn_answer", "files_changed", "end_reason",
                         "context_window", "last_turn_error", "parent_messages", "turn_id", "created_at", "ended_at"):
                self.assertEqual(detail[name] or None, record[name] or None, f"{sid}.{name}")
            self.assertEqual(detail["terminal_text"], "plain 文本" if sid == "pwsh-d" else SCREEN)
            self.assertFalse({"wait_handle", "conversation_ref", "profile_snapshot"} & set(detail))
            self.assertIn("launch.env", detail["withheld"])
            records = detail["records"]
            for name, rows in (("tool_calls", old.get_recent_tool_calls(sid)),
                               ("intermediate_messages", old.get_recent_intermediate_messages(sid))):
                self.assertEqual([{k: r[k] for k in rows[0]} for r in records[name]], rows)
            event, = detail["events"]
            self.assertEqual((event["object_id"], event["kind"], event["at_ms"], event["payload"]["data"]["tool"]),
                             ("legacy_" + sid, "approval_request", int((T0 + 2.5) * 1000), "bash"))
        records = self.show("--session", "legacy_codex-a")["records"]
        self.assertEqual({k: len(v) for k, v in records.items() if k in TABLES and k != "worker_events"},
                         {"tool_calls": 2, "intermediate_messages": 1, "approval_reviews": 1, "approval_principles": 1,
                          "routing_reviews": 1, "hub_v2_objects": 1, "hub_v2_events": len(records["hub_v2_events"]),
                          "hub_v2_command_receipts": 2, "hub_v2_command_events": 2, "hub_v2_command_audit": 2,
                          "hub_v2_dispatch_pauses": 0, "hub_v2_answer_claims": 1})
        self.assertEqual(records["approval_reviews"][0]["risk_tags"], ["low"])
        self.assertEqual(records["hub_v2_events"][-1]["event"]["payload"]["state"], "completed")
        proof, = records["deliveries"]
        self.assertEqual((proof["turn_id"], proof["request_id"], proof["content_sha256"]),
                         ("turn-codex-a", "req-codex-a", hashlib.sha256("done-A 完成".encode()).hexdigest()))
        for sid in ("codex-a", "legacy_agy-deleted", "legacy_"):
            self.assertIn("unknown session", self.show("--session", sid))

    def test_settings(self):
        report = self.run_import()
        settings = self.show()["settings"]
        self.assertEqual(settings["profiles"], {
            "codex": {"engine": "codex", "executable": "C:/tools/codex.exe", "model": "gpt-x", "enabled": True,
                      "bypass_approvals": False},
            "kimi-fast": {"engine": "kimi", "enabled": False, "bypass_approvals": False}})
        self.assertEqual(settings["profile_info"], {
            "codex": {"thinking_level": "high", "when_to_use": "难题"}, "kimi-fast": {}})
        self.assertEqual(settings["concurrency"], {
            "engines": {"codex": 64, "kimi": 2}, "model_groups": {"codex": {"openai": 3}},
            "max_queue": 50, "queue_timeout_sec": 0})
        self.assertEqual(settings["engine_policies"], {"codex": {"enabled": True, "disabled_models": ["m1"]}})
        presets = PROFILES["routing_presets"]
        self.assertEqual(settings["routing"], {k: presets[k] for k in ("revision", "active", "previous", "items")} | {
            "policy": presets["policy"] | {"projects": {"w:\\synthetic": "p0"}}})
        self.assertEqual((settings["v"], settings["idle_timeout_minutes"], settings["deleted_profiles"]), (1, 30, ["agy"]))
        reviewer = settings["approval"]["review"]
        self.assertEqual(reviewer["backend"]["extra_headers"], {"X-Ref": {"env": "REVIEW_REF"}})
        self.assertEqual((reviewer["enabled"], reviewer["gate_mode"]), (True, "layered"))
        accounts = {k: ACCOUNTS[k] for k in ("version", "accounts", "bindings", "pools", "policies", "weights")}
        accounts["accounts"] = {k: {n: v for n, v in row.items() if n != "failed"}
                                for k, row in accounts["accounts"].items()}
        self.assertEqual(settings["accounts"], accounts)
        usage = settings["usage"]
        self.assertEqual([(c["engine"], c["account"], c["model"]) for c in usage["cooldowns"]],
                         [("codex", "a" * 20, None), ("agy", "default", "gemini-x")])
        self.assertTrue(all(c["until_ms"] > time.time() * 1000 for c in usage["cooldowns"]))
        limit, = usage["rate_limits"]
        self.assertEqual((limit["engine"], limit["account"], limit["primary_used_pct"]), ("codex", "default", 40))
        total, = usage["totals"]
        self.assertEqual([total[k] for k in ("engine", "account", "model", "input_tokens", "cache_read_tokens",
                                             "output_tokens", "total_tokens")], ["codex", "a" * 20, "gpt-x", 100, 20, 5, 105])
        skipped = [entry["path"] for entry in report["not_applied"]]
        self.assertEqual(sorted(skipped), sorted([
            "profiles.codex.kind", "profiles.codex.env.OPENAI_API_KEY", "profiles.kimi-fast.command",
            "profiles.kimi-fast.args", "profiles.codex.args", "profiles.old",
            "concurrency.engines.dsh", "engine_policies.dsh",
            "engine_policies.codex.surprise", "global_routing_instructions", "routing_presets.temporary",
            "routing_presets.policy.projects./srv/x", "approval_reviewer.backend.extra_headers.X-Static",
            "approval_reviewer.backend.api_key", "accounts.cursors", f"accounts.{'a' * 20}.login",
            f"accounts.{'b' * 20}.login", f"accounts.{'b' * 20}.failed", "mystery", "account_usage.db",
            "account_usage.db.expired", "account_usage.db.session_usage_watermarks", "wait_inbox.db", "pause.hub.all",
            "approval_principles.pr-1"]))
        self.assertTrue(all(entry["reason"] for entry in report["not_applied"]))

    def odd_settings(self):
        """Values the old Hub ignored or repaired, and the new one would not accept."""
        odd = json.loads(json.dumps(PROFILES))
        odd["profiles"]["codex"] |= {"default_model": ["x"], "default_thinking_level": "Very High", "name": "n" * 5000,
                                     "disabled_models": [1], "command": 7, "env": SECRET, "enabled": "yes"}
        odd["profiles"]["broken"] = SECRET
        odd["engine_policies"]["codex"] = {"enabled": 1, "disabled_models": "m1", "model_notes": {"m": "n"}}
        odd["approval_reviewer"] |= {"review_timeout_sec": 9999}
        odd["routing_critic"] = {
            "enabled": False, "base_url": "https://critic.invalid#" + SECRET, "model": "m", "api_key": SECRET,
            "api_key_env": "sk-" + SECRET, "extra_headers": {"X-A": {"env": "OK", "raw": SECRET}, "X-B": SECRET, "X-C": {"env": "B C"}}}
        odd["concurrency"] = {"default": "6", "engines": {"codex": -1}, "max_queue": 99999, "queue_timeout_sec": 10**9}
        odd["subagent_idle_timeout_minutes"] = -5
        save(self.data / "agent_profiles.json", odd)

    def test_odd_settings_are_listed_and_not_applied(self):
        self.odd_settings()
        report = self.run_import()
        self.assertIsInstance(report, dict, report)
        settings = self.show()["settings"]
        self.assertEqual(settings["profiles"]["codex"], {"engine": "codex", "enabled": True, "bypass_approvals": False})
        self.assertEqual(settings["profile_info"]["codex"], {"when_to_use": "难题"})
        self.assertEqual(settings["engine_policies"], {"codex": {"model_notes": {"m": "n"}}})
        self.assertEqual(settings["approval"]["review"], {})  # the old Hub switched reviews off too
        self.assertEqual(settings["routing_critic"], {"enabled": False, "model": "m", "extra_headers": {}})
        self.assertEqual((settings["concurrency"]["max_queue"], settings["concurrency"]["queue_timeout_sec"]), (1000, 86400))
        self.assertIsNone(settings["idle_timeout_minutes"])
        skipped = [entry["path"] for entry in report["not_applied"]]
        self.assertEqual(len(skipped), len(set(skipped)), skipped)
        codex = [f"profiles.codex.{n}" for n in ("default_model", "default_thinking_level", "name", "disabled_models",
                                                 "command", "env", "enabled")]
        critic = [f"routing_critic.{n}" for n in ("base_url", "api_key", "api_key_env", "extra_headers.X-A",
                                                  "extra_headers.X-B", "extra_headers.X-C")]
        self.assertLessEqual({*codex, *critic, "profiles.broken", "engine_policies.codex.enabled", "approval_reviewer",
                              "engine_policies.codex.disabled_models", "concurrency.default", "concurrency.engines.codex",
                              "subagent_idle_timeout_minutes"}, set(skipped))
        self.assertNotIn(SECRET.encode(), (self.new / "legacy.db").read_bytes())
        odd = load(self.data / "agent_profiles.json")
        shutil.rmtree(self.new)
        for headers in (SECRET, [SECRET]):
            with self.trial(f"headers as {type(headers).__name__}"):
                odd["routing_critic"]["extra_headers"] = headers
                save(self.data / "agent_profiles.json", odd)
                self.assertIn("routing_critic.extra_headers", [e["path"] for e in self.run_import()["not_applied"]])
                self.assertNotIn(SECRET.encode(), (self.new / "legacy.db").read_bytes())

    def test_no_secret_or_handle_is_stored(self):
        self.run_import()
        stored = (self.new / "legacy.db").read_bytes()
        key, = sql(self.data / "hub_state.db", "SELECT secret FROM hub_v2_source")[0]
        for value in [SECRET.encode(), key, b"native-", *(r["handle"].encode() for r in load(self.dir / "receipts.json"))]:
            self.assertNotIn(value, stored)

    def test_unfinished_work_is_refused_with_every_reason(self):
        state, inbox = self.data / "hub_state.db", self.data / "wait_inbox.db"
        with self.trial("all at once"):
            sql(state, "UPDATE sessions SET status='running' WHERE session_id='codex-a'")
            sql(state, "UPDATE approval_reviews SET state='reviewing'")
            save(self.data / "resume_on_start.json", {"sessions": {"codex-a": {}}})
            self.refused("nothing was imported, 3 problems", "codex-a: session is not archived",
                         "codex-a: approval review is unfinished", "resume_on_start.json: a restart")
            self.assertIn("not verified", self.show())
            # The same directory works once the old Hub has really finished.
            shutil.rmtree(self.data)
            shutil.copytree(self.sample / "data", self.data)
            self.assertEqual(self.run_import()["state"], "ready")
            self.assertEqual(len(self.show()["sessions"]), 5)
        archived = "codex-a: session is not archived"
        command = "codex-a: command has no confirmed outcome"
        self.refusals(
            *((archived, lambda s=s: sql(state, f"UPDATE sessions SET {s} WHERE session_id='codex-a'")) for s in (
                "status='idle'", "status='queued'", "status='completed'", "archived_at=NULL", "archived_at=0", "archived_at=''")),
            *((command, lambda s=s: sql(state, "UPDATE hub_v2_command_receipts SET state=? WHERE command_id='c2'", s))
              for s in ("accepted", "accepted_async", "unknown_outcome")),
            ("claude-c: command has no confirmed outcome", lambda: sql(
                state, "INSERT INTO hub_v2_command_pending VALUES('p','c9','claude-c','i','t','steer','e')")),
            ("kimi-b: task is unfinished", lambda: sql(
                state, "INSERT INTO hub_v2_objects VALUES('t2',90,'kimi-b','task','needs_owner','t2')")),
            ("kimi-b: approval or question is still open", lambda: sql(
                state, "INSERT INTO hub_v2_objects VALUES('r2',91,'kimi-b','request','open','t2')")),
            ("codex-a: approval key was sent", lambda: sql(
                state, "UPDATE approval_reviews SET state='approved',executed_state='sent'")),
            ("codex-a: routing review is unfinished", lambda: sql(
                state, "UPDATE routing_reviews SET status='pending',verdict=NULL,reason_code=NULL,finished_at=NULL")),
            ("codex-a: the parent never collected this approval_request", lambda: sql(
                inbox, "UPDATE wait_inbox_events SET consumed=0 WHERE event_type='approval_request'")),
            ("omp-e: the parent still has a question to answer", lambda: sql(
                inbox, f"UPDATE wait_handles SET state='ask' WHERE {handle_of('omp-e')}")))
        self.accepted("the answer of a parent", lambda: sql(
            state, "UPDATE approval_reviews SET state='answered',actor='parent',executed_state='sent'"))
        end = "UPDATE hub_v2_command_receipts SET action='terminate_session',state='unknown_outcome'{} WHERE command_id='c2'"
        self.accepted("the end of an archived session", lambda: sql(state, end.format("")))
        self.refusals(("ghost: command has no confirmed outcome", lambda: sql(state, end.format(",target_id='ghost'"))))
        request, taken, result = (self.data / f"resume_on_start{part}.json" for part in ("", ".taken", ".result"))
        self.refusals(
            ("resume_on_start.json: a restart", lambda: save(request, {"completed": True})),
            ("resume_on_start.taken.json: a restart", lambda: save(taken, {"restart_id": "r1"})),
            ("resume_on_start.taken.json: a restart", lambda: (
                save(taken, {"restart_id": "r1"}), save(result, {"restart_id": "r0", "completed": True}))),
            ("resume_on_start.result.json: a restart", lambda: (
                save(taken, {"restart_id": "r1"}), save(result, {"restart_id": "r1", "completed": False}))))
        self.accepted("answered by its flag", lambda: save(taken, {"restart_id": "r1", "completed": True}))
        self.accepted("answered by its result", lambda: (
            save(taken, {"restart_id": "r1"}), save(result, {"restart_id": "r1", "completed": True})))

    def test_unproven_delivery_is_refused(self):
        state, inbox = self.data / "hub_state.db", self.data / "wait_inbox.db"
        codex, claude, omp = 0, 2, 3
        self.refusals(
            ("codex-a: no receipt proves", lambda: self.receipts(lambda r: r.pop(codex))),
            ("another answer", lambda: self.receipts(lambda r: r[codex].update(content="done-A"))),
            ("another answer", lambda: self.receipts(lambda r: r[claude].update(content="made up"))),
            ("another answer", lambda: self.receipts(lambda r: r[omp].update(content="answer of an earlier turn"))),
            ("does not know", lambda: self.receipts(lambda r: r[codex].update(turn="turn-0"))),
            ("does not know", lambda: self.receipts(lambda r: r.append(dict(r[codex], sid="ghost")))),
            ("does not know", lambda: self.receipts(lambda r: r[codex].update(handle="wh_other"))),
            ("repeated", lambda: self.receipts(lambda r: r.append(r[codex]))),
            ("another result id", lambda: self.receipts(lambda r: r[claude].update(result="result:x"))),
            ("another result id", lambda: self.receipts(lambda r: r[claude].update(result=None))),
            ("receipt 0: expected an object", lambda: save(self.dir / "receipts.json", [1])))

        # What the parent never fetched, although its receipts look complete.
        def event(sid, kind, content=None, **payload):
            body = dict(type=kind, session_id=sid, content=content, **payload)
            sql(inbox, f"INSERT INTO wait_inbox_events(handle,event_key,event_type,payload_json,created_at) "
                       f"SELECT handle,?,?,?,1 FROM wait_handles WHERE {handle_of(sid)}", kind, kind, json.dumps(body))

        def uncollected():
            sql(inbox, f"UPDATE wait_handles SET state='waiting',result_json=NULL,result_id=NULL WHERE {handle_of('claude-c')}")
            sql(inbox, "UPDATE wait_inbox_events SET consumed=0 WHERE result_id LIKE '%claude-c%'")

        self.refusals(
            ("omp-e: the parent never collected this restart_resume_failed", lambda: event("omp-e", "restart_resume_failed")),
            ("omp-e: the parent never collected this crashed", lambda: sql(
                inbox, "UPDATE wait_inbox_events SET consumed=0 WHERE event_type='crashed'")),
            ("claude-c: the parent never collected this turn_completed", uncollected),
            ("codex-a: the parent never collected this delivery_failed", lambda: event("codex-a", "delivery_failed")),
            ("damaged event", lambda: sql(inbox, "UPDATE wait_inbox_events SET payload_json='{' WHERE event_type='crashed'")))
        self.accepted("the exit after a collected answer", lambda: event("codex-a", "exited", turn_id="turn-codex-a"))

        # A binding that does not say which turn was delivered.
        def turns(value):
            return lambda: sql(inbox, f"UPDATE wait_handles SET turn_ids_json=? WHERE {handle_of('omp-e')}", value)

        def forgotten(result):
            sql(state, "DELETE FROM sessions WHERE session_id='omp-e'")
            sql(inbox, "DELETE FROM wait_inbox_events WHERE event_type='crashed'")
            sql(inbox, f"UPDATE wait_handles SET result_json=? WHERE {handle_of('omp-e')}", result)

        self.refusals(
            *(("damaged binding", turns(v)) for v in ("{", "[]", "123", '{"omp-e":123}', '{"omp-e":null}')),
            ("damaged binding", lambda: sql(inbox, f"UPDATE wait_handles SET result_json='{{' WHERE {handle_of('omp-e')}")),
            ("omp-e: damaged launch record", lambda: sql(
                state, "UPDATE sessions SET profile_snapshot='{' WHERE session_id='omp-e'")),
            ("omp-e: no receipt proves", turns('{"omp-e":"turn-0"}')),
            ("codex-a: no receipt proves", lambda: sql(
                state, "UPDATE sessions SET turn_id='turn-2',final_response='new',previous_turn_id='turn-codex-a',"
                       "previous_turn_answer='done-A 完成' WHERE session_id='codex-a'")),
            ("omp-e: the old Hub no longer has the answer", lambda: forgotten(None)))
        self.accepted("an old handle without a binding", turns("{}"))
        self.accepted("an empty binding", turns('{"omp-e":""}'))
        self.accepted("a deleted session", lambda: forgotten('{"session_id":"omp-e","final_response":""}'))

        # The session names its handle even if the inbox lost it, so the receipt is still needed.
        sql(inbox, f"DELETE FROM wait_handles WHERE {handle_of('omp-e')}")
        sql(inbox, "DELETE FROM wait_inbox_events WHERE event_type='crashed'")
        self.accepted("a lost handle", lambda: None)
        self.refusals(("omp-e: no receipt proves", lambda: self.receipts(lambda r: r.pop(omp))))
        # The same goes for a session whose parent never asked for a handle.
        sql(state, "UPDATE sessions SET wait_handle='' WHERE session_id='omp-e'")
        self.refusals(("omp-e: no receipt proves", lambda: self.receipts(lambda r: r.pop(omp))))
        self.accepted("no handle at all", lambda: self.receipts(lambda r: r[omp].pop("handle")))

    def test_every_turn_of_a_handle_needs_its_receipt(self):
        answers = {"kimi-late": "done late"}

        async def work(db, inbox):
            inbox.set_state_provider(provider(answers))
            receipts, turns = [], {"turn-1": "answer 1", "turn-2": None, "turn-3": "answer 3", "turn-codex-t": "answer 4"}
            single = (await inbox.create(["codex-t"], {"codex-t": "turn-1"}))["wait_handle"]
            for turn, content in turns.items():
                if turn != "turn-1":
                    await inbox.update_turn(single, "codex-t", turn)
                await inbox.publish_event(completed("codex-t", turn, content))
                receipts += await collect(inbox, single)
            finish(db, session("codex-t", wait_handle=single, final_response="answer 4", previous_turn_id="turn-3",
                               previous_turn_answer="answer 3"))
            # The first of two ends this handle. The other one is collected with its own.
            both = (await inbox.create(["omp-x", "omp-y"], {"omp-x": "turn-omp-x", "omp-y": "turn-omp-y"}, mode="any_settled"))["wait_handle"]
            await inbox.publish_event(completed("omp-x", "turn-omp-x", "done X"))
            receipts += await collect(inbox, both)
            own = (await inbox.create(["omp-y"], {"omp-y": "turn-omp-y"}))["wait_handle"]
            await inbox.publish_event(completed("omp-y", "turn-omp-y", "done Y"))
            receipts += await collect(inbox, own)
            # This one had ended before its parent asked: the answer is computed and never stored.
            late = (await inbox.create(["kimi-late"], {"kimi-late": "turn-kimi-late"}))["wait_handle"]
            receipts += await collect(inbox, late)
            finish(db, session("omp-x", wait_handle=both, final_response="done X"))
            finish(db, session("omp-y", wait_handle=own, final_response="done Y"))
            finish(db, session("kimi-late", wait_handle=late, final_response="done late"))
            return receipts

        self.old_hub(work)
        first = len(load(self.dir / "receipts.json")) - 7
        with self.trial("all turns"):
            report = self.run_import()
            self.assertIsInstance(report, dict, report)
            self.assertEqual(report["counts"]["deliveries"]["imported"], 11)
            proofs = self.show("--session", "legacy_codex-t")["records"]["deliveries"]
            self.assertEqual({p["turn_id"] for p in proofs}, {"turn-1", "turn-2", "turn-3", "turn-codex-t"})
        self.refusals(
            *((f"{sid}: no receipt proves that the parent got the answer of {turn}", lambda n=n: self.receipts(lambda r: r.pop(first + n)))
              for n, (sid, turn) in enumerate([("codex-t", "turn-1"), ("codex-t", "turn-2"), ("codex-t", "turn-3"),
                                               ("codex-t", "turn-codex-t"), ("omp-x", "turn-omp-x"), ("omp-y", "turn-omp-y"),
                                               ("kimi-late", "turn-kimi-late")])),
            ("codex-t: the receipt has another answer", lambda: self.receipts(lambda r: r[first].update(content="answer 4"))),
            ("codex-t: the receipt has another answer", lambda: self.receipts(lambda r: r[first + 1].update(content="answer 1"))),
            ("codex-t: the receipt has another result id",
             lambda: self.receipts(lambda r: r[first].update(result="result:codex-t:turn-2"))),
            ("kimi-late: the receipt has another result id",
             lambda: self.receipts(lambda r: r[first + 6].update(result="group:kimi-late:turn-0"))))

    def test_damaged_input_is_refused(self):
        state, good = self.data / "hub_state.db", (self.data / "hub_state.db").read_bytes()

        def scramble():
            raw = bytearray(good)
            for page in range(4096, len(raw), 4096):
                raw[page:page + 64] = b"\xa5" * 64
            state.write_bytes(raw)

        def edit(name, change):
            def apply():
                value = load(self.data / name)
                change(value)
                save(self.data / name, value)
            return apply

        profiles, wal, usage = (self.data / n for n in ("agent_profiles.json", "hub_state.db-wal", "account_usage.db"))
        presets, accounts = "agent_profiles.json: routing_presets", "engine_accounts.json is damaged"
        self.refusals(
            ("hub_state.db", scramble),
            ("hub_state.db", lambda: state.write_bytes(good[:len(good) // 2])),
            ("hub_state.db", lambda: state.write_bytes(b"")),
            ("wait_inbox.db", (self.data / "wait_inbox.db").unlink),
            ("account_usage.db", lambda: usage.write_bytes(b"x" * 5000)),
            ("unsaved changes", lambda: wal.write_bytes(b"x")),
            ("unknown table future", lambda: sql(state, "CREATE TABLE future(a)")),
            ("not a database of the old Hub", lambda: sql(state, "PRAGMA user_version=7")),
            ("codex-a: damaged terminal history", lambda: sql(
                state, "UPDATE sessions SET scrollback=x'789c0102' WHERE session_id='codex-a'")),
            ("agent_profiles.json: invalid JSON", lambda: profiles.write_text('{"profiles":', encoding="utf-8")),
            ("agent_profiles.json: invalid JSON", lambda: profiles.write_text('{"a":1,"a":2}', encoding="utf-8")),
            ("agent_profiles.json", profiles.unlink),
            ("agent_profiles.json: profiles", edit("agent_profiles.json", lambda v: v.update(profiles=[]))),
            (presets, edit("agent_profiles.json", lambda v: v.update(routing_presets=[]))),
            (presets, edit("agent_profiles.json", lambda v: v["routing_presets"].update(items={"p1": {}}))),
            (presets, edit("agent_profiles.json", lambda v: v["routing_presets"].update(active="p9"))),
            (accounts, edit("engine_accounts.json", lambda v: v.update(version=2))),
            (accounts, edit("engine_accounts.json", lambda v: v.update(accounts=[]))),
            (accounts, edit("engine_accounts.json", lambda v: v["bindings"]["codex"].update({"gpt-x": "c" * 20}))),
            ("receipts: expected a list", lambda: save(self.dir / "receipts.json", {})))
        self.assertEqual(self.run_import()["state"], "ready")

    def test_killed_import_is_never_served(self):
        with closing(sqlite3.connect(self.data / "hub_state.db")) as conn, conn:
            conn.execute("PRAGMA journal_mode=DELETE")
            conn.executemany("INSERT INTO worker_events(session_id,timestamp,type,content) VALUES('codex-a',1,'x',?)",
                             ((f"{n} " + "x" * 400,) for n in range(60_000)))
        before = hashes(self.data)
        journal, db = self.new / "legacy.db-journal", self.new / "legacy.db"
        with subprocess.Popen(self.command(*self.sources()), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                              creationflags=subprocess.CREATE_NO_WINDOW) as child:
            limit = time.monotonic() + 30
            while not (db.exists() and db.stat().st_size > 5_000_000 and journal.exists() and journal.stat().st_size):
                self.assertIsNone(child.poll(), "the import ended before it could be killed")
                self.assertLess(time.monotonic(), limit)
                time.sleep(0.005)
            child.kill()
        self.assertGreater(journal.stat().st_size, 0)
        self.assertIsInstance(self.show(), str)
        self.assertEqual(hashes(self.data), before)
        report = self.run_import()
        self.assertEqual(report["counts"]["worker_events"]["imported"], 60_006)
        self.assertEqual(len(self.show("--session", "legacy_codex-a")["events"]), 60_001)

    def test_directories_and_locks(self):
        import msvcrt
        self.new.mkdir()
        self.assertIn("no import", self.show())
        with open(self.new / "hub.lock", "w+b") as lock:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            self.assertIn("data_in_use", self.run_import())
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
        with closing(sqlite3.connect(self.data / "hub_state.db")) as conn:  # the old Hub still runs
            conn.execute("SELECT count(*) FROM sessions").fetchone()
            self.assertIn("is the old Hub stopped?", self.hub(*self.sources()))
        for new in (self.data, self.data / "new", self.dir):
            error = self.hub(*self.sources()[:-1], new)
            self.assertIn("must not contain each other", error)
        inside = self.new / "receipts.json"
        shutil.copy(self.dir / "receipts.json", inside)
        self.assertIn("--receipts", self.hub("--source", self.data, "--receipts", inside, "--data-dir", self.new))
        inside.unlink()
        self.assertEqual(self.run_import()["state"], "ready")
        (self.new / "runtime.db").touch()  # served since then
        first = hashes(self.new)
        self.assertTrue(self.run_import()["already_imported"])
        sql(self.data / "hub_state.db", "UPDATE sessions SET title='other'")
        self.assertIn("import of different files", self.run_import())
        self.assertEqual(hashes(self.new), first)
        self.assertEqual(len(self.show()["sessions"]), 5)

    @contextmanager
    def service(self, code=0):
        """The new Hub on `self.new`, with a trusted file that knows two of the old profiles."""
        home = self.dir / "home"
        home.mkdir(exist_ok=True)
        profile = {"executable": sys.executable, "cwd": str(home), "home": str(home), "model": "from-file"}
        save(self.dir / "hub.json", {
            "v": 1, "actor": "desktop", "token": "owner-" + "0" * 16, "clients": [{"actor": "other", "token": "other-" + "0" * 16}],
            "profiles": {"codex": {"engine": "codex", **profile}, "omp": {"engine": "omp", **profile}}})
        env = {k: os.environ[k] for k in ("SystemRoot", "ProgramFiles")} | dict.fromkeys(("TEMP", "TMP", "USERPROFILE"), str(home))
        command = [HUB, "serve", "--listen", "127.0.0.1:0", "--profile", self.dir / "hub.json", "--data-dir", self.new,
                   "--shutdown-on-stdin-close"]
        with subprocess.Popen(command, env=env, cwd=home, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              creationflags=subprocess.CREATE_NO_WINDOW) as child:
            try:
                ready = Queue()
                Thread(target=lambda: ready.put(child.stdout.readline()), daemon=True).start()
                line = ready.get(timeout=20)
                self.port = int(json.loads(line)["base_url"].rsplit(":", 1)[1]) if line else None
                yield child
            finally:
                child.stdin.close()
                try:
                    self.assertEqual(child.wait(timeout=20), code)
                finally:
                    child.kill()

    def http(self, path, body=None, actor="owner", expected=200):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=20)
        with closing(conn):
            conn.request("POST" if body else "GET", path, json.dumps(body) if body else None,
                         {"Authorization": f"Bearer {actor}-" + "0" * 16, "Content-Type": "application/json"})
            reply = conn.getresponse()
            text = reply.read()
            self.assertEqual(reply.status, expected, text)
            return json.loads(text)

    def test_service_shows_the_history_and_uses_the_settings(self):
        self.assertIsInstance(self.run_import(), dict)
        shown, detail = self.show(), self.show("--session", "legacy_codex-a")
        first = hashes(self.new)["legacy.db"]
        for start in range(2):
            with self.service():
                sessions = self.http("/api/sessions")
                self.assertEqual((sessions["sessions"], sessions["total"]), (shown["sessions"], 5))
                self.assertEqual(self.http("/api/sessions?limit=2&offset=1")["sessions"], shown["sessions"][1:3])
                self.assertEqual(self.http("/api/archive/legacy_codex-a"), detail)
                feed = self.http("/api/sessions/legacy_codex-a/feed")
                self.assertEqual((feed["archived"], feed["read_only"], feed["pending_request"]), (True, True, None))
                kinds = [e["kind"] for e in feed["entries"]]
                self.assertEqual(kinds, ["task", "assistant", "interaction", "tool", "tool", "final"])
                tools = [e["tool"]["input"] for e in feed["entries"] if e["kind"] == "tool"]
                self.assertEqual(tools, ["echo 1 中文", "echo 2 中文"])
                asst = [e["text"] for e in feed["entries"] if e["kind"] == "assistant"]
                self.assertEqual(asst, ["message of codex-a"])
                ask = next(e for e in feed["entries"] if e["kind"] == "interaction")
                self.assertEqual((ask["id"], ask["pending"], ask["resolution_state"], ask["approved"]),
                                 ("req-codex-a", False, "resolved", True))
                self.assertEqual(self.http(f"/api/sessions/legacy_codex-a/feed?since={feed['version']}")["unchanged"], True)
                self.http("/api/sessions/legacy_codex-a/feed", actor="other", expected=404)
                self.assertEqual(self.http("/api/sessions", actor="other")["sessions"], [])
                self.http("/api/archive/legacy_codex-a", actor="other", expected=404)
                for n, (action, payload) in enumerate({
                        "send_to_subagent": {"text": "go"}, "resume_subagent": {"text": "go"}, "terminate_subagent": {},
                        "respond_to_subagent": {"decision": "approve"}}.items()):
                    target = {"session_id": "legacy_codex-a"} | ({"request_id": "req-codex-a"} if "respond" in action else {})
                    self.http("/api/commands", {"v": 1, "command_id": f"c{start}{n}", "action": action, "target": target,
                                                "payload": payload}, expected=404)
                self.http("/api/sessions/legacy_codex-a/screen", expected=404)
                self.http("/api/wait/" + load(self.dir / "receipts.json")[0]["handle"], expected=404)
                settings = self.http("/api/settings")["settings"]
                codex = settings["profiles"]["codex"]
                self.assertEqual((codex["model"], codex["thinking_level"], codex["when_to_use"]), ("gpt-x", "high", "难题"))
                self.assertEqual(set(settings["profiles"]), {"codex", "omp"})  # an import never adds one
                self.assertEqual((settings["concurrency"]["max_queue"], settings["concurrency"]["engines"]), (50, {"codex": 64, "kimi": 2}))
                self.assertEqual(settings["engines"]["codex"]["disabled_models"], ["m1"])
                self.assertEqual((settings["routing"]["active"], settings["routing"]["policy"]["projects"]),
                                 ("p1", {"w:\\synthetic": "p0"}))
                self.assertEqual(settings["accounts"]["accounts"]["a" * 20]["state"], "home_undeclared")
                self.assertEqual((settings["idle_timeout_minutes"], settings["approval"]["review"]["gate_mode"]), (30, "layered"))
            self.assertEqual(hashes(self.new)["legacy.db"], first)
        self.assertTrue(self.run_import()["already_imported"])

    def test_service_starts_with_odd_settings(self):
        self.odd_settings()
        self.assertIsInstance(self.run_import(), dict)
        with self.service():
            settings = self.http("/api/settings")["settings"]
            self.assertEqual((settings["profiles"]["codex"]["model"], settings["concurrency"]["max_queue"]), ("from-file", 1000))

    def test_service_refuses_an_unverified_import(self):
        self.receipts(lambda r: r.pop())
        self.refused("omp-e: no receipt proves")
        with self.service(code=3) as child:
            self.assertIsNone(self.port)
            self.assertIn(b"import_incomplete", child.stderr.read())
        self.assertEqual(set(hashes(self.new)), {"legacy.db", "hub.lock"})

    def test_directory_of_a_running_hub_is_left_alone(self):
        with self.service():
            self.assertEqual(self.http("/api/sessions")["sessions"], [])
        before = hashes(self.new)
        self.assertIn("runtime.db", before)
        self.assertIn("use a new directory", self.run_import())
        self.assertEqual(hashes(self.new), before)
        self.assertIn("no import", self.show())
        with self.service():
            self.assertEqual(self.http("/api/sessions")["sessions"], [])
        other = self.dir / "other"
        other.mkdir()
        (other / "notes.txt").write_text("mine", encoding="utf-8")
        self.assertIn("use a new directory", self.hub(*self.sources()[:-1], other))
        self.assertEqual(set(hashes(other)), {"notes.txt"})

    def test_legacy_staging_cleans_on_missing_blob_and_surfaces_cleanup_errors(self):
        missing_dir = self.dir / "missing-blob-stage"
        with self.assertRaisesRegex(RuntimeError, "missing git blob"):
            stage_legacy_modules(missing_dir, modules=("hub_database", "definitely_missing_blob_xyz"))
        self.assertFalse(missing_dir.exists())
        self.assertIsNotNone(_LEGACY_DIR)
        self.assertEqual(_LEGACY_DIR.parent, WORK.resolve())

    def test_data_of_a_real_old_hub(self):
        if not REHEARSAL:
            self.skipTest("needs --rehearsal")
        from tools.legacy_rehearsal import fixture
        # The fixture itself checks its data afterwards and starts the old Hub on it again.
        with fixture(*REHEARSAL) as work:
            shutil.rmtree(self.data)
            shutil.copytree(work / "data", self.data)
            shutil.copy(work / "parent.json", self.dir / "receipts.json")
            rows = load(self.dir / "receipts.json")
            self.refusals((f"{rows[0]['sid']}: no receipt proves", lambda: self.receipts(lambda r: r.pop(0))))
            report = self.run_import()
            self.assertIsInstance(report, dict, report)
            self.assertEqual((report["counts"]["sessions"]["imported"], len(rows)), (2, 2))
            with self.service():
                self.assertEqual({s["legacy_session_id"] for s in self.http("/api/sessions")["sessions"]}, {r["sid"] for r in rows})
                for row in rows:
                    detail = self.http("/api/archive/legacy_" + row["sid"])
                    self.assertEqual((detail["final_response"], detail["turn_id"]), (row["content"], row["turn"]))
                    self.assertEqual(len(detail["records"]["deliveries"]), 1)
                    self.assertTrue(detail["events"])


def option(name, count):
    if name not in sys.argv:
        return []
    at = sys.argv.index(name)
    values = [Path(v).resolve() for v in sys.argv[at + 1:at + 1 + count]]
    del sys.argv[at:at + 1 + count]
    return values


if __name__ == "__main__":
    HUB, = option("--hub", 1) or [HUB]
    REHEARSAL = option("--rehearsal", 2)
    WORK.mkdir(parents=True)
    os.environ.update(TEMP=str(WORK), TMP=str(WORK))
    try:
        _load_legacy_modules(WORK)
        unittest.main()
    finally:
        try:
            _unload_legacy_modules()
        finally:
            shutil.rmtree(WORK)
