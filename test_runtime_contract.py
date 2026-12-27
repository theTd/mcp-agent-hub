"""Legacy adapter and replay inputs. Run with python -I -B tools/runtime_contract.py."""
import asyncio
from contextlib import asynccontextmanager
from datetime import datetime
import importlib.util
import json
import os
from pathlib import Path
import socket
import sys
from unittest.mock import patch

import httpx
import pytest
import uvicorn
from websockets.asyncio.client import connect

import test_hub_v2_commands as v2
from test_hub_persistence import is_replay_end


ROOT = Path(__file__).resolve().parent
server_module = v2.server_module


def test_approval_grants(server_module, tmp_path, monkeypatch):
    """ASGI fixture. A different scope or target cannot spend the owner's answer."""
    monkeypatch.setattr(v2.commands, "now", lambda: datetime.fromisoformat(v2.NOW))

    async def case(hub, client):
        session, _ = v2.setup(hub, "winner", {})
        for change in (dict(allowed_scopes=["Q"]), dict(allowed_targets=["s-2"])):
            grant = dict(v2.GRANT, actor="other", **change)
            monkeypatch.setenv("HUB_API_V2_TOKENS", json.dumps({"other": grant}))
            reply = await client.post(v2.API + "commands", headers={"Authorization": "Bearer other"},
                                      json=v2.command("winner", actor="other"))
            assert reply.status_code == 403 and reply.json()["error"] == "forbidden"
            session.write_input.assert_not_called()
        grants = {"service": v2.GRANT, "peer": dict(v2.GRANT, actor="peer")}
        monkeypatch.setenv("HUB_API_V2_TOKENS", json.dumps(grants))
        await v2.send(client, "winner")
        session.write_input.assert_called_once()
        # Even a peer with matching grant scope and target has a separate receipt namespace.
        receipt = v2.API + "commands/" + v2.command("winner")["command_id"]
        assert (await client.get(receipt, headers=v2.HEADERS)).status_code == 200
        assert (await client.get(receipt, headers={"Authorization": "Bearer peer"})).status_code == 404

    v2.run_isolated(server_module, tmp_path, case)


@asynccontextmanager
async def legacy_server(home):
    """A fresh app and SQLite writer on each start. Disable installed CLI discovery."""
    from session_manager import HubSessionManager

    with socket.socket() as sock, patch.dict(os.environ, {}):
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        os.environ["HUB_PORT"] = str(port)
        spec = importlib.util.spec_from_file_location("contract_server", ROOT / "server.py")
        server = importlib.util.module_from_spec(spec)
        with patch.object(HubSessionManager, "_initial_discovery", lambda h: h._discovery_ready.set()):
            spec.loader.exec_module(server)
        assert server.DATA_DIR == home and server.PROFILES_PATH == home / "profiles.json"
        app = uvicorn.Server(uvicorn.Config(server.app, log_level="error", access_log=False))
        task = asyncio.create_task(app.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(10):
                while not app.started:
                    if task.done():
                        await task
                        pytest.fail("server exited before startup")
                    await asyncio.sleep(0.02)
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", trust_env=False) as client:
                health = (await client.get("/health")).raise_for_status().json()
                assert health["hub_port"] == port and health["active_sessions"] == 0
                # Console launches do not issue a parent handle. Seed one as the MCP adapter does.
                yield client, server._wait_contract
        finally:
            app.should_exit = True
            await asyncio.wait_for(task, 15)


@asynccontextmanager
async def terminal(client, sid):
    ticket = (await client.get(f"/api/sessions/{sid}/terminal-ticket")).raise_for_status().json()
    port = (await client.get("/health")).json()["terminal_ws"]["port"]
    assert ticket["url"].startswith(f"ws://127.0.0.1:{port}/")
    async with connect(ticket["url"], proxy=None) as ws:
        yield ws


async def history(client):
    rows = (await client.get("/api/history/sessions")).raise_for_status().json()["sessions"]
    return [(r["session_id"], r["status"], r["exit_code"]) for r in rows]


async def exercise(client, home, issue_wait):
    """HTTP and WS observations. The child prints READY, then exits with the supplied code."""
    create = dict(profile_id="probe", cwd=str(home))
    denied = await client.post("/api/sessions", json=dict(create, profile_id="missing"))
    assert denied.status_code == 400 and await history(client) == []
    expected = []
    for code, status in [(0, "exited"), (7, "crashed")]:
        response = await client.post("/api/sessions", json=create)
        assert response.status_code == 200, response.text
        session = response.json()["session"]
        sid = session["session_id"]
        assert session["process_alive"]
        wait = await issue_wait([sid], turn_ids={sid: session["turn_id"]})
        url = f"/api/wait/{wait['wait_handle']}"
        waiting = (await client.get(url, params={"timeout": 0.1})).raise_for_status().json()
        assert waiting["state"] == "waiting"
        async with asyncio.timeout(10):
            async with terminal(client, sid) as ws:
                seen = ""
                while "READY" not in seen:
                    seen += await ws.recv()
                ws.transport.abort()
            async with terminal(client, sid) as ws:
                replay = ""
                while not is_replay_end(frame := await ws.recv()):
                    replay += frame
                assert "READY" in replay
                await ws.send(json.dumps({"type": "input", "data": f"{code}\r"}))
                # Even a clean exit without an answer must not count as successful work.
                settled = (await client.get(url, params={"timeout": 4})).raise_for_status().json()
                assert settled["state"] == "failed"
            expected.insert(0, (sid, status, code))
            while await history(client) != expected:
                await asyncio.sleep(0.05)
    return expected


def test_process_reconnect_and_history():
    home = Path.cwd()
    if home.parent != ROOT / ".local-build" / "runtime-contract" or Path.home() != home:
        pytest.skip("use tools/runtime_contract.py for an isolated home and PATH")
    profile = dict(engine="generic", kind="tui", command=sys.executable,
                   args=["-I", "-B", "-u", "-c", "print('READY'); raise SystemExit(int(input()))"])
    (home / "profiles.json").write_text(json.dumps({"profiles": {"probe": profile}}), encoding="utf-8")

    async def run():
        async with legacy_server(home) as (client, issue_wait):
            expected = await exercise(client, home, issue_wait)
        async with legacy_server(home) as (client, _):
            stored = await history(client)
            assert stored == expected
            print("reopened history", [(status, code) for _, status, code in stored])

    asyncio.run(run())
