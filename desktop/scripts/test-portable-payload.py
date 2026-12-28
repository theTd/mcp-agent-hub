"""Headless check of a built portable EXE: what it unpacks, and how its hub.exe serves, restarts and stops.

    python -B desktop/scripts/test-portable-payload.py --exe <portable.exe> [--package-only]

Starts no window, no engine and nothing outside its own temporary directory. Python is only the test
driver here: the EXE and the hub run with a PATH that has none. `--package-only` skips the service
half, for a package whose hub.exe does not have the desktop interface yet.
"""
import argparse
import ctypes
import hashlib
import http.client
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import time

REPO = Path(__file__).resolve().parents[2]
HUB = "terminal-core/target/release/hub.exe"
OTHER_EDITION = b"local.mcp-agent-hub.rust-desktop"
NO_WINDOW = subprocess.CREATE_NO_WINDOW
PORTABLE = Path("Local/mah-r/portable")
APP = Path("Local/mcp-agent-hub-rust-portable")


def check(condition, message):
    if not condition:
        raise AssertionError(message)
    print("PASS:", message, flush=True)


def isolated_env(root):
    """A bare machine: system tools only, no network, and leftovers of the Python edition."""
    keep = ("SystemRoot", "SystemDrive", "windir", "ComSpec", "PATHEXT", "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE")
    env = {name: os.environ[name] for name in keep if name in os.environ}
    temp = root / "Temp"
    temp.mkdir()
    env.update(
        PATH=str(Path(os.environ["SystemRoot"]) / "System32"), TEMP=str(temp), TMP=str(temp),
        USERPROFILE=str(root), APPDATA=str(root / "Roaming"), LOCALAPPDATA=str(root / "Local"),
        HTTP_PROXY="http://127.0.0.1:1", HTTPS_PROXY="http://127.0.0.1:1",
        AGENT_HUB_REPO="Q:\\old-repository", AGENT_HUB_PYTHON="Q:\\missing.exe", AGENT_HUB_PORT="invalid",
        HUB_TOKEN="foreign-credential-0001", PYTHONHOME="Q:\\missing",
    )
    return env


def free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def descendants(pid):
    """{pid: (name, command line)} of everything below `pid`."""
    query = "Get-CimInstance Win32_Process | Select-Object ProcessId, ParentProcessId, Name, CommandLine | ConvertTo-Json -Compress"
    listed = subprocess.run(["powershell", "-NoProfile", "-Command", "[Console]::OutputEncoding=[Text.Encoding]::UTF8;" + query],
                            capture_output=True, check=True, timeout=60, creationflags=NO_WINDOW)
    rows, found, parents = json.loads(listed.stdout), {}, {pid}
    while parents:
        level = {r["ProcessId"]: (r["Name"].lower(), r["CommandLine"] or "") for r in rows if r["ParentProcessId"] in parents and r["ProcessId"] not in found}
        found.update(level)
        parents = set(level)
    return found


def alive(pid):
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.restype = ctypes.c_void_p
    handle = kernel.OpenProcess(0x100000, False, pid)  # SYNCHRONIZE
    if not handle:
        return False
    try:
        return kernel.WaitForSingleObject(ctypes.c_void_p(handle), 0) != 0
    finally:
        kernel.CloseHandle(ctypes.c_void_p(handle))


def tree(root):
    return {p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest() for p in root.rglob("*") if p.is_file()}


def check_package(source_exe, root, env):
    # The identifier in the configuration compiled in. The wrong one ended the app right after its start.
    check(OTHER_EDITION not in source_exe.read_bytes(), "the EXE carries the portable configuration, not the other edition's")
    old = root / "Local/mcp-agent-hub-portable/portable/data/hub_state.db"
    old.parent.mkdir(parents=True)
    old.write_bytes(b"live data of the Python edition")
    exe = root / "中文 空格" / "Agent Hub.exe"
    exe.parent.mkdir()
    shutil.copy2(source_exe, exe)

    def run(*args, environment=env):
        return subprocess.run([str(exe), *args], env=environment, cwd=root, timeout=60, capture_output=True, creationflags=NO_WINDOW)

    info = json.loads(run("--print-build-info").stdout)
    check(info["portable"] is True and info["update_boot_protocol"] == 2, "the EXE is a portable build of the Rust edition")
    check(info["exe_sha256"] == hashlib.sha256(exe.read_bytes()).hexdigest(), "the EXE reports its own hash")

    # A different synthetic LocalAppData already has an unrelated short directory.
    other = root / "occupied"
    foreign = other / PORTABLE
    foreign.mkdir(parents=True)
    (foreign / "keep.txt").write_bytes(b"foreign")
    before = tree(foreign.parent)
    refused = run("--portable-prepare-only", environment={**env, "LOCALAPPDATA": str(other / "Local")})
    check(refused.returncode == 1 and tree(foreign.parent) == before and not (foreign / "resources").exists(),
          "an unowned directory is neither adopted nor cleaned")
    check((other / APP / "logs/desktop.log").is_file(), "a failed prepare logs outside the occupied directory")

    prepared = run("--portable-prepare-only")
    check(prepared.returncode == 0, "the EXE unpacks offline, without Python, below a non-ASCII path")
    portable = root / PORTABLE
    check((portable / ".mcp-agent-hub-rust-v1").is_file() and not (root / APP / "portable").exists(),
          "the marked portable root is separate from the original logs directory")
    resources = portable / "resources" / info["payload_id"]
    listed = (REPO / "desktop/portable/payload.txt").read_text(encoding="utf-8").split()
    files = tree(resources)
    names = {name.removeprefix("desktop/portable/") if name != HUB else "hub.exe" for name in listed}
    check(set(files) == names, f"exactly the {len(listed)} listed files are unpacked, hub.exe the only program")
    stale = [n for n in listed if n.startswith("static/") and files[n] != hashlib.sha256((REPO / n).read_bytes()).hexdigest()]
    check(not stale, "the console files match the sources" + (f", except {stale}: rebuild the EXE" if stale else ""))
    check(not (portable / "launch.json").exists(), "preparing claims no port and records no hub")

    (resources / "static/index.html").write_bytes(b"damaged")
    check(run("--portable-prepare-only").returncode == 0 and tree(resources) == files, "a damaged file is restored")
    check(old.read_bytes() == b"live data of the Python edition" and [p for p in old.parents[2].rglob("*") if p.is_file()] == [old],
          "the Python edition's directory is untouched")
    return resources


class Service:
    """hub.exe with the desktop's arguments and an isolated synthetic profile."""

    def __init__(self, resources, root, env):
        self.token = "synthetic-token-" + os.urandom(16).hex()
        self.client = "synthetic-client-" + os.urandom(16).hex()
        self.port = free_port()
        self.root = root / PORTABLE
        self.log = root / APP / "logs/hub.log"
        self.log.parent.mkdir(parents=True, exist_ok=True)
        self.env = {name: value for name, value in env.items() if not name.startswith(("HUB_", "AGENT_HUB_", "PYTHON"))}
        for name in ("workspace", "engine-home/pwsh", "private", "data"):
            (self.root / name).mkdir(parents=True)
        shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        self.profile = self.root / "private/hub-profile.json"
        self.profile.write_text(json.dumps({
            "v": 1, "actor": "desktop", "token": self.token, "clients": [{"actor": "parent", "token": self.client}],
            "concurrency": {"default": 4, "max_queue": 100},
            "profiles": {"pwsh": {"engine": "pwsh", "enabled": True, "executable": str(shell),
                                  "cwd": str(self.root / "workspace"), "home": str(self.root / "engine-home/pwsh")}}}), encoding="utf-8")
        self.command = [str(resources / "hub.exe"), "serve", "--listen", f"127.0.0.1:{self.port}",
                        "--profile", str(self.profile), "--data-dir", str(self.root / "data"),
                        "--assets", str(resources / "static"), "--supervised", "--shutdown-on-stdin-close", "--desktop"]
        self.process = None

    def start(self):
        with self.log.open("ab") as log:
            self.process = subprocess.Popen(self.command, env=self.env, cwd=self.root / "data", creationflags=NO_WINDOW,
                                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=log)
        line = self.process.stdout.readline()
        check(line and json.loads(line) == {"v": 1, "base_url": f"http://127.0.0.1:{self.port}"},
              "the first output line names exactly the requested endpoint")

    def ask(self, path, *, token=None, body=None, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            headers = dict(headers or {})
            if token:
                headers["Authorization"] = f"Bearer {token}"
            if body is not None:
                headers["Content-Type"] = "application/json"
            connection.request("GET" if body is None else "POST", path, body and json.dumps(body), headers)
            response = connection.getresponse()
            return response.status, response.read()
        finally:
            connection.close()

    def json(self, path, **kwargs):
        status, body = self.ask(path, token=self.token, **kwargs)
        return status, json.loads(body)

    def preview(self, token):
        """`hub restart --dry-run`, the program's own command line, as a process."""
        env = {**self.env, "HUB_API_URL": f"http://127.0.0.1:{self.port}", "HUB_TOKEN": token}
        return subprocess.Popen([self.command[0], "restart", "--command-id", "payload-cli-0001", "--dry-run", "--timeout-seconds", "20"],
                                env=env, creationflags=NO_WINDOW, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def wait(self, timeout=20):
        return self.process.wait(timeout)


def check_service(resources, root, env):
    hub = Service(resources, root, env)
    try:
        hub.start()
        check((hub.root / "data/runtime.db").is_file(), "the service opens the portable data directory")
        check(hub.json("/health") == (200, {"ok": True, "v": 1, "desktop": True}), "the hub answers our token and names its desktop")
        for path in ("/health", "/api/sessions", "/api/profiles", "/api/commands/none"):
            check(hub.ask(path)[0] == 401 and hub.ask(path, token="synthetic-token-wrong")[0] == 401, f"{path} refuses other callers")
        check(hub.ask("/health", token=hub.token, headers={"Origin": "https://example.invalid"})[0] in (401, 403), "a foreign origin is refused")
        for name in ("index.html", "dist/wave0.mjs", "css/tokens.css"):
            route = "/" if name == "index.html" else f"/static/{name}"
            status, body = hub.ask(route)
            check(status == 200 and body == (resources / "static" / name).read_bytes(), f"{route} serves the packaged file")
            check(hub.token.encode() not in body, f"{route} carries no credential")
        check(hub.json("/api/sessions")[1]["sessions"] == [], "a new hub has no sessions")
        check([p["id"] for p in hub.json("/api/profiles")[1]["profiles"]] == ["pwsh"], "only the configured profile is offered")

        refused = hub.preview(hub.client)
        check(refused.communicate(timeout=30) and refused.returncode == 3, "an ordinary client cannot ask the desktop")
        asked = hub.preview(hub.token)
        line = json.loads(hub.process.stdout.readline())
        check((line["type"], line["id"], line["payload"]["op"]) == ("desktop", "payload-cli-0001", "preview"),
              "the command line reaches the desktop through the pipe, and nothing before it did")
        report = {"v": 1, "type": "desktop", "id": line["id"], "state": "previewed", "result": {"would": "restart"}}
        hub.process.stdin.write(json.dumps(report).encode() + b"\n")
        hub.process.stdin.flush()
        answer = json.loads(asked.communicate(timeout=30)[0])
        check(asked.returncode == 0 and answer["state"] == "previewed" and answer["result"] == report["result"],
              "the desktop's report is what the command line prints")

        restart = {"v": 1, "command_id": "payload-restart-0001", "action": "restart", "payload": {}}
        status, receipt = hub.json("/api/commands", body=restart)
        check(status == 200 and receipt["state"] == "restarting", "an idle supervised hub accepts a restart")
        check(hub.wait() == 75, "it asks its supervisor for a new process with exit code 75")
        hub.start()
        deadline = time.monotonic() + 20
        while (state := hub.json("/api/commands/payload-restart-0001")[1]["state"]) != "restarted" and time.monotonic() < deadline:
            time.sleep(0.2)
        check(state == "restarted", "the new process settles the same receipt")

        spawn = {"agent_type": "pwsh", "task": "Write-Output HUB_OK", "leaf_worker": True, "approval_mode": "ask", "approval_reviewer": False}
        status, created = hub.json("/api/commands", body={"v": 1, "command_id": "payload-spawn-0001", "action": "spawn_subagent", "payload": spawn})
        check(status == 200 and created["state"] == "accepted", "a terminal session starts")
        ticket = f"/api/sessions/{created['session_id']}/terminal-ticket"
        check(hub.ask(ticket, body={})[0] == 401, "a terminal ticket needs the token")
        status, issued = hub.json(ticket, body={})
        check(status == 200 and issued["session_instance"] == created["session_instance"] and hub.token not in issued["url"],
              "a terminal ticket is bound to its session and is not the token")
        children = descendants(hub.process.pid)
        names = sorted(name for name, _ in children.values())
        check("powershell.exe" in names and not any("python" in name for name in names), f"the hub runs {names}")
        check(not any(hub.token in line for _, line in children.values()), "no child's command line carries the token")

        hub.process.stdin.close()
        check(hub.wait() == 0, "closing its stdin stops the hub cleanly")
        deadline = time.monotonic() + 10
        while (left := [pid for pid in children if alive(pid)]) and time.monotonic() < deadline:
            time.sleep(0.2)
        check(not left, "no child process outlives the hub")
        with socket.socket() as probe:
            check(probe.connect_ex(("127.0.0.1", hub.port)) != 0, "the port is released")
        check(hub.token.encode() not in hub.log.read_bytes(), "the log carries no credential")
    finally:
        if hub.process and hub.process.poll() is None:
            hub.process.kill()
            hub.process.wait(10)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--exe", required=True, type=Path)
    parser.add_argument("--package-only", action="store_true")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="hub-exe-") as temporary:
        root = Path(temporary).resolve()
        env = isolated_env(root)
        resources = check_package(args.exe.resolve(strict=True), root, env)
        if args.package_only:
            print("SKIPPED: the service half was not run", flush=True)
        else:
            check_service(resources, root, env)


if __name__ == "__main__":
    main()
