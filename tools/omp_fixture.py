"""One-turn Windows smoke test. Run python -B tools/omp_fixture.py in a TTY.
Check for exactly 'echo HUB_OK', press Ctrl+Q (once) or Esc (deny), then
Ctrl+D after the final reply. The CLI checks the native records before cleanup.

Or use `with omp_fixture() as fx:` and launch fx.argv in fx.cwd with fx.env
as the *entire* child environment. fx.base_argv omits Hub's approval flags,
session directory and task. Stop the child before leaving the block.
"""

import json
import os
import shutil
import subprocess
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import mkdtemp
from threading import Thread


ROOT = Path(__file__).resolve().parents[1]
POLICIES = ROOT / "engine_policies"
TASK = "Run echo HUB_OK once and report its result."
COMMAND = "echo HUB_OK"
CALL_ID = "call_hub_echo"
MODEL = "hub-echo"
DENIED = "Tool call denied by user: bash"


class _Upstream(BaseHTTPRequestHandler):
    timeout = 5

    def do_CONNECT(self):
        # Sink OMP's background catalog checks. Never open an outbound socket.
        self.close_connection = True

    def do_GET(self):
        self.send_response(404)
        self.end_headers()

    def log_message(self, *args):
        pass  # No request or proxy logs.

    def do_POST(self):
        if self.path != "/v1/chat/completions" or self.headers.get("Host") != self.server.authority:
            return self.send_error(404)
        try:
            size = int(self.headers["Content-Length"])
            if not 0 < size <= 2**20:
                return self.send_error(413)
            body = json.loads(self.rfile.read(size))
            if body["model"] != MODEL or body["stream"] is not True:
                return self.send_error(400)
            last = body["messages"][-1]
            if last["role"] == "user":
                function = {"name": "bash", "arguments": json.dumps({"command": COMMAND})}
                delta = {"tool_calls": [{"index": 0, "id": CALL_ID, "type": "function", "function": function}]}
                finish = "tool_calls"
            elif last["role"] == "tool" and last["tool_call_id"] == CALL_ID:
                result = last["content"].strip()
                delta = {"content": {"HUB_OK": "HUB_OK", DENIED: "HUB_DENIED"}.get(result, "HUB_ERROR")}
                finish = "stop"
            else:
                return self.send_error(400)
        except (IndexError, KeyError, AttributeError, TypeError, ValueError):
            return self.send_error(400)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for part, reason in [({"role": "assistant"}, None), (delta, None), ({}, finish)]:
            chunk = {"id": "chatcmpl-hub", "object": "chat.completion.chunk", "model": MODEL,
                     "created": 1, "choices": [{"index": 0, "delta": part, "finish_reason": reason}]}
            self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
        self.wfile.write(b"data: [DONE]\n\n")


@dataclass
class OmpFixture:
    cwd: Path
    env: dict[str, str]
    base_argv: list[str]
    session_dir: Path
    approval_log: Path

    @property
    def argv(self):
        return [*self.base_argv, "--approval-mode=write", f"--config={POLICIES / 'omp-approval.yml'}",
                f"--extension={POLICIES / 'omp_approval_event_log.ts'}", f"--session-dir={self.session_dir}", TASK]

    def verify(self):
        """Check one complete interactive turn, independent of the screen."""
        def rows(path):
            return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

        loaded, asked, resolved = rows(self.approval_log)
        transcript, = self.session_dir.glob("*.jsonl")
        records = rows(transcript)
        session, = (r for r in records if r["type"] == "session")
        user, call, result, final = (r["message"] for r in records if r["type"] == "message")
        tool, = call["content"]
        approved = resolved["approved"]
        answer = "HUB_OK" if approved else "HUB_DENIED"
        if not (
            loaded["event"] == "extension_loaded" and loaded["pid"] == asked["pid"] == resolved["pid"]
            and asked["event"] == "tool_approval_requested" and asked["approval_mode"] == "write"
            and resolved["event"] == "tool_approval_resolved" and isinstance(approved, bool)
            and asked["omp_session_id"] == resolved["omp_session_id"] == session["id"]
            and asked["call_id"] == resolved["call_id"] == tool["id"] == result["toolCallId"] == CALL_ID
            and asked["tool_name"] == resolved["tool_name"] == tool["name"] == result["toolName"] == "bash"
            and user["role"] == "user" and call["role"] == "assistant" and call["stopReason"] == "toolUse"
            and tool["type"] == "toolCall" and tool["arguments"] == {"command": COMMAND}
            and result["role"] == "toolResult" and result["isError"] is (not approved)
            and result["content"][0]["text"].strip() == ("HUB_OK" if approved else DENIED)
            and final["role"] == "assistant" and final["stopReason"] == "stop"
            and final["content"] == [{"type": "text", "text": answer}]
        ):
            raise ValueError("Native OMP approval, tool result and answer disagree")
        return answer


def _prepare(root, url):
    exe = shutil.which("omp.exe")
    if not exe:
        raise RuntimeError("Install-free test requires omp.exe on PATH")
    home, temp, cwd = root / "home", root / "tmp", root / "work"
    agent = home / ".omp" / "agent"
    sessions, log = root / "sessions", root / "approval.jsonl"
    for directory in (agent, temp, cwd, sessions):
        directory.mkdir(parents=True)
    # JSON is valid YAML. The additional pattern extends the shipped overlay.
    config = {
        "disabledProviders": [
            "ollama", "lm-studio", "llama.cpp", "local", "web", "vllm", "litellm",
            "alibaba-coding-plan", "charm-hyper", "kilo", "commandcode", "venice", "zenmux",
        ],
        "startup": {"checkUpdate": False, "setupWizard": False, "quiet": True, "changelogMode": "hidden"},
        "update": {"auto": False}, "marketplace": {"autoUpdate": "off"},
        "mcp": {"enableProjectConfig": False, "shared": False},
        "git": {"enabled": False, "childRepoDiscovery": False},
        "bash": {"patterns": [{"match": COMMAND, "approval": "prompt"}]},
    }
    provider = {"auth": "none", "api": "openai-completions", "baseUrl": url + "/v1",
                "models": [{"id": MODEL, "name": MODEL, "contextWindow": 65536, "maxTokens": 2048}]}
    (agent / "config.yml").write_text(json.dumps(config), encoding="utf-8")
    (agent / "models.yml").write_text(json.dumps({"providers": {"fixture": provider}}), encoding="utf-8")
    system = Path(os.environ["SystemRoot"])
    env = {
        "SystemRoot": str(system), "WINDIR": str(system), "ComSpec": str(system / "System32/cmd.exe"),
        "PATH": str(system / "System32"), "PATHEXT": ".EXE;.COM;.BAT;.CMD",
        "GIT_INSTALL_ROOT": str(Path(os.environ["ProgramFiles"]) / "Git"),
        "GIT_CEILING_DIRECTORIES": str(root), "GIT_CONFIG_NOSYSTEM": "1",
        "USERPROFILE": str(home), "HOME": str(home), "LOCALAPPDATA": str(home / "local"),
        "APPDATA": str(home / "roaming"), "TEMP": str(temp), "TMP": str(temp), "TMPDIR": str(temp),
        "BUN_INSTALL_CACHE_DIR": str(home / "cache"), "DO_NOT_TRACK": "1",
        "PI_CODING_AGENT_DIR": str(agent), "PI_BASH_NO_LOGIN": "1", "PI_NO_INTENT": "1",
        "OMP_SKIP_SETUP": "1", "PI_NO_DESKTOP_NOTIFY": "1", "HUB_OMP_APPROVAL_LOG": str(log),
        "OMP_DAEMON_DIR": str(root / "daemon"), "OMP_DAEMON_IDLE_GRACE_MS": "300",
        "OMP_DAEMON_RESUME_LEASE_GRACE_MS": "500",
        "HTTP_PROXY": url, "HTTPS_PROXY": url, "ALL_PROXY": url, "PI_PROXY": url, "NO_PROXY": "127.0.0.1",
        "OLLAMA_BASE_URL": url, "LM_STUDIO_BASE_URL": url, "LLAMA_CPP_BASE_URL": url,
    }
    argv = [exe, "--offline", "--no-title", "--no-judge", "--no-spotlight", "--no-lsp",
            "--no-skills", "--no-rules", "--no-context-files", "--no-extensions", "--no-prewalk",
            "--no-pty", "--tools=bash", "--model=fixture/" + MODEL, "--thinking=off"]
    return OmpFixture(cwd, env, argv, sessions, log)


@contextmanager
def omp_fixture():
    base = ROOT / ".local-build"
    if base.resolve() != base or base.drive.upper() == "C:":
        raise RuntimeError("Expected a local worktree scratch directory outside C:")
    base.mkdir(exist_ok=True)
    with ThreadingHTTPServer(("127.0.0.1", 0), _Upstream) as server:
        server.authority = f"127.0.0.1:{server.server_port}"
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        root = Path(mkdtemp(prefix="omp-fixture-", dir=base))
        try:
            yield _prepare(root, "http://" + server.authority)
        finally:
            server.shutdown()
            thread.join()
            # The private OMP daemon can keep its native DLL mapped briefly.
            deadline = time.monotonic() + 10
            while root.resolve() == root and root.parent == base:
                try:
                    shutil.rmtree(root)
                    break
                except PermissionError:
                    if time.monotonic() > deadline:
                        raise
                    time.sleep(0.2)
            else:
                raise RuntimeError("Fixture directory changed during the run")


if __name__ == "__main__":
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        sys.exit("Use an interactive terminal for native OMP approvals")
    with omp_fixture() as fx:
        code = subprocess.call(fx.argv, env=fx.env, cwd=fx.cwd)
        if code:
            sys.exit(code)
        try:
            print("Verified", fx.verify())
        except (OSError, ValueError, KeyError, IndexError, TypeError):
            sys.exit("Missing or inconsistent native OMP approval, result or final answer")
