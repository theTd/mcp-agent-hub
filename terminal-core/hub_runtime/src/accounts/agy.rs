//! The adapter supplies --no-server. An isolated login must also be able
//! to prove that it actually reads tokens from its own USERPROFILE.
use super::{engines, local, Value};
use serde_json::json;
use std::{
    collections::HashMap,
    fs::{self, File},
    io::{self, Read},
    os::windows::{fs::OpenOptionsExt, io::AsRawHandle, process::CommandExt},
    path::{Path, PathBuf},
    process::{Command, Stdio},
    sync::{LazyLock, Mutex},
    time::{Duration, Instant},
};
use windows::Win32::{
    Foundation::HANDLE,
    Storage::FileSystem::{
        GetFileInformationByHandle, BY_HANDLE_FILE_INFORMATION, FILE_ATTRIBUTE_REPARSE_POINT,
        FILE_FLAG_OPEN_REPARSE_POINT, FILE_SHARE_READ,
    },
};

const MODE: &str = "AGY_CLI_FORCE_FILE_TOKEN_STORAGE";

/// Only caller-supplied arguments, never the adapter's own switches.
pub(crate) fn agy_reserved(arg: &str) -> bool {
    let raw = arg.split('=').next().unwrap_or_default();
    let name = raw
        .trim_start_matches('-')
        .to_ascii_lowercase()
        .replace('_', "-");
    if !raw.starts_with('-') {
        return matches!(
            name.as_str(),
            "server" | "remote-control" | "install" | "update" | "mic-serve" | "login" | "logout"
        );
    }
    name.starts_with("remote")
        || matches!(
            name.as_str(),
            "server"
                | "no-server"
                | "hub"
                | "hub-port"
                | "auth"
                | "account"
                | "data-dir"
                | "home"
                | "gemini-dir"
                | "app-data-dir"
                | "use-host-auth"
                | "host-bridge-url"
                | "cli-dir-name"
                | "csrf-token"
                | "release-base-url"
                | "bg-updater"
        )
}

fn unsupported() -> io::Error {
    io::Error::new(io::ErrorKind::Unsupported, "agy_private_login_unsupported")
}

/// Hold the returned handle through spawn, outside the runtime write lock.
pub(crate) fn agy_launch(profile: &Value) -> io::Result<Option<File>> {
    if profile["env"][MODE] != "true" || profile["engine"].as_str().is_some_and(|e| e != "agy") {
        return Ok(None);
    }
    let exe = profile["executable"].as_str().ok_or_else(unsupported)?;
    checked_program(Path::new(exe))
        .map(Some)
        .map_err(|_| unsupported())
}

// Verify only the bytes which Windows will allow the caller to execute.
// Cache positive evidence, never an unsupported result or an open handle.
type Signature = (u32, u32, u32, u64, std::time::SystemTime);
static VERIFIED: LazyLock<Mutex<HashMap<PathBuf, Signature>>> = LazyLock::new(Default::default);

pub(super) fn checked_program(exe: &Path) -> io::Result<File> {
    if !local::plain(exe)
        || !exe
            .extension()
            .is_some_and(|e| e.eq_ignore_ascii_case("exe"))
    {
        return Err(unsupported());
    }
    let mut file = File::options()
        .read(true)
        .share_mode(FILE_SHARE_READ.0)
        .custom_flags(FILE_FLAG_OPEN_REPARSE_POINT.0)
        .open(exe)?;
    let mut info = BY_HANDLE_FILE_INFORMATION::default();
    // SAFETY: both the file handle and the output are live for this call.
    unsafe { GetFileInformationByHandle(HANDLE(file.as_raw_handle()), &mut info) }
        .map_err(|_| unsupported())?;
    let meta = file.metadata()?;
    if !meta.is_file() || info.dwFileAttributes & FILE_ATTRIBUTE_REPARSE_POINT.0 != 0 {
        return Err(unsupported());
    }
    let sig = (
        info.dwVolumeSerialNumber,
        info.nFileIndexHigh,
        info.nFileIndexLow,
        meta.len(),
        meta.modified()?,
    );
    if VERIFIED.lock().unwrap().get(exe) != Some(&sig) {
        verify_marker(&mut file)?;
        probe(exe)?;
        VERIFIED.lock().unwrap().insert(exe.to_owned(), sig);
    }
    Ok(file)
}

fn verify_marker(file: &mut File) -> io::Result<()> {
    let mut buf = vec![0; 128 * 1024];
    let mut kept = 0;
    loop {
        let n = file.read(&mut buf[kept..])?;
        if n == 0 {
            return Err(unsupported());
        }
        let end = kept + n;
        if buf[..end].windows(MODE.len()).any(|s| s == MODE.as_bytes()) {
            return Ok(());
        }
        kept = (MODE.len() - 1).min(end);
        buf.copy_within(end - kept..end, 0);
    }
}

/// Match the previous account check. No prompt, actual account, inherited
/// credentials, or diagnostic output is ever passed to the caller.
fn probe(exe: &Path) -> io::Result<()> {
    let root = std::env::temp_dir().join(crate::contract::id("agy-probe-"));
    if local::safe(&root) != Ok(false) {
        return Err(unsupported());
    }
    fs::create_dir(&root)?;
    let result = probe_in(exe, &root);
    if local::plain(&root) {
        fs::remove_dir_all(&root)?;
    }
    result
}

fn probe_in(exe: &Path, root: &Path) -> io::Result<()> {
    let home = root.join("profile");
    let other = root.join("home");
    fs::create_dir(&home)?;
    fs::create_dir(&other)?;
    let mut profile = json!({"home":home});
    engines::sign_in("agy", &mut profile, &home);
    let mut env = engines::environment(&profile, root)?;
    env.insert("HOME".into(), other.to_string_lossy().into_owned());
    env.insert("AGY_CLI_DISABLE_AUTO_UPDATE".into(), "1".into());
    env.insert("ANTIGRAVITY_DISABLE_TELEMETRY".into(), "1".into());
    let invoke = |args: &[&str]| {
        let mut cmd = Command::new(exe);
        cmd.args(args).current_dir(&home).env_clear().envs(&env);
        let result = output(cmd)?;
        check_tree(root)?;
        Ok::<_, io::Error>(result)
    };
    let (ok, help) = invoke(&["--help"])?;
    if !ok
        || !help
            .split_whitespace()
            .any(|s| s.split('=').next() == Some("--no-server"))
        || !help.lines().any(|l| {
            l.split_whitespace()
                .next()
                .is_some_and(|s| s.trim_end_matches(':') == "login")
        })
    {
        return Err(unsupported());
    }
    let status = || {
        let (ok, message) = invoke(&["--no-server", "login", "--status"])?;
        if ok
            || message.is_empty()
            || [
                "unknown flag",
                "unknown shorthand flag",
                "flag provided but not defined",
                "flag needs an argument",
                "usage:",
            ]
            .iter()
            .any(|s| message.contains(s))
        {
            return Err(unsupported());
        }
        // A changing time, process id or request id cannot establish
        // that the file was read. Compare the stable diagnostic only.
        Ok(message
            .split_whitespace()
            .map(|word| {
                let value = word.trim_matches(|c: char| !c.is_ascii_alphanumeric());
                if value
                    .strip_prefix("pid=")
                    .or_else(|| value.strip_prefix("pid:"))
                    .is_some_and(|s| s.bytes().all(|b| b.is_ascii_digit()))
                    || (value.len() >= 8
                        && value.bytes().all(|b| b.is_ascii_hexdigit() || b == b'-'))
                    || (value.matches(':').count() >= 2
                        && value
                            .bytes()
                            .all(|b| b.is_ascii_digit() || b"tz:.-+".contains(&b)))
                {
                    "<id>"
                } else {
                    word
                }
            })
            .collect::<Vec<_>>()
            .join(" "))
    };
    let empty = status()?;
    let store = home.join(local::AGY);
    fs::create_dir_all(&store)?;
    for name in ["antigravity-oauth-token-unified", "antigravity-oauth-token"] {
        let file = store.join(name);
        let session = store.join("antigravity-oauth-token-unified-session");
        use std::io::Write;
        File::create_new(&file)?.write_all(b"hub-isolation-probe\n")?;
        if name.ends_with("-unified") {
            File::create_new(&session)?;
        }
        let changed = status()? != empty;
        for path in [file, session] {
            if let Err(err) = fs::remove_file(path) {
                if err.kind() != io::ErrorKind::NotFound {
                    return Err(err);
                }
            }
        }
        if changed {
            if status()? != empty {
                return Err(unsupported());
            }
            return Ok(());
        }
    }
    Err(unsupported())
}

fn check_tree(path: &Path) -> io::Result<()> {
    for entry in fs::read_dir(path)? {
        let path = entry?.path();
        if !local::plain(&path)
            || ["cli-server.json", "cli-server.lock"]
                .iter()
                .any(|s| path.file_name().is_some_and(|n| n.eq_ignore_ascii_case(s)))
        {
            return Err(unsupported());
        }
        if path.is_dir() {
            check_tree(&path)?;
        }
    }
    Ok(())
}

fn output(mut cmd: Command) -> io::Result<(bool, String)> {
    use std::{sync::mpsc, thread};
    let mut child = cmd
        .creation_flags(0x08000000)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()?;
    let collect = |pipe: Box<dyn Read + Send>| {
        let (tx, rx) = mpsc::channel();
        thread::spawn(move || {
            let mut bytes = Vec::new();
            let read = pipe.take(65537).read_to_end(&mut bytes);
            if read.is_ok() && bytes.len() <= 65536 {
                let _ = tx.send(bytes);
            }
        });
        rx
    };
    let out = collect(Box::new(child.stdout.take().unwrap()));
    let err = collect(Box::new(child.stderr.take().unwrap()));
    let end = Instant::now() + Duration::from_secs(15);
    let status = loop {
        if let Some(s) = child.try_wait()? {
            break s;
        }
        if Instant::now() >= end {
            let _ = child.kill();
            let _ = child.wait();
            return Err(unsupported());
        }
        thread::sleep(Duration::from_millis(20));
    };
    let mut text = String::new();
    for rx in [out, err] {
        let bytes = rx
            .recv_timeout(end.saturating_duration_since(Instant::now()))
            .map_err(|_| unsupported())?;
        text.push_str(&String::from_utf8_lossy(&bytes));
        text.push('\n');
    }
    Ok((status.success(), text.trim().to_ascii_lowercase()))
}
