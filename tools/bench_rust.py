"""The Rust side of bench_terminal.py: hub.exe through its public HTTP, and a simulated Claude.

`shell` (all scenarios but burst-agent) runs the unchanged engine of bench_fixture.py under the owner's `pwsh` profile. That
adapter always passes PowerShell flags, so cmd.exe carries the engine and is counted apart.
`agent` (burst-agent) writes the same output from a process that also keeps Claude's transcript and starts
the hook that Claude would start. Approval and completion then take the product's own way,
which includes the detection that the old baseline skipped, so it is never paired with it. No model, account or real engine.
"""
import asyncio
import hashlib
import json
import os
import secrets
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

sys.path[:0] = [str(p) for p in Path(__file__).resolve().parents[:2]]
import bench_fixture as fixture
from bench_fixture import request, require
from tools.subprocess_no_window import hidden_window_kwargs

ROOT = fixture.ROOT.with_name("paired-rust")
CREATE_SUSPENDED = 4
# Every step of a session, so that a lost or repeated one is found.
STEPS = {"shell": ["spawn_accepted", "started", "close_requested", "archived"],
         "agent": ["spawn_accepted", "started", "approval_requested", "answer_claimed",
                   "approval_resolved", "turn_ended", "close_requested", "archived"]}
COMMITS = {"ask": "approval_requested", "done": "turn_ended"}


def publish(path, text):
    temp = path.with_suffix(".tmp")
    temp.write_text(text)
    temp.rename(path)


def wall_offset():
    """Unix time minus perf_counter, read at a tick: time.time() may only move every 16 ms."""
    old = time.time()
    while (now := time.time()) == old:
        pass
    return now - time.perf_counter()


class RustHub:
    runtime, root, server = "rust", ROOT, None

    def __init__(self, exe, python, scenario):
        self.exe, self.python, self.scenario = exe, python, scenario
        self.engine = "agent" if scenario == "burst-agent" else "shell"
        self.token, self.handles, self.signals = secrets.token_hex(24), {}, {}
        self.identity = dict(runtime=self.runtime, engine=self.engine, build=exe.parent.name,
                             hub_sha256=hashlib.sha256(exe.read_bytes()).hexdigest())

    # The process. ------------------------------------------------------------

    def launch(self, work, env):
        home = work / "home"
        home.mkdir()
        for var, folder in (("APPDATA", "appdata"), ("LOCALAPPDATA", "localappdata")):
            sub = work / folder
            sub.mkdir(exist_ok=True)
            env[var] = str(sub)
        run = [self.python, *fixture.FLAGS]
        if self.engine == "agent":
            engine, command = "claude", [*run, str(Path(__file__).resolve()), "agent"]
        else:
            engine = "pwsh"
            command = [str(Path(env["SystemRoot"]) / "System32/cmd.exe"), "/d", "/c", *run, fixture.__file__, "engine"]
            # Everything after /c is one unquoted command line.
            require(not any(c in part for part in command for c in ' "&|<>^%()'), "path needs quoting")
        profile = dict(engine=engine, executable=command[0], args=command[1:], cwd=str(work), home=str(home))
        config = dict(v=1, actor="desktop", token=self.token, profiles=dict(bench=profile),
                      concurrency=dict(engines=dict(claude=fixture.SCENARIOS["burst"][0])))
        (work / "profile.json").write_text(json.dumps(config), encoding="utf-8")
        args = [str(self.exe), "serve", "--shutdown-on-stdin-close", "--listen", "127.0.0.1:0",
                "--profile", str(work / "profile.json"), "--data-dir", str(work / "data")]
        # Suspended until it belongs to the Job, as the old Hub waits for its start line.
        return args, env, CREATE_SUSPENDED

    def begin(self, proc, resume):
        resume()

    def address(self, line):
        self.base = json.loads(line)["base_url"]
        return self.base, {"Authorization": "Bearer " + self.token}

    async def check(self, client, pid):
        profile, = (await request(client, "/api/profiles"))["profiles"]
        limit = fixture.SCENARIOS["burst"][0]
        require(profile["id"] == "bench" and profile["available"]
                and (self.engine == "shell" or profile["limit"] == limit), f"profile refused: {profile}")

    def stop(self, proc):
        """The regular shutdown. Whatever it leaves in the Job is a leak."""
        proc.stdin.close()
        require(proc.wait(20) == 0, f"hub.exe exit code {proc.returncode}")

    # Sessions. ----------------------------------------------------------------

    async def command(self, client, action, target=None, **payload):
        body = dict(v=1, command_id="bench-" + uuid.uuid4().hex, action=action, payload=payload)
        reply = await request(client, "/api/commands", "POST", json=body | ({"target": target} if target else {}))
        async with asyncio.timeout(20):
            while reply["state"] in ("starting", "closing", "unconfirmed"):
                await asyncio.sleep(.05)
                reply = await request(client, "/api/commands/" + body["command_id"])
        return reply

    async def spawn(self, client, directory, index):
        reply = await self.command(client, "spawn_subagent", agent_type="bench", task=str(index),
                                   leaf_worker=self.engine == "agent", cwd=str(directory))
        require(reply["state"] == "accepted", f"spawn {reply['state']}: {reply.get('error')}")
        self.directory = directory
        self.handles[reply["session_id"]] = reply["wait_handle"]
        return reply["session_id"]

    async def ticket(self, client, sid):
        reply = await request(client, f"/api/sessions/{sid}/terminal-ticket", "POST")
        return reply["url"], self.base

    async def stats(self, client, pid):
        rows = (await request(client, "/api/sessions?limit=200"))["sessions"]
        rows = [row for row in rows if not row["archived"]]
        require(all(row["session_id"] in self.handles for row in rows), "foreign session")
        return dict(sessions=len(rows), active=sum(row["status"] in ("running", "done") for row in rows))

    async def drops(self, client):
        """Bytes that slow terminal clients lost since the start. None until hub.exe reports them."""
        return (await request(client, "/health")).get("socket_dropped_bytes")

    async def close(self, client, sid):
        reply = await self.command(client, "terminate_subagent", {"session_id": sid})
        require(reply["state"] == "closed", f"close {reply['state']}")

    async def audit(self, client, output):
        """After the measurement: the durable steps of every session, and when they were committed."""
        for sid in self.handles:
            events = (await request(client, "/api/archive/" + sid))["events"]
            kinds = [e["kind"] for e in events if e["kind"] != "insights"]
            require(kinds == STEPS[self.engine], f"unexpected steps: {kinds}")
            for state, batch in self.signals.items():
                at = next(e["at_ms"] for e in events if e["kind"] == COMMITS[state])
                batch["commit_ms"].append(round((at / 1000 - self.offset - batch["due"]) * 1000, 3))
        for batch in self.signals.values():
            del batch["due"]
        output["steps"] = {kind: len(self.handles) for kind in STEPS[self.engine]}
        self.handles, self.signals = {}, {}

    # Notifications. --------------------------------------------------------------

    async def notify(self, client, start):
        """Time from the moment the engines act until the reply of every long poll."""
        self.offset = wall_offset()

        async def receive(state, sid, handle):
            sent = time.perf_counter()
            reply = await request(client, f"/api/wait/{handle}?timeout=15")
            at = time.perf_counter()
            require(reply["state"] == state and reply["session_id"] == sid, f"expected {state}, got {reply['state']}")
            return sent, at, reply

        for state in COMMITS:
            async with asyncio.TaskGroup() as group:
                waiting = [group.create_task(receive(state, *item)) for item in self.handles.items()]
                await asyncio.sleep(0)
                due = time.perf_counter() + 1
                publish(self.directory / state, str(due))
            replies = [t.result() for t in waiting]
            require(all(sent < due - .5 and at > due for sent, at, _ in replies), "a wait was not open in time")
            self.signals[state] = dict(at=round(due - start, 5), due=due, commit_ms=[],
                                       ms=[round((at - due) * 1000, 3) for _, at, _ in replies])
            if state == "ask":
                cards = [reply["requests"] for *_, reply in replies]
                require(all(len(c) == 1 and c[0]["command"].startswith("echo BENCH_") for c in cards)
                        and len({c[0]["command"] for c in cards}) == len(cards), "wrong approval cards")
                answers = await asyncio.gather(*(self.command(
                    client, "respond_to_subagent", {k: card[k] for k in ("session_id", "request_id")},
                    decision="approve") for card, in cards))
                require(all(a["state"] == "confirmed" for a in answers), "approval not confirmed")
            else:
                texts = {reply["final_response"] for *_, reply in replies}
                require(texts == {f"ok {i}" for i in range(len(replies))}, "wrong results")
        return self.signals


# The simulated Claude. ------------------------------------------------------------

class Agent:
    """One Claude turn: a prompt, one approved command and an answer, on the driver's signal."""

    def __init__(self, argv):
        self.prompt = argv[-1]
        self.index = int(self.prompt.splitlines()[-1])
        self.session = argv[argv.index("--session-id") + 1]
        settings = next(a.partition("=")[2] for a in argv if a.startswith("--settings="))
        self.hook, = json.loads(settings)["hooks"]["PermissionRequest"][0]["hooks"]
        folder = Path(os.environ["USERPROFILE"]) / ".claude/projects/bench"
        folder.mkdir(parents=True, exist_ok=True)
        self.record = folder / f"{self.session}.jsonl"

    def write(self, *rows):
        common = dict(sessionId=self.session, isSidechain=False)
        with self.record.open("a", encoding="utf-8") as f:
            f.write("".join(json.dumps(common | row) + "\n" for row in rows))

    def begin(self):
        self.write(dict(type="user", promptSource="typed", message=dict(content=self.prompt)))
        # Agents start at 160x48. The console then asks for the size of the baseline.
        end = time.perf_counter() + 15
        while list(os.get_terminal_size(1)) != fixture.plan("idle", True)["screen"]:
            require(time.perf_counter() < end, "terminal was not resized")
            time.sleep(.05)
        threading.Thread(target=self.turn, daemon=True).start()

    def wait(self, signal):
        path = Path(signal)
        while not path.exists():
            time.sleep(.05)
        time.sleep(max(0, float(path.read_text()) - time.perf_counter()))

    def turn(self):
        call, tool = "toolu_" + self.session, dict(command=f"echo BENCH_{self.index}")
        self.wait("ask")
        self.write(dict(type="assistant", message=dict(id="m1", stop_reason="tool_use", content=[
            dict(type="tool_use", id=call, name="Bash", input=tool)])))
        payload = dict(hook_event_name="PermissionRequest", session_id=self.session, cwd=os.getcwd(),
                       tool_name="Bash", tool_input=tool)
        reply = subprocess.run([self.hook["command"], *self.hook["args"]], input=json.dumps(payload).encode(),
                               stdout=subprocess.PIPE, check=True, **hidden_window_kwargs()).stdout
        decision = json.loads(reply)["hookSpecificOutput"]["decision"]["behavior"]
        self.write(dict(type="attachment", attachment=dict(
                       type="hook_permission_decision", toolUseID=call, decision=decision)),
                   dict(type="user", message=dict(content=[
                       dict(type="tool_result", tool_use_id=call, content="simulated")])))
        self.wait("done")
        self.write(dict(type="assistant", message=dict(id="m2", stop_reason="end_turn", content=[
                       dict(type="text", text=f"ok {self.index}")])),
                   dict(type="system", subtype="turn_duration"))


if __name__ == "__main__" and sys.argv[1] == "agent":
    simulated = Agent(sys.argv)
    fixture.engine(simulated.index, simulated.begin)
