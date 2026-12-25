"""Isolated FastAPI, live manager and SQLite writer, no external agents."""

import asyncio
import contextlib
import json
import sqlite3
import shutil
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from hub_database import HubDatabase
import hub_v2_commands as commands
import hub_v2_events as native
from hub_v2_schema import API_VERSION, digest
from hub_v2_store import append, task_for
from session_manager import AgentSession, QueuedLaunch, CapacityError
from test_hub_v2_events import API, run_isolated
import test_hub_v2_events as events

server_module = events.server_module

NOW = "2026-12-13T16:20:00Z"
OPTIONS = [
    dict(label="Allow once", action="once"),
    dict(label="Allow session", action="session"),
]
GRANT = dict(
    actor="user-1",
    allowed_scopes=["P"],
    allowed_targets=["P", "task-1", "s-1"],
    allowed_actions=list(commands.FIELDS),
)
HEADERS = {"Host": "localhost:9001", "Authorization": "Bearer service"}


@pytest.fixture(scope="module")
def empty_database(tmp_path_factory):
    # Copy a closed, fully migrated empty database per trial. Rebuilding all
    # historical Hub migrations per vector dominates runtime on Windows.
    path = tmp_path_factory.mktemp("template") / "hub_state.db"
    HubDatabase(path)
    return path


@pytest.fixture(autouse=True)
def config(monkeypatch, tmp_path, empty_database):
    shutil.copyfile(empty_database, tmp_path / "hub_state.db")
    monkeypatch.setenv("HUB_API_V2_TOKENS", json.dumps({"service": GRANT}))
    monkeypatch.setattr(commands, "now", lambda: datetime.fromisoformat(NOW))


def command(name, **changes):
    action, payload = {
        "pause_dispatch": ("pause_dispatch", dict(scope_kind="scope", scope_id="P")),
        "resume_dispatch": ("resume_dispatch", dict(scope_kind="scope", scope_id="P")),
        "message": (
            "send_message",
            dict(text="continue", intent="message", allow_wake=False),
        ),
        "interrupt": ("interrupt_turn", {}),
        "terminate": ("terminate_session", {}),
        "cancel": ("cancel_queued", dict(queue_ticket="ticket-1")),
        "winner": (
            "respond_approval",
            dict(
                request_id="request-1",
                option_digest=digest(OPTIONS),
                scope="once",
                option_index=0,
            ),
        ),
        "loser": (
            "respond_approval",
            dict(
                request_id="request-1",
                option_digest=digest(OPTIONS),
                scope="session",
                option_index=1,
            ),
        ),
        "handoff": ("handoff", dict(owner_ref="user-2")),
    }[name]
    scope = action in commands.SCOPES
    c = dict(
        schema_version=API_VERSION,
        actor="user-1",
        action=action,
        command_id="cmd-" + {"message": "msg"}.get(name, name),
        target_id="P" if scope else "task-1" if name == "handoff" else "s-1",
        session_instance=None if scope else "si-1",
        expected_turn=None if scope or name in ("terminate", "cancel") else "turn-1",
        expected_revision=0 if name == "pause_dispatch" else 1,
        payload=payload,
        expires_at="2026-12-13T16:21:00Z",
    )
    c.update(changes)
    return dict(c, payload_digest=digest(c))


def ticket(sid, scope):
    entry = QueuedLaunch(
        sid,
        "turn-1",
        "codex-a",
        "test",
        "codex",
        "tui",
        "test",
        ".",
        "",
        None,
        None,
        "agent",
        None,
        "test",
        {},
    )
    entry.profile_snapshot = {
        "v2_context": dict(
            task_id="task-" + sid, scope_refs=[scope], queue_ticket="ticket-1"
        )
    }
    return entry


def setup(hub, name, setup):
    c = command(name)
    s = AgentSession(
        "s-1", "codex-a", "test", "tui", "test", ".", "test", [], core=hub.core
    )
    s.session_instance = setup.get("session_instance", "si-1")
    s.turn_id = setup.get("expected_turn", "turn-1")
    s.engine = "codex"
    s.status = "exited" if setup.get("ended") else "running"
    s._alive = not setup.get("ended")
    s.turn_open = True
    s.codex_thread_id = "thread"
    s.codex_active_turn_id = "native-turn"
    s.write_input = Mock(return_value=True)
    stop = AsyncMock(
        return_value=dict(state="stopped", thread_id="thread", turn_id="native-turn")
    )
    if setup.get("dedicated_interrupt", True):
        s._codex_daemon = SimpleNamespace(connected=True, interrupt_turn=stop)
    ctx = dict(
        task_id="task-1",
        scope_refs=["P"],
        owner_ref="user-1",
        session_instance=s.session_instance,
        parent_task_id=setup.get("parent_task_id"),
    )
    s.profile_snapshot = {"v2_context": ctx}
    state = "running"
    if c.get("action") == "cancel_queued":
        item = ticket("s-1", "P")
        item.session_instance = s.session_instance
        ctx["queue_ticket"] = setup.get("queue_ticket", "ticket-1")
        item.profile_snapshot = s.profile_snapshot
        if setup.get("state") == "starting":
            hub._launching_queued["s-1"] = item
        else:
            hub.queued_launches["s-1"] = item
        state = "queued"
    else:
        hub.sessions["s-1"] = s
    if c.get("action") == "respond_approval" or setup.get("pending_interaction"):
        opts = setup.get("options", OPTIONS)
        s.pending_interaction = dict(
            kind="question" if setup.get("custom_allowed") else "approval_request",
            title="approval",
            request_id="native-1",
            v2_request_id="request-1",
            waiting_on="parent",
            options=[o["label"] for o in opts],
            metadata=dict(
                option_actions=[o["action"] for o in opts],
                custom_allowed=setup.get("custom_allowed", False),
            ),
        )
        state = "waiting"
    with sqlite3.connect(hub.db.db_path) as db:
        if setup.get("parent_task_id"):
            native.transition(
                db,
                "s-parent",
                "running",
                turn_id="turn-parent",
                context=dict(ctx, task_id="task-0", parent_task_id=None),
            )
        event = native.transition(db, "s-1", state, context=ctx, turn_id=s.turn_id)
        for i in range(
            1, setup.get("task_revision", setup.get("expected_revision", 1))
        ):
            event = append(db, dict(event["payload"], title=str(i)))
        if s.pending_interaction:
            native.request_event(
                db, event["payload"], native.interaction(s.pending_interaction)
            )
        if setup.get("readonly"):
            db.execute(
                "CREATE TRIGGER readonly BEFORE INSERT ON hub_v2_command_audit BEGIN SELECT RAISE(ABORT,'readonly'); END"
            )

    async def close(sid, source, *, bound_session):
        assert s is bound_session
        with sqlite3.connect(hub.db.db_path) as db:
            assert db.execute(
                "SELECT state FROM hub_v2_command_receipts"
            ).fetchone() == ("accepted",)
        if setup.get("lost_ack"):
            raise TimeoutError
        s._alive = False
        s.status = "terminated"
        return dict(was_alive=True, status="terminated")

    async def resume(sid, text, **kwargs):
        assert hub._resume_lock(sid).locked()
        new = AgentSession(sid, "codex-a", "test", "tui", "test", ".", "test", [])
        hub.sessions[sid] = new
        return dict(session=new, resumed=True, delivered=True, injection="argv")

    hub._close_session = AsyncMock(side_effect=close)
    hub._resume_locked = AsyncMock(side_effect=resume)
    hub.poll_tui_screen_interactions_once = AsyncMock()
    hub._deliver_live_text_to_tui = AsyncMock(
        return_value=dict(
            pty_written=not setup.get("delivery_failed"),
            queued=setup.get("async_delivery", False),
            injection="pending" if setup.get("async_delivery") else "live_write",
        )
    )
    return s, stop


def receipt(name, result, state="succeeded", revision=2):
    c = command(name)
    return dict(
        schema_version=API_VERSION,
        command_id=c["command_id"],
        target_id=c["target_id"],
        payload_digest=c["payload_digest"],
        target_revision=revision,
        state=state,
        result=result,
    )


def expected(name):
    if name in ("dequeued", "ticket"):
        field, before, after, reason = (
            ("state", "queued", "starting", "already_dequeued")
            if name == "dequeued"
            else ("queue_ticket", "ticket-1", "ticket-2", "ticket_changed")
        )
        return 409, dict(
            schema_version=API_VERSION,
            error="stale",
            reason=reason,
            diff=[dict(field=field, expected=before, actual=after)],
        )
    if name == "loser":
        return 409, dict(
            schema_version=API_VERSION,
            error="already_resolved",
            winner=expected("winner")[1]["result"],
        )
    if name in commands.SCOPES:
        paused = name == "pause_dispatch"
        rev = 1 if paused else 2
        return 200, receipt(
            name,
            dict(
                paused=paused,
                scope_revision=rev,
                running_tasks=["task-1"],
                uncovered_dispatchers=[],
            ),
            revision=rev,
        )
    if name in ("pending_message", "undelivered"):
        return 200, receipt(
            "message",
            dict(
                delivery_state="accepted"
                if name == "pending_message"
                else "undelivered"
            ),
            "accepted_async" if name == "pending_message" else "failed",
        )
    return 200, receipt(
        name,
        {
            "terminate": dict(outcome="terminated"),
            "interrupt": dict(interrupted_turn="turn-1"),
            "cancel": dict(cancelled=True, queue_ticket="ticket-1"),
            "message": dict(delivery_state="delivered"),
            "handoff": dict(owner_ref="user-2", owner_revision=2),
            "winner": dict(
                resolved_request_id="request-1",
                chosen_option_index=0,
                chosen_label="Allow once",
                requested_approval_action="once",
                approval_action="once",
                response_state="delivered",
                delivered=True,
            ),
        }[name],
    )


async def send(client, name):
    key = {"ticket": "cancel", "dequeued": "cancel", "pending_message": "message"}.get(
        name, name
    )
    response = await client.post(API + "commands", headers=HEADERS, json=command(key))
    assert response.headers["cache-control"] == "no-store"
    assert (response.status_code, response.json()) == expected(name)


@pytest.mark.parametrize(
    "name",
    [
        "terminate",
        "interrupt",
        "cancel",
        "message",
        "handoff",
        "winner",
        "pause_dispatch",
    ],
)
def test_receipts(server_module, tmp_path, name):
    async def case(hub, client):
        session, stop = setup(
            hub,
            name,
            {"task_revision": 7, "parent_task_id": "task-0"}
            if name == "handoff"
            else {},
        )
        await send(client, name)
        await send(client, name)
        lookup = await client.get(
            API + "commands/" + command(name)["command_id"], headers=HEADERS
        )
        assert lookup.json() == expected(name)[1]
        assert sum(
            m.call_count
            for m in (
                session.write_input,
                stop,
                hub._close_session,
                hub._deliver_live_text_to_tui,
            )
        ) == int(name in ("terminate", "interrupt", "message", "winner"))

    run_isolated(server_module, tmp_path, case)


def test_pause_restart_and_dequeue(server_module, tmp_path):
    async def pause(hub, client):
        setup(hub, "pause_dispatch", {})
        await send(client, "pause_dispatch")

    run_isolated(server_module, tmp_path, pause)

    async def restart(hub, client):
        await hub._restore_dispatch_pauses()

        async def spawn(scope):
            return await hub.create_session(
                "codex-a",
                task="test",
                cwd=str(tmp_path),
                owner_ref="gc-1",
                scope_refs=[scope],
            )

        with pytest.raises(CapacityError):
            await spawn("P")
        assert await spawn("Q")
        with (
            patch.object(hub, "_ensure_queue_tick"),
            patch.object(hub, "_spawn_queued") as launch,
        ):
            for proj in ("P", "Q"):
                hub._register_queued(ticket(proj, proj))
            await hub._drain_queues()
            assert list(hub._launching_queued) == ["Q"]
            assert list(hub.queued_launches) == ["P"]
            result = await client.post(
                API + "commands", headers=HEADERS, json=command("resume_dispatch")
            )
            assert result.status_code == 200
            assert [a.args[1] for a in launch.call_args_list] == ["Q", "P"]
            rows = (await client.get(API + "dispatch-pauses", headers=HEADERS)).json()[
                "pauses"
            ]
            assert (
                len(rows) == 1
                and not rows[0]["paused"]
                and rows[0]["scope_revision"] == 2
            )

    run_isolated(server_module, tmp_path, restart)


def test_racing_start(server_module, tmp_path):
    async def case(hub, client):
        s, stop = setup(hub, "cancel", {})
        with (
            patch.object(hub, "_ensure_queue_tick"),
            patch.object(hub, "_spawn_queued") as launch,
        ):
            hub._register_queued(hub.queued_launches["s-1"])
            async with hub._admission_lock:
                drain = asyncio.create_task(hub._drain_queues())
                await asyncio.sleep(0)
                cancel = asyncio.create_task(send(client, "dequeued"))
            await asyncio.gather(drain, cancel)
            launch.assert_called_once()
            assert not hub._launching_queued["s-1"].cancelled_while_launching
            hub._close_session.assert_not_called()
            stop.assert_not_called()

    run_isolated(server_module, tmp_path, case)


def test_interrupt_registration_race(server_module, tmp_path):
    async def case(hub, client):
        s, stop = setup(hub, "interrupt", {})
        original = hub.db.v2_command

        async def register(operation, *args):
            result = await original(operation, *args)
            if operation == "begin":
                await hub.register_pending_interaction(
                    s, "question", "title", "choose", ["ok"], "test", "native"
                )
            return result

        with patch.object(hub.db, "v2_command", register):
            reply = await client.post(
                API + "commands", headers=HEADERS, json=command("interrupt")
            )
        assert (
            reply.status_code == 409 and reply.json()["reason"] == "pending_interaction"
        )
        stop.assert_not_called()
        s.write_input.assert_not_called()

    run_isolated(server_module, tmp_path, case)


def test_same_interaction(server_module, tmp_path):
    async def case(hub, client):
        s, _ = setup(hub, "winner", {})
        a, b = await asyncio.gather(
            *(
                client.post(API + "commands", headers=HEADERS, json=command(name))
                for name in ("winner", "loser")
            )
        )
        winner, loser = sorted([a, b], key=lambda r: r.status_code)
        assert winner.status_code == 200 and loser.status_code == 409
        assert loser.json()["error"] == "already_resolved"
        assert loser.json()["winner"] == winner.json()["result"]
        assert s.write_input.call_count == 1
        s.turn_id = "new-turn"
        reply = await client.post(
            API + "commands", headers=HEADERS, json=command("winner", command_id="new")
        )
        assert reply.json() == loser.json()
        s.session_instance = "replacement"
        reply = await client.post(
            API + "commands",
            headers=HEADERS,
            json=command("winner", command_id="newer"),
        )
        assert reply.json()["error"] == "stale"

    run_isolated(server_module, tmp_path, case)


def test_parallel_owners(server_module, tmp_path, monkeypatch):
    async def case(hub, client):
        async def spawn(owner):
            return await hub.create_session(
                "codex-a",
                task="test",
                cwd=str(tmp_path),
                owner_ref=owner,
                scope_refs=["P"],
                launch_source="agent",
                leaf_worker=True,
            )

        sessions = await asyncio.gather(spawn("gc-1"), spawn("gc-2"), spawn(None))
        await hub.db.flush()
        with sqlite3.connect(hub.db.db_path) as db:
            tasks = [task_for(db, s.session_id)["payload"] for s in sessions]
        assert tasks[2]["state"] == "needs_owner"
        tokens = {
            t["owner_ref"]: dict(
                GRANT, actor=t["owner_ref"], allowed_targets=[t["task_id"]]
            )
            for t in tasks[:2]
        }
        monkeypatch.setenv("HUB_API_V2_TOKENS", json.dumps(tokens))

        async def handoff(t):
            actor = t["owner_ref"]
            body = command(
                "handoff",
                actor=actor,
                target_id=t["task_id"],
                session_instance=t["session_instance"],
                expected_turn=t["turn_id"],
            )
            r = await client.post(
                API + "commands",
                json=body,
                headers={"Authorization": "Bearer " + actor},
            )
            assert r.status_code == 200 and r.json()["target_revision"] == 2

        await asyncio.gather(*(handoff(t) for t in tasks[:2]))

    run_isolated(server_module, tmp_path, case)


def test_receipt_and_grants(server_module, tmp_path, monkeypatch):
    async def case(hub, client):
        s, stop = setup(hub, "interrupt", {})
        stop.return_value = {"state": "ack"}
        body = command("interrupt")

        async def post():
            return await client.post(API + "commands", json=body, headers=HEADERS)

        a, b = await asyncio.gather(post(), post())
        assert (
            a.json() == b.json()
            and a.json()["state"] == "accepted_async"
            and not a.json()["result"]
        )
        stop.assert_called_once()
        lookup = API + "commands/" + body["command_id"]
        assert (await client.get(lookup, headers=HEADERS)).json() == a.json()
        await hub.db.v2_command(
            "evidence", "interrupt_turn", ("s-1", "si-2", "native-turn")
        )
        assert (await client.get(lookup, headers=HEADERS)).json() == a.json()
        await hub.db.v2_command(
            "evidence", "interrupt_turn", ("s-1", "si-1", "native-turn")
        )
        assert (await post()).json() == expected("interrupt")[1]
        stop.assert_called_once()
        for field in ("allowed_scopes", "allowed_actions", "allowed_targets"):
            monkeypatch.setenv(
                "HUB_API_V2_TOKENS",
                json.dumps({"service": dict(GRANT, **{field: []})}),
            )
            assert (await post()).status_code == 403
            assert (await client.get(lookup, headers=HEADERS)).status_code == 403
        with sqlite3.connect(hub.db.db_path) as db:
            assert db.execute(
                "SELECT count(*) FROM hub_v2_command_events"
            ).fetchone() == (3,)

    run_isolated(server_module, tmp_path, case)


def test_conflict_recovery(server_module, tmp_path):
    async def case(hub, client):
        setup(hub, "cancel", {"queue_ticket": "ticket-2"})
        await send(client, "ticket")
        hub.queued_launches.clear()
        await send(client, "ticket")
        r = await client.get(API + "commands/cmd-cancel", headers=HEADERS)
        assert r.status_code == 200 and r.json() == expected("ticket")[1]
        for bad in (
            dict(Origin="http://localhost:9999"),
            dict(Origin="https://localhost:9001"),
            dict(Host="foreign"),
        ):
            assert (
                await client.get(API + "dispatch-pauses", headers=dict(HEADERS, **bad))
            ).status_code == 403
        for headers in (
            [*HEADERS.items(), ("Authorization", "Bearer service")],
            [*HEADERS.items(), ("Host", "localhost:9001")],
        ):
            assert (
                await client.get(API + "dispatch-pauses", headers=headers)
            ).status_code in (401, 403)
        for data in (
            '{"a":1,"a":2}',
            json.dumps(dict(command("message"), expected_revision=True)),
            json.dumps(dict(command("message"), actor="other")),
        ):
            assert (
                await client.post(API + "commands", headers=HEADERS, content=data)
            ).status_code == 400

    run_isolated(server_module, tmp_path, case)


def test_native_winner_and_replacement(server_module, tmp_path):
    async def case(hub, client):
        s, _ = setup(hub, "winner", {})
        await hub.respond_to_interaction(
            s.session_id, request_id="native-1", option_index=1
        )
        await send(client, "loser")
        assert s.write_input.call_count == 1
        replacement = AgentSession(
            "s-1", "codex-a", "test", "tui", "test", ".", "test", []
        )
        replacement.session_instance = "si-2"
        hub.sessions["s-1"] = replacement
        reply = await client.post(
            API + "commands", headers=HEADERS, json=command("terminate")
        )
        assert reply.status_code == 409 and reply.json()["diff"][0]["actual"] == "si-2"
        hub._close_session.assert_not_called()

    run_isolated(server_module, tmp_path, case)


def test_delayed_message_turn_guard(server_module, tmp_path):
    async def case(hub, client):
        s, _ = setup(hub, "message", {})
        hub.core.spawn(s.session_id, ["fixture"])
        submitted = []

        async def queue(session, text, turn_before, **kwargs):
            submitted.append(kwargs["steer"])
            return dict(injection="pending", queued=True, pty_written=False)

        hub._deliver_live_text_to_tui = queue
        await send(client, "pending_message")
        assert not hub._steer_guard_result(s, submitted[0])
        hub.begin_new_turn(s)
        failure = hub._steer_guard_result(s, submitted[0])
        assert failure["ok"] is False
        await hub._record_tui_injection(s, failure, steer=submitted[0])
        reply = await client.get(API + "commands/cmd-msg", headers=HEADERS)
        assert reply.json() == expected("undelivered")[1]
        s.write_input.assert_not_called()

    run_isolated(server_module, tmp_path, case)


def test_refused_native_write_allows_new_command(server_module, tmp_path):
    async def case(hub, client):
        s, _ = setup(hub, "winner", {})
        del s.write_input
        s._pid = 1
        first = command("winner", command_id="cmd-1")
        with patch.object(hub.core, "write", side_effect=TimeoutError) as write:
            reply = await client.post(API + "commands", headers=HEADERS, json=first)
            assert reply.json()["state"] == "failed"
            assert reply.json()["result"]["response_state"] == "undelivered"
            assert not reply.json()["result"]["delivered"]
            write.assert_called_once()
        assert s.pending_interaction["v2_request_id"] == "request-1"
        retry = command(
            "winner",
            command_id="cmd-2",
            expected_revision=reply.json()["target_revision"],
        )
        with patch.object(hub.core, "write", return_value=True) as write:
            replay = await client.post(API + "commands", headers=HEADERS, json=first)
            assert replay.json() == reply.json()
            write.assert_not_called()
            answer = await client.post(API + "commands", headers=HEADERS, json=retry)
            assert answer.status_code == 200
            assert answer.json()["state"] == "succeeded"
            assert answer.json()["result"]["delivered"] is True
            assert answer.json()["result"]["chosen_option_index"] == 0
            write.assert_called_once()

    run_isolated(server_module, tmp_path, case)


def test_terminate_cancels_locked_recovery(server_module, tmp_path, monkeypatch):
    async def case(hub, client):
        s, _ = setup(hub, "terminate", {})
        sid = s.session_id
        s.engine = "doubao"
        started = asyncio.Event()

        async def recover():
            async with hub._resume_lock(sid):
                started.set()
                await asyncio.Event().wait()

        task = asyncio.create_task(recover())
        hub._recovery_tasks[sid] = task
        await started.wait()
        try:
            with monkeypatch.context() as m:
                m.setenv(
                    "HUB_API_V2_TOKENS",
                    json.dumps({"service": dict(GRANT, allowed_scopes=["Q"])}),
                )
                denied = await asyncio.wait_for(
                    client.post(
                        API + "commands", headers=HEADERS, json=command("terminate")
                    ),
                    3,
                )
                assert denied.status_code == 403 and not task.done()
            await asyncio.wait_for(send(client, "terminate"), 3)
            assert task.cancelled() and not hub._resume_lock(sid).locked()
            hub._close_session.assert_awaited_once()
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    run_isolated(server_module, tmp_path, case)


def test_starting_before_registration(server_module, tmp_path):
    async def case(hub, client):
        s, _ = setup(hub, "terminate", {})
        hub._starting_queued[s.session_id] = s.profile_snapshot["v2_context"]
        del hub.sessions[s.session_id]
        r = await client.post(
            API + "commands", headers=HEADERS, json=command("terminate")
        )
        assert r.status_code == 409 and r.json()["diff"][0]["actual"] == "starting"
        hub._close_session.assert_not_called()

    run_isolated(server_module, tmp_path, case)


def test_committed_resume_survives_drain_failure(server_module, tmp_path, caplog):
    async def case(hub, client):
        setup(hub, "pause_dispatch", {})
        await send(client, "pause_dispatch")
        with patch.object(
            hub, "_drain_queues", side_effect=RuntimeError("drain fault")
        ) as drain:
            await send(client, "resume_dispatch")
            await send(client, "resume_dispatch")
            drain.assert_awaited_once()
        assert not hub._paused_scopes and "Queue drain failed" in caplog.text

    run_isolated(server_module, tmp_path, case)


def test_body_limit_and_token_scan(server_module, tmp_path, monkeypatch):
    async def case(hub, client):
        monkeypatch.setenv(
            "HUB_API_V2_TOKENS", json.dumps({"service": GRANT, "second": GRANT})
        )

        async def chunks():
            yield b" " * commands.MAX_BODY_BYTES
            yield b"{}"
            pytest.fail("read past the body limit")

        with patch.object(
            commands.hmac, "compare_digest", wraps=commands.hmac.compare_digest
        ) as compare:
            r = await client.post(API + "commands", headers=HEADERS, content=chunks())
            assert r.status_code == 400 and r.json()["error"] == "invalid"
            assert compare.call_count == 2
        r = await client.post(
            API + "commands",
            headers=HEADERS,
            content=b" " * (commands.MAX_BODY_BYTES + 1),
        )
        assert r.status_code == 400

    run_isolated(server_module, tmp_path, case)


def _make_escalated_approval(s, *, command_text="rm -rf /tmp/out-of-scope", custom_allowed=False):
    s.pending_interaction["metadata"].update(
        command=command_text,
        custom_allowed=custom_allowed,
    )
    s.pending_interaction["review"] = {
        "decision": "escalate",
        "stage": "L3",
        "reason_code": "sandbox_bypass",
        "detail": "BypassSandbox=true requires a parent principle",
        "principle_required": True,
        "subject_kind": "exec",
        "subject_family": "exec",
        "subject_summary": command_text,
    }


@pytest.mark.parametrize(
    "selector",
    [
        {"option_index": 1},
        {"decision": "deny_feedback"},
        {"custom_input": "Allow once"},
    ],
)
def test_denial_requires_principle_when_escalated(server_module, tmp_path, selector):
    async def case(hub, client):
        principle = "禁止放行越界或不可核验操作，此类请求一律拒绝"
        opts = [
            OPTIONS[0],
            dict(label="Reject", action="deny"),
            dict(label="Feedback", action="deny_feedback"),
        ]
        # No fake metadata["principles"] and no monkeypatch of _principle_refusal.
        s, _ = setup(hub, "winner", {"options": opts})
        _make_escalated_approval(s, custom_allowed=True)
        base = dict(request_id="request-1", scope="once", option_digest=digest(opts))

        async def choose(cid="cmd-winner", **fields):
            return await client.post(
                API + "commands",
                headers=HEADERS,
                json=command("winner", command_id=cid, payload=dict(base, **fields)),
            )

        bare_approve = await choose("cmd-approve-bare", option_index=0)
        assert bare_approve.status_code == 403
        assert bare_approve.json()["error"] == "principle_required"
        assert bare_approve.json()["reason_code"] == "sandbox_bypass"

        bare_deny = await choose("cmd-deny-bare", **selector)
        assert bare_deny.status_code == 403
        assert bare_deny.json()["error"] == "principle_required"

        filler_deny = await choose("cmd-deny-filler", approval_principle="拒绝", **selector)
        assert filler_deny.status_code == 403
        assert filler_deny.json()["error"] == "principle_required"

        s.write_input.assert_not_called()
        with sqlite3.connect(hub.db.db_path) as db:
            assert db.execute("SELECT count(*) FROM hub_v2_answer_claims").fetchone() == (0,)

        if "custom_input" not in selector:
            # With principle but without deny_reason, Guard 3 refuses with deny_reason_required
            # before claiming any answer or pressing any key.
            no_reason = await choose(
                "cmd-deny-no-reason", approval_principle=principle, **selector
            )
            assert no_reason.status_code == 403
            assert no_reason.json()["error"] == "deny_reason_required"
            assert no_reason.json()["code"] == "deny_reason_required"
            assert no_reason.json()["reason_code"] == "deny_reason_required"
            s.write_input.assert_not_called()
            with sqlite3.connect(hub.db.db_path) as db:
                assert db.execute("SELECT count(*) FROM hub_v2_answer_claims").fetchone() == (0,)

        extra = {} if "custom_input" in selector else {"deny_reason": "不要删除外部目录，改用只读检查"}
        reply = await choose(
            "cmd-deny-with-principle", approval_principle=principle, **selector, **extra
        )
        assert reply.status_code == 200, reply.text
        assert reply.json()["state"] == "succeeded"
        s.write_input.assert_called_once_with("n")
        if "custom_input" in selector:
            assert reply.json()["result"]["approval_action"] == "custom"
            assert reply.json()["result"]["chosen_option_index"] is None

        recorded = await hub.approval_principles_for_session(s.session_id)
        assert len(recorded) == 1
        assert recorded[0]["decision"] == "forbid"
        assert recorded[0]["text"] == principle

    run_isolated(server_module, tmp_path, case)


def test_escalated_approve_requires_usable_principle_without_allowlist(server_module, tmp_path):
    async def case(hub, client):
        principle = "只放行本仓库内只读检查命令，越界写盘仍需问我"
        s, _ = setup(hub, "winner", {"options": APPROVE_OR_DENY})
        _make_escalated_approval(s, command_text="git status --short")
        base = dict(request_id="request-1", scope="once", option_digest=digest(APPROVE_OR_DENY))

        async def choose(cid, **fields):
            return await client.post(
                API + "commands",
                headers=HEADERS,
                json=command("winner", command_id=cid, payload=dict(base, **fields)),
            )

        bare = await choose("cmd-approve-bare", option_index=0)
        assert bare.status_code == 403
        assert bare.json()["error"] == "principle_required"

        filler = await choose("cmd-approve-filler", option_index=0, approval_principle="可以")
        assert filler.status_code == 403
        assert filler.json()["error"] == "principle_required"
        s.write_input.assert_not_called()

        ok = await choose("cmd-approve-ok", option_index=0, approval_principle=principle)
        assert ok.status_code == 200, ok.text
        assert ok.json()["state"] == "succeeded"
        s.write_input.assert_called_once_with("y")

        recorded = await hub.approval_principles_for_session(s.session_id)
        assert len(recorded) == 1
        assert recorded[0]["decision"] == "permit"
        assert recorded[0]["text"] == principle

    run_isolated(server_module, tmp_path, case)


def test_reviewer_exception_and_success(server_module, tmp_path):
    from approval_review_host import HubApprovalReviewHost

    async def case(hub, client):
        s, _ = setup(hub, "winner", {})
        host = hub.review_host

        async def approve(snapshot, review_id, check, **kwargs):
            assert await check()
            if review_id == "first":
                raise RuntimeError("before write")
            return "sent"

        with (
            patch.object(
                host, "review_target", return_value=(s, s.pending_interaction)
            ),
            patch.object(
                HubApprovalReviewHost, "review_approve_once", side_effect=approve
            ),
        ):
            with pytest.raises(RuntimeError, match="before write"):
                await host.review_approve_once(
                    None, "first", AsyncMock(return_value=True)
                )
            assert (
                await host.review_approve_once(
                    None, "second", AsyncMock(return_value=True)
                )
                == "sent"
            )
        reply = await client.post(
            API + "commands", headers=HEADERS, json=command("loser")
        )
        assert reply.status_code == 409 and reply.json()["error"] == "already_resolved"
        assert reply.json()["winner"]["delivered"] is True
        assert reply.json()["winner"]["response_state"] == "delivered"
        s.write_input.assert_not_called()

    run_isolated(server_module, tmp_path, case)


def test_command_guards(server_module, tmp_path, monkeypatch):
    async def case(hub, client):
        s, stop = setup(hub, "message", {})

        async def post(body):
            return await client.post(API + "commands", headers=HEADERS, json=body)

        for k, v in (
            ("session_instance", "si-2"),
            ("expected_turn", "turn-2"),
            ("expected_revision", 2),
        ):
            r = await post(command("message", command_id=k, **{k: v}))
            assert r.status_code == 409
            assert r.json()["diff"] == [
                dict(field=k, expected=v, actual=command("message")[k])
            ]
        expired = command("message", expires_at="2020-01-01T00:00:00Z")
        assert (await post(expired)).json()["error"] == "expired"
        assert (await post(command("message"))).json()["error"] == "key_reuse"
        for raw in ("1.0", "NaN", "Infinity", "-Infinity"):
            body = json.dumps(command("message")).replace(
                '"expected_revision": 1', '"expected_revision": ' + raw
            )
            assert (
                await client.post(API + "commands", headers=HEADERS, content=body)
            ).status_code == 400
        assert (await post(command("message", origin="hub"))).status_code == 400
        assert (
            await client.get(API + "commands/missing", headers=HEADERS)
        ).status_code == 404
        s._codex_daemon = None
        assert (await post(command("interrupt"))).json()[
            "error"
        ] == "unsupported_action"
        s._alive = False
        s.status = "exited"
        assert (await post(command("message", command_id="ended"))).json()[
            "reason"
        ] == "wake_required"
        hub._deliver_live_text_to_tui.assert_not_called()
        hub._resume_locked.assert_not_called()
        stop.assert_not_called()
        for key, value in (
            ("allowed_targets", ["*"]),
            ("allowed_actions", [None]),
            ("actor", ""),
            ("allowed_scopes", [""]),
        ):
            monkeypatch.setenv(
                "HUB_API_V2_TOKENS",
                json.dumps({"service": dict(GRANT, **{key: value})}),
            )
            assert (await post(command("message"))).status_code == 401

    run_isolated(server_module, tmp_path, case)


def test_pause_visibility(server_module, tmp_path, monkeypatch):
    async def case(hub, client):
        cmd = command(
            "pause_dispatch",
            payload=dict(scope_kind="scope", scope_id="P", reason="maintenance"),
        )
        assert (
            await client.post(API + "commands", headers=HEADERS, json=cmd)
        ).status_code == 200

        async def rows():
            return (await client.get(API + "dispatch-pauses", headers=HEADERS)).json()

        assert await rows() == dict(
            schema_version=API_VERSION,
            pauses=[
                dict(
                    scope_kind="scope",
                    scope_id="P",
                    scope_revision=1,
                    paused=True,
                    updated_at=NOW,
                    updated_by="user-1",
                    reason="maintenance",
                )
            ],
        )
        monkeypatch.setenv(
            "HUB_API_V2_TOKENS",
            json.dumps({"service": dict(GRANT, allowed_scopes=["Q"])}),
        )
        assert (await rows())["pauses"] == []

    run_isolated(server_module, tmp_path, case)


def test_reject_wider_scope_and_stale_options(server_module, tmp_path):
    async def case(hub, client):
        s, stop = setup(hub, "winner", {})

        async def post(name, **updates):
            c = command(name)
            body = command(name, payload=dict(c["payload"], **updates))
            return await client.post(API + "commands", headers=HEADERS, json=body)

        assert (await post("loser", scope="once")).status_code == 403
        r = await post("winner", option_digest="0" * 64)
        assert r.status_code == 409 and r.json()["diff"][0]["field"] == "option_digest"
        r = await post("interrupt")
        assert r.status_code == 409 and r.json()["reason"] == "pending_interaction"
        stop.assert_not_called()
        s.write_input.assert_not_called()

    run_isolated(server_module, tmp_path, case)


APPROVE_OR_DENY = [
    dict(label="Allow once", action="approve_once"),
    dict(label="Reject", action="deny"),
]


@pytest.mark.parametrize("field", ["command_truncated", "screen_command_clipped", "opaque_command"])
def test_incomplete_command_approval_is_refused_before_any_claim(server_module, tmp_path, field):
    """B6: an agent approval of an incomplete/clipped/opaque command never claims the answer."""

    async def case(hub, client):
        s, _ = setup(hub, "winner", {"options": APPROVE_OR_DENY})
        s.pending_interaction["metadata"][field] = True
        payload = dict(request_id="request-1", option_index=0, scope="once",
                       option_digest=digest(APPROVE_OR_DENY))
        reply = await client.post(API + "commands", headers=HEADERS,
                                  json=command("winner", payload=payload))
        assert reply.status_code == 403, reply.text
        body = reply.json()
        assert body["error"] == "incomplete_command_cannot_approve"
        assert body["reason_code"] == "incomplete_command"
        assert body["detail"] == field
        assert field in body["message"]
        s.write_input.assert_not_called()
        with contextlib.closing(sqlite3.connect(hub.db.db_path)) as db:
            assert db.execute("SELECT count(*) FROM hub_v2_answer_claims").fetchone() == (0,)
            assert db.execute("SELECT count(*) FROM hub_v2_command_receipts").fetchone() == (0,)
            assert db.execute("SELECT count(*) FROM hub_v2_command_pending").fetchone() == (0,)
        # The refusal left nothing durable behind: a bare deny is refused with deny_reason_required
        # (still no claim), and denying with a concrete deny_reason succeeds.
        bare_deny = command("winner", command_id="cmd-deny-bare",
                            payload=dict(payload, option_index=1))
        reply = await client.post(API + "commands", headers=HEADERS, json=bare_deny)
        assert reply.status_code == 403, reply.text
        assert reply.json()["error"] == "deny_reason_required"
        assert reply.json()["code"] == "deny_reason_required"
        s.write_input.assert_not_called()
        with contextlib.closing(sqlite3.connect(hub.db.db_path)) as db:
            assert db.execute("SELECT count(*) FROM hub_v2_answer_claims").fetchone() == (0,)

        deny = command("winner", command_id="cmd-deny",
                       payload=dict(payload, option_index=1, deny_reason="命令被截断，请重新输出完整命令"))
        reply = await client.post(API + "commands", headers=HEADERS, json=deny)
        assert reply.status_code == 200, reply.text
        assert reply.json()["state"] == "succeeded"
        assert reply.json()["result"]["approval_action"] == "deny"
        assert reply.json()["result"]["deny_reason_delivery"] == "scheduled"
        s.write_input.assert_called_once_with("n")

    run_isolated(server_module, tmp_path, case)


def test_incomplete_command_refusal_precedes_principle_refusal(server_module, tmp_path):
    """Error precedence: an incomplete command is refused with its typed refusal even when the
    principle guard would also refuse (same check order as respond_to_interaction)."""

    async def case(hub, client):
        s, _ = setup(hub, "winner", {"options": APPROVE_OR_DENY})
        _make_escalated_approval(s)
        s.pending_interaction["metadata"]["command_truncated"] = True
        payload = dict(request_id="request-1", option_index=0, scope="once",
                       option_digest=digest(APPROVE_OR_DENY))
        reply = await client.post(API + "commands", headers=HEADERS,
                                  json=command("winner", payload=payload))
        assert reply.status_code == 403, reply.text
        body = reply.json()
        assert body["error"] == "incomplete_command_cannot_approve"
        assert body["reason_code"] == "incomplete_command"
        assert body["detail"] == "command_truncated"
        s.write_input.assert_not_called()
        with contextlib.closing(sqlite3.connect(hub.db.db_path)) as db:
            assert db.execute("SELECT count(*) FROM hub_v2_answer_claims").fetchone() == (0,)
            assert db.execute("SELECT count(*) FROM hub_v2_command_receipts").fetchone() == (0,)

    run_isolated(server_module, tmp_path, case)


def test_typed_refusal_after_claim_is_recorded_as_failed_and_releases_the_claim(server_module, tmp_path):
    """B6: a typed refusal raised by respond_to_interaction still releases the durable claim."""
    from session_manager import ApprovalPrincipleRequired

    async def case(hub, client):
        s, _ = setup(hub, "winner", {"options": APPROVE_OR_DENY})

        async def refuse(*args, **kwargs):
            raise ApprovalPrincipleRequired(
                "incomplete_command_cannot_approve: 这条审批请求的命令文本不完整或不可核验",
                reason_code="incomplete_command",
                detail="screen_command_clipped",
                code="incomplete_command_cannot_approve",
            )

        payload = dict(request_id="request-1", option_index=0, scope="once",
                       option_digest=digest(APPROVE_OR_DENY))
        with patch.object(hub, "respond_to_interaction", side_effect=refuse):
            reply = await client.post(API + "commands", headers=HEADERS,
                                      json=command("winner", payload=payload))
        assert reply.status_code == 200, reply.text
        body = reply.json()
        assert body["state"] == "failed"
        assert body["result"] == dict(
            error="incomplete_command_cannot_approve",
            code="incomplete_command_cannot_approve",
            reason_code="incomplete_command",
            detail="screen_command_clipped",
            message="incomplete_command_cannot_approve: 这条审批请求的命令文本不完整或不可核验",
            delivered=False,
            response_state="undelivered",
        )
        s.write_input.assert_not_called()
        with contextlib.closing(sqlite3.connect(hub.db.db_path)) as db:
            assert db.execute("SELECT count(*) FROM hub_v2_answer_claims").fetchone() == (0,)
            assert db.execute("SELECT count(*) FROM hub_v2_command_pending").fetchone() == (0,)
        # No claim survives: a fresh command id (on the revision the failed receipt left) can
        # answer the same request.
        reply = await client.post(API + "commands", headers=HEADERS,
                                  json=command("winner", command_id="cmd-answer",
                                               expected_revision=2, payload=payload))
        assert reply.status_code == 200, reply.text
        assert reply.json()["state"] == "succeeded"
        s.write_input.assert_called_once_with("y")

    run_isolated(server_module, tmp_path, case)


def test_incomplete_command_appearing_after_admission_races_to_a_typed_refusal(server_module, tmp_path):
    """B6: the admit snapshot was complete, the interaction turns incomplete before the key press.

    respond_to_interaction's own guard refuses it; the command is recorded as a failed answer
    with the typed fields, the claim is released and no key is written."""

    async def case(hub, client):
        s, _ = setup(hub, "winner", {"options": APPROVE_OR_DENY})
        original = hub.db.v2_command

        async def begin_then_truncate(operation, *args):
            result = await original(operation, *args)
            if operation == "begin":
                s.pending_interaction["metadata"]["command_truncated"] = True
            return result

        payload = dict(request_id="request-1", option_index=0, scope="once",
                       option_digest=digest(APPROVE_OR_DENY))
        with patch.object(hub.db, "v2_command", begin_then_truncate):
            reply = await client.post(API + "commands", headers=HEADERS,
                                      json=command("winner", payload=payload))
        assert reply.status_code == 200, reply.text
        body = reply.json()
        assert body["state"] == "failed"
        assert body["result"]["error"] == "incomplete_command_cannot_approve"
        assert body["result"]["reason_code"] == "incomplete_command"
        assert body["result"]["detail"] == "command_truncated"
        assert body["result"]["delivered"] is False
        s.write_input.assert_not_called()
        with contextlib.closing(sqlite3.connect(hub.db.db_path)) as db:
            assert db.execute("SELECT count(*) FROM hub_v2_answer_claims").fetchone() == (0,)
            assert db.execute("SELECT count(*) FROM hub_v2_command_pending").fetchone() == (0,)

    run_isolated(server_module, tmp_path, case)


def test_hub_v2_standalone_deny_reason_without_custom_allowed_and_filler_refusal(server_module, tmp_path):
    """Hub V2 allows standalone deny_reason even when meta.custom_allowed is False, refuses
    empty/filler deny_reason with 403 deny_reason_required before claiming, and rejects
    approving + deny_reason with 400."""

    async def case(hub, client):
        s, _ = setup(hub, "winner", {"options": APPROVE_OR_DENY})
        s.pending_interaction["metadata"]["custom_allowed"] = False
        base = dict(request_id="request-1", scope="once", option_digest=digest(APPROVE_OR_DENY))

        for cid, extra in (
            ("cmd-filler", dict(decision="deny", deny_reason="拒绝")),
            ("cmd-empty", dict(decision="deny", deny_reason="   ")),
            ("cmd-standalone-filler", dict(deny_reason="no")),
        ):
            refused = await client.post(
                API + "commands", headers=HEADERS,
                json=command("winner", command_id=cid, payload=dict(base, **extra)),
            )
            assert refused.status_code == 403, refused.text
            body = refused.json()
            assert body["error"] == "deny_reason_required"
            assert body["code"] == "deny_reason_required"
            assert body["reason_code"] == "deny_reason_required"
        s.write_input.assert_not_called()
        with contextlib.closing(sqlite3.connect(hub.db.db_path)) as db:
            assert db.execute("SELECT count(*) FROM hub_v2_answer_claims").fetchone() == (0,)

        conflict = await client.post(
            API + "commands", headers=HEADERS,
            json=command("winner", command_id="cmd-conflict",
                         payload=dict(base, option_index=0, deny_reason="不要删文件")),
        )
        assert conflict.status_code == 400, conflict.text
        s.write_input.assert_not_called()

        ok = await client.post(
            API + "commands", headers=HEADERS,
            json=command("winner", command_id="cmd-standalone",
                         payload=dict(base, deny_reason="不要执行该命令，改为只读排查")),
        )
        assert ok.status_code == 200, ok.text
        obody = ok.json()
        assert obody["state"] == "succeeded"
        assert obody["result"]["deny_reason_delivery"] == "scheduled"
        s.write_input.assert_called_once_with("n")

    run_isolated(server_module, tmp_path, case)


def test_hub_v2_standalone_deny_reason_refused_for_question_kind(server_module, tmp_path):
    """Standalone deny_reason on a question interaction must return 400 invalid before claiming
    or pressing any key (never falling back to option 1)."""

    async def case(hub, client):
        q_opts = [
            dict(label="Yes", action="once"),
            dict(label="No", action="deny"),
        ]
        s, _ = setup(hub, "winner", {"custom_allowed": True, "options": q_opts})
        assert s.pending_interaction["kind"] == "question"
        base = dict(request_id="request-1", scope="once", option_digest=digest(q_opts))
        for cid, reason in (("cmd-q-reason", "因为不安全"), ("cmd-q-ws", "   ")):
            reply = await client.post(
                API + "commands",
                headers=HEADERS,
                json=command("winner", command_id=cid, payload=dict(base, deny_reason=reason)),
            )
            assert reply.status_code == 400, reply.text
            assert reply.json()["error"] == "invalid"
        s.write_input.assert_not_called()
        with contextlib.closing(sqlite3.connect(hub.db.db_path)) as db:
            assert db.execute("SELECT count(*) FROM hub_v2_answer_claims").fetchone() == (0,)

    run_isolated(server_module, tmp_path, case)
