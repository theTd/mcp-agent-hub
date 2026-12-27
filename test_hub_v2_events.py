"""No real terminal, profile directory, production database or listener."""

import asyncio
import hashlib
import importlib.util
import json
import os
import sqlite3
from contextlib import closing, nullcontext
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

import hub_v2_events as native
import hub_v2_commands as commands
import hub_v2_store
from hub_v2_schema import API_VERSION, digest
from hub_database import HubDatabase

ROOT = Path(__file__).resolve().parent
API = "/api/v2/"


def memory_backend(conn):
    """Exercise the real schema and writer on one in-memory connection, without a file WAL."""
    conn.row_factory = sqlite3.Row
    db = HubDatabase.__new__(HubDatabase)
    db._conn = lambda: nullcontext(conn)
    db._create_schema()
    return db


def assert_command_admitted(conn, hub, session, turn, action, payload):
    sid = session.session_id
    event = hub_v2_store.task_for(conn, sid)
    grant = dict(actor="parent", allowed_targets=[sid], allowed_scopes=["fixture"], allowed_actions=[action])
    cmd = dict(command_id="check-" + action, actor=grant["actor"], target_id=sid,
               expected_revision=event["revision"], expected_turn=turn, session_instance=session.session_instance,
               action=action, payload=payload, payload_digest=digest(payload),
               expires_at=commands.stamp(commands.now() + timedelta(minutes=1)))
    result = commands.begin(conn, cmd, grant, commands.live_state(hub, sid))
    assert result[0] is None, result


def test_v2_reader_cannot_write_even_without_pragma(tmp_path):
    db = HubDatabase(tmp_path / "hub #1.db")
    from hub_v2_reads import read

    def probe(conn, *args):
        page = read(conn, *args)
        assert conn.execute("PRAGMA query_only").fetchone()[0] == 1
        conn.execute("PRAGMA query_only=OFF")
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            conn.execute("UPDATE hub_v2_source SET watermark=1")
        return page

    with patch("hub_database.reads.read", probe):
        assert db.v2_read("snapshot", {}, "test")[0] == 200


@pytest.fixture(scope="module")
def server_module(tmp_path_factory):
    from session_manager import HubSessionManager

    root = tmp_path_factory.mktemp("isolated")
    profiles = root / "profiles.json"
    profiles.write_text('{"profiles":{}}', encoding="utf-8")
    spec = importlib.util.spec_from_file_location("v2_test_server", ROOT / "server.py")
    server = importlib.util.module_from_spec(spec)
    with patch.dict(
        os.environ,
        HUB_DATA_DIR=str(root),
        HUB_PROFILES_PATH=str(profiles),
        HUB_PORT="0",
    ):
        with patch.object(
            HubSessionManager, "_initial_discovery", lambda h: h._discovery_ready.set()
        ):
            spec.loader.exec_module(server)
    return server


def run_isolated(server, tmp_path, case):
    from fake_terminal_core import FakeTerminal
    from test_engine_concurrency import (
        PROFILES,
        DISCOVERY,
        _test_schedule,
        AgentSession,
    )

    profiles = tmp_path / "profiles.json"
    profiles.write_text(json.dumps(PROFILES), encoding="utf-8")
    with patch.object(
        server.HubSessionManager,
        "_initial_discovery",
        lambda h: h._discovery_ready.set(),
    ):
        hub = server.HubSessionManager(profiles, base_dir=ROOT, data_dir=tmp_path)
    hub.core = FakeTerminal()
    hub.load_profiles(discovery=DISCOVERY)

    async def run():
        hub.db.batch_delay = 0
        await hub.db.start()
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=server.app),
                base_url="http://127.0.0.1:0",
            ) as client:
                await case(hub, client)
        finally:
            await hub.db.close()

    with (
        patch.object(server, "hub", hub),
        patch.object(AgentSession, "start_pty"),
        patch.object(type(hub), "_schedule", _test_schedule),
    ):
        asyncio.run(run())


def test_http_errors_outside_v2_handlers(server_module, tmp_path):
    async def case(hub, client):
        for method, path, headers, status, token in [
            ("POST", "snapshot", {}, 405, "invalid"),
            ("GET", "snapshot", {"Host": "untrusted.invalid"}, 403, "denied"),
            ("GET", "unknown-route", {}, 404, "unknown"),
        ]:
            response = await client.request(method, API + path, headers=headers)
            assert response.status_code == status
            assert response.json() == dict(schema_version=API_VERSION, error=token)
            if status == 405:
                assert "GET" in response.headers["allow"]
        ordinary = await client.get("/api/unrelated-missing-route")
        assert ordinary.status_code == 404 and "detail" in ordinary.json()

    run_isolated(server_module, tmp_path, case)


def test_native_transient_and_read_purity(server_module, tmp_path):
    from session_manager import AgentSession, ScreenRead

    async def case(hub, client):
        async def spawn(owner):
            return await hub.create_session(
                "codex-a",
                task="test",
                cwd=str(tmp_path),
                launch_source="agent",
                owner_ref=owner,
                scope_refs=["P"],
            )

        a, b = await asyncio.gather(spawn("gc-alpha"), spawn("gc-beta"))
        sid = a.session_id
        await hub.wait_inbox.create([sid], {sid: a.turn_id})
        inter = await hub.register_pending_interaction(
            a, "question", "choice", "pick", ["一", "二"], "test", "native"
        )
        # start_pty is stubbed. Model the actual question panel and its close
        # so a delivered event requires a verified answer in this fixture too.
        keys = []

        def screen(**kwargs):
            text = ("Question 1/1\npick\n› 1. 一\n  2. 二\nenter to submit answer | esc to interrupt"
                    if not keys else "─" * 60 + "\n› \n" + "─" * 60 + "\n  GPT-6 · fixture")
            return ScreenRead(text, 2, 0, 120, 36, 0)

        with (
            patch.object(hub, "poll_tui_screen_interactions_once"),
            patch.object(hub, "_write_keys_scheduled"),
            patch.object(a, "is_process_alive", return_value=True),
            patch.object(a, "read_screen", screen),
            patch.object(a, "write_input", lambda key: keys.append(key) or True),
        ):
            await hub.respond_to_interaction(sid, option_index=2, request_id="native")
        assert keys == ["2"]
        await hub.db.flush()
        await hub.wait_inbox._run_db(lambda: None)

        def state():
            db = hub.db.db_path
            wal = Path(str(db) + "-wal")
            with closing(sqlite3.connect(hub.wait_inbox.db_path)) as conn:
                return (
                    hub.wait_inbox.db_path.read_bytes(),
                    list(conn.iterdump()),
                    hashlib.sha256(db.read_bytes()).digest(),
                    hashlib.sha256(wal.read_bytes()).digest() if wal.exists() else None,
                    a.status,
                    b.status,
                    a.turn_id,
                    a.wait_handle,
                    hub.global_seq,
                    len(hub.worker_events),
                )

        before = state()
        assert any('INSERT INTO "wait_inbox_events"' in line for line in before[1])
        with (
            patch.object(AgentSession, "to_dict", side_effect=AssertionError),
            patch.object(hub, "wait_inbox", wraps=hub.wait_inbox) as inbox,
        ):
            snap = (await client.get(API + "snapshot")).json()
            changes = (
                await client.get(
                    API + "changes",
                    params=dict(source_instance=snap["source_instance"], after_seq=0),
                )
            ).json()
            requests = [
                e for e in changes["events"] if e["type"].startswith("request.")
            ]
            assert [e["type"] for e in requests] == ["request.open", "request.resolved"]
            obj = (
                await client.get(API + "objects/" + requests[0]["object_id"])
            ).json()["object"]
            assert not inbox.mock_calls
        assert before == state()
        facts = requests[0]["payload"]["facts"]
        assert (
            facts["valid"]
            and facts["step_blocked"]
            and facts["only_recipient"]
            and not facts["authorized_alternative"]
            and facts["unresolved"]
        )
        assert facts["option_digest"] == digest(facts["options"])
        assert not obj["payload"]["facts"]["unresolved"]
        assert obj["payload"]["resolved_request_id"] == inter["request_id"]
        assert (
            obj["payload"]["chosen_option_index"] == 2
            and obj["payload"]["chosen_label"] == "二"
        )
        assert obj["payload"]["delivered"] is True
        assert {o["owner_ref"] for o in snap["objects"]} == {"gc-alpha", "gc-beta"}

    run_isolated(server_module, tmp_path, case)


def test_queue_failure_cancel_dequeue_and_resume(server_module, tmp_path):
    from test_engine_concurrency import DISCOVERY
    from hub_persistence import PersistenceUnavailable

    async def case(hub, client):
        profiles = json.loads(hub.profiles_path.read_text(encoding="utf8"))
        profiles["concurrency"]["engines"] = {"codex": 1}
        hub.profiles_path.write_text(json.dumps(profiles), encoding="utf8")
        hub.load_profiles(discovery=DISCOVERY)
        hub._loop = asyncio.get_running_loop()

        async def spawn(**kw):
            return await hub.create_session(
                "codex-a", task="test", cwd=str(tmp_path), launch_source="agent", **kw
            )

        first = await spawn(owner_ref="gc-alpha", scope_refs=["P"])
        parent = {"hub_session_id": first.session_id}
        with patch.object(hub.db, "upsert_session", side_effect=PersistenceUnavailable):
            with pytest.raises(PersistenceUnavailable):
                await spawn(spawned_by=parent)
        assert not hub.queued_launches
        cancelled = await spawn(spawned_by=parent)
        started = await spawn(spawned_by=parent)
        await hub.cancel_queued_launch(cancelled.session_id)
        await hub.record_worker_event(
            first.session_id, dict(type="turn_completed", content="done")
        )
        await hub._queue_idle()
        snap = (await client.get(API + "snapshot")).json()
        tasks = {obj["payload"]["session_id"]: obj for obj in snap["objects"]}
        assert len(tasks) == 3
        assert tasks[cancelled.session_id]["state"] == "cancelled"
        task = tasks[started.session_id]
        assert task["state"] == "running" and task["owner_ref"] == "gc-alpha"
        assert task["payload"]["parent_task_id"] == tasks[first.session_id]["object_id"]
        assert task["scope_refs"] == ["P"]
        assert (
            task["payload"]["queue_ticket"]
            != tasks[cancelled.session_id]["payload"]["queue_ticket"]
        )
        events = (
            await client.get(
                API + "changes",
                params=dict(source_instance=snap["source_instance"], after_seq=0),
            )
        ).json()["events"]
        history = [e["payload"] for e in events if e["object_id"] == task["object_id"]]
        assert [p["state"] for p in history] == ["queued", "queued", "running"]
        assert (
            history[1]["dequeued"]
            and history[2]["session_instance"] != history[0]["session_instance"]
        )
        live = hub.sessions[started.session_id]
        old = live.turn_id
        with sqlite3.connect(hub.db.db_path) as db:
            native.handoff(db, task["payload"], "gc-beta")
        await hub.record_worker_event(
            live.session_id, dict(type="turn_completed", data={"outcome": "error"})
        )
        hub.begin_new_turn(live, status="running")
        await hub.persist_session(live)
        assert old != live.turn_id
        events = (
            await client.get(
                API + "changes",
                params=dict(
                    source_instance=snap["source_instance"],
                    after_seq=snap["watermark_seq"],
                ),
            )
        ).json()["events"]
        assert [e["type"] for e in events] == [
            "task.running",
            "task.failed",
            "task.running",
        ]
        assert (
            events[-1]["owner_ref"] == "gc-beta"
            and events[-1]["payload"]["owner_revision"] == 2
        )

    run_isolated(server_module, tmp_path, case)


def test_leaf_launch_ownership(server_module, tmp_path):
    async def case(hub, client):
        sessions = {}
        for source in ("user", "console", "agent"):
            session = await hub.create_session(
                "codex-a",
                task="test",
                cwd=str(tmp_path),
                launch_source=source,
                leaf_worker=True,
            )
            sessions[source] = session.session_id
        snap = (await client.get(API + "snapshot")).json()
        rows = {o["payload"]["session_id"]: o for o in snap["objects"]}
        for source in ("user", "console"):
            sid = sessions[source]
            assert rows[sid]["owner_ref"] == sid and rows[sid]["state"] == "running"
        assert rows[sessions["agent"]]["state"] == "needs_owner"

    run_isolated(server_module, tmp_path, case)


def test_reviewer_decision_survives_confirmation(server_module, tmp_path):
    async def case(hub, client):
        session = await hub.create_session("codex-a", task="test", cwd=str(tmp_path))
        inter = await hub.register_pending_interaction(
            session,
            "approval_request",
            "read",
            "test",
            ["Allow", "Deny"],
            "test",
            "choice",
            metadata={"option_actions": ["approve_once", "deny"]},
        )
        inter["metadata"].update(review_id="rv-test", response_state="unconfirmed")
        await hub.record_worker_event(
            session.session_id,
            dict(
                type="approval_auto_resolved",
                data=dict(review_id="rv-test", decision="deny", executed_state="sent"),
            ),
        )
        await hub.clear_pending_interaction(session, "choice", native_confirmed=True)
        snap = (await client.get(API + "snapshot")).json()
        answer = next(o["payload"] for o in snap["objects"] if o["kind"] == "request")
        assert answer["state"] == "resolved" and answer["answered_by"] == "reviewer"
        assert (
            answer["requested_approval_action"] == answer["approval_action"] == "deny"
        )
        assert answer["chosen_option_index"] == 2 and answer["chosen_label"] == "Deny"

    run_isolated(server_module, tmp_path, case)


def test_escalation_expiry_and_approval_result(server_module, tmp_path):
    async def case(hub, client):
        session = await hub.create_session(
            "codex-a",
            task="test",
            cwd=str(tmp_path),
            owner_ref="gc-alpha",
            responder_ref="user-1",
        )

        async def ask(rid):
            return await hub.register_pending_interaction(
                session,
                "approval_request",
                "read",
                "test",
                ["Allow", "Always", "Deny"],
                "test",
                rid,
                metadata={
                    "option_actions": ["approve_once", "approve_session", "deny"]
                },
            )

        def take_review(sess, inter, ids):
            inter["waiting_on"] = "reviewer"
            return True

        with patch.object(hub.approval_reviews, "start", take_review):
            inter = await ask("one")
        inter["waiting_on"] = "parent"
        await hub._emit_pending_interaction(session, inter)
        await hub.clear_pending_interaction(session, "one", closure="expired")
        session.engine = "omp"
        await ask("two")
        with (
            patch.object(hub, "poll_tui_screen_interactions_once"),
            patch.object(
                hub, "_answer_omp_approval", return_value=("sent", "downgraded")
            ),
        ):
            await hub.respond_to_interaction(
                session.session_id, decision="approve_session", request_id="two"
            )
        snap = (await client.get(API + "snapshot")).json()
        events = (
            await client.get(
                API + "changes",
                params=dict(source_instance=snap["source_instance"], after_seq=0),
            )
        ).json()["events"]
        history = [e["payload"] for e in events if e["type"].startswith("request.")]
        assert [p["state"] for p in history] == [
            "open",
            "open",
            "expired",
            "open",
            "resolved",
        ]
        assert len({p["request_id"] for p in history[:3]}) == 1
        assert history[1]["responder_ref"] == "user-1"
        assert not history[2]["facts"]["unresolved"]
        assert [p["facts"]["facts_revision"] for p in history[:3]] == [1, 2, 3]
        assert [p["facts"]["block_round"] for p in history[:3]] == [1, 1, 1]
        assert history[-1]["requested_approval_action"] == "approve_session"
        assert history[-1]["approval_action"] == "approve_once"
        assert history[-1]["response_state"] == "sent"

    run_isolated(server_module, tmp_path, case)


def test_snapshot_and_changes_during_writes(server_module, tmp_path):
    async def case(hub, client):
        async def create(sid):
            ctx = dict(
                task_id="task-" + sid, session_instance="i-" + sid, scope_refs=["P"]
            )
            await hub.db.v2_record_transition(
                sid, "running", turn_id="turn-1", context=ctx
            )

        await asyncio.gather(*(create(sid) for sid in "abc"))
        await hub.db.flush()

        async def get(route, **params):
            r = await client.get(API + route, params=params)
            assert r.headers["cache-control"] == "no-store"
            return r.json()

        snap = await get("snapshot", limit=1)
        assert snap["watermark_seq"] == 3
        params = dict(source_instance=snap["source_instance"], after_seq=0, limit=1)
        changes = await get("changes", **params)
        assert changes["events"][0]["source_seq"] == 1
        await hub.db.v2_record_transition("b", "completed")
        await create("d")
        await hub.db.flush()
        cursor = snap["next_cursor"]
        obj, second, delta = await asyncio.gather(
            get("objects/task-b"),
            get("snapshot", cursor=cursor, limit=1),
            get("changes", cursor=changes["next_cursor"], **params),
        )
        assert obj["watermark_seq"] == 5 and obj["object"]["state"] == "completed"
        assert second["watermark_seq"] == delta["watermark_seq"] == 3
        assert second["objects"][0]["state"] == "running"
        assert delta["events"][0]["source_seq"] == 2
        last = await get("snapshot", cursor=second["next_cursor"], limit=1)
        assert not last["has_more"] and last["next_cursor"] is None
        assert last["objects"][0]["object_id"] == "task-c"
        for bad in (
            dict(limit=2, cursor=cursor),
            dict(limit=1, cursor="!" + cursor),
            dict(limit=1, cursor=changes["next_cursor"]),
        ):
            assert (await get("snapshot", **bad))["error"] == "resync_required"
        with patch("hub_v2_reads.time") as clock:
            clock.time.return_value = 10**10
            assert (await get("snapshot", limit=1, cursor=cursor))[
                "error"
            ] == "resync_required"
        for k, v in (("source_instance", "other"), ("after_seq", 6), ("after_seq", -1)):
            assert (await get("changes", **dict(params, **{k: v})))["truncated"]
        with sqlite3.connect(hub.db.db_path) as db:
            db.execute("DELETE FROM hub_v2_events WHERE seq=2")
        assert (await get("changes", **params))["truncated"]

    run_isolated(server_module, tmp_path, case)


def test_scoped_history(server_module, tmp_path, monkeypatch):
    async def case(hub, client):
        for key, refs in (("a", ["P"]), ("b", ["P", "Q"]), ("c", ["P"]), ("d", [])):
            ctx = dict(
                task_id="task-" + key, session_instance="i-" + key, scope_refs=refs
            )
            await hub.db.v2_record_transition(
                key, "running", turn_id="turn", context=ctx
            )
        await hub.db.flush()
        grant = dict(
            actor="observer",
            allowed_scopes=["P"],
            allowed_actions=[],
            allowed_targets=[],
        )
        monkeypatch.setenv("HUB_API_V2_TOKENS", json.dumps({"read": grant}))
        headers = {"Authorization": "Bearer read"}
        page = (await client.get(API + "snapshot", headers=headers)).json()
        assert [o["object_id"] for o in page["objects"]] == ["task-a", "task-c"]
        assert (
            await client.get(API + "objects/task-b", headers=headers)
        ).status_code == 404
        params = dict(source_instance=page["source_instance"], after_seq=0, limit=1)
        first = (
            await client.get(API + "changes", params=params, headers=headers)
        ).json()
        params.update(cursor=first["next_cursor"])
        assert (await client.get(API + "changes", params=params)).status_code == 410
        last = (
            await client.get(API + "changes", params=params, headers=headers)
        ).json()
        assert last["events"][0]["source_seq"] == 3 and not last["has_more"]
        assert last["watermark_seq"] == 4

    run_isolated(server_module, tmp_path, case)


def test_cursor_binds_object_id(tmp_path):
    db = HubDatabase(tmp_path / "history.db")
    for sid in ("a", "b"):
        ctx = dict(task_id="task-" + sid, session_instance="i-" + sid, scope_refs=["P"])
        db.v2_record_transition(sid, "running", turn_id="t", context=ctx)
    query = {"limit": "1"}
    _, page = db.v2_read("snapshot", query, "reader", "task-a")
    query["cursor"] = page["next_cursor"]
    assert db.v2_read("snapshot", query, "reader", "task-a")[0] == 200
    for other in ("task-b", None):
        status, body = db.v2_read("snapshot", query, "reader", other)
        assert status == 410 and body["error"] == "resync_required"


def test_transition_rollback_and_restart(tmp_path):
    db = HubDatabase(tmp_path / "rollback.db")
    ctx = dict(task_id="task-a", session_instance="i-a", scope_refs=["P"])
    with pytest.raises(RuntimeError), db._v2_writer() as conn:
        native.transition(conn, "a", "running", turn_id="t", context=ctx)
        raise RuntimeError("rollback")
    assert db.v2_read("snapshot", {}, "test")[1]["watermark_seq"] == 0
    event = db.v2_record_transition("a", "running", turn_id="t", context=ctx)
    reopened = HubDatabase(db.db_path)
    assert (
        reopened.v2_record_transition("a", "running", turn_id="t", context=ctx) == event
    )
    page = reopened.v2_read("snapshot", {}, "test")[1]
    assert event["source_instance"] == page["source_instance"]
    assert page["watermark_seq"] == 1 and page["objects"][0]["revision"] == 1
