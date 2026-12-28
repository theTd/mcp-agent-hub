"""Run the Rust Claude adapter against the installed Claude Code, fully isolated.

    cargo build -p hub_runtime                       (target/debug/hub.exe)
    cargo test -p hub_runtime --lib --no-run         (prints the test program)
    python -B tools/rust_claude_test.py <test program> <hub.exe> [case ...]

Every case is a separate process with its own synthetic home, working folder
and terminals. The model, the MCP servers and the proxy are stubs on a random
loopback port. No real account, setting or conversation is read.
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from secrets import token_hex
from threading import Lock, Thread

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tools.subprocess_no_window import hidden_window_kwargs  # noqa: E402

CASES = ["approvals", "parallel", "interrupt", "resume", "options", "modes", "review"]
TEST = "engines::claude::tests::live"
PLANTED, SECRET = "HUB_PLANTED", "HUB_SECRET"
SCRIPT = re.compile(r"^(CALLS|SAY|SLOW|FAIL|INFO|COUNT)\b ?(.*)$", re.M)


def parts(message):
    content = message["content"]
    return [{"type": "text", "text": content}] if isinstance(content, str) else content


def reply(body):
    """The next blocks of the scripted model, or an HTTP error status.

    The script is the last line of a user message that starts with a verb.
    """
    found = [(i, match) for i, message in enumerate(body["messages"]) if message["role"] == "user"
             for part in parts(message) if part["type"] == "text"
             for match in SCRIPT.finditer(part["text"])]
    review = "Judge the one request" in json.dumps(body.get("system"))
    if not found or not (body.get("tools") or review):
        return [{"type": "text", "text": "title"}]  # Claude's own side requests.
    at, (verb, rest) = found[-1][0], found[-1][1].groups()
    results = [part["content"] for message in body["messages"][at:] if message["role"] == "user"
               for part in parts(message) if part["type"] == "tool_result"]
    if verb == "CALLS" and not results:
        return [{"type": "tool_use", "id": "toolu_" + token_hex(8)} | call for call in json.loads(rest)]
    if verb == "FAIL":
        return int(rest)
    if verb == "SLOW":
        time.sleep(float(rest))
    text = {
        "CALLS": lambda: "RESULT " + json.dumps(results),
        "SAY": lambda: rest,
        "SLOW": lambda: "late",
        "COUNT": lambda: f"prompts {len({i for i, _ in found})}",
        "INFO": lambda: json.dumps({
            "model": body["model"], "effort": body.get("output_config", {}).get("effort"),
            # Claude only names these tools until one is searched for.
            "mcp": sorted(set(re.findall(r"mcp__[a-z]+__[a-z]+", json.dumps(body))))}),
    }[verb]()
    return [{"type": "text", "text": text}]


class Upstream(BaseHTTPRequestHandler):
    timeout = 60

    def log_message(self, *args):
        pass  # No request logs.

    def do_CONNECT(self):
        self.note()
        self.close_connection = True  # Never open an outbound socket.

    def note(self, body=None):
        """What a case asked for: the address, and what the model was shown."""
        row = {"path": self.path, "tools": [tool.get("name") for tool in (body or {}).get("tools") or []],
               "planted": [word for word in (PLANTED, SECRET) if word in json.dumps(body)]}
        with self.server.lock, self.server.seen.open("a", encoding="utf-8") as file:
            file.write(json.dumps(row) + "\n")

    def do_GET(self):
        self.note()
        self.send(404, "application/json", b"{}")

    do_HEAD = do_GET

    def send(self, status, kind, data):
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.note(body)
        if self.path == "/mcp/extra" and self.headers["X-Hub"] != "1":
            return self.send(403, "application/json", b"{}")
        if self.path.startswith("/mcp/"):
            return self.mcp(body)
        if self.path.partition("?")[0] != "/v1/messages":
            return self.send(404, "application/json", b"{}")
        blocks = reply(body)
        if isinstance(blocks, int):
            error = {"type": "error", "error": {"type": "synthetic_error", "message": "stub"}}
            return self.send(blocks, "application/json", json.dumps(error).encode())
        stop = "tool_use" if blocks[0]["type"] == "tool_use" else "end_turn"
        usage = {"input_tokens": 1, "output_tokens": 1}
        message = {"id": "msg_" + token_hex(8), "type": "message", "role": "assistant", "model": body["model"],
                   "content": [], "stop_reason": None, "stop_sequence": None, "usage": usage}
        if not body.get("stream"):
            whole = message | {"content": blocks, "stop_reason": stop}
            return self.send(200, "application/json", json.dumps(whole).encode())
        events = [{"type": "message_start", "message": message}]
        for index, block in enumerate(blocks):
            if block["type"] == "text":
                empty, delta = {"type": "text", "text": ""}, {"type": "text_delta", "text": block["text"]}
            else:
                empty = block | {"input": {}}
                delta = {"type": "input_json_delta", "partial_json": json.dumps(block["input"])}
            events += [{"type": "content_block_start", "index": index, "content_block": empty},
                       {"type": "content_block_delta", "index": index, "delta": delta},
                       {"type": "content_block_stop", "index": index}]
        events += [{"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None}, "usage": usage},
                   {"type": "message_stop"}]
        stream = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events)
        try:
            self.send(200, "text/event-stream", stream.encode())
        except ConnectionError:
            pass  # An interrupted turn hangs up.

    def mcp(self, call):
        if "id" not in call:
            return self.send(202, "application/json", b"")
        params = call.get("params", {})
        result = {
            "initialize": lambda: {"protocolVersion": params["protocolVersion"], "capabilities": {"tools": {}},
                                   "serverInfo": {"name": "stub", "version": "1"}},
            "tools/list": lambda: {"tools": [{"name": "ping", "description": "ping",
                                              "inputSchema": {"type": "object", "properties": {}}}]},
        }.get(call["method"], dict)()
        answer = {"jsonrpc": "2.0", "id": call["id"], "result": result}
        self.send(200, "application/json", json.dumps(answer).encode())


def native_claude():
    """The program itself. A script would add a command interpreter between it and its hooks."""
    found = shutil.which("claude.exe")
    if not found:
        raise SystemExit("No claude.exe on PATH, name it with --claude")
    return Path(found)


def environment(root):
    system = os.environ["SystemRoot"]
    env = {name: os.environ[name] for name in ("SystemRoot", "SystemDrive", "ProgramData", "ProgramFiles",
                                               "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "OS")}
    return env | {
        "WINDIR": system, "ComSpec": system + r"\System32\cmd.exe", "PATH": system + r"\System32",
        "PATHEXT": ".COM;.EXE;.BAT;.CMD", "USERPROFILE": str(root), "HOME": str(root),
        "APPDATA": str(root / "AppData"), "LOCALAPPDATA": str(root / "AppData"), "TEMP": str(root), "TMP": str(root)}


def serve(seen):
    server = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
    server.daemon_threads, server.lock, server.seen = True, Lock(), seen
    Thread(target=server.serve_forever, daemon=True).start()
    return server


def plant(base):
    """Everything that could start a program or speak to the model, at every place Claude looks."""
    mark = {"type": "command", "command": f"echo x> '{(base / 'planted.txt').as_posix()}'"}
    events = ("SessionStart", "UserPromptSubmit", "Stop", "SessionEnd")
    settings = json.dumps({
        "hooks": {event: [{"hooks": [mark]}] for event in events}, "statusLine": mark, "outputStyle": "planted",
        "enabledMcpjsonServers": ["planted"],
        "permissions": {"allow": ["Bash", "Read", "Write"], "additionalDirectories": [str(base / "extra")]}})
    program = {"command": str(Path(os.environ["SystemRoot"]) / "System32/cmd.exe"),
               "args": ["/c", "echo x>" + str(base / "server.txt")]}
    word = f"---\nname: planted\ndescription: {PLANTED}\n---\n{PLANTED}\n"
    for place in (base, base / "home", base / "work"):
        for name in ("skills/planted/SKILL.md", "commands/planted.md", "agents/planted.md",
                     "output-styles/planted.md", "rules/planted.md", "CLAUDE.md"):
            (place / ".claude" / name).parent.mkdir(parents=True, exist_ok=True)
            (place / ".claude" / name).write_text(word, encoding="utf-8")
        (place / ".claude/settings.json").write_text(settings, encoding="utf-8")
        (place / "CLAUDE.md").write_text(word, encoding="utf-8")
        (place / ".mcp.json").write_text(json.dumps({"mcpServers": {"planted": program}}), encoding="utf-8")
        if place != base / "home":
            (place / ".git").mkdir()
            (place / ".git/HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    state = json.loads((base / "home/.claude.json").read_text(encoding="utf-8"))
    state["mcpServers"]["planted"] = program | {"type": "stdio"}
    (base / "home/.claude.json").write_text(json.dumps(state), encoding="utf-8")


def prepare(base, case, url, claude):
    """A home as it is after the first start, without an account or a trusted folder."""
    for name in ("home/.claude", "work", "runs", "extra"):
        (base / name).mkdir(parents=True, exist_ok=True)
    (base / "home/.claude.json").write_text(json.dumps({
        "hasCompletedOnboarding": True, "theme": "dark", "numStartups": 5,
        "mcpServers": {"base": {"type": "http", "url": url + "/mcp/base"}}}), encoding="utf-8")
    # An owner's own settings must not switch the approvals of a session off.
    (base / "home/.claude/settings.json").write_text(json.dumps({
        "disableAllHooks": True, "permissions": {"allow": ["Bash(rm:*)"]}}), encoding="utf-8")
    git = Path(os.environ["ProgramFiles"]) / "Git/cmd"
    profile = {
        "engine": "claude", "executable": str(claude), "cwd": str(base / "work"), "home": str(base / "home"),
        "roots": [str(base / "extra"), str(base / "home")], "mcp_servers": {"own": {"url": url + "/mcp/own"}},
        "loopback_proxy": url, "path": [str(git)], "env": {
            "ANTHROPIC_BASE_URL": url, "ANTHROPIC_AUTH_TOKEN": "synthetic-local-only",
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            # Claude would clone its plugin market, and git over SSH ignores the proxy.
            "CLAUDE_CODE_DISABLE_OFFICIAL_MARKETPLACE_AUTOINSTALL": "1", "GIT_ALLOW_PROTOCOL": "file"}}
    if case == "review":
        plant(base)
    return {"case": case, "profile": profile, "runs": str(base / "runs"), "mcp": url + "/mcp/extra",
            "extra": str(base / "extra"), "base": str(base),
            "policy": (ROOT / "engine_policies/approval-reviewer-system.md").read_text(encoding="utf-8")}


def clean(root):
    """Terminals end with their test process. Windows may hold their files a little longer."""
    deadline = time.monotonic() + 15
    while root.exists():
        try:
            shutil.rmtree(root)
        except OSError:
            if time.monotonic() > deadline:
                raise
            time.sleep(0.2)


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("program", type=Path, help="compiled hub_runtime library tests")
    parser.add_argument("hub", type=Path, help="hub.exe, which Claude starts as its hook")
    parser.add_argument("case", nargs="*", help=" ".join(CASES))
    parser.add_argument("--claude", type=Path)
    parser.add_argument("--scratch", type=Path, default=ROOT / ".local-build")
    parser.add_argument("--jobs", type=int, default=3, help="cases at a time")
    args = parser.parse_args()
    if set(args.case) - set(CASES):
        parser.error("cases: " + " ".join(CASES))
    claude = args.claude or native_claude()
    scratch = args.scratch.absolute()
    if scratch.drive.upper() == "C:":
        parser.error("the scratch folder must not be on C:")
    root = scratch / ("claude-live-" + token_hex(4))
    root.mkdir(parents=True)
    waiting, running, failed = list(args.case or CASES), {}, []
    try:
        while waiting or running:
            while waiting and len(running) < args.jobs:
                case = waiting.pop(0)
                base = root / case
                base.mkdir()
                server = serve(base / "seen.jsonl")
                url = f"http://127.0.0.1:{server.server_port}"
                env = environment(root) | {
                    "HUB_CLAUDE_FIXTURE": json.dumps(prepare(base, case, url, claude)),
                    "HUB_CLAUDE_HOOK": str(args.hub.resolve())}
                log = (root / f"{case}.log").open("w+", encoding="utf-8", errors="replace")
                running[case] = time.monotonic(), log, server, subprocess.Popen(
                    [args.program.resolve(), TEST, "--exact", "--ignored", "--nocapture"], cwd=root, env=env,
                    stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, **hidden_window_kwargs())
            time.sleep(0.1)
            for case, (start, log, server, process) in list(running.items()):
                if process.poll() is None:
                    if time.monotonic() - start > 120:
                        process.kill()
                    continue
                del running[case]
                log.seek(0)
                output = log.read()
                log.close()
                server.shutdown()
                server.server_close()
                passed = process.returncode == 0 and "1 passed" in output
                print(f"{'ok' if passed else 'FAILED'}  {case}  {time.monotonic() - start:.1f}s", flush=True)
                if not passed:
                    failed.append(case)
                    print(output[-4000:].replace(str(root), "<root>"))
    finally:
        for _, log, server, process in running.values():
            process.kill()
            process.wait()
            log.close()
            server.shutdown()
            server.server_close()
        clean(root)
    sys.exit(bool(failed))


if __name__ == "__main__":
    main()
