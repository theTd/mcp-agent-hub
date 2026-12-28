//! Where the hub lives and how it is launched. The portable build only knows its embedded payload and
//! its own directories; a development build resolves env first, then `config.json`, then the repo
//! this app was built from.

#[cfg(any(not(feature = "portable"), test))]
use std::path::Component;
use std::path::{Path, PathBuf};

use serde::Deserialize;
use serde_json::Value;

use crate::desktop_app_bridge::UpdatePreferences;
use crate::update_feed::FeedPolicy;
pub use crate::update_store::UpdateChannel;

/// Not 4444: that endpoint belongs to the Python edition, which may be running next to this one.
pub const DEFAULT_PORT: u16 = 4455;
/// Config and logs of the Rust edition. Never shared with the Python edition's
/// `mcp-agent-hub-portable` / `mcp-agent-hub-desktop` directories.
#[cfg(not(feature = "portable"))]
pub const APP_DIR_NAME: &str = "mcp-agent-hub-rust-desktop";
#[cfg(feature = "portable")]
pub const APP_DIR_NAME: &str = "mcp-agent-hub-rust-portable";
/// Managed Codex homes leave only 58 UTF-8 bytes for the real data directory.
const PORTABLE_DIR_NAME: &str = "mah-r";
const PORTABLE_OWNER: &str = ".mcp-agent-hub-rust-v1";
/// The start-at-login registry value. The display name is shared with the Python edition.
#[cfg(not(feature = "portable"))]
pub const AUTOSTART_NAME: &str = "MCP Agent Hub (Rust)";
#[cfg(feature = "portable")]
pub const AUTOSTART_NAME: &str = "MCP Agent Hub Portable (Rust)";

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct HubConfig {
    pub hub_exe: PathBuf,
    /// The directory holding the console's `index.html`.
    pub assets: PathBuf,
    /// The trusted service profile, which holds the desktop's Bearer token. Private to this user.
    pub profile: PathBuf,
    pub data_dir: PathBuf,
    pub port: u16,
}

impl HubConfig {
    fn new(hub_exe: PathBuf, assets: PathBuf, state_root: &Path, port: u16) -> Self {
        HubConfig {
            hub_exe,
            assets,
            profile: state_root.join("private").join("hub-profile.json"),
            data_dir: state_root.join("data"),
            port,
        }
    }

    pub fn origin(&self) -> String {
        format!("http://127.0.0.1:{}", self.port)
    }

    pub fn console_url(&self, session_id: Option<&str>) -> String {
        match session_id {
            Some(sid) => format!("{}/?session={}", self.origin(), encode_query_value(sid)),
            None => format!("{}/", self.origin()),
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Deserialize)]
#[serde(default)]
pub struct UpdaterConfig {
    pub auto_update: bool,
    pub auto_download: bool,
    pub auto_apply_on_restart: bool,
    pub update_channel: UpdateChannel,
    pub update_check_interval_minutes: u32,
    pub update_feed_url: Option<String>,
}

/// The candidate never goes online by itself: checking and downloading are opt-in until cutover.
impl Default for UpdaterConfig {
    fn default() -> Self {
        Self {
            auto_update: false,
            auto_download: false,
            auto_apply_on_restart: true,
            update_channel: UpdateChannel::Stable,
            update_check_interval_minutes: 360,
            update_feed_url: None,
        }
    }
}

/// Hub settings and updater settings share a flat file but have independent validation.
#[derive(Debug, Default, Clone, PartialEq, Deserialize)]
#[serde(from = "RawFileConfig")]
pub struct FileConfig {
    /// Development build only: the portable build always runs its embedded hub.
    pub repo_dir: Option<String>,
    pub hub_exe: Option<String>,
    pub port: Option<Value>,
    pub updater: UpdaterConfig,
    pub updater_config_error: Option<String>,
}

#[derive(Deserialize)]
struct RawFileConfig {
    #[serde(default)]
    repo_dir: Option<String>,
    #[serde(default)]
    hub_exe: Option<String>,
    #[serde(default)]
    port: Option<Value>,
    #[serde(flatten)]
    updater_fields: serde_json::Map<String, Value>,
}

impl From<RawFileConfig> for FileConfig {
    fn from(raw: RawFileConfig) -> Self {
        let result = parse_updater_config(raw.updater_fields);
        let (updater, updater_config_error) = match result {
            Ok(updater) => (updater, None),
            Err(error) => (UpdaterConfig {
                auto_update: false,
                auto_download: false,
                auto_apply_on_restart: false,
                ..UpdaterConfig::default()
            }, Some(error)),
        };
        Self { repo_dir: raw.repo_dir, hub_exe: raw.hub_exe, port: raw.port, updater, updater_config_error }
    }
}

fn parse_updater_config(mut fields: serde_json::Map<String, Value>) -> Result<UpdaterConfig, String> {
    fn field<T: serde::de::DeserializeOwned>(fields: &mut serde_json::Map<String, Value>, name: &str, default: T) -> Result<T, String> {
        fields.remove(name).map_or(Ok(default), |value| {
            serde_json::from_value(value).map_err(|_| format!("config.json 的 {name} 无效"))
        })
    }
    let defaults = UpdaterConfig::default();
    let config = UpdaterConfig {
        auto_update: field(&mut fields, "auto_update", defaults.auto_update)?,
        auto_download: field(&mut fields, "auto_download", defaults.auto_download)?,
        auto_apply_on_restart: field(&mut fields, "auto_apply_on_restart", defaults.auto_apply_on_restart)?,
        update_channel: field(&mut fields, "update_channel", defaults.update_channel)?,
        update_check_interval_minutes: field(&mut fields, "update_check_interval_minutes", defaults.update_check_interval_minutes)?,
        update_feed_url: field(&mut fields, "update_feed_url", defaults.update_feed_url)?,
    };
    if !(15..=10080).contains(&config.update_check_interval_minutes) {
        return Err("config.json 的 update_check_interval_minutes 必须在 15..=10080 范围内".into());
    }
    if let Some(url) = &config.update_feed_url {
        FeedPolicy::production().validate_manifest_url(url)
            .map_err(|_| "config.json 的 update_feed_url 必须是本仓库的规范 HTTPS latest.json 地址")?;
    }
    Ok(config)
}

pub fn parse_file_config(text: &str) -> Result<FileConfig, String> {
    serde_json::from_str(text.trim_start_matches('\u{feff}')).map_err(|e| format!("config.json 无法解析：{e}"))
}

/// The portable startup record next to `prepare.lock`: which hub process this root started and which
/// app instance owns it. A later start uses it to tell a leftover hub from an unrelated process. It
/// never carries a credential.
#[cfg(any(feature = "portable", test))]
pub mod launch_record {
    use std::path::{Path, PathBuf};

    use serde::{Deserialize, Serialize};

    use crate::update_store;
    use crate::windows_process::{self, ProcessIdentity};

    pub const LAUNCH_RECORD_VERSION: u32 = 1;

    #[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
    #[serde(deny_unknown_fields)]
    pub struct LaunchRecord {
        pub version: u32,
        pub hub_exe: PathBuf,
        pub data_dir: PathBuf,
        pub port: u16,
        /// The hub process and its Windows creation time; both 0 until a hub has been launched.
        pub pid: u32,
        pub creation_time: u64,
        #[serde(default, with = "update_store::optional_identity")]
        pub app: Option<ProcessIdentity>,
        pub state: String,
    }

    impl LaunchRecord {
        pub fn prepared(config: &super::HubConfig) -> Self {
            LaunchRecord {
                version: LAUNCH_RECORD_VERSION,
                hub_exe: config.hub_exe.clone(),
                data_dir: config.data_dir.clone(),
                port: config.port,
                pid: 0,
                creation_time: 0,
                app: None,
                state: "prepared".into(),
            }
        }

        /// Pin the record to the process that was just spawned and to the app that spawned it.
        /// Fails when either is already gone, so a record never names a PID it did not observe.
        pub fn with_owner(mut self, hub_pid: u32, app_pid: u32) -> Result<Self, String> {
            let hub = windows_process::process_identity(hub_pid)
                .ok_or_else(|| format!("无法读取刚启动的 Hub 进程 PID {hub_pid} 的创建时间"))?;
            self.pid = hub.pid;
            self.creation_time = hub.creation_time;
            self.app = Some(
                windows_process::process_identity(app_pid)
                    .ok_or_else(|| format!("无法读取应用进程 PID {app_pid} 的创建时间"))?,
            );
            self.state = "running".into();
            validate_launch_record(&self)?;
            Ok(self)
        }

        /// The recorded app, when it is still that exact process. A reused PID (same number,
        /// different creation time) is another program and never keeps an orphan hub alive.
        pub fn live_app_pid(&self) -> Option<u32> {
            self.app
                .filter(|identity| windows_process::process_is_alive(*identity))
                .map(|identity| identity.pid)
        }
    }

    pub fn parse_launch_record(text: &str) -> Result<LaunchRecord, String> {
        let record: LaunchRecord = serde_json::from_str(text.trim_start_matches('\u{feff}'))
            .map_err(|e| format!("launch.json 无法解析：{e}"))?;
        validate_launch_record(&record)?;
        Ok(record)
    }

    pub fn validate_launch_record(record: &LaunchRecord) -> Result<(), String> {
        if record.version != LAUNCH_RECORD_VERSION {
            return Err(format!("launch.json 版本 {} 不受支持", record.version));
        }
        if record.port == 0 {
            return Err("launch.json 的 port 不是有效端口：0".into());
        }
        for (field, path) in [("hub_exe", &record.hub_exe), ("data_dir", &record.data_dir)] {
            if !path.is_absolute() {
                return Err(format!("launch.json 的 {field} 不是绝对路径：{}", path.display()));
            }
        }
        if (record.pid == 0) != (record.creation_time == 0)
            || record.app.is_some_and(|app| app.pid == 0 || app.creation_time == 0)
        {
            return Err("launch.json 的进程标识不完整".into());
        }
        if record.state.trim().is_empty() {
            return Err("launch.json 的 state 为空".into());
        }
        Ok(())
    }

    /// Atomic: a reader sees the old record or the new one, never a prefix.
    pub fn write_launch_record(path: &Path, record: &LaunchRecord) -> Result<(), String> {
        validate_launch_record(record)?;
        update_store::write_json(path, record)
    }

    /// `None` when the record does not exist. An unreadable or invalid record is moved aside, so a
    /// damaged file cannot block every later start.
    pub fn recover_launch_record(path: &Path) -> Result<Option<LaunchRecord>, String> {
        let bytes = match std::fs::read(path) {
            Ok(bytes) => bytes,
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => return Ok(None),
            Err(error) => return Err(format!("无法读取 {}：{error}", path.display())),
        };
        match parse_launch_record(&String::from_utf8_lossy(&bytes)) {
            Ok(record) => Ok(Some(record)),
            Err(error) => {
                let aside = path.with_file_name(format!(
                    ".launch.json.invalid-{}",
                    update_store::new_update_id()?
                ));
                std::fs::rename(path, &aside).map_err(|e| {
                    format!("{error}；且无法移走损坏的 {}（{e}），请手动删除", path.display())
                })?;
                Ok(None)
            }
        }
    }

}

#[cfg(feature = "portable")]
pub use launch_record::parse_launch_record;
#[cfg(any(feature = "portable", test))]
pub use launch_record::{recover_launch_record, write_launch_record, LaunchRecord};

/// The repo this app was built from: `CARGO_MANIFEST_DIR\..\..` (desktop\src-tauri → repo).
#[cfg(any(not(feature = "portable"), test))]
pub fn built_from_repo() -> PathBuf {
    normalize(&Path::new(env!("CARGO_MANIFEST_DIR")).join("..").join(".."))
}

/// Lexical normalisation (drops `.` and resolves `..`), so paths read cleanly in the error view.
#[cfg(any(not(feature = "portable"), test))]
pub fn normalize(path: &Path) -> PathBuf {
    let mut out = PathBuf::new();
    for comp in path.components() {
        match comp {
            Component::CurDir => {}
            Component::ParentDir => {
                if !out.pop() {
                    out.push("..");
                }
            }
            other => out.push(other.as_os_str()),
        }
    }
    out
}

#[cfg(any(test, not(feature = "portable")))]
fn non_empty(value: Option<String>) -> Option<String> {
    value
        .map(|v| v.trim().to_string())
        .filter(|v| !v.is_empty())
}

fn parse_port(text: &str, source: &str) -> Result<u16, String> {
    match text.trim().parse::<u16>() {
        Ok(p) if p > 0 => Ok(p),
        _ => Err(format!("{source} 不是有效端口：{text}")),
    }
}

fn port_from_json(value: &Value) -> Result<Option<u16>, String> {
    match value {
        Value::Null => Ok(None),
        Value::Number(n) => match n.as_u64() {
            Some(p) if (1..=65535).contains(&p) => Ok(Some(p as u16)),
            _ => Err(format!("config.json 的 port 不是有效端口：{n}")),
        },
        Value::String(s) if s.trim().is_empty() => Ok(None),
        Value::String(s) => parse_port(s, "config.json 的 port").map(Some),
        other => Err(format!("config.json 的 port 不是有效端口：{other}")),
    }
}

/// Development build: env var, else config.json, else the default. The hub and the console default to
/// the resolved repo's release build and `static/`.
#[cfg(any(not(feature = "portable"), test))]
pub fn resolve(
    env: &dyn Fn(&str) -> Option<String>,
    file: &FileConfig,
    default_repo: &Path,
    state_root: &Path,
) -> Result<HubConfig, String> {
    let repo = non_empty(env("AGENT_HUB_REPO"))
        .or_else(|| non_empty(file.repo_dir.clone()))
        .map(PathBuf::from)
        .unwrap_or_else(|| default_repo.to_path_buf());
    let hub_exe = non_empty(env("AGENT_HUB_EXE"))
        .or_else(|| non_empty(file.hub_exe.clone()))
        .map(PathBuf::from)
        .unwrap_or_else(|| repo.join("terminal-core/target/release/hub.exe"));
    let port = match non_empty(env("AGENT_HUB_PORT")) {
        Some(text) => parse_port(&text, "AGENT_HUB_PORT")?,
        None => configured_port(file)?,
    };
    Ok(HubConfig::new(hub_exe, repo.join("static"), state_root, port))
}

/// The portable build runs only what it unpacked: no environment, repository or executable override.
#[cfg(feature = "portable")]
pub fn resolve_portable(file: &FileConfig, resources: &Path, root: &Path) -> Result<HubConfig, String> {
    Ok(HubConfig::new(
        resources.join("hub.exe"),
        resources.join("static"),
        root,
        configured_port(file)?,
    ))
}

/// One configured endpoint. Silently moving to another port would let a second hub open the same
/// data directory while the first one is still alive.
pub fn configured_port(file: &FileConfig) -> Result<u16, String> {
    Ok(file.port.as_ref().map(port_from_json).transpose()?.flatten().unwrap_or(DEFAULT_PORT))
}

/// Both launch inputs must exist; the message names the missing path.
pub fn validate(cfg: &HubConfig) -> Result<(), String> {
    for (what, path) in [
        ("Hub 程序", cfg.hub_exe.clone()),
        ("控制台页面", cfg.assets.join("index.html")),
    ] {
        if !path.is_file() {
            return Err(format!("找不到{what}：{}", path.display()));
        }
    }
    Ok(())
}

fn env_dir(var: &str) -> PathBuf {
    std::env::var_os(var)
        .map(PathBuf::from)
        .unwrap_or_else(std::env::temp_dir)
}

/// `%APPDATA%\<app dir>\config.json`
pub fn config_file_path() -> PathBuf {
    env_dir("APPDATA").join(APP_DIR_NAME).join("config.json")
}

pub fn ui_theme_path() -> PathBuf {
    config_file_path().with_file_name("ui-theme.json")
}

pub fn ui_theme_preference() -> String {
    #[derive(Deserialize)]
    #[serde(deny_unknown_fields)]
    struct Theme {
        preference: String,
    }

    crate::update_store::read_json::<Theme>(&ui_theme_path(), 128)
        .ok()
        .flatten()
        .map(|theme| theme.preference)
        .filter(|value| matches!(value.as_str(), "system" | "dark" | "light"))
        .unwrap_or_else(|| "system".into())
}

/// `%LOCALAPPDATA%\<app dir>\logs`
pub fn log_dir() -> PathBuf {
    env_dir("LOCALAPPDATA").join(APP_DIR_NAME).join("logs")
}

pub(crate) fn portable_root_path() -> PathBuf {
    env_dir("LOCALAPPDATA").join(PORTABLE_DIR_NAME).join("portable")
}

pub fn resolved_portable_root() -> Result<PathBuf, String> {
    let local = std::env::var_os("LOCALAPPDATA").ok_or("缺少本机应用数据目录")?;
    portable_root_in(Path::new(&local))
}

/// Only the known LocalAppData parent may have been relocated. Never
/// follow a junction at the short name or adopt a pre-existing directory.
fn portable_root_in(local: &Path) -> Result<PathBuf, String> {
    use crate::update_store;
    use std::path::{Component, Prefix};
    let drive = matches!(local.components().next(), Some(Component::Prefix(p))
        if matches!(p.kind(), Prefix::Disk(_) | Prefix::VerbatimDisk(_)));
    if !drive || !local.is_absolute() {
        return Err("本机应用数据目录必须是本地磁盘的绝对路径".into());
    }
    let local = update_store::resolve_real_root(local)?;
    let base = local.join(PORTABLE_DIR_NAME);
    if update_store::safe_metadata(&base)?.is_none() {
        publish_portable_root(&base)?;
    }
    let root = base.join("portable");
    let conflict = || format!("无法确认 {} 属于本便携版，已停止启动，请核对目录归属", base.display());
    let owner = update_store::read_json::<(u32, u32, u32)>(&root.join(PORTABLE_OWNER), 128)
        .map_err(|_| conflict())?;
    if owner != Some(portable_identity(&root).map_err(|_| conflict())?) {
        return Err(conflict());
    }
    Ok(root)
}

/// Keep the non-secret marker bound to this directory across a rename.
fn portable_identity(root: &Path) -> Result<(u32, u32, u32), String> {
    use std::os::windows::{fs::OpenOptionsExt, io::AsRawHandle};
    use windows_sys::Win32::Storage::FileSystem::{
        GetFileInformationByHandle, BY_HANDLE_FILE_INFORMATION, FILE_ATTRIBUTE_DIRECTORY,
        FILE_ATTRIBUTE_REPARSE_POINT, FILE_FLAG_BACKUP_SEMANTICS, FILE_FLAG_OPEN_REPARSE_POINT,
    };
    if !crate::update_store::safe_metadata(root)?.is_some_and(|m| m.is_dir()) {
        return Err("unsafe_portable_root".into());
    }
    let dir = std::fs::OpenOptions::new()
        .access_mode(0)
        .custom_flags(FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT)
        .open(root)
        .map_err(|e| e.to_string())?;
    let mut info = BY_HANDLE_FILE_INFORMATION::default();
    // SAFETY: the handle and output storage are live for the call.
    if unsafe { GetFileInformationByHandle(dir.as_raw_handle(), &mut info) } == 0 {
        return Err(std::io::Error::last_os_error().to_string());
    }
    let kind = info.dwFileAttributes & (FILE_ATTRIBUTE_DIRECTORY | FILE_ATTRIBUTE_REPARSE_POINT);
    if kind != FILE_ATTRIBUTE_DIRECTORY {
        return Err("unsafe_portable_root".into());
    }
    Ok((info.dwVolumeSerialNumber, info.nFileIndexHigh, info.nFileIndexLow))
}

/// Concurrent first starts can only see a complete marked installation.
/// Publish without replacement, then verify whichever directory won.
fn publish_portable_root(base: &Path) -> Result<(), String> {
    use crate::update_store;
    use std::fs;
    let nonce = update_store::new_update_id()?;
    let stage = base.with_file_name(format!(".mah-r-{nonce}"));
    let root = stage.join("portable");
    let marker = root.join(PORTABLE_OWNER);
    fs::create_dir(&stage).map_err(|e| e.to_string())?;
    if let Err(error) = fs::create_dir(&root) {
        let _ = fs::remove_dir(&stage);
        return Err(error.to_string());
    }
    let mut marked = None;
    let result = (|| {
        let identity = portable_identity(&root)?;
        // The directory itself is staged. An extra atomic-write temp file
        // here would lengthen the path and allow replacing an existing mark.
        let file = fs::File::create_new(&marker).map_err(|e| e.to_string())?;
        marked = Some(identity);
        serde_json::to_writer(&file, &identity).map_err(|e| e.to_string())?;
        file.sync_all().map_err(|e| e.to_string())?;
        drop(file);
        update_store::move_file(&stage, base, false)
    })();
    // Never recursively delete entries or clean the destination.
    if let Err(error) = result {
        if marked.is_some() && portable_identity(&root).ok() == marked {
            let _ = fs::remove_file(&marker);
        }
        let _ = fs::remove_dir(&root);
        let _ = fs::remove_dir(&stage);
        if update_store::safe_metadata(base)?.is_none() {
            return Err(error);
        }
    }
    Ok(())
}

/// The preferences in config.json right now. A file that cannot be read turns everything off, as
/// the update controller does.
pub fn saved_update_preferences() -> UpdatePreferences {
    load_file().map_or(
        UpdatePreferences {
            auto_update: false,
            auto_download: false,
            auto_apply_on_restart: false,
        },
        |file| UpdatePreferences::from(&file.updater),
    )
}

pub fn save_update_preferences(
    path: &Path,
    preferences: &UpdatePreferences,
) -> Result<(), String> {
    let mut fields: serde_json::Map<String, Value> = match std::fs::read_to_string(path) {
        Ok(text) => serde_json::from_str(text.trim_start_matches('\u{feff}'))
            .map_err(|_| "invalid_updater_config")?,
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => Default::default(),
        Err(_) => return Err("read_updater_config_failed".into()),
    };
    fields.insert("auto_update".into(), preferences.auto_update.into());
    fields.insert("auto_download".into(), preferences.auto_download.into());
    fields.insert(
        "auto_apply_on_restart".into(),
        preferences.auto_apply_on_restart.into(),
    );
    crate::update_store::write_json(path, &fields)
}

/// Load and resolve the live configuration (process env + config.json if present).
pub fn load_file() -> Result<FileConfig, String> {
    let path = config_file_path();
    match std::fs::read(&path) {
        Ok(bytes) => {
            let text = String::from_utf8_lossy(&bytes);
            parse_file_config(text.trim_start_matches('\u{feff}'))
        }
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(FileConfig::default()),
        Err(e) => Err(format!("无法读取 {}：{e}", path.display())),
    }
}

#[cfg(not(feature = "portable"))]
pub fn load() -> Result<HubConfig, String> {
    let env = |name: &str| std::env::var(name).ok();
    let state_root = crate::update_store::resolve_real_root(&env_dir("LOCALAPPDATA").join(APP_DIR_NAME))?;
    resolve(&env, &load_file()?, &built_from_repo(), &state_root)
}

fn encode_query_value(value: &str) -> String {
    let mut out = String::with_capacity(value.len());
    for b in value.bytes() {
        if b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_' | b'.' | b'~') {
            out.push(b as char);
        } else {
            out.push_str(&format!("%{b:02X}"));
        }
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::collections::HashMap;

    fn env_of(pairs: &[(&str, &str)]) -> impl Fn(&str) -> Option<String> {
        let map: HashMap<String, String> = pairs
            .iter()
            .map(|(k, v)| (k.to_string(), v.to_string()))
            .collect();
        move |name: &str| map.get(name).cloned()
    }

    fn resolved(pairs: &[(&str, &str)], file: &str) -> Result<HubConfig, String> {
        let file = parse_file_config(file).unwrap();
        resolve(&env_of(pairs), &file, Path::new(r"C:\built\repo"), Path::new(r"C:\state"))
    }

    #[test]
    fn defaults_follow_the_built_repo_and_keep_state_apart() {
        let cfg = resolved(&[], "{}").unwrap();
        assert_eq!(cfg.hub_exe, Path::new(r"C:\built\repo\terminal-core\target\release\hub.exe"));
        assert_eq!(cfg.assets, Path::new(r"C:\built\repo\static"));
        assert_eq!(cfg.profile, Path::new(r"C:\state\private\hub-profile.json"));
        assert_eq!(cfg.data_dir, Path::new(r"C:\state\data"));
        assert_eq!(cfg.port, DEFAULT_PORT);
    }

    #[test]
    fn portable_root_is_published_once_and_resists_foreign_directories() {
        use std::fs;
        assert!(portable_root_in(Path::new("relative")).is_err());
        let dir = tempfile::tempdir().unwrap();
        let local = crate::update_store::resolve_real_root(dir.path()).unwrap();
        let base = local.join("mah-r");
        let root = base.join("portable");
        fs::create_dir(&base).unwrap();
        assert!(portable_root_in(&local).is_err());
        assert!(!root.exists());
        fs::create_dir(&root).unwrap();
        let foreign = root.join("keep.txt");
        fs::write(&foreign, "untouched").unwrap();
        assert!(portable_root_in(&local).is_err());
        assert!(!root.join(PORTABLE_OWNER).exists());

        let fresh = local.join("中文 user");
        fs::create_dir(&fresh).unwrap();
        let installed = portable_root_in(&fresh).unwrap();
        assert_eq!(installed, fresh.join(r"mah-r\portable"));
        let marker = installed.join(PORTABLE_OWNER);
        let before = crate::update_store::file_identity(&marker).unwrap();
        // A concurrent creator loses the no-replace rename. It must leave
        // the winner and all of its files alone and remove its own staging.
        publish_portable_root(installed.parent().unwrap()).unwrap();
        assert_eq!(fs::read_dir(&fresh).unwrap().count(), 1);
        assert_eq!(portable_root_in(&fresh).unwrap(), installed);
        assert_eq!(crate::update_store::file_identity(&marker).unwrap(), before);

        let copied = root.join(PORTABLE_OWNER);
        fs::copy(marker, &copied).unwrap();
        assert!(portable_root_in(&local).is_err());
        fs::write(&copied, "invalid").unwrap();
        assert!(portable_root_in(&local).is_err());
        assert_eq!(fs::read_to_string(copied).unwrap(), "invalid");
        assert_eq!(fs::read_to_string(foreign).unwrap(), "untouched");
        assert_eq!(fs::read_dir(root).unwrap().count(), 2);
    }

    #[test]
    #[cfg(feature = "portable")]
    fn portable_paths_match_the_managed_codex_socket_budget() {
        assert_eq!(APP_DIR_NAME, "mcp-agent-hub-rust-portable");
        for (user, bytes) in [("bob", 46), ("张三", 49), ("Test User 12345", 58), ("Test User 123456", 59)] {
            let local = PathBuf::from(format!(r"X:\Users\{user}\AppData\Local"));
            let root = local.join(PORTABLE_DIR_NAME).join("portable");
            let cfg = resolve_portable(&parse_file_config("{}").unwrap(), &root.join("resources"), &root).unwrap();
            assert_eq!(cfg.data_dir, local.join(r"mah-r\portable\data"));
            assert_eq!(cfg.profile, root.join(r"private\hub-profile.json"));
            assert_eq!(cfg.data_dir.to_str().unwrap().len(), bytes);
            let socket = cfg.data_dir.join(r"c1234\app-server-control\app-server-control.sock");
            assert_eq!(socket.to_str().unwrap().len() <= 107, bytes <= 58);
        }
    }

    #[test]
    fn this_edition_shares_no_endpoint_or_directory_with_the_python_edition() {
        assert_ne!(DEFAULT_PORT, 4444);
        for name in [APP_DIR_NAME, PORTABLE_DIR_NAME] {
            assert!(!["mcp-agent-hub-portable", "mcp-agent-hub-desktop"].contains(&name));
        }
        for config in [include_str!("../tauri.conf.json"), include_str!("../tauri.portable.conf.json")] {
            let config: Value = serde_json::from_str(config).unwrap();
            let identifier = config["identifier"].as_str().unwrap();
            assert!(!["local.mcp-agent-hub.portable", "local.mcp-agent-hub.desktop"].contains(&identifier));
        }
        assert!(!["MCP Agent Hub", "MCP Agent Hub Portable"].contains(&AUTOSTART_NAME));
    }

    #[test]
    fn env_overrides_file_per_key_and_blank_values_are_ignored() {
        let file = r#"{"repo_dir":"D:\\hub","hub_exe":"D:\\built\\hub.exe","port":"4500"}"#;
        let cfg = resolved(&[], file).unwrap();
        assert_eq!((cfg.hub_exe.as_path(), cfg.port), (Path::new(r"D:\built\hub.exe"), 4500));
        assert_eq!(cfg.assets, Path::new(r"D:\hub\static"));
        let cfg = resolved(&[("AGENT_HUB_PORT", "4465"), ("AGENT_HUB_REPO", r"E:\wt"), ("AGENT_HUB_EXE", " ")], file).unwrap();
        assert_eq!((cfg.hub_exe.as_path(), cfg.port), (Path::new(r"D:\built\hub.exe"), 4465));
        assert_eq!(cfg.assets, Path::new(r"E:\wt\static"));
        assert_eq!(resolved(&[], r#"{"repo_dir":"  ","port":""}"#).unwrap().port, DEFAULT_PORT);
    }

    #[test]
    fn invalid_ports_are_errors() {
        for port in ["abc", "0", "70000"] {
            assert!(resolved(&[("AGENT_HUB_PORT", port)], "{}").is_err(), "{port}");
        }
        for file in [r#"{"port":99999}"#, r#"{"port":0}"#, r#"{"port":true}"#] {
            assert!(resolved(&[], file).is_err(), "{file}");
        }
    }

    #[test]
    fn unknown_keys_and_bad_json() {
        assert!(parse_file_config(r#"{"other": 1}"#).is_ok());
        assert!(parse_file_config("{not json").is_err());
    }

    #[test]
    fn updater_defaults_stay_offline_and_match_the_example_config() {
        let empty = parse_file_config("{}").unwrap();
        let example = parse_file_config(include_str!("../../portable/config.example.json")).unwrap();
        assert!(!empty.updater.auto_update && !empty.updater.auto_download);
        assert_eq!(empty, example);
        assert_eq!(empty.updater_config_error, None);
    }

    #[test]
    fn invalid_updater_fields_are_isolated_from_hub_config() {
        for (name, value) in [
            ("auto_update", "\"yes\""),
            ("auto_download", "null"),
            ("auto_apply_on_restart", "3"),
            ("update_channel", "\"nightly\""),
            ("update_check_interval_minutes", "14"),
            ("update_check_interval_minutes", "10081"),
            ("update_feed_url", "\"http://127.0.0.1:9/latest.json?token=private\""),
        ] {
            let input = format!("\u{feff}{{\"hub_exe\":\"hub.exe\",\"repo_dir\":\"repo\",\"port\":4500,\"unknown\":true,\"{name}\":{value}}}");
            let file = parse_file_config(&input).unwrap();
            let error = file.updater_config_error.as_deref().unwrap();
            assert!(error.contains(name));
            assert!(!error.contains("private"));
            assert!(!file.updater.auto_update);
            assert!(!file.updater.auto_download);
            assert!(!file.updater.auto_apply_on_restart);
            let hub = resolved(&[], &input).unwrap();
            assert_eq!((hub.port, hub.hub_exe), (4500, PathBuf::from("hub.exe")));
        }
    }

    #[test]
    fn updater_accepts_the_canonical_release_url_and_interval_bounds() {
        for minutes in [15, 10080] {
            let raw = format!(r#"{{"update_channel":"prerelease","update_check_interval_minutes":{minutes},"auto_update":true,"update_feed_url":"https://github.com/theTd/mcp-agent-hub/releases/download/v2.0.0-rc.1/latest.json","auto_download":false}}"#);
            let file = parse_file_config(&raw).unwrap();
            assert_eq!(file.updater.update_channel, UpdateChannel::Prerelease);
            assert_eq!(file.updater.update_check_interval_minutes, minutes);
            assert!(file.updater.auto_update);
            assert!(!file.updater.auto_download);
            assert!(file.updater.update_feed_url.is_some());
            assert!(file.updater_config_error.is_none());
        }
    }

    #[test]
    fn built_from_repo_points_at_the_repo_root() {
        let root = built_from_repo();
        assert!(root.join("static/index.html").is_file(), "{}", root.display());
        assert!(!root.to_string_lossy().contains(".."));
    }

    #[test]
    fn normalize_resolves_parent_components() {
        assert_eq!(normalize(Path::new(r"C:\a\b\..\c\.\d")), PathBuf::from(r"C:\a\c\d"));
    }

    fn config_in(dir: &Path) -> HubConfig {
        HubConfig::new(dir.join("hub.exe"), dir.join("static"), dir, 4465)
    }

    #[test]
    fn validate_names_the_missing_path() {
        let dir = tempfile::tempdir().unwrap();
        let cfg = config_in(dir.path());
        assert!(validate(&cfg).unwrap_err().contains("hub.exe"));
        std::fs::write(&cfg.hub_exe, "").unwrap();
        assert!(validate(&cfg).unwrap_err().contains("index.html"));
        std::fs::create_dir(&cfg.assets).unwrap();
        std::fs::write(cfg.assets.join("index.html"), "").unwrap();
        assert!(validate(&cfg).is_ok());
    }

    #[test]
    fn console_url_encodes_the_session() {
        let cfg = config_in(Path::new(r"C:\x"));
        assert_eq!(cfg.console_url(None), "http://127.0.0.1:4465/");
        assert_eq!(cfg.console_url(Some("ab-12")), "http://127.0.0.1:4465/?session=ab-12");
        assert_eq!(cfg.console_url(Some("a b&c")), "http://127.0.0.1:4465/?session=a%20b%26c");
    }

    #[cfg(feature = "portable")]
    #[test]
    fn portable_runs_only_its_own_payload() {
        let file = parse_file_config(r#"{"repo_dir":"E:\\old-hub","hub_exe":"E:\\other.exe","port":4500}"#).unwrap();
        let cfg = resolve_portable(&file, Path::new(r"C:\r\resources\id"), Path::new(r"C:\r")).unwrap();
        assert_eq!(cfg.hub_exe, Path::new(r"C:\r\resources\id\hub.exe"));
        assert_eq!(cfg.assets, Path::new(r"C:\r\resources\id\static"));
        assert_eq!(cfg.data_dir, Path::new(r"C:\r\data"));
        assert_eq!(cfg.port, 4500);
    }

    #[test]
    fn launch_record_pins_both_processes_and_carries_no_credential() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("launch.json");
        let me = std::process::id();
        let prepared = LaunchRecord::prepared(&config_in(dir.path()));
        assert_eq!(prepared.live_app_pid(), None);
        let record = prepared.with_owner(me, me).unwrap();
        write_launch_record(&path, &record).unwrap();
        assert!(!std::fs::read_to_string(&path).unwrap().contains("token"));
        assert_eq!(recover_launch_record(&path).unwrap(), Some(record.clone()));
        assert_eq!(record.live_app_pid(), Some(me));
        // Same number, different creation time: Windows reused the PID for another program.
        let mut reused = record.clone();
        reused.app.as_mut().unwrap().creation_time += 1;
        assert_eq!(reused.live_app_pid(), None);
    }

    #[test]
    fn a_bad_launch_record_is_rejected_and_moved_aside() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("launch.json");
        let good = LaunchRecord::prepared(&config_in(dir.path()));
        write_launch_record(&path, &good).unwrap();
        for change in [
            (|r: &mut LaunchRecord| r.port = 0) as fn(&mut LaunchRecord),
            |r| r.version = 2,
            |r| r.pid = 7,
            |r| r.hub_exe = "relative.exe".into(),
        ] {
            let mut bad = good.clone();
            change(&mut bad);
            assert!(write_launch_record(&path, &bad).is_err());
        }
        assert_eq!(recover_launch_record(&path).unwrap(), Some(good), "a rejected record never replaces the published one");
        std::fs::write(&path, "{not json").unwrap();
        assert_eq!(recover_launch_record(&path).unwrap(), None);
        assert!(!path.exists());
        assert_eq!(std::fs::read_dir(dir.path()).unwrap().count(), 1, "the damaged record is kept aside");
    }
}
