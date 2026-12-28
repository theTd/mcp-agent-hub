//! The embedded Rust payload (`hub.exe` and the console) and the single-owner startup gate of one
//! portable root: unpack and verify, end a hub that outlived its app, and claim the port.
//!
//! `data.lock` decides who owns the root. Whoever holds it owns the launch record, the port and the
//! data directory; whoever cannot take it touches nothing. The only process this module ever ends
//! is the exact instance that this root's own record names, running this root's own payload, after
//! the app that started it is gone.
use crate::{
    hub_config::{self, HubConfig, LaunchRecord},
    owned_hub, update_store,
    windows_process::{self, ProcessIdentity, ProcessRef},
};
use std::{
    fs,
    io::Write,
    path::{Path, PathBuf},
    sync::atomic::{AtomicBool, AtomicU64, Ordering},
    time::{Duration, Instant, SystemTime},
};

include!(concat!(env!("OUT_DIR"), "/portable_resources.rs"));

const STAGING_PREFIX: &str = ".staging-";
const INCOMPLETE_PREFIX: &str = ".incomplete-";
const STALE_STAGING_AGE: Duration = Duration::from_secs(60 * 60);
/// A hub whose app just died closes by itself when its stdin does.
const ORPHAN_EXIT_WAIT: Duration = Duration::from_secs(3);
const ORPHAN_KILL_WAIT: Duration = Duration::from_secs(10);
const PREPARE_LOCK_WAIT: Duration = Duration::from_secs(120);

static EXTRACT_SEQUENCE: AtomicU64 = AtomicU64::new(0);

/// A portable start failure that the shell can show as it is.
#[derive(Debug, Clone)]
pub struct PortableError(String);

impl PortableError {
    pub fn new(message: impl Into<String>) -> Self {
        PortableError(message.into())
    }
}

impl From<String> for PortableError {
    fn from(message: String) -> Self {
        PortableError::new(message)
    }
}

impl From<&str> for PortableError {
    fn from(message: &str) -> Self {
        PortableError::new(message)
    }
}

impl std::fmt::Display for PortableError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(&self.0)
    }
}

impl std::error::Error for PortableError {}

fn path_key(path: &Path) -> String {
    let text = path.to_string_lossy().replace('/', "\\");
    text.trim_start_matches("\\\\?\\")
        .trim_end_matches('\\')
        .to_lowercase()
}

fn is_within(path: &Path, dir: &Path) -> bool {
    let path = path_key(path);
    let dir = path_key(dir);
    path == dir || path.starts_with(&(dir + "\\"))
}

/// A payload directory is complete only when every embedded file matches its embedded bytes. The
/// directory name is the content hash of those files (`PAYLOAD_ID`), so a published directory is
/// immutable and is never repaired in place while a Hub may still be serving it.
fn payload_complete(dest: &Path) -> bool {
    FILES.iter().all(|(name, bytes)| {
        fs::read(dest.join(name)).is_ok_and(|actual| actual == *bytes)
    })
}

fn write_payload_file(path: &Path, bytes: &[u8]) -> Result<(), String> {
    let mut file = fs::File::create(path).map_err(|e| format!("无法展开程序资源：{e}"))?;
    file.write_all(bytes)
        .and_then(|()| file.sync_all())
        .map_err(|e| format!("无法展开程序资源：{e}"))
}

fn stage_path(resources: &Path) -> PathBuf {
    let sequence = EXTRACT_SEQUENCE.fetch_add(1, Ordering::Relaxed);
    resources.join(format!(
        "{STAGING_PREFIX}{PAYLOAD_ID}-{}-{sequence}",
        std::process::id()
    ))
}

fn aside_path(resources: &Path) -> PathBuf {
    let sequence = EXTRACT_SEQUENCE.fetch_add(1, Ordering::Relaxed);
    resources.join(format!(
        "{INCOMPLETE_PREFIX}{PAYLOAD_ID}-{}-{sequence}",
        std::process::id()
    ))
}

/// Best-effort removal of staging directories left by a crash. The caller holds `prepare.lock`, and
/// only old directories in our own naming are touched. A junction is never followed: what it points
/// to is not ours.
fn cleanup_stale_staging(resources: &Path) {
    let Ok(entries) = fs::read_dir(resources) else {
        return;
    };
    let now = SystemTime::now();
    for entry in entries.flatten() {
        let name = entry.file_name();
        let name = name.to_string_lossy();
        if !name.starts_with(STAGING_PREFIX) && !name.starts_with(INCOMPLETE_PREFIX) {
            continue;
        }
        let old = update_store::safe_metadata(&entry.path())
            .ok()
            .flatten()
            .filter(fs::Metadata::is_dir)
            .and_then(|meta| now.duration_since(meta.modified().ok()?).ok())
            .is_some_and(|age| age > STALE_STAGING_AGE);
        if old {
            let _ = fs::remove_dir_all(entry.path());
        }
    }
}

fn payload_lock_error(dest: &Path, detail: impl std::fmt::Display) -> PortableError {
    PortableError::new(format!(
        "无法展开程序资源：{} 被占用（{detail}）。请关闭正在使用这个目录的程序后重试",
        dest.display()
    ))
}

fn unpack(root: &Path) -> Result<PathBuf, PortableError> {
    let resources = root.join("resources");
    // Neither the directory nor anything above it may lead somewhere else.
    update_store::ensure_dir(&resources)
        .map_err(|error| format!("无法使用资源目录 {}：{error}", resources.display()))?;
    let dest = resources.join(PAYLOAD_ID);
    update_store::safe_metadata(&dest)
        .map_err(|error| format!("无法使用资源目录 {}：{error}", dest.display()))?;
    // Published payloads are never rewritten: a stale hub may still serve this exact directory.
    if payload_complete(&dest) {
        return Ok(dest);
    }
    cleanup_stale_staging(&resources);
    // `create_dir` fails on anything that is already there, so the files below land in a new one.
    let staging = stage_path(&resources);
    fs::create_dir(&staging).map_err(|e| format!("无法展开程序资源：{e}"))?;
    for (name, bytes) in FILES {
        let path = staging.join(name);
        fs::create_dir_all(path.parent().unwrap()).map_err(|e| e.to_string())?;
        write_payload_file(&path, bytes)?;
    }
    if !payload_complete(&staging) {
        let _ = fs::remove_dir_all(&staging);
        return Err(PortableError::new("无法展开程序资源：展开后的文件不完整"));
    }
    // The rename publishes a complete directory in one step; a crash leaves only a staging dir.
    let Err(error) = fs::rename(&staging, &dest) else {
        return Ok(dest);
    };
    let aside = aside_path(&resources);
    let published = fs::rename(&dest, &aside)
        .map_err(|move_error| format!("{move_error}；{error}"))
        .and_then(|()| {
            fs::rename(&staging, &dest).map_err(|error| {
                let _ = fs::rename(&aside, &dest);
                error.to_string()
            })
        });
    match published {
        Ok(()) => {
            let _ = fs::remove_dir_all(&aside);
            Ok(dest)
        }
        Err(error) => {
            let _ = fs::remove_dir_all(&staging);
            Err(payload_lock_error(&dest, error))
        }
    }
}

/// The hub that an earlier app of this root left behind. Every part has to match: that very process
/// instance still runs, its image is the recorded one inside this root's own `resources`, the record
/// is about this root's data directory, and the app that owned it is gone. Anything else is somebody
/// else's process, whatever its name, command line or port says.
fn orphan_hub(root: &Path, record: &LaunchRecord) -> Option<ProcessRef> {
    let owner_lives = record
        .live_app_pid()
        .is_some_and(|pid| pid != std::process::id());
    let ours = path_key(&record.data_dir) == path_key(&root.join("data"))
        && is_within(&record.hub_exe, &root.join("resources"));
    if owner_lives || !ours {
        return None;
    }
    let hub = ProcessRef::open(ProcessIdentity {
        pid: record.pid,
        creation_time: record.creation_time,
    })?;
    let image = hub.image()?;
    (path_key(&image) == path_key(&record.hub_exe)).then_some(hub)
}

/// End the leftover hub, if there is one. It gets a moment to finish the shutdown that its app's
/// death started. The caller holds the data lock. Returns the PID that was ended.
async fn end_orphan(root: &Path) -> Result<Option<u32>, PortableError> {
    let Some(record) = hub_config::recover_launch_record(&root.join("launch.json"))? else {
        return Ok(None);
    };
    let Some(hub) = orphan_hub(root, &record) else {
        return Ok(None);
    };
    for (end, wait) in [(false, ORPHAN_EXIT_WAIT), (true, ORPHAN_KILL_WAIT)] {
        if end {
            hub.terminate();
        }
        let deadline = Instant::now() + wait;
        while Instant::now() < deadline {
            if !hub.is_running() {
                return Ok(Some(hub.pid()));
            }
            tokio::time::sleep(Duration::from_millis(50)).await;
        }
    }
    Err(PortableError::new(format!(
        "上次残留的 Hub（PID {}）无法结束，请手动结束它后重试",
        hub.pid()
    )))
}

/// The configured port must be free. Whoever listens there is named and left alone.
async fn claim_port(port: u16, wait: Duration) -> Result<(), PortableError> {
    // A process that has just ended may still hold its listener for a moment.
    if !owned_hub::wait_port_free(port, wait).await {
        let occupier = owned_hub::port_occupier(port).unwrap_or_else(|| "另一个程序".into());
        return Err(PortableError::new(format!(
            "端口 {port} 已被{occupier}占用。本应用不会连接或结束它，请关闭它后重试，或在 config.json 中换一个端口"
        )));
    }
    // A listener check alone can lose the race.
    std::net::TcpListener::bind(windows_process::loopback(port))
        .map(drop)
        .map_err(|error| PortableError::new(format!("端口 {port} 当前不可绑定：{error}")))
}

/// A root that is ready for one hub. The lock goes to the hub that is started with it.
#[derive(Debug)]
pub struct Prepared {
    pub config: HubConfig,
    pub data_lock: fs::File,
    /// The leftover hub that had to be ended, for the log.
    pub ended: Option<u32>,
}

/// Unpack the payload and claim this root for the hub that is about to start.
pub async fn prepare(
    progress: impl Fn(&str, &str),
    cancel: &AtomicBool,
) -> Result<Prepared, PortableError> {
    let root = hub_config::resolved_portable_root()?;
    prepare_in(&root, &hub_config::load_file()?, &progress, cancel).await
}

async fn prepare_in(
    root: &Path,
    file: &hub_config::FileConfig,
    progress: &impl Fn(&str, &str),
    cancel: &AtomicBool,
) -> Result<Prepared, PortableError> {
    let _lock = prepare_lock(root, progress, cancel).await?;
    let data_lock = claim_data(root)?;
    let ended = end_orphan(root).await?;
    let config = unpacked_config(root, file)?;
    let wait = if ended.is_some() { ORPHAN_KILL_WAIT } else { Duration::ZERO };
    claim_port(config.port, wait).await?;
    let mut record = LaunchRecord::prepared(&config);
    record.app = windows_process::process_identity(std::process::id());
    hub_config::write_launch_record(&root.join("launch.json"), &record)?;
    Ok(Prepared { config, data_lock, ended })
}

/// Another live copy of this app, wherever it was started from, holds this lock with its hub.
fn claim_data(root: &Path) -> Result<fs::File, PortableError> {
    update_store::lock_exclusive(&root.join("data.lock"), Duration::ZERO).map_err(|error| {
        if error != "update_lock_busy" {
            return PortableError::new(format!("无法取得便携版数据锁：{error}"));
        }
        // Read only to name it. The record of a live owner is not ours to repair or move.
        let owner = fs::read_to_string(root.join("launch.json"))
            .ok()
            .and_then(|text| hub_config::parse_launch_record(&text).ok())
            .and_then(|record| record.live_app_pid())
            .map(|pid| format!("（PID {pid}）"))
            .unwrap_or_default();
        PortableError::new(format!(
            "另一个便携版实例{owner}正在使用这份数据，本次启动已中止，没有改动它。请使用那个窗口，或先完全退出它"
        ))
    })
}

/// `--portable-prepare-only`: check that this package unpacks completely and that its hub and
/// console are in place. It may run next to a live app, so it claims no port and no launch record.
pub async fn prepare_only() -> Result<HubConfig, PortableError> {
    let root = hub_config::resolved_portable_root()?;
    let _lock = prepare_lock(&root, &|_: &str, _: &str| {}, &AtomicBool::new(false)).await?;
    unpacked_config(&root, &hub_config::load_file()?)
}

fn unpacked_config(root: &Path, file: &hub_config::FileConfig) -> Result<HubConfig, PortableError> {
    let cfg = hub_config::resolve_portable(file, &unpack(root)?, root)?;
    hub_config::validate(&cfg)?;
    Ok(cfg)
}

async fn prepare_lock(
    root: &Path,
    progress: &impl Fn(&str, &str),
    cancel: &AtomicBool,
) -> Result<fs::File, PortableError> {
    let path = root.join("prepare.lock");
    let deadline = Instant::now() + PREPARE_LOCK_WAIT;
    loop {
        match update_store::lock_exclusive(&path, Duration::ZERO) {
            Ok(lock) => return Ok(lock),
            Err(error) if error == "update_lock_busy" => {}
            Err(error) => return Err(PortableError::new(format!("无法锁定便携版目录：{error}"))),
        }
        if cancel.load(Ordering::SeqCst) {
            return Err("启动已取消".into());
        }
        if Instant::now() >= deadline {
            return Err("等待另一个启动中的便携版超时，可重试".into());
        }
        progress("正在等待另一个启动中的便携版…", "");
        tokio::time::sleep(Duration::from_millis(250)).await;
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::windows::process::CommandExt;
    use std::process::{Child, Command, Stdio};

    const CREATE_NO_WINDOW: u32 = 0x0800_0000;

    fn block_on<F: std::future::Future>(f: F) -> F::Output {
        tauri::async_runtime::block_on(f)
    }

    fn leftovers(root: &Path) -> usize {
        fs::read_dir(root.join("resources"))
            .unwrap()
            .flatten()
            .filter(|entry| entry.file_name().to_string_lossy().starts_with('.'))
            .count()
    }

    #[test]
    fn the_payload_is_the_hub_and_its_console_and_nothing_else() {
        let names: Vec<_> = FILES.iter().map(|(name, _)| *name).collect();
        assert!(names.contains(&"hub.exe") && names.contains(&"static/index.html"));
        for name in &names {
            assert!(
                matches!(*name, "hub.exe" | "README.zh-CN.md") || name.starts_with("static/"),
                "unexpected payload member {name}"
            );
        }
        let hub = FILES.iter().find(|(name, _)| *name == "hub.exe").unwrap().1;
        assert_eq!(crate::update_helper::sha256_hex(hub), HUB_SHA256);
    }

    #[test]
    fn a_published_payload_is_complete_and_never_rewritten() {
        let temp = tempfile::tempdir().unwrap();
        let path = unpack(temp.path()).unwrap();
        assert_eq!(path, temp.path().join("resources").join(PAYLOAD_ID));
        assert!(payload_complete(&path));
        fs::write(path.join("user-marker"), b"keep").unwrap();
        assert_eq!(unpack(temp.path()).unwrap(), path);
        assert_eq!(fs::read(path.join("user-marker")).unwrap(), b"keep");
        assert_eq!(leftovers(temp.path()), 0);
    }

    #[test]
    fn a_changed_or_incomplete_payload_is_replaced_as_a_whole_directory() {
        let temp = tempfile::tempdir().unwrap();
        let path = unpack(temp.path()).unwrap();
        for damage in [
            (|path: &Path| fs::write(path.join("hub.exe"), "broken").unwrap()) as fn(&Path),
            |path| fs::remove_file(path.join("static/index.html")).unwrap(),
        ] {
            damage(&path);
            fs::write(path.join("left-by-a-crash"), b"old").unwrap();
            assert_eq!(unpack(temp.path()).unwrap(), path);
            assert!(payload_complete(&path));
            assert!(!path.join("left-by-a-crash").exists(), "replaced, not merged");
            assert_eq!(leftovers(temp.path()), 0);
        }
    }

    #[test]
    fn payload_paths_are_case_and_separator_insensitive() {
        let resources = Path::new(r"C:\Users\me\portable\resources");
        assert!(is_within(Path::new("c:/users/me/PORTABLE/resources/id/hub.exe"), resources));
        assert!(is_within(Path::new(r"\\?\C:\Users\me\portable\resources"), resources));
        assert!(!is_within(Path::new(r"C:\Users\me\portable\resources-other\hub.exe"), resources));
    }

    // --- Only this root's own leftover is ever ended ---------------------------------------------

    /// A copy of a system program that idles, started from `path`, so the OS reports that image.
    struct StandIn(Child);

    impl StandIn {
        fn at(path: &Path) -> Self {
            fs::create_dir_all(path.parent().unwrap()).unwrap();
            let system = PathBuf::from(std::env::var_os("SystemRoot").unwrap()).join("System32");
            fs::copy(system.join("PING.EXE"), path).unwrap();
            let child = Command::new(path)
                .args(["-n", "60", "127.0.0.1"])
                .creation_flags(CREATE_NO_WINDOW)
                .stdin(Stdio::null())
                .stdout(Stdio::null())
                .stderr(Stdio::null())
                .spawn()
                .expect("spawn a stand-in process");
            StandIn(child)
        }

        fn identity(&self) -> ProcessIdentity {
            windows_process::process_identity(self.0.id()).expect("a live stand-in")
        }
    }

    impl Drop for StandIn {
        fn drop(&mut self) {
            let _ = self.0.kill();
            let _ = self.0.wait();
        }
    }

    fn free_port() -> u16 {
        std::net::TcpListener::bind("127.0.0.1:0").unwrap().local_addr().unwrap().port()
    }

    fn config(root: &Path, port: u16) -> HubConfig {
        HubConfig {
            hub_exe: root.join("resources").join("id").join("hub.exe"),
            assets: root.join("resources").join("id").join("static"),
            profile: root.join("private").join("hub-profile.json"),
            data_dir: root.join("data"),
            port,
        }
    }

    fn publish(root: &Path, port: u16, hub: ProcessIdentity, app: ProcessIdentity) -> LaunchRecord {
        let mut record = LaunchRecord::prepared(&config(root, port));
        (record.pid, record.creation_time, record.app) = (hub.pid, hub.creation_time, Some(app));
        hub_config::write_launch_record(&root.join("launch.json"), &record).unwrap();
        record
    }

    /// The identity of a process that is gone: a live number, but another instance.
    fn gone(process: &StandIn) -> ProcessIdentity {
        let mut identity = process.identity();
        identity.creation_time += 1;
        identity
    }

    fn prepare_at(root: &Path, port: u16) -> Result<Prepared, PortableError> {
        let file = hub_config::parse_file_config(&format!(r#"{{"port":{port}}}"#)).unwrap();
        block_on(prepare_in(root, &file, &|_: &str, _: &str| {}, &AtomicBool::new(false)))
    }

    fn recorded(root: &Path) -> LaunchRecord {
        hub_config::recover_launch_record(&root.join("launch.json")).unwrap().unwrap()
    }

    #[test]
    fn a_held_data_lock_stops_a_second_start_before_it_touches_anything() {
        let temp = tempfile::tempdir().unwrap();
        let root = update_store::resolve_real_root(temp.path()).unwrap();
        let cfg = config(&root, free_port());
        let hub = StandIn::at(&cfg.hub_exe);
        let app = StandIn::at(&root.join("elsewhere").join("app.exe"));
        // Even a record that would allow it: the lock alone decides.
        for owner in [app.identity(), gone(&app)] {
            let record = publish(&root, cfg.port, hub.identity(), owner);
            let held = claim_data(&root).unwrap();
            let error = prepare_at(&root, cfg.port).unwrap_err().to_string();
            assert!(error.contains("另一个便携版实例"), "{error}");
            assert_eq!(error.contains(&format!("PID {}", app.0.id())), owner == app.identity());
            assert!(windows_process::process_is_alive(hub.identity()));
            assert_eq!(recorded(&root), record);
            assert!(!root.join("resources").join(PAYLOAD_ID).exists(), "nothing was unpacked");
            drop(held);
        }
    }

    #[test]
    fn the_leftover_hub_of_a_dead_app_is_ended_and_the_root_can_be_claimed() {
        let temp = tempfile::tempdir().unwrap();
        let root = update_store::resolve_real_root(temp.path()).unwrap();
        let port = free_port();
        let mut hub = StandIn::at(&config(&root, port).hub_exe);
        // Windows reused the app's PID for another program: same number, another instance.
        let bystander = StandIn::at(&root.join("elsewhere").join("app.exe"));
        publish(&root, port, hub.identity(), gone(&bystander));

        let prepared = prepare_at(&root, port).unwrap();
        assert_eq!(prepared.ended, Some(hub.0.id()));
        assert!(hub.0.try_wait().unwrap().is_some());
        assert!(windows_process::process_is_alive(bystander.identity()));
        let claimed = recorded(&root);
        assert_eq!((claimed.pid, claimed.port), (0, port));
        assert_eq!(claimed.live_app_pid(), Some(std::process::id()));
        assert!(claim_data(&root).is_err(), "the claim lasts as long as the lock");
        drop(prepared);
        claim_data(&root).unwrap();
    }

    #[test]
    fn a_process_that_only_looks_like_ours_is_never_ended() {
        let temp = tempfile::tempdir().unwrap();
        let root = update_store::resolve_real_root(temp.path()).unwrap();
        let other_root = root.join("other");
        let port = free_port();
        let dead = StandIn::at(&root.join("elsewhere").join("app.exe"));
        let app = gone(&dead);
        let ours = config(&root, port).hub_exe;
        // Same name elsewhere, another program of this payload, the same payload of another root.
        let same_image = StandIn::at(&ours);
        let elsewhere = StandIn::at(&root.join("elsewhere").join("hub.exe"));
        let neighbour = StandIn::at(&root.join("resources").join("id").join("other.exe"));
        let foreign = StandIn::at(&config(&other_root, port).hub_exe);
        // A command line that merely names the payload directory.
        let payload = root.join("resources").join(PAYLOAD_ID);
        let mentions = Command::new("cmd.exe")
            .args(["/d", "/c"])
            .raw_arg(format!("title {}\\x && ping -n 60 127.0.0.1 >nul", payload.display()))
            .creation_flags(CREATE_NO_WINDOW)
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .spawn()
            .map(StandIn)
            .unwrap();
        let line = windows_process::process_command_line(mentions.0.id()).unwrap();
        assert!(line.contains(PAYLOAD_ID), "{line}");

        let everyone = [&same_image, &elsewhere, &neighbour, &foreign, &mentions];
        let refuse = |record: &LaunchRecord| {
            assert!(orphan_hub(&root, record).is_none(), "{record:?}");
        };
        for process in everyone {
            // Named by the record as our hub.exe, but running another image.
            if process.0.id() != same_image.0.id() {
                refuse(&publish(&root, port, process.identity(), app));
            }
            // The recorded instance is gone and its number belongs to this process now.
            refuse(&publish(&root, port, gone(process), app));
        }
        // The right image, started for other data, or still owned by a live app.
        let mut record = publish(&root, port, same_image.identity(), app);
        record.data_dir = other_root.join("data");
        refuse(&record);
        refuse(&publish(&root, port, same_image.identity(), dead.identity()));
        // A hub of another root, recorded faithfully, in this root's record.
        let mut record = publish(&other_root, port, foreign.identity(), app);
        refuse(&record);
        record.data_dir = root.join("data");
        refuse(&record);

        // A whole start leaves every one of them running.
        publish(&root, port, gone(&same_image), app);
        assert_eq!(prepare_at(&root, port).unwrap().ended, None);
        for process in everyone {
            assert!(windows_process::process_is_alive(process.identity()));
        }
    }

    #[test]
    fn a_foreign_listener_is_named_and_left_alone() {
        let temp = tempfile::tempdir().unwrap();
        let root = update_store::resolve_real_root(temp.path()).unwrap();
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        let stale = StandIn::at(&root.join("elsewhere").join("app.exe"));
        let record = publish(&root, port, gone(&stale), gone(&stale));
        let error = prepare_at(&root, port).unwrap_err().to_string();
        assert!(error.contains(&format!("PID {}", std::process::id())), "{error}");
        assert_eq!(recorded(&root), record, "a failed start leaves the record as it was");
        drop(listener);
        assert_eq!(prepare_at(&root, port).unwrap().config.port, port);
    }

    #[test]
    fn cleanup_keeps_what_is_not_an_old_staging_directory_of_ours() {
        let temp = tempfile::tempdir().unwrap();
        let root = update_store::resolve_real_root(temp.path()).unwrap();
        let resources = root.join("resources");
        let outside = root.join("outside");
        fs::create_dir_all(&resources).unwrap();
        fs::create_dir(&outside).unwrap();
        fs::write(outside.join("keep"), b"theirs").unwrap();
        let old = |name: &str| {
            let path = resources.join(name);
            fs::create_dir(&path).unwrap();
            fs::write(path.join("part"), b"x").unwrap();
            age(&path);
            path
        };
        let ours = [old(".staging-x-1-0"), old(".incomplete-x-1-0")];
        let foreign = old("notes");
        let fresh = resources.join(".staging-x-2-0");
        fs::create_dir(&fresh).unwrap();
        // Old by both dates, the link's and its target's: only what it is protects it.
        let link = resources.join(".staging-link");
        junction(&link, &outside);
        age(&outside);
        age(&link);
        cleanup_stale_staging(&resources);
        assert!(fs::symlink_metadata(&link).is_ok());
        assert!(ours.iter().all(|path| !path.exists()));
        assert!(foreign.join("part").exists() && fresh.exists());
        assert_eq!(fs::read(outside.join("keep")).unwrap(), b"theirs");

        // `resources` itself, or the payload directory in it, leading elsewhere is refused.
        fs::remove_dir(&link).unwrap();
        junction(&resources.join(PAYLOAD_ID), &outside);
        assert!(unpack(&root).is_err());
        fs::remove_dir(resources.join(PAYLOAD_ID)).unwrap();
        fs::remove_dir_all(&resources).unwrap();
        junction(&resources, &outside);
        assert!(unpack(&root).is_err());
        assert_eq!(fs::read_dir(&outside).unwrap().count(), 1);
        fs::remove_dir(&resources).unwrap();
    }

    fn age(path: &Path) {
        use std::os::windows::fs::OpenOptionsExt;
        const FILE_FLAG_BACKUP_SEMANTICS: u32 = 0x0200_0000;
        const FILE_FLAG_OPEN_REPARSE_POINT: u32 = 0x0020_0000;
        let dir = fs::OpenOptions::new()
            .write(true)
            .custom_flags(FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT)
            .open(path)
            .unwrap();
        dir.set_modified(SystemTime::now() - STALE_STAGING_AGE * 2).unwrap();
    }

    fn junction(link: &Path, target: &Path) {
        let status = Command::new("cmd.exe")
            .args(["/d", "/c", "mklink", "/J"])
            .args([link, target])
            .stdout(Stdio::null())
            .status()
            .unwrap();
        assert!(status.success());
        assert!(update_store::safe_metadata(link).is_err());
    }

    #[test]
    fn a_second_start_waits_for_the_prepare_lock_until_cancelled() {
        let temp = tempfile::tempdir().unwrap();
        let root = update_store::resolve_real_root(temp.path()).unwrap();
        let cancel = AtomicBool::new(false);
        let held = block_on(prepare_lock(&root, &|_: &str, _: &str| {}, &cancel)).unwrap();
        let cancel_on_progress = |_: &str, _: &str| cancel.store(true, Ordering::SeqCst);
        assert!(block_on(prepare_lock(&root, &cancel_on_progress, &cancel)).is_err());
        drop(held);
        block_on(prepare_lock(&root, &|_: &str, _: &str| {}, &cancel)).unwrap();
    }
}
