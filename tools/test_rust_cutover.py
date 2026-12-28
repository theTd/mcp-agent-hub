"""Windows development rehearsal only. No installation, profile or port discovery.

See docs/rust-rehearsal.md for the two public inputs and the failure matrix.
"""
import argparse
import base64
import csv
import hashlib
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
from contextlib import closing, contextmanager, ExitStack
from pathlib import Path

SCRIPT = Path(__file__).resolve()
ROOT = SCRIPT.parents[1]
BUILD = ROOT / ".local-build"
URL = "http://127.0.0.1:{port}/mcp"
OLD = dict(program="legacy_rehearsal.py", packages="packages", data="data")
NEW = dict(program="hub.exe", profile="profile.json", data="runtime")
LOCKS = ("prepare.lock", "updates/apply.lock", "data.lock")


def write(path, obj):
    with path.open("w", encoding="utf-8") as out:
        json.dump(obj, out)
        out.flush()
        os.fsync(out.fileno())
    assert read(path) == obj


def read(path):
    return json.loads(path.read_bytes())


def sha(path):
    with path.open("rb") as src:
        return hashlib.file_digest(src, "sha256").hexdigest()


def candidate(path):
    """Only read a named worktree artifact. Never search an installation or follow a junction."""
    if (not path.is_absolute() or not path.is_relative_to(ROOT)
            or path.name.lower() != "hub.exe" or ".." in path.parts):
        raise ValueError("expected an absolute path to hub.exe inside this worktree")
    current = ROOT
    for part in path.relative_to(ROOT).parts:
        current /= part
        if ":" in part or current.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError("links, junctions and streams are not allowed")
    if path.resolve(strict=True) != path or not path.is_file():
        raise ValueError("expected a regular hub.exe")
    return path


def staged_hub(directory):
    # In the worker ROOT is the private copy. Both CLI and service must use the selected build.
    assert directory.parent == ROOT and directory.name in {"pending", "check", "active"}
    binary = candidate(directory / "hub.exe")
    assert sha(binary) == read(ROOT / "candidate.json")["sha256"], "candidate copy changed"
    return binary


def stage_packages(source, active):
    """Copy only the files of the locked distributions. No pip, .pth or site startup."""
    target = active / "packages"
    assert source.resolve(strict=True) == source
    # Only the specified 3.14 Windows interpreter. Apply the same exclusions as the
    # legacy runner. Do not enumerate the installation, import from it or copy scripts.
    lock = (active / "legacy/requirements.lock").read_text(encoding="utf-8")
    records = []
    for line in lock.splitlines():
        if line[:1].isalpha() and "==" in line:
            name, version = line.split()[0].split("==")
            if name not in {"httpx2-jsfetch", "uvloop"}:  # Emscripten and non-Windows
                records.append(f"{name.replace('-', '_')}-{version}.dist-info/RECORD")
    assert len(set(records)) == len(records) == 69
    for record in records:
        index = source / record
        assert index.resolve(strict=True) == index
        for name, digest, size in csv.reader(index.read_text(encoding="utf-8").splitlines()):
            rel = Path(name)
            if ".." in rel.parts or rel.suffix in {".pyc", ".pth"} or "__pycache__" in rel.parts:
                continue
            assert not rel.anchor and not any(p.lower().startswith(".env") or ":" in p for p in rel.parts)
            path = source / rel
            assert path.resolve(strict=True) == path and path.is_relative_to(source)
            data = path.read_bytes()
            if digest:
                actual = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
                assert digest == "sha256=" + actual and len(data) == int(size), rel
            else:
                assert path == index, rel
            dest = target / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
    print("staged 94 payload files + 69 locked dependencies", flush=True)


@contextmanager
def lock(path):
    import msvcrt
    with path.open("a+b") as f:
        f.seek(0)
        msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        yield  # closing the file also releases the Windows byte-range lock


def boot(root, phase, slot="active"):
    from tools.runtime_contract import run_child
    assert slot in {"active", "rollback-pkg"}
    work = root / slot
    with lock((root if slot == "active" else work) / "data.lock"):
        entry = read(work / "desktop.json")
        assert entry == OLD
        env = legacy.environment(work)
        assert Path(env["HUB_DATA_DIR"]) == work / entry["data"]
        run_child(work / entry["program"], [phase, str(work / entry["packages"])],
                  cwd=work, env=env, timeout=100)


def redispatch(root, rows, slot="active"):
    work = root / slot
    boot(root, "redispatch", slot)
    assert read(work / "parent.json") == rows
    fresh = read(work / "fresh.json")
    legacy.verify_stopped(work, rows, fresh)
    return fresh


def prepare(root, args):
    active = root / "active"
    active.mkdir()
    (root / "updates").mkdir()
    legacy.stage(args.resources.resolve(strict=True), active / "legacy")
    stage_packages(args.packages, active)
    runner = active / OLD["program"]
    shutil.copyfile(legacy.SCRIPT, runner)
    (active / "data").mkdir()
    write(active / "data/agent_profiles.json", legacy.profile(runner))
    write(active / "desktop.json", OLD)
    write(active / "mcp.json", {"url": URL})
    write(active / "cli.json", {"path": "legacy/tools/hub_wait.py"})
    boot(root, "drain")
    rows = read(active / "parent.json")
    legacy.verify_stopped(active, rows)
    return rows


REFUSALS = {
    "unfinished": "task is unfinished",
    "approval": "approval or question is still open",
    "uncollected": "no receipt proves",
    "import": "agent_profiles.json: invalid JSON",
}
CASES = [*REFUSALS, "selfcheck", "entry", "precommit", "committed"]


def inject(active, case):
    if case in ("unfinished", "approval"):
        sid = read(active / "parent.json")[0]["sid"]
        kind, state = ("task", "needs_owner") if case == "unfinished" else ("request", "open")
        with closing(sqlite3.connect(active / "data/hub_state.db")) as db, db:
            db.execute("INSERT INTO hub_v2_objects VALUES('hold',901,?,?,?,'t')", (sid, kind, state))
            assert db.execute("SELECT kind,state FROM hub_v2_objects WHERE object_id='hold'").fetchone() == (kind, state)
    elif case == "uncollected":
        # Caller lost the response even though consumed=1. Retain the ticket for a new GET.
        a, b = read(active / "parent.json")
        write(active / "ticket.json", {k: a[k] for k in ("sid", "turn", "handle", "request")})
        write(active / "parent.json", [b])


def command(directory, *args, error=None):
    from tools.subprocess_no_window import hidden_window_kwargs
    result = subprocess.run([staged_hub(directory), *args], cwd=directory, env=dict(os.environ),
                            capture_output=True, timeout=45, stdin=subprocess.DEVNULL, **hidden_window_kwargs())
    if error:
        assert result.returncode == 3 and not result.stdout and error in result.stderr.decode(), result.stderr
        return
    assert result.returncode == 0 and not result.stderr, result.stderr
    return json.loads(result.stdout)


def refused_start(directory, error):
    command(directory, "serve", "--profile", "profile.json", "--listen", "127.0.0.1:0",
            "--data-dir", directory / NEW["data"], "--shutdown-on-stdin-close", error=error)


def migrate(root, case):
    active, pending = root / "active", root / "pending"
    source = root / "snapshot"
    shutil.copytree(active / "data", source)
    shutil.copyfile(active / "parent.json", root / "receipts.json")
    if case == "import":
        (source / "agent_profiles.json").write_bytes(b"{")
    original = legacy.frozen_files(source) | {"receipts": bytes.fromhex(sha(root / "receipts.json"))}
    args = ("import", "--data-dir", pending / NEW["data"], "--source", source, "--receipts", root / "receipts.json")
    reason = REFUSALS.get(case)
    if case in ("unfinished", "approval", "uncollected"):
        row = read(active / ("ticket.json" if case == "uncollected" else "parent.json"))
        reason = (row if case == "uncollected" else row[0])["sid"] + ": " + reason
    report = command(pending, *args, error=reason)
    assert original == legacy.frozen_files(source) | {"receipts": bytes.fromhex(sha(root / "receipts.json"))}
    if reason:
        refused_start(pending, "import_incomplete")
        assert not (pending / "runtime/runtime.db").exists()
        return
    assert report["state"] == "ready" and report["counts"]["sessions"]["imported"] == 2
    assert report["counts"]["deliveries"]["imported"] == 2
    assert all(original[k].hex() == v["sha256"] for k, v in report["files"].items())
    assert {"hub_state.db", "wait_inbox.db", "agent_profiles.json", "receipts"} <= report["files"].keys()
    assert command(pending, *args) == dict(report, already_imported=True)
    return report


def serve(directory):
    """Use the original synthetic desktop slot, and the runtime_e2e HTTP/MCP/CLI clients."""
    from tools import runtime_e2e as e2e
    from omp_fixture import OmpFixture

    entry, cli = read(directory / "desktop.json"), read(directory / "cli.json")
    assert entry == NEW and cli["path"] == entry["program"]
    e2e.HUB = staged_hub(directory)
    config = read(directory / entry["profile"])
    omp = config["omp"]
    assert omp["home"] == os.environ["HOME"] and omp["loopback_proxy"] == os.environ["HTTP_PROXY"]
    tokens = {client["actor"]: client["token"] for client in config["clients"]}
    assert config["actor"] == "desktop" and cli["token"] == tokens["parent"]
    assert len({config["token"], tokens["parent"], tokens["other"]}) == 3
    fx = OmpFixture(Path(omp["cwd"]), dict(os.environ), [omp["executable"]], None, None)

    class Client(e2e.Service):
        def __init__(self):
            self.fx, self.env, self.token = fx, fx.env, cli["token"]
            self.owner, self.other = config["token"], tokens["other"]
            self.data, self.profile = directory / entry["data"], directory / entry["profile"]
            self.serial = 0

        def http(self, path, *args, **kwargs):
            if path == "/mcp":
                mcp = read(directory / "mcp.json")
                assert mcp["url"].format(port=self.port) == self.base + path
                kwargs.setdefault("actor", mcp["token"])
            return super().http(path, *args, **kwargs)

    return Client()


def clients(hub, rows, *, bad=False):
    from tools.runtime_e2e import PROTOCOL
    # The first real server has already announced readiness and owns this runtime directory.
    refused_start(hub.data.parent, "data_in_use")
    assert hub.http("/health", actor=hub.owner) == {"ok": True, "v": 1, "socket_dropped_bytes": 0}
    assert hub.http("/health") == {"ok": True, "v": 1}
    hub.http("/health", actor="wrong-fixture-client", expected=401)
    print(hub.data.parent.name, "second instance refused, original healthy", flush=True)
    args = dict(protocolVersion=PROTOCOL, capabilities={}, clientInfo=dict(name="rehearsal", version="1"))
    if bad:
        packet = dict(jsonrpc="2.0", method="initialize", id=1, params=args)
        hello = hub.http("/mcp", packet, actor=hub.token)["result"]
    else:
        assert read(hub.data.parent / "mcp.json")["token"] == hub.token
        hello = hub.rpc("initialize", args)
    assert hello["protocolVersion"] == PROTOCOL
    info = hello["serverInfo"]
    assert info["name"] == "agent-hub" and info["version"] == read(ROOT / "candidate.json")["version"], info
    print("MCP agent-hub", info["version"], flush=True)
    if bad:
        hub.http("/mcp", packet, expected=401)
        return
    assert hub.rpc("notifications/initialized", {}) is None
    assert "spawn_subagent" in {tool["name"] for tool in hub.rpc("tools/list", {})["tools"]}
    hub.http("/api/settings", expected=403)
    settings = hub.http("/api/settings", actor=hub.owner)["settings"]
    assert settings["concurrency"]["default"] == settings["concurrency"]["max_queue"] == 1
    for row in rows:
        detail = hub.cli("archive", "legacy_" + row["sid"], actor=hub.owner)
        assert detail["archived"] and detail["read_only"] and not detail["resumable"]
        assert detail["final_response"] == row["content"] and detail["turn_id"] == row["turn"]
        proof, = detail["records"]["deliveries"]
        assert proof["turn_id"] == row["turn"]
        assert proof["content_sha256"] == hashlib.sha256(row["content"].encode()).hexdigest()


def storage_failure(hub, spec):
    """Abort the real spawn transaction before it can publish or start a process."""
    with closing(sqlite3.connect(hub.data / "runtime.db", autocommit=True)) as db:
        db.execute("""CREATE TRIGGER refuse_spawn BEFORE INSERT ON events WHEN NEW.kind='spawn_accepted'
                      BEGIN SELECT RAISE(ABORT,'rehearsal'); END""")
        body = dict(v=1, action="spawn_subagent", command_id=spec["command_id"],
                    payload={k: v for k, v in spec.items() if k != "command_id"})
        reply = hub.http("/api/commands", body, expected=503)
        assert reply["code"] == "unavailable" and reply["retryable"]
        hub.http("/api/commands/C1", expected=404)
        for table in ("sessions", "receipts", "events"):
            assert db.execute(f"SELECT count(*) FROM {table}").fetchone() == (0,)
        assert not any((hub.data / "runs").iterdir())
        db.execute("DROP TRIGGER refuse_spawn")


def approved_work(root, hub, *, restart):
    from tools.runtime_e2e import COMMAND, TASK, lose_response

    def durable(receipt):
        # The port is per boot. Check this boot's exact URL before comparing the stored fields.
        assert receipt.pop("wait_url") == hub.base + "/api/wait/" + receipt["wait_handle"]
        return receipt

    file = root / "observed.json"
    spec = dict(command_id="C1", agent_type="omp", task=TASK, leaf_worker=True, approval_mode="ask")
    if restart:
        before = read(file)
        assert durable(hub.cli("receipt", "C1")) == before["launch"]
        assert durable(hub.cli("receipt", "C2")) == before["receipt"]
    else:
        storage_failure(hub, spec)
    spawn = durable(hub.tool("spawn_subagent", **spec))
    sid, handle = spawn["session_id"], spawn["wait_handle"]
    run = hub.data / "runs" / spawn["session_instance"]
    hub.fx.session_dir, hub.fx.approval_log = run / "sessions", run / "approval.jsonl"
    if not restart:
        ask = hub.cli("wait", handle)
        request, = ask["requests"]
        assert request["command"] == COMMAND and request["session_id"] == sid and ask["state"] == "ask"
        answer = dict(v=1, command_id="C2", action="respond_to_subagent",
                      target=dict(session_id=sid, request_id=request["request_id"]), payload=dict(decision="approve"))
        lose_response(hub, answer)  # discard the actual HTTP response, reconnect via CLI
    else:
        assert sid == before["sid"] and handle == before["handle"]
        answer = before["answer"]
    receipt = durable(hub.cli("command", stdin=answer))
    assert durable(hub.cli("receipt", "C2")) == receipt
    hub.http("/api/commands/C2", actor=hub.other, expected=404)
    done = hub.cli("wait", handle)
    assert receipt["delivery"] == "confirmed" and receipt["input_count"] == done["input_count"] == 1
    assert done["state"] == "done" and done["final_response"] == hub.fx.verify() == "HUB_OK"
    assert hub.tool("collect_and_terminate", command_id="C3", session_id=sid)["archived"]
    archive = hub.cli("archive", sid)
    assert archive["final_response"] == "HUB_OK" and archive["input_count"] == 1
    events = archive["events"]
    assert [e["kind"] for e in events] == [
        "spawn_accepted", "started", "approval_requested", "answer_claimed",
        "approval_resolved", "turn_ended", "close_requested", "archived"]
    claim = events[3]["payload"]["claim"]
    assert claim["actor"] == "parent" and claim["command_id"] == "C2" and claim["decision"] == "approve"
    assert events[4]["payload"]["request_id"] == answer["target"]["request_id"]
    assert events[4]["payload"]["approved"] is True and events[4]["payload"]["input_count"] == 1
    assert all(e["binding"]["turn_id"] == spawn["turn_id"] and e["object_id"] == sid for e in events)
    assert list(run.parent.iterdir()) == [run] and hub.http("/api/sessions", actor=hub.owner)["total"] == 3
    assert hub.http("/api/sessions")["total"] == 1
    hub.http("/api/archive/" + sid, actor=hub.other, expected=404)
    observed = dict(launch=spawn, sid=sid, handle=handle, answer=answer, receipt=receipt, archive=archive,
                    log=sha(hub.fx.approval_log), transcript=sha(next(hub.fx.session_dir.glob("*.jsonl"))))
    if restart:
        assert before == observed, [k for k in before if before[k] != observed[k]]
    else:
        write(file, observed)


@contextmanager
def exclusion(root):
    with ExitStack() as stack:
        for name in LOCKS:
            stack.enter_context(lock(root / name))
        yield


def old_paths_absent(root):
    # The former desktop launch command and CLI path must both actually fail.
    from tools.subprocess_no_window import hidden_window_kwargs
    for path in (OLD["program"], "legacy/tools/hub_wait.py", "legacy/server.py"):
        program = root / "active" / path
        assert not program.exists()
        out = subprocess.run([sys._base_executable, *legacy.FLAGS, program, "--help"],
                             capture_output=True, timeout=10, **hidden_window_kwargs())
        assert out.returncode == 2 and b"No such file" in out.stderr


def switch(root, case):
    pending, active = root / "pending", root / "active"
    with exclusion(root):
        # Same Windows File::try_lock as the old shell. The extra link belongs
        # solely to this probe and points to the actual data.lock file.
        probe = root / "probe"
        probe.mkdir()
        (probe / "hub.lock").hardlink_to(root / "data.lock")
        command(pending, "serve", "--profile", "profile.json", "--listen", "127.0.0.1:0",
                "--data-dir", probe, "--shutdown-on-stdin-close", error="data_in_use")
        report = migrate(root, case)
        if not report:
            return
        rows = read(active / "parent.json")
        assert read(root / "receipts.json") == rows
        assert legacy.frozen_files(active / "data") == legacy.frozen_files(root / "snapshot")
        active.rename(root / "backup")
        old_paths_absent(root)
        # Test clients on a disposable copy. The pending runtime cannot accept a task.
        with lock(pending / "runtime/hub.lock"):
            refused_start(pending, "data_in_use")
            check = root / "check"
            shutil.copytree(pending, check)
            if case == "selfcheck":
                write(check / "profile.json", {"v": 999})
                refused_start(check, "invalid profile")
                return
            if case == "entry":
                write(pending / "mcp.json", dict(url=URL, token="wrong-fixture-client"))
                shutil.copyfile(pending / "mcp.json", check / "mcp.json")
            hub = serve(check)
            with hub.running():
                clients(hub, rows, bad=case == "entry")
                assert hub.http("/api/sessions", actor=hub.owner)["total"] == 2
                assert hub.http("/api/sessions")["total"] == 0
            if case == "entry":
                return
            assert not (pending / "runtime/runtime.db").exists()
            write(pending / "commit.json", dict(v=1, backup="backup", payload=legacy.PAYLOAD,
                                               hub=sha(pending / "hub.exe"), report=report))
            if case == "precommit":
                os._exit(81)
        pending.rename(active)  # sole publication point, including the durable record
        os._exit(82)


def recover(root):
    """Fresh process: no case name or fault flag. Fail closed on ambiguous state."""
    active, backup = root / "active", root / "backup"
    with exclusion(root):
        if not active.exists():
            # Missing active *and* pending is ambiguous, never resurrect a post-commit backup.
            assert (root / "pending").is_dir() and read(backup / "desktop.json") == OLD
            backup.rename(active)
        if not (active / "commit.json").exists():
            assert not backup.exists() and read(active / "desktop.json") == OLD
            return
        marker = read(active / "commit.json")
        assert marker["v"] == 1 and marker["backup"] == "backup" and marker["payload"] == legacy.PAYLOAD
        assert not (root / "pending").exists() and backup.is_dir() and read(active / "desktop.json") == NEW
        assert sha(active / "hub.exe") == marker["hub"]
        report = command(active, "import", "--show", "--data-dir", active / NEW["data"])["report"]
        assert report == marker["report"]
        old_paths_absent(root)


def worker(action):
    root = Path.cwd()
    assert root == ROOT and root.name.startswith("cutover-") and root.parent.name == ".local-build"
    assert root.resolve() == root and root.drive.upper() != "C:"
    assert all(os.environ.get(k) == v for k, v in read(root / "env.json").items())
    if action in CASES:
        switch(root, action)
        return
    recover(root)
    if action == "recover":
        return
    assert action in ("crash", "restart")
    hub = serve(root / "active")
    with hub.running() as proc:
        clients(hub, read(root / "backup/parent.json"))
        approved_work(root, hub, restart=action == "restart")
        if action == "crash":
            proc.kill()
            assert proc.wait(timeout=10) == 1
            os._exit(83)


def frozen(active):
    """All old program, environment and data files, including sidecars, not just rows."""
    files = {}
    for base, _, names in active.walk(on_error=raise_error):
        assert not (base.is_junction() or base.is_symlink())
        for name in names:
            path = base / name
            assert not path.is_symlink()
            info = path.stat()
            assert info.st_nlink == 1, "shared file in legacy package"
            files[path.relative_to(active)] = (info.st_mtime_ns, sha(path))
    return files


def raise_error(error):
    raise error


def exercise(root, cases, rows, fx):
    from tools.runtime_contract import run_child
    from tools import runtime_e2e

    # Only development harness files go on the controller's import path in its children.
    driver = root / "tools"
    driver.mkdir()
    for name in (SCRIPT.name, "runtime_e2e.py", "legacy_rehearsal.py", "omp_fixture.py", "subprocess_no_window.py"):
        shutil.copyfile(SCRIPT.parent / name, driver / name)
    active, pending, backup = root / "active", root / "pending", root / "backup"
    shutil.copyfile(active / "legacy/subprocess_no_window.py", root / "subprocess_no_window.py")
    base = runtime_e2e.Service(fx, as_agent=True)
    write(root / "env.json", base.env)

    def run(action, code=0):
        try:
            run_child(driver / SCRIPT.name, [action], cwd=root, env=base.env, timeout=180)
        except subprocess.CalledProcessError as exc:
            if not code or exc.returncode != code:
                raise
        else:
            assert code == 0, "expected process death"

    seed = root / "seed"
    shutil.copytree(active / "data", seed)
    launches = (active / "launches").read_bytes()
    for case in cases:
        print(f"begin {case}", flush=True)
        assert read(active / "parent.json") == rows
        inject(active, case)
        before = frozen(active)
        pending.mkdir()
        shutil.copyfile(root / "hub.exe", pending / "hub.exe")
        shutil.copyfile(base.profile, pending / "profile.json")
        write(pending / "desktop.json", NEW)
        write(pending / "cli.json", dict(path="hub.exe", token=base.token))
        write(pending / "mcp.json", dict(url=URL, token=base.token))
        run(case, {"precommit": 81, "committed": 82}.get(case, 0))
        if case in REFUSALS:
            assert active.is_dir() and not backup.exists()
        elif case == "committed":
            assert (active / "commit.json").is_file() and not pending.exists()
        else:
            assert not active.exists() and backup.is_dir()
        if case == "precommit":
            # Prove the copy works in place while even an accidental fallback to active is impossible.
            package = root / "rollback-pkg"
            shutil.copytree(backup, package)
            assert frozen(package) == before
            write(package / "data/agent_profiles.json", legacy.profile(package / OLD["program"]))
            independent = redispatch(root, rows, package.name)
            assert not active.exists() and frozen(backup) == before
            print("rollback-pkg: fresh R via old MCP/CLI, 3 archives, active absent", flush=True)
        run("recover")
        if case == "committed":
            assert not (active / "runtime/runtime.db").exists() and frozen(backup) == before
            run("crash", 83)
            assert (active / "runtime/runtime.db").is_file() and frozen(backup) == before
            run("restart")
            assert frozen(backup) == before
            print("PASS committed: restart, MCP/CLI, OMP approval, lost reply, kill, restart, no replay", flush=True)
            break
        assert frozen(active) == before
        fresh = redispatch(root, rows)
        if case == "precommit":
            assert all(fresh[k] != independent[k] for k in ("sid", "handle", "result"))
        print(f"PASS {case}: recovered, fresh R via old MCP/CLI, 3 archives", flush=True)

        # Restore the same drained input for the next independent fault only after
        # verification. Keep all test output private until the outer job cleanup.
        previous = root / case
        previous.mkdir()
        for name in ("snapshot", "pending", "check", "probe", "receipts.json"):
            if (root / name).exists():
                (root / name).rename(previous / name)
        for name in ("data", "fresh.json", "R", "ticket.json"):
            if (active / name).exists():
                (active / name).rename(previous / name)
        shutil.copytree(seed, active / "data")
        (active / "launches").write_bytes(launches)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--resources", type=Path, required=True)
    parser.add_argument("--packages", type=Path, required=True)
    parser.add_argument("--hub", type=Path, default=ROOT / "terminal-core/target/debug/hub.exe",
                        help="absolute worktree path to hub.exe (default: terminal-core/target/debug/hub.exe)")
    parser.add_argument("--case", choices=CASES, help="default: run all cases serially")
    args = parser.parse_args()
    try:
        source = candidate(args.hub)
    except (ValueError, OSError) as error:
        parser.error(f"--hub: {error}")
    from tools import omp_fixture
    assert BUILD.resolve(strict=True) == BUILD and BUILD.drive.upper() != "C:"
    tmp = Path(os.environ["TEMP"])
    assert tmp.parent == BUILD and tmp.name.startswith("cutover-") and tmp.resolve(strict=True) == tmp
    assert tmp.is_dir() and tmp == Path(os.environ["TMP"]) == Path(tempfile.gettempdir())
    assert os.environ["PYTHON_DOTENV_DISABLED"] == "1"
    root = Path(tempfile.mkdtemp(dir=BUILD, prefix="cutover-"))
    try:
        binary = root / "hub.exe"
        digest = sha(source)
        shutil.copyfile(source, binary)
        assert not binary.samefile(source) and digest == sha(binary) == sha(source), "hub.exe changed during copy"
        version = (ROOT / "VERSION").read_text(encoding="utf-8").strip()
        write(root / "candidate.json", dict(sha256=digest, version=version))
        print("hub", source.relative_to(ROOT), "source/copy SHA-256", digest, flush=True)
        rows = prepare(root, args)
        omp_fixture.ROOT = root  # keep the private model stub and home inside this run as well
        with omp_fixture.omp_fixture() as fx:
            assert fx.cwd.resolve(strict=True).is_relative_to(root)
            exercise(root, [args.case] if args.case else CASES, rows, fx)
    finally:
        assert root.resolve(strict=True) == root and root.parent == BUILD and root.name.startswith("cutover-")
        shutil.rmtree(root)


if __name__ == "__main__":
    if not (__debug__ and sys.platform == "win32" and sys.version_info[:3] == (3, 14, 7)
            and sys.flags.isolated and sys.flags.dont_write_bytecode and sys.flags.no_site and sys.flags.utf8_mode):
        raise SystemExit("Use the baseline Windows CPython 3.14.7 with -I -B -S -X utf8")
    sys.path.insert(0, str(ROOT))
    from tools import legacy_rehearsal as legacy
    if len(sys.argv) == 2 and sys.argv[1] in (*CASES, "recover", "crash", "restart"):
        worker(sys.argv[1])
    else:
        main()
