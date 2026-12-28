"""Only synthetic accounts. Never run an installed engine or an interactive login.

Pass --unit PATH to the hub_runtime test binary, --hub PATH to hub.exe, or both.
--scratch specifies a short local parent for an exclusive temporary data tree.
Build the binaries with cargo test -p hub_runtime --lib --no-run and cargo build
-p hub_runtime --bin hub. The mock is a standalone, std-only Rust program.
"""
import argparse
import contextlib
import http.client
import json
import os
from pathlib import Path
import secrets
import shutil
import sqlite3
import subprocess
import tempfile
import time
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
MOCK = r'''
use std::{env,fs,path::Path};
fn main() {
    if env::args().nth(1).as_deref() == Some("-NoLogo") {
        std::thread::sleep(std::time::Duration::from_secs(20));
        return;
    }
    let home = env::current_dir().unwrap();
    let codex = env::current_exe().unwrap().ends_with("codex.exe");
    let args = env::args().skip(1).collect::<Vec<_>>();
    assert_eq!(env::var("USERPROFILE").unwrap(), home.to_str().unwrap());
    for name in ["HUB_TOKEN", "OPENAI_API_KEY", "DO_NOT_INHERIT", "AGY_ACCOUNT"] {
        assert!(env::var_os(name).is_none());
    }
    if !codex {
        assert_eq!(env::var("AGY_CLI_FORCE_FILE_TOKEN_STORAGE").unwrap(),"true");
        assert_eq!(env::var("AGY_CLI_DISABLE_AUTO_UPDATE").unwrap(),"1");
        if args == ["--help"] || args == ["--no-server", "login", "--status"] {
            assert_eq!(home.file_name().unwrap(), "profile");
            assert_eq!(Path::new(&env::var("HOME").unwrap()), home.parent().unwrap().join("home"));
            assert!(!home.join(".hub-id").exists());
            if args == ["--help"] {
                println!("Usage of agy:\n  --no-server\n  login  Sign in");
                return;
            }
            let exe = env::current_exe().unwrap();
            let ignored = exe.with_extension("ignore").exists();
            if exe.with_extension("shared").exists() {
                fs::write("cli-server.lock", "mock").unwrap();
            }
            let file = if exe.with_extension("legacy").exists() {
                "antigravity-oauth-token"
            } else {
                "antigravity-oauth-token-unified"
            };
            let token = home.join(".gemini/antigravity-cli").join(file);
            eprintln!("pid={} {}", std::process::id(),
                      if !ignored && token.is_file() {"synthetic invalid file"} else {"synthetic empty"});
            std::process::exit(1)
        }
    }
    if codex {
        assert_eq!(env::var("CODEX_HOME").unwrap(), home.to_str().unwrap());
        let id = fs::read_to_string(".hub-id").unwrap();
        assert_eq!(home.file_name().unwrap().to_str().unwrap(), format!("c{}", &id[..4]));
    } else {
        assert_eq!(home.parent().unwrap().file_name().unwrap(), "accounts");
    }
    assert_eq!(env::var("HOME").unwrap(), home.to_str().unwrap());
    if args.first().map(String::as_str) == Some("app-server") {
        assert!(codex && args.len() == 3 && args[1] == "daemon");
        let socket = home.join("app-server-control").join("app-server-control.sock");
        assert!(socket.to_str().unwrap().len() <= 107);
        let running = fs::read_to_string("running").unwrap();
        if args[2] == "stop" {
            assert_eq!(running, "local");
            fs::File::create_new("stops").unwrap();
            fs::write("stops","x").unwrap();
            fs::write("running","stopped").unwrap();
        } else {
            assert_eq!(args[2], "version");
        }
        if fs::read_to_string("running").unwrap() == "stopped" {
            println!("{{\"status\":\"stopped\"}}");
        } else {
            let socket = if running == "local" {socket} else {home.join("foreign.sock")};
            println!("{{\"status\":\"running\",\"socketPath\":\"{}\"}}",
                     socket.to_str().unwrap().replace('\\',"\\\\"));
        }
        return;
    }
    if codex {
        assert_eq!(args, ["login"]);
    } else {
        assert_eq!(args, ["--no-server", "login"]);
        assert_eq!(fs::read_to_string(".hub-id").unwrap(), home.file_name().unwrap().to_str().unwrap());
    }
    let calls=Path::new("calls");
    let mut buf=fs::read(calls).unwrap_or_default();
    buf.push(b'x');
    fs::write(calls,buf).unwrap();
    if Path::new("partial").exists() {
        let target = if Path::new("auth.json").exists() {"auth.json"}
                     else {".gemini/antigravity-cli/antigravity-oauth-token-unified"};
        fs::write(target,"partial update").unwrap();
        std::process::exit(1);
    }
    if Path::new("cancel").exists() { std::process::exit(1) }
    if codex {
        fs::write("auth.json","synthetic").unwrap();
    } else {
        fs::create_dir_all(".gemini/antigravity-cli").unwrap();
        fs::write(".gemini/antigravity-cli/antigravity-oauth-token-unified","synthetic").unwrap();
    }
}
'''
TEST = "config::accounts::local::synthetic_maintenance"


def fixture(work, env):
    mock = work / "mock-accounts"
    mock.mkdir()
    src = mock / "mock.rs"
    src.write_text(MOCK, encoding="utf-8")
    rustc = os.environ.get("RUSTC") or shutil.which("rustc")
    subprocess.run([rustc, "--edition=2021", "-C", "debuginfo=0", "-C", "codegen-units=1",
                    src, "-o", mock / "codex.exe"], cwd=mock, env=env, check=True)
    shutil.copyfile(mock / "codex.exe", mock / "agy.exe")
    return mock


def unit(exe, work, env, mock, test=TEST, **extra):
    fixture_vars = dict(HUB_SYNTHETIC_ACCOUNTS=str(mock), HUB_TOKEN="fake", OPENAI_API_KEY="fake",
                        AGY_ACCOUNT="fake", **extra)
    env = dict(env, **fixture_vars)
    assert all(env[k] == v for k, v in fixture_vars.items())
    result = subprocess.run([exe, "--ignored", "--exact", test, "--test-threads=1"], env=env,
                            cwd=work, stdout=subprocess.PIPE, text=True, timeout=50)
    print(result.stdout)
    assert result.returncode == 0 and "1 passed" in result.stdout


def api(exe, work, env, mock, tests, skip_session):
    profile, data = work / "config.json", work / "data"
    home, cwd = work / "private", work / "project"
    home.mkdir()
    cwd.mkdir()
    tokens = [secrets.token_hex(16), secrets.token_hex(16)]
    cfg = dict(v=1, actor="owner", token=tokens[0], clients=[dict(actor="agent", token=tokens[1])],
               profiles={"base": dict(engine="codex", home=str(home), cwd=str(cwd),
                                      executable=str(mock / "codex.exe"),
                                      model="m", models=["m", "n"], env={"LANG": "private-value"}),
                         "shell": dict(engine="pwsh", home=str(home), cwd=str(cwd),
                                       executable=str(mock / "codex.exe"))})
    profile.write_text(json.dumps(cfg), encoding="utf-8")
    args = ["--profile", profile, "--data-dir", data]
    help_text = subprocess.check_output([exe, "account", "--help"], cwd=work, env=env, timeout=10)
    assert b"--data-dir" in help_text and b"58" in help_text

    @contextlib.contextmanager
    def serve():
        with subprocess.Popen([exe, "serve", "--listen", "127.0.0.1:0", *args, "--shutdown-on-stdin-close"],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=env, cwd=work) as p:
            try:
                base = urlsplit(json.loads(p.stdout.readline())["base_url"])
                assert base.hostname == "127.0.0.1" and base.port
                with contextlib.closing(http.client.HTTPConnection(base.hostname, base.port, timeout=10)) as c:
                    def call(payload=None, *, actor=0, status=200, cid=None, action="configure"):
                        headers = {"Authorization": "Bearer " + tokens[actor], "Content-Type": "application/json"}
                        if payload is None:
                            c.request("GET", "/api/settings", headers=headers)
                        else:
                            body = dict(v=1, command_id=cid or secrets.token_hex(8), action=action, payload=payload)
                            c.request("POST", "/api/commands", json.dumps(body), headers)
                        response = c.getresponse()
                        raw = response.read().decode()
                        assert response.status == status, (response.status, status, raw[:160])
                        assert all(value not in raw for value in [*tokens, "private-value", "uninstalled", work.name])
                        return json.loads(raw)
                    yield call
            finally:
                p.stdin.close()
                assert p.wait(timeout=15) == 0

    add = {"accounts": {"add": {"engine": "codex", "name": "工作"}}}
    create = {"create_profile": {"template": "base", "id": "short", "model": "n"}}
    with serve() as call:
        call(actor=1, status=403)
        call(create, actor=1, status=403)
        call(create, cid="new")
        call({"create_profile": {**create["create_profile"], "id": "unsafe", "env": {}}}, status=400)
        receipt = call(add, cid="add")
        assert call(add, cid="add") == receipt
        call(create, status=409, cid="add")
        settings = call()["settings"]
        assert settings["profiles"]["short"]["model"] == "n"
        [(key, row)] = settings["accounts"]["accounts"].items()
        assert row == dict(engine="codex", enabled=True, name="工作", managed=True, state="login_required")
        for op in [{"login": key}, {"accounts": {key: {"home": "x"}}}, {"accounts": {key: {"verified": True}}}]:
            call({"accounts": op}, status=400)
        call({"accounts": {"bindings": {"codex": {"m": key}}}}, status=409)
        clear = {"accounts": {"clear_cooldown": {"engine": "codex", "member": key}}}
        cleared = call(clear, cid="clear-before")
        call({"accounts": {"accounts": {key: {"enabled": False, "name": "暂停"}}}})
        call({"remove_profile": "short"}, cid="remove")
        if not skip_session:
            call({"create_profile": {"template": "shell", "id": "occupied"}})
            spawn = dict(agent_type="occupied", leaf_worker=False, task="")
            call(spawn, action="spawn_subagent", actor=1, status=403)
            assert call(spawn, action="spawn_subagent")["session_id"]
            assert call({"remove_profile": "occupied"}, status=409)["code"] == "profile_in_use"
    # Insert a later quota event into this stopped synthetic runtime only.
    with contextlib.closing(sqlite3.connect(data / "runtime.db")) as db:
        db.execute("INSERT INTO usage(at_ms,kind,engine,model,account,preset,revision) "
                   "VALUES(?, 'quota', 'codex', 'm', ?, NULL, 0)", (time.time_ns() // 1_000_000, key))
        db.commit()
    with serve() as call:
        assert call(add, cid="add") == receipt
        assert call(clear, cid="clear-before") == cleared
        saved = call()["settings"]
        assert "short" not in saved["profiles"]
        row = saved["accounts"]["accounts"][key]
        assert row["name"] == "暂停" and not row["enabled"] and row["state"] == "disabled"
        assert [row["account"] for row in saved["accounts"]["resting"]] == [key]
        call(clear, cid="clear-after")
        assert not call()["settings"]["accounts"]["resting"]
        call(create, status=409)
        if not skip_session:
            call({"remove_profile": "occupied"})
    result = subprocess.run([exe, "account", "login", *args, "--account", key], cwd=work,
                            stdin=subprocess.DEVNULL, capture_output=True, timeout=10, env=env)
    assert result.returncode and b"local_confirmation_required" in result.stderr
    assert not (data / "accounts").exists()
    print("Owner settings, replay, restart, cooldown, login isolation and redaction passed.")
    if not tests:
        return

    def same_size(size, label):
        pad = size - len(str(work / label).encode())
        assert pad >= 0, "choose a shorter --scratch parent"
        return work / (label + "x" * pad)

    for user, label in [("bob", "b"), ("张三", "中"), ("Test User 12345", "A B")]:
        base = rf"X:\Users\{user}\AppData\Local"
        short = len((base + r"\mah-r\portable\data").encode())
        data = same_size(short, label)
        args[-1] = data
        with serve() as call:
            receipt = call(add, cid="create")
            [(key, row)] = call()["settings"]["accounts"]["accounts"].items()
            assert row["state"] == "login_required"
            assert not (data / ("c" + key[:4])).exists()
        fixture_env = dict(HUB_SYNTHETIC_DATA=str(data), HUB_SYNTHETIC_ID=key)
        unit(tests, work, env, mock, "config::accounts::local::synthetic_service_login", **fixture_env)
        unit(tests, work, env, mock, "engines::codex::daemon::synthetic_retire", **fixture_env)
        with serve() as call:
            assert call(add, cid="create") == receipt
            members = call()["settings"]["accounts"]["accounts"]
            assert list(members) == [key] and members[key]["state"] == "ready"
            call({"accounts": {"bindings": {"codex": {"m": key}}}})
        print(f"Protected data {short} bytes, socket {short + 49} bytes: ready after restart.")
    for size, label in [(59, "long"), (68, "bob"), (71, "张三"), (130, "custom")]:
        args[-1] = same_size(size, label)
        with serve() as call:
            assert call(add, status=409)["code"] == "account_home_too_long"
            assert not call()["settings"]["accounts"]["accounts"]
        print(f"Rejected {size}-byte root before persistence.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--unit", type=Path)
    parser.add_argument("--hub", type=Path)
    parser.add_argument("--scratch", type=Path, required=True, help="existing short local scratch parent")
    parser.add_argument("--skip-session", action="store_true", help="omit the synthetic terminal fixture")
    parser.add_argument("--agy-only", action="store_true", help="only the isolated AGY mock and unit binary")
    args = parser.parse_args()
    if not args.unit and not args.hub:
        parser.error("pass --unit or --hub")
    if args.agy_only and (not args.unit or args.hub):
        parser.error("--agy-only requires --unit without --hub")
    parent = args.scratch.resolve(strict=True)
    if (parent != args.scratch.absolute() or len(parent.drive) != 2
            or parent.drive.lower() == "c:" or (not args.agy_only and len(str(parent).encode()) > 35)):
        parser.error("use a short dedicated local scratch parent on a non-system drive (<=35 UTF-8 bytes)")
    with tempfile.TemporaryDirectory(dir=parent, prefix="") as tmp:
        work = Path(tmp)
        assert work.resolve().parent == parent.resolve()
        env = {k: os.environ[k] for k in ("SystemRoot", "SystemDrive", "WINDIR", "ProgramFiles",
               "ProgramFiles(x86)", "ProgramData", "PATH", "PATHEXT", "ComSpec", "LIB", "INCLUDE")
               if k in os.environ}
        build = Path(os.environ["TEMP"]).resolve(strict=True)
        assert build.is_relative_to((ROOT / ".local-build").resolve(strict=True))
        isolated = {k: str(work) for k in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA")}
        isolated.update({k: str(build) for k in ("TEMP", "TMP", "TMPDIR")})
        env.update(isolated)
        assert all(env[k] == v for k, v in isolated.items())
        print("Synthetic work", work, flush=True)
        mock = fixture(work, env)
        if args.unit:
            unit(args.unit.resolve(strict=True), work, env, mock,
                 **({"HUB_TEST_AGY_ONLY": "1"} if args.agy_only else {}))
        if args.hub:
            tests = args.unit.resolve(strict=True) if args.unit else None
            api(args.hub.resolve(strict=True), work, env, mock, tests, args.skip_session)


if __name__ == "__main__":
    main()
