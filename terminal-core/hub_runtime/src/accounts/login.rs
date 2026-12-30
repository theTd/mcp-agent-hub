//! A local, interactive maintenance operation. This module never reads the
//! content of a native login file and never accepts arbitrary launch options.
use super::super::layout;
use super::*;
use rusqlite::{Connection, OpenFlags};
use std::{
    collections::HashMap,
    fs,
    io::{self, IsTerminal, Read, Write},
    os::windows::{
        fs::{MetadataExt, OpenOptionsExt},
        io::AsRawHandle,
    },
    path::{Component, PathBuf, Prefix},
    process::Command,
};
use windows::Win32::{
    Foundation::HANDLE,
    Storage::FileSystem::{
        GetFileInformationByHandle, BY_HANDLE_FILE_INFORMATION, FILE_ATTRIBUTE_REPARSE_POINT,
        FILE_FLAG_OPEN_REPARSE_POINT,
    },
};

const BAD_HOME: Error = Error(409, "account_home_unsafe");
const BUSY: Error = Error(409, "account_in_use");
const FAILED: Error = Error(409, "login_failed");
const USAGE: &str = "hub account login --profile FILE --data-dir DIR --account ID [--online [--hub-url http://127.0.0.1:PORT]]";
const SHORT_ROOT: &str = "Codex 托管账号需使用不超过 58 个 UTF-8 字节的受保护本地数据目录。服务和登录须使用同一 --data-dir，已有数据请先停服并协调迁移。";
pub(super) const AGY: &str = ".gemini/antigravity-cli";

/// Refuse junctions and symlinks on every existing component, including a
/// dangling link. Missing components are allowed only during preparation.
pub(crate) fn safe(path: &Path) -> Result<bool> {
    let drive = matches!(path.components().next(),Some(Component::Prefix(p)) if matches!(p.kind(),Prefix::Disk(_)|Prefix::VerbatimDisk(_)));
    if !drive || !path.is_absolute() || path.components().any(|c| c == Component::ParentDir) {
        return Err(BAD_HOME);
    }
    let mut cursor = PathBuf::new();
    for part in path.components() {
        cursor.push(part);
        if !matches!(part, Component::Normal(_)) {
            continue;
        }
        match fs::symlink_metadata(&cursor) {
            Ok(m) if m.file_attributes() & FILE_ATTRIBUTE_REPARSE_POINT.0 == 0 => {}
            Err(e) if e.kind() == io::ErrorKind::NotFound => return Ok(false),
            _ => return Err(BAD_HOME),
        }
    }
    Ok(true)
}
pub(crate) fn plain(path: &Path) -> bool {
    safe(path) == Ok(true)
}

#[derive(PartialEq)]
struct Stamp {
    file: (u32, u32),
    size: (u32, u32),
    written: (u32, u32),
}

fn regular(path: &Path) -> Result<Option<Stamp>> {
    if !safe(path)? {
        return Ok(None);
    }
    // Zero access requests metadata only. A hard link to another login
    // must not be accepted, any more than a symlink to it.
    let file = fs::OpenOptions::new()
        .access_mode(0)
        .custom_flags(FILE_FLAG_OPEN_REPARSE_POINT.0)
        .open(path)
        .map_err(|_| BAD_HOME)?;
    let mut info = BY_HANDLE_FILE_INFORMATION::default();
    // SAFETY: the handle and the output buffer remain live for this call.
    unsafe { GetFileInformationByHandle(HANDLE(file.as_raw_handle()), &mut info) }
        .map_err(|_| BAD_HOME)?;
    if info.nNumberOfLinks != 1
        || info.dwFileAttributes & FILE_ATTRIBUTE_REPARSE_POINT.0 != 0
        || !path.is_file()
    {
        return Err(BAD_HOME);
    }
    Ok(Some(Stamp {
        file: (info.nFileIndexHigh, info.nFileIndexLow),
        size: (info.nFileSizeHigh, info.nFileSizeLow),
        written: (
            info.ftLastWriteTime.dwHighDateTime,
            info.ftLastWriteTime.dwLowDateTime,
        ),
    }))
}

fn stamp(home: &Path, engine: &str) -> Result<Option<[Option<Stamp>; 2]>> {
    let files = match engine {
        "codex" => [regular(&home.join("auth.json"))?, None],
        "agy" => {
            let dir = home.join(AGY);
            regular(&dir.join("antigravity-oauth-token-unified-session"))?;
            [
                regular(&dir.join("antigravity-oauth-token-unified"))?,
                regular(&dir.join("antigravity-oauth-token"))?,
            ]
        }
        _ => return Err(INVALID),
    };
    Ok(files
        .iter()
        .flatten()
        .any(|s| s.size != (0, 0))
        .then_some(files))
}

const OWNER: &str = ".hub-id";

pub(crate) fn check_owner(home: &Path, id: &str) -> Result<()> {
    let path = home.join(OWNER);
    if regular(&path)?.is_none() {
        return Err(BAD_HOME);
    }
    let mut owner = Vec::new();
    fs::OpenOptions::new()
        .read(true)
        .custom_flags(FILE_FLAG_OPEN_REPARSE_POINT.0)
        .open(path)
        .and_then(|file| file.take(21).read_to_end(&mut owner))
        .map_err(|_| BAD_HOME)?;
    (owner == id.as_bytes()).then_some(()).ok_or(BAD_HOME)
}

fn claim(home: &Path, id: &str) -> Result<()> {
    if !safe(home)? {
        // Only the creator of an empty directory may mark it. Never
        // adopt an existing login, including after a partial creation.
        fs::create_dir(home).map_err(|_| BAD_HOME)?;
        if !plain(home) {
            return Err(BAD_HOME);
        }
        fs::File::create_new(home.join(OWNER))
            .and_then(|mut file| file.write_all(id.as_bytes()))
            .map_err(|_| BAD_HOME)?;
    }
    check_owner(home, id)
}

pub(crate) fn ready(home: &Path, engine: &str, managed: Option<&str>) -> Result<bool> {
    if let Some(id) = managed {
        check_owner(home, id)?;
    }
    Ok(stamp(home, engine)?.is_some())
}

fn directory(path: &Path) -> Result<()> {
    if !safe(path)? {
        fs::create_dir(path).map_err(|_| BAD_HOME)?;
    }
    if !plain(path) || !path.is_dir() {
        return Err(BAD_HOME);
    }
    Ok(())
}

/// The caller supplies the existing adapter's private daemon check, not
/// a shell command. This is exposed only from the local binary entry point.
type Retire = fn(&Path, &Path, &HashMap<String, String>) -> Result<()>;

fn interactive(engine: &str, id: &str, program: &Path) -> bool {
    if !io::stdin().is_terminal() || !io::stdout().is_terminal() {
        return false;
    }
    #[link(name = "user32")]
    extern "system" {
        fn MessageBoxW(window: isize, text: *const u16, title: *const u16, style: u32) -> i32;
    }
    // A PTY can synthesize keyboard input. A local GUI confirmation is
    // independent of the CLI's stdin and defaults to No.
    let question = format!(
        "要在本机登录 {engine} 账号 {id} 吗？\n请先确认是本人发起，并核对官方程序。\n{}\n将关闭此托管账号的空闲后台服务。",
        program.display()
    );
    let wide = |s: &str| s.encode_utf16().chain([0]).collect::<Vec<_>>();
    let (text, title) = (wide(&question), wide("Hub · 账号登录"));
    // SAFETY: both strings are terminated and valid through the modal call.
    unsafe { MessageBoxW(0, text.as_ptr(), title.as_ptr(), 0x124) == 6 }
}

pub(super) fn maintain(
    profile: &Path,
    data: &Path,
    id: &str,
    confirm: fn(&str, &str, &Path) -> bool,
    retire: Retire,
) -> Result<()> {
    if !plain(data)
        || !plain(profile)
        || !plain(&data.join("hub.lock"))
        || !plain(&data.join("runtime.db"))
    {
        return Err(BAD_HOME);
    }
    let lock = fs::OpenOptions::new()
        .read(true)
        .write(true)
        .open(data.join("hub.lock"))
        .map_err(|_| BAD_HOME)?;
    lock.try_lock().map_err(|_| BUSY)?;
    crate::import::check(data).map_err(|_| Error(503, "import_incomplete"))?;
    let db =
        Connection::open_with_flags(data.join("runtime.db"), OpenFlags::SQLITE_OPEN_READ_WRITE)?;
    if db.query_row(
        "SELECT EXISTS(SELECT 1 FROM sessions WHERE archived=0)",
        [],
        |row| row.get::<_, bool>(0),
    )? {
        return Err(BUSY);
    }
    let _guard = managed_id(id).then(|| account_lock(data, id)).transpose()?;
    run_login(profile, data, id, confirm, retire, &db, false).map(drop)
}

/// A stable file shared by login, session admission and deletion. Never unlink
/// an unlocked file: a second process may already have opened it.
pub(crate) fn account_lock(data: &Path, id: &str) -> Result<fs::File> {
    if !managed_id(id) || !plain(data) {
        return Err(INVALID);
    }
    let path = data.join(format!("account-{id}.lock"));
    safe(&path)?;
    let file = fs::OpenOptions::new()
        .read(true)
        .write(true)
        .create(true)
        .truncate(false)
        .share_mode(3)
        .custom_flags(FILE_FLAG_OPEN_REPARSE_POINT.0)
        .open(&path)
        .map_err(|_| BAD_HOME)?;
    regular(&path)?.ok_or(BAD_HOME)?;
    file.try_lock().map_err(|_| BUSY)?;
    Ok(file)
}

fn online_db(data: &Path, id: &str) -> Result<(fs::File, Connection)> {
    let guard = account_lock(data, id)?;
    let path = data.join("runtime.db");
    if !plain(&path) {
        return Err(BAD_HOME);
    }
    let db = Connection::open_with_flags(path, OpenFlags::SQLITE_OPEN_READ_ONLY)?;
    let busy: i64 = db.query_row(
        "SELECT count(*) FROM sessions WHERE archived=0 AND json_extract(image,'$.account')=?1",
        [id],
        |row| row.get(0),
    )?;
    if busy != 0 {
        return Err(BUSY);
    }
    Ok((guard, db))
}

fn run_login(
    profile: &Path,
    data: &Path,
    id: &str,
    confirm: fn(&str, &str, &Path) -> bool,
    retire: Retire,
    db: &Connection,
    online: bool,
) -> Result<String> {
    if !plain(profile) {
        return Err(BAD_HOME);
    }
    let raw: String = db.query_row("SELECT body FROM settings WHERE id=1", [], |row| row.get(0))?;
    let mut saved = parse_object(raw.as_bytes())?;
    let mut cfg = Config::parse(&fs::read(profile).map_err(|_| INVALID)?)?;
    drop(cfg.credentials());
    let trusted: Vec<_> = cfg
        .set
        .profiles
        .values()
        .filter(|p| p.enabled)
        .map(|p| (p.engine.clone(), p.executable.clone()))
        .collect();
    if let Some(imported) =
        crate::import::settings(data).map_err(|_| Error(503, "import_incomplete"))?
    {
        cfg.adopt(&imported)?;
    }
    cfg.account_root = Some(data.to_owned());
    // Never take the interactive program from an import or the settings DB.
    // A stale template reference is quarantined instead of blocking every
    // unrelated account; the strict write path keeps rejecting it.
    let set = cfg.load_settings(&saved)?;
    if !set.accounts.managed.contains_key(id) {
        return Err(Error(400, "account_not_managed"));
    }
    let account = &set.accounts.accounts[id];
    let engine = account.engine.as_str();
    if !account.enabled || set.engines.get(engine).is_some_and(|e| !e.enabled) {
        return Err(Error(409, "account_unavailable"));
    }
    let mut programs = trusted
        .iter()
        .filter(|(name, _)| name == engine)
        .map(|(_, path)| path)
        .filter(|path| {
            path.file_name()
                .is_some_and(|n| n.eq_ignore_ascii_case(format!("{engine}.exe")))
        });
    let program = programs.next().ok_or(Error(409, "login_program_missing"))?;
    if programs.any(|other| other != program) || !plain(program) || !program.is_file() {
        return Err(Error(409, "login_program_ambiguous"));
    }
    let home = account.home.as_deref().ok_or(BAD_HOME)?;
    if engine == "codex" {
        layout::control_socket(home)?;
    }
    if !confirm(engine, id, program) {
        return Err(Error(403, "local_confirmation_required"));
    }
    let _agy_exe = if engine == "agy" {
        let guard = agy::checked_program(program)
            .map_err(|_| Error(409, "agy_private_login_unsupported"))?;
        directory(&data.join("accounts"))?;
        Some(guard)
    } else {
        None
    };
    claim(home, id)?;
    let before = stamp(home, engine)?;
    for part in [
        "AppData",
        "AppData/Local",
        "AppData/Roaming",
        "tmp",
        "app-server-control",
    ] {
        safe(&home.join(part))?;
    }
    let mut profile = json!({"home":home});
    engines::sign_in(engine, &mut profile, home);
    let temp = data.join(crate::contract::id("login-"));
    fs::create_dir(&temp).map_err(|_| BAD_HOME)?;
    let result = (|| {
        let mut env = engines::environment(&profile, &temp).map_err(|_| BAD_HOME)?;
        if engine == "agy" {
            env.insert("AGY_CLI_DISABLE_AUTO_UPDATE".into(), "1".into());
        } else {
            retire(home, program, &env)?;
        }
        let mut verified = |flag: bool| -> Result<()> {
            // Online, only the running Hub may change settings.
            if online {
                return Ok(());
            }
            saved["managed_accounts"][id]["verified"] = json!(flag);
            if db.execute("UPDATE settings SET body=? WHERE id=1", [saved.to_string()])? != 1 {
                return Err(STALE);
            }
            Ok(())
        };
        // Block the account across interruption. A clean cancellation may
        // retain an already verified login only if every stamp is unchanged.
        verified(false)?;
        let mut command = Command::new(program);
        if engine == "agy" {
            command.arg("--no-server");
        }
        let success = command
            .arg("login")
            .env_clear()
            .envs(env)
            .current_dir(home)
            .status()
            .is_ok_and(|status| status.success());
        check_owner(home, id)?;
        let after = stamp(home, engine)?;
        if after.is_some() && (success || (set.accounts.managed[id] && before == after)) {
            verified(true)?;
            if success {
                return Ok(());
            }
        }
        Err(FAILED)
    })();
    let _ = fs::remove_dir(temp.join("tmp"));
    let _ = fs::remove_dir(temp);
    result.map(|_| engine.to_owned())
}

#[derive(Debug, PartialEq)]
enum Mode {
    Offline,
    Online(Option<u16>),
}
fn mode(options: &[String]) -> Result<Mode> {
    match options {
        [] => Ok(Mode::Offline),
        [o] if o == "--online" => Ok(Mode::Online(None)),
        [o, h, url] if o == "--online" && h == "--hub-url" => {
            let port = url
                .strip_prefix("http://127.0.0.1:")
                .and_then(|p| p.parse::<u16>().ok())
                .filter(|p| *p != 0 && *url == format!("http://127.0.0.1:{p}"))
                .ok_or(INVALID)?;
            Ok(Mode::Online(Some(port)))
        }
        _ => Err(INVALID),
    }
}

async fn notify_hub(port: u16, profile: &Path, engine: &str, account: &str) -> Result<()> {
    if !plain(profile) {
        return Err(BAD_HOME);
    }
    let cfg = Config::parse(&fs::read(profile).map_err(|_| INVALID)?)?;
    let cid = crate::contract::id("verify-");
    let client = reqwest::Client::builder()
        .no_proxy()
        .redirect(reqwest::redirect::Policy::none())
        .retry(reqwest::retry::never())
        .timeout(std::time::Duration::from_secs(10))
        .build()
        .map_err(|_| FAILED)?;
    let response = client
        .post(format!("http://127.0.0.1:{port}/api/commands"))
        .bearer_auth(&cfg.token)
        .json(&json!({"v":1,"command_id":cid,"action":"configure",
            "payload":{"accounts":{"verify":{"engine":engine,"account":account}}}}))
        .send()
        .await
        .map_err(|_| FAILED)?;
    if !response.status().is_success() {
        return Err(FAILED);
    }
    let receipt = response.json::<Value>().await.map_err(|_| FAILED)?;
    if receipt["command_id"] != cid || receipt["state"] != "accepted" {
        return Err(FAILED);
    }
    Ok(())
}

fn online(profile: &Path, data: &Path, id: &str, port: Option<u16>, retire: Retire) -> Result<()> {
    let (_guard, db) = online_db(data, id)?;
    let engine = run_login(profile, data, id, interactive, retire, &db, true)?;
    if let Some(port) = port {
        // The synchronous library entry may already be inside Tokio.
        std::thread::scope(|scope| {
            scope
                .spawn(|| {
                    tokio::runtime::Builder::new_current_thread()
                        .enable_all()
                        .build()
                        .map_err(|_| FAILED)?
                        .block_on(notify_hub(port, profile, &engine, id))
                })
                .join()
                .map_err(|_| FAILED)
        })??;
    }
    Ok(())
}

fn login_args(args: &[String]) -> Result<(&Path, &Path, &str, Mode)> {
    let [verb, rest @ ..] = args else {
        return Err(INVALID);
    };
    if verb != "login" || rest.len() < 6 {
        return Err(INVALID);
    }
    // Desktop puts the online flags first. Keep the original six arguments
    // intact and also accept appending the flags to the offline invocation.
    let (base, options) = if rest[0] == "--online" {
        let (opts, base) = rest.split_at(rest.len() - 6);
        (base, opts)
    } else {
        rest.split_at(6)
    };
    let [p, profile, d, data, a, id] = base else {
        return Err(INVALID);
    };
    let mode = mode(options)?;
    if p != "--profile"
        || d != "--data-dir"
        || a != "--account"
        || (mode != Mode::Offline && !managed_id(id))
    {
        return Err(INVALID);
    }
    Ok((Path::new(profile), Path::new(data), id, mode))
}

pub fn login(args: &[String], retire: Retire) -> std::result::Result<(), String> {
    if matches!(args,[help] if matches!(help.as_str(),"--help"|"-h")) {
        println!("{USAGE}\n{SHORT_ROOT}");
        return Ok(());
    }
    let (profile, data, id, mode) = login_args(args).map_err(|_| USAGE.to_owned())?;
    if !io::stdin().is_terminal() || !io::stdout().is_terminal() {
        return Err("local_confirmation_required".into());
    }
    match mode {
        Mode::Offline => maintain(profile, data, id, interactive, retire),
        Mode::Online(port) => online(profile, data, id, port, retire),
    }
    .map_err(|e| {
        if e.1 == "account_home_too_long" {
            eprintln!("{SHORT_ROOT}");
        }
        e.1.to_owned()
    })?;
    println!("account_ready");
    Ok(())
}

/// Only tools/rust_accounts_test.py builds the mock EXEs and creates this
/// otherwise empty directory. Neither PATH nor an installed CLI is consulted.
#[cfg(test)]
#[test]
#[ignore = "requires synthetic fixture from tools/rust_accounts_test.py"]
fn synthetic_maintenance() {
    let Some(dir) = std::env::var_os("HUB_SYNTHETIC_ACCOUNTS") else {
        return;
    };
    let dir = PathBuf::from(dir);
    assert!(dir.is_absolute() && dir.file_name().unwrap() == "mock-accounts");
    let agy_only = std::env::var_os("HUB_TEST_AGY_ONLY").is_some();
    for (engine, leaf) in [
        ("codex", "normal"),
        ("codex", "张三"),
        ("codex", "A B"),
        ("agy", "agy"),
    ] {
        if agy_only && engine != "agy" {
            continue;
        }
        let exe = dir.join(format!("{engine}.exe"));
        assert!(exe.is_file());
        let data = dir.parent().unwrap().join(leaf);
        fs::create_dir(&data).unwrap();
        let profile = data.join("synthetic.json");
        let raw = json!({"v":1,"actor":"owner","token":"synthetic-auth-value","profiles":{
            "p":{"engine":engine,"executable":exe,"home":dir,"cwd":dir,"env":{"DO_NOT_INHERIT":"true"}}}});
        fs::write(&profile, raw.to_string()).unwrap();
        let mut c = Config::parse(raw.to_string().as_bytes()).unwrap();
        c.account_root = Some(data.clone());
        let saved = c
            .amend(
                &c.set,
                &json!({}),
                &json!({"accounts":{"add":{"engine":engine,"name":"test"}}}),
            )
            .unwrap();
        let id = saved["managed_accounts"]
            .as_object()
            .unwrap()
            .keys()
            .next()
            .unwrap();
        let db = Connection::open(data.join("runtime.db")).unwrap();
        db.execute_batch(
            "CREATE TABLE settings(id INTEGER,body TEXT);CREATE TABLE sessions(archived INTEGER)",
        )
        .unwrap();
        db.execute("INSERT INTO settings VALUES(1,?)", [saved.to_string()])
            .unwrap();
        let verified = || {
            let text: String = db
                .query_row("SELECT body FROM settings", [], |r| r.get(0))
                .unwrap();
            parse_object(text.as_bytes()).unwrap()["managed_accounts"][id]["verified"] == true
        };
        let lock = fs::File::create(data.join("hub.lock")).unwrap();
        let yes = |_: &str, _: &str, _: &Path| true;
        let idle = |_: &Path, _: &Path, _: &HashMap<String, String>| Ok(());
        let run = || maintain(&profile, &data, id, yes, idle);
        lock.try_lock().unwrap();
        assert_eq!(run(), Err(BUSY));
        drop(lock);
        db.execute("INSERT INTO sessions VALUES(0)", []).unwrap();
        assert_eq!(run(), Err(BUSY));
        db.execute("UPDATE sessions SET archived=1", []).unwrap();
        assert_eq!(
            maintain(&profile, &data, id, |_, _, _| false, idle),
            Err(Error(403, "local_confirmation_required"))
        );
        assert!(!verified() && !data.join("accounts").exists());
        if engine == "codex" {
            assert_eq!(
                maintain(&profile, &data, id, yes, |_, _, _| Err(Error(
                    409,
                    "account_daemon_busy"
                ))),
                Err(Error(409, "account_daemon_busy"))
            );
        }
        let set = c.overlay(&saved).unwrap();
        let home = set.accounts.accounts[id].home.clone().unwrap();
        if engine == "agy" {
            let mut isolated = json!({"engine":"agy", "executable":exe, "env":{}});
            assert!(agy_launch(&isolated).unwrap().is_none());
            engines::sign_in("agy", &mut isolated, &home);
            let other = dir.join("test.exe");
            fs::copy(&exe, &other).unwrap();
            isolated["executable"] = json!(other);
            fs::write(other.with_extension("ignore"), "").unwrap();
            // This mock advertises the flag but ignores USERPROFILE.
            assert_eq!(
                agy_launch(&isolated).unwrap_err().kind(),
                io::ErrorKind::Unsupported
            );
            fs::remove_file(other.with_extension("ignore")).unwrap();
            fs::write(other.with_extension("shared"), "").unwrap();
            assert_eq!(
                agy_launch(&isolated).unwrap_err().kind(),
                io::ErrorKind::Unsupported
            );
            fs::remove_file(other.with_extension("shared")).unwrap();
            fs::write(other.with_extension("legacy"), "").unwrap();
            let guard = agy_launch(&isolated).unwrap().unwrap();
            assert!(fs::OpenOptions::new().write(true).open(&other).is_err());
            drop(guard);
            fs::write(&other, "unsupported").unwrap();
            assert_eq!(
                agy_launch(&isolated).unwrap_err().kind(),
                io::ErrorKind::Unsupported
            );
            isolated.as_object_mut().unwrap().remove("engine");
            assert_eq!(
                agy_launch(&isolated).unwrap_err().kind(),
                io::ErrorKind::Unsupported
            );
            let unowned = data.join("unowned");
            fs::create_dir_all(unowned.join(AGY)).unwrap();
            fs::write(
                unowned.join(AGY).join("antigravity-oauth-token-unified"),
                "synthetic",
            )
            .unwrap();
            assert!(ready(&unowned, engine, None).unwrap());
            assert_eq!(ready(&unowned, engine, Some(id)), Err(BAD_HOME));
            assert_eq!(claim(&unowned, id), Err(BAD_HOME));
            assert!(!unowned.join(OWNER).exists());
        }
        run().unwrap();
        assert!(verified() && ready(&home, engine, Some(id)).unwrap());
        {
            if engine == "codex" {
                assert_eq!(home.parent(), Some(data.as_path()));
            } else {
                assert_eq!(home, data.join("accounts").join(id));
            }
            let reload = || {
                let raw: String = db
                    .query_row("SELECT body FROM settings", [], |r| r.get(0))
                    .unwrap();
                c.overlay(&parse_object(raw.as_bytes()).unwrap()).unwrap()
            };
            assert_eq!(reload().accounts.state(id), "ready");
            let marker = home.join(OWNER);
            assert_eq!(fs::read_to_string(&marker).unwrap(), id.as_str());
            let foreign = format!("{}{}", &id[..19], if id.ends_with('0') { 1 } else { 0 });
            assert_ne!(foreign, *id);
            fs::write(&marker, foreign).unwrap();
            assert_eq!(run(), Err(BAD_HOME));
            assert_eq!(reload().accounts.state(id), "home_unsafe");
            fs::write(marker, id).unwrap();
            let orphan = data.join("orphan");
            fs::create_dir(&orphan).unwrap();
            fs::write(orphan.join("auth.json"), "synthetic").unwrap();
            assert_eq!(claim(&orphan, id), Err(BAD_HOME));
            assert!(!orphan.join(OWNER).exists());
        }
        run().unwrap();
        assert_eq!(fs::read_to_string(home.join("calls")).unwrap(), "xx");
        fs::write(home.join("cancel"), "").unwrap();
        assert_eq!(run(), Err(FAILED));
        assert!(verified());
        fs::write(home.join("partial"), "").unwrap();
        assert_eq!(run(), Err(FAILED));
        assert!(!verified());
        if agy_only {
            continue;
        }
        let file = if engine == "codex" {
            home.join("auth.json")
        } else {
            home.join(AGY).join("antigravity-oauth-token-unified")
        };
        fs::hard_link(file, data.join("alias")).unwrap();
        assert_eq!(run(), Err(BAD_HOME));
    }
}

/// The fixture stops its private service before this test, then starts
/// the same service again to verify the ID, home, and command receipts.
#[cfg(test)]
#[test]
#[ignore = "requires stopped synthetic service from tools/rust_accounts_test.py"]
fn synthetic_service_login() {
    let mock = PathBuf::from(std::env::var_os("HUB_SYNTHETIC_ACCOUNTS").unwrap());
    let data = PathBuf::from(std::env::var_os("HUB_SYNTHETIC_DATA").unwrap());
    let id = std::env::var("HUB_SYNTHETIC_ID").unwrap();
    let work = mock.parent().unwrap();
    assert!(mock.is_absolute() && mock.ends_with("mock-accounts") && data.parent() == Some(work));
    let profile = work.join("config.json");
    let mut cfg = Config::parse(&fs::read(&profile).unwrap()).unwrap();
    assert_eq!(cfg.set.profiles["base"].executable, mock.join("codex.exe"));
    cfg.account_root = Some(data.clone());
    maintain(&profile, &data, &id, |_, _, _| true, |_, _, _| Ok(())).unwrap();
    let db = Connection::open(&data.join("runtime.db")).unwrap();
    let raw: String = db
        .query_row("SELECT body FROM settings", [], |r| r.get(0))
        .unwrap();
    let set = cfg.overlay(&parse_object(raw.as_bytes()).unwrap()).unwrap();
    let launch = set.signed_in("base", Some(&id)).unwrap();
    let home = data.join(format!("c{}", &id[..4]));
    assert_eq!(launch["home"], json!(home));
    assert_eq!(launch["env"]["CODEX_HOME"], json!(home));
    assert_eq!(fs::read_to_string(home.join("calls")).unwrap(), "x");
}

#[test]
fn online_flags_accept_only_a_canonical_local_listener() {
    let parse = |s: &str| mode(&s.split_whitespace().map(str::to_owned).collect::<Vec<_>>());
    assert_eq!(parse(""), Ok(Mode::Offline));
    assert_eq!(parse("--online"), Ok(Mode::Online(None)));
    assert_eq!(
        parse("--online --hub-url http://127.0.0.1:12345"),
        Ok(Mode::Online(Some(12345)))
    );
    for url in [
        "http://127.0.0.1:0",
        "http://127.0.0.1:65536",
        "http://127.0.0.1:001",
        "http://localhost:12",
        "https://127.0.0.1:12",
        "http://127.0.0.1:12@elsewhere",
        "http://127.0.0.1:12/",
        "http://127.0.0.1:12?x",
        "http://127.0.0.2:12",
    ] {
        assert_eq!(parse(&format!("--online --hub-url {url}")), Err(INVALID));
    }
    assert_eq!(parse("--hub-url http://127.0.0.1:12345"), Err(INVALID));
    assert_eq!(parse("--online --online"), Err(INVALID));
    let base = "--profile file --data-dir data --account 1234abcd1234abcd1234";
    let online = "--online --hub-url http://127.0.0.1:12345";
    for line in [
        format!("login {online} {base}"),
        format!("login {base} {online}"),
    ] {
        let args = line
            .split_whitespace()
            .map(str::to_owned)
            .collect::<Vec<_>>();
        assert_eq!(
            login_args(&args).unwrap(),
            (
                Path::new("file"),
                Path::new("data"),
                "1234abcd1234abcd1234",
                Mode::Online(Some(12345))
            )
        );
    }
}

#[test]
fn online_maintenance_locks_only_one_account_and_never_writes_settings() {
    let dir = std::env::temp_dir().join(crate::contract::id("online-"));
    fs::create_dir(&dir).unwrap();
    let id = "abcde123456789012345";
    let other = "abcde123456789012346";
    {
        let lock = fs::File::create(dir.join("hub.lock")).unwrap();
        lock.try_lock().unwrap();
        let db = Connection::open(dir.join("runtime.db")).unwrap();
        db.execute_batch("CREATE TABLE sessions(archived INTEGER,image TEXT); CREATE TABLE settings(id INTEGER,body TEXT);").unwrap();
        let saved =
            json!({"managed_accounts":{(id):{"engine":"agy","name":"test","verified":false}}});
        db.execute("INSERT INTO settings VALUES(1,?)", [saved.to_string()])
            .unwrap();
        for (archived, account) in [(0, other), (1, id)] {
            db.execute(
                "INSERT INTO sessions VALUES(?1,?2)",
                rusqlite::params![archived, json!({"account":account}).to_string()],
            )
            .unwrap();
        }
        let profile = dir.join("profile.json");
        let exe = dir.join("agy.exe");
        fs::write(&exe, "never execute").unwrap();
        fs::write(&profile,json!({"v":1,"actor":"owner","token":"synthetic-test-token","profiles":{"base":{"engine":"agy","executable":exe,"home":dir,"cwd":dir}}}).to_string()).unwrap();
        let no = |_: &str, _: &str, _: &Path| false;
        let idle = |_: &Path, _: &Path, _: &HashMap<String, String>| Ok(());
        assert_eq!(maintain(&profile, &dir, id, no, idle), Err(BUSY));
        assert!(matches!(online_db(&dir, other), Err(BUSY)));
        assert!(matches!(online_db(&dir, "../escape"), Err(INVALID)));
        let (guard, ro) = online_db(&dir, id).unwrap();
        assert!(ro.execute("UPDATE settings SET body='{}'", []).is_err());
        assert_eq!(
            run_login(&profile, &dir, id, no, idle, &ro, true),
            Err(Error(403, "local_confirmation_required"))
        );
        assert!(matches!(online_db(&dir, id), Err(BUSY)));
        db.execute("UPDATE sessions SET archived=1", []).unwrap();
        let _independent = online_db(&dir, other).unwrap();
        drop(guard);
        assert!(online_db(&dir, id).is_ok());
    }
    fs::remove_dir_all(dir).unwrap();
}

#[tokio::test]
async fn online_verify_posts_owner_command_and_checks_matching_receipt() {
    use axum::{http::HeaderMap, routing::post, Json, Router};
    let dir = std::env::temp_dir().join(crate::contract::id("verify-"));
    fs::create_dir(&dir).unwrap();
    let profile = dir.join("profile.json");
    let id = "1234abcd1234abcd1234";
    fs::write(
        &profile,
        json!({"v":1,"actor":"owner","token":"synthetic-owner-token",
        "clients":[{"actor":"other","token":"synthetic-other-token"}],
        "profiles":{"base":{"engine":"agy","executable":dir.join("agy.exe"),"cwd":dir,"home":dir}}})
        .to_string(),
    )
    .unwrap();
    let (tx, mut rx) = tokio::sync::mpsc::channel(2);
    let app = Router::new().route(
        "/api/commands",
        post(move |headers: HeaderMap, Json(body): Json<Value>| {
            let tx = tx.clone();
            async move {
                assert_eq!(headers["authorization"], "Bearer synthetic-owner-token");
                assert_eq!(body["v"], 1);
                assert_eq!(body["action"], "configure");
                assert!(!body.to_string().contains("synthetic"));
                let engine = body["payload"]["accounts"]["verify"]["engine"]
                    .as_str()
                    .unwrap();
                assert_eq!(
                    body["payload"],
                    json!({"accounts":{"verify":{"engine":engine,"account":id}}})
                );
                let cid = body["command_id"].as_str().unwrap();
                tx.send(cid.to_owned()).await.unwrap();
                Json(json!({"command_id":if engine=="agy" {cid} else {"stale"},"state":"accepted"}))
            }
        }),
    );
    let listener = tokio::net::TcpListener::bind(("127.0.0.1", 0))
        .await
        .unwrap();
    let port = listener.local_addr().unwrap().port();
    let server = tokio::spawn(async move { axum::serve(listener, app).await.unwrap() });
    notify_hub(port, &profile, "agy", id).await.unwrap();
    assert_eq!(notify_hub(port, &profile, "codex", id).await, Err(FAILED));
    assert_ne!(rx.recv().await.unwrap(), rx.recv().await.unwrap());
    server.abort();
    let _ = server.await;
    fs::remove_dir_all(dir).unwrap();
}
