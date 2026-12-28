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
const USAGE: &str = "hub account login --profile FILE --data-dir DIR --account ID";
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

fn check_owner(home: &Path, id: &str) -> Result<()> {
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
    result
}

pub fn login(args: &[String], retire: Retire) -> std::result::Result<(), String> {
    if matches!(args,[help] if matches!(help.as_str(),"--help"|"-h")) {
        println!("{USAGE}\n{SHORT_ROOT}");
        return Ok(());
    }
    let [verb, p, profile, d, data, a, id] = args else {
        return Err(USAGE.into());
    };
    if verb != "login" || p != "--profile" || d != "--data-dir" || a != "--account" {
        return Err(USAGE.into());
    }
    if !io::stdin().is_terminal() || !io::stdout().is_terminal() {
        return Err("local_confirmation_required".into());
    }
    maintain(Path::new(profile), Path::new(data), id, interactive, retire).map_err(|e| {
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
