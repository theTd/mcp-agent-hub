//! Portable executable verification and journaled Windows replacement.

use std::fs;
use std::io::{Read, Write};
use std::net::{SocketAddr, TcpStream};
use std::path::{Path, PathBuf};
use std::process::Command;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};

use crate::update_store::{
    self, file_identity, is_digest, is_id, move_file, now_timestamp, open_regular, safe_metadata,
    strip_build_metadata, timestamp_seconds, wide_path, AttemptJournal, AttemptPhase,
    FailedVersionRecord, ReadyReceipt, UpdateActivity, UpdateErrorRecord, UpdateOutcome,
    UpdateOutcomeRecord, UpdateState, UpdateStore, MAX_EXE_BYTES,
};
use crate::windows_process::{self, ProcessIdentity};

/// Legacy plan version for Hub-only restarts.
pub const PLAN_VERSION: u32 = 1;
/// The plan authorization window shared with the Python CLI.
pub const RESTART_PLAN_TTL_SECS: f64 = 600.0;
const OLD_PROCESS_WAIT: Duration = Duration::from_secs(30);
const APPLY_LOCK_WAIT: Duration = Duration::from_secs(10);
const REPLACE_RETRY_WINDOW: Duration = Duration::from_secs(30);
const HUB_READY_WAIT: Duration = Duration::from_secs(120);
/// A live new app that has not answered yet may still be building its first venv.
const HUB_READY_WAIT_WHILE_BOOTSTRAPPING: Duration = Duration::from_secs(300);
/// `progress.json` written this recently proves the bootstrap is still moving.
const PROGRESS_FRESH_WINDOW: Duration = Duration::from_secs(60);
const HTTP_TIMEOUT: Duration = Duration::from_millis(2500);
const CMD_POLL: Duration = Duration::from_millis(500);
const HELPER_STALE_AGE: Duration = Duration::from_secs(60 * 60);
const HELPER_PREFIX: &str = "hub-update-helper-";
const STAGED_PREFIX: &str = ".hub-update-";

/// A 32-hex-character identifier from the system RNG.
#[cfg(feature = "portable")]
pub fn random_nonce() -> Result<String, String> {
    update_store::new_update_id()
}

/// `<target dir>\.hub-update-<nonce>.exe` — same volume and directory as the EXE it will replace.
#[cfg(feature = "portable")]
pub fn staged_exe_path(target: &Path, nonce: &str) -> PathBuf {
    target.with_file_name(format!("{STAGED_PREFIX}{nonce}.exe"))
}

/// `%TEMP%\hub-update-helper-<nonce>.exe` — a copy of this program, outside the exiting app's tree.
#[cfg(feature = "portable")]
pub fn helper_exe_path(nonce: &str) -> PathBuf {
    std::env::temp_dir().join(format!("{HELPER_PREFIX}{nonce}.exe"))
}

/// `<target>.bak` next to the target, so `ReplaceFileW` can rename the old bytes beside it.
#[cfg(feature = "portable")]
pub fn backup_exe_path(target: &Path) -> PathBuf {
    let name = target
        .file_name()
        .map(|n| n.to_string_lossy().into_owned())
        .unwrap_or_else(|| "app.exe".to_string());
    target.with_file_name(format!("{name}.bak"))
}

/// What the shell asks the helper (or itself) to do, and what both sides must agree on before
/// touching an EXE.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct RestartPlan {
    pub version: u32,
    pub restart_id: String,
    /// `"hub"` (in-place graceful restart).
    pub mode: String,
    pub requested_at: f64,
    pub expires_at: f64,
    #[serde(default)]
    pub port: u16,
    #[serde(default)]
    pub app_pid: u32,
    #[serde(default)]
    pub app_creation_time: u64,
    #[serde(default)]
    pub hub_pid: u32,
    #[serde(default)]
    pub hub_creation_time: u64,
    #[serde(default)]
    pub data_dir: Option<PathBuf>,
    #[serde(default)]
    pub target_exe: Option<PathBuf>,
    #[serde(default)]
    pub old_exe_sha256: Option<String>,
    #[serde(default)]
    pub new_exe: Option<PathBuf>,
    #[serde(default)]
    pub new_exe_sha256: Option<String>,
    #[serde(default)]
    pub staged_exe: Option<PathBuf>,
    #[serde(default)]
    pub backup_exe: Option<PathBuf>,
}

impl RestartPlan {
    /// A plan at or past its deadline, or one with no deadline at all, must never move an EXE.
    pub fn is_expired(&self, now: f64) -> bool {
        self.expires_at <= 0.0 || now >= self.expires_at
    }

    /// The exact desktop-app instance this plan belongs to, when the plan names one.
    pub fn app_identity(&self) -> Option<ProcessIdentity> {
        if self.app_pid == 0 || self.app_creation_time == 0 {
            return None;
        }
        Some(ProcessIdentity {
            pid: self.app_pid,
            creation_time: self.app_creation_time,
        })
    }

    pub fn hub_identity(&self) -> Option<ProcessIdentity> {
        if self.hub_pid == 0 || self.hub_creation_time == 0 {
            return None;
        }
        Some(ProcessIdentity {
            pid: self.hub_pid,
            creation_time: self.hub_creation_time,
        })
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum UpdateSource {
    Cold,
    Tray,
    Toast,
    Console,
    Cli,
}

pub const UPDATE_PLAN_VERSION: u32 = 2;
pub const UPDATE_BOOT_PROTOCOL: u32 = 1;

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct RestartPlanV2 {
    pub version: u32,
    pub restart_id: String,
    pub mode: String,
    pub requested_at: f64,
    pub expires_at: f64,
    pub port: u16,
    #[serde(default)]
    pub app_pid: u32,
    #[serde(default)]
    pub app_creation_time: u64,
    #[serde(default)]
    pub hub_pid: u32,
    #[serde(default)]
    pub hub_creation_time: u64,
    pub data_dir: Option<PathBuf>,
    pub target_exe: Option<PathBuf>,
    pub old_exe_sha256: Option<String>,
    pub new_exe: Option<PathBuf>,
    pub new_exe_sha256: Option<String>,
    pub staged_exe: Option<PathBuf>,
    pub backup_exe: Option<PathBuf>,
    pub source: UpdateSource,
    pub from_version: String,
    pub to_version: String,
    pub stage_id: Option<String>,
    pub new_exe_bytes: u64,
    pub expected_payload_id: String,
}

impl RestartPlanV2 {
    fn identities(&self) -> impl Iterator<Item = ProcessIdentity> {
        [
            (self.app_pid, self.app_creation_time),
            (self.hub_pid, self.hub_creation_time),
        ]
        .into_iter()
        .filter(|(pid, _)| *pid != 0)
        .map(|(pid, creation_time)| ProcessIdentity { pid, creation_time })
    }

    fn old_hash(&self) -> &str {
        self.old_exe_sha256.as_deref().unwrap_or_default()
    }

    fn new_hash(&self) -> &str {
        self.new_exe_sha256.as_deref().unwrap_or_default()
    }
}

#[allow(dead_code)] // The coordinator writes the v2 handoff in Wave 2A.
pub fn write_restart_plan_v2(path: &Path, plan: &RestartPlanV2) -> Result<(), String> {
    update_store::write_json(path, plan)
}

pub fn now_secs() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0)
}

/// `restart_plan.json`: `<portable_root>/restart_plan.json`. An installed (non-portable) build has
/// no portable root, so its development runs keep the file next to the logs.
pub fn restart_plan_path() -> PathBuf {
    #[cfg(feature = "portable")]
    {
        crate::hub_config::portable_root().join("restart_plan.json")
    }
    #[cfg(not(feature = "portable"))]
    {
        crate::hub_config::log_dir().join("restart_plan.json")
    }
}

/// `None` for a missing, unreadable or malformed plan: a broken plan must only ever be ignored.
pub fn read_restart_plan(path: &Path) -> Option<RestartPlan> {
    let text = fs::read_to_string(path).ok()?;
    let plan: RestartPlan = serde_json::from_str(text.trim_start_matches('\u{feff}')).ok()?;
    (plan.version == PLAN_VERSION && plan.mode == "hub").then_some(plan)
}

/// Written before the hub is asked to stop, so a second window or a restarted shell can tell a
/// planned stop from a crash. Atomic: a reader sees the previous plan or the whole new one.
pub fn write_restart_plan(path: &Path, plan: &RestartPlan) -> Result<(), String> {
    let bytes = serde_json::to_vec_pretty(plan)
        .map_err(|e| format!("restart_plan.json 无法序列化：{e}"))?;
    update_store::write_atomic(path, &bytes)
}

pub fn remove_restart_plan(path: &Path) {
    let _ = fs::remove_file(path);
}

#[cfg(any(feature = "portable", test))]
pub fn sha256_hex(data: &[u8]) -> String {
    format!("{:x}", Sha256::digest(data))
}

fn sha256_reader(mut file: impl Read) -> std::io::Result<String> {
    let mut hasher = Sha256::new();
    std::io::copy(&mut file, &mut hasher)?;
    Ok(format!("{:x}", hasher.finalize()))
}

pub(crate) fn sha256_regular(file: fs::File) -> Result<String, String> {
    sha256_reader(file).map_err(|e| e.to_string())
}

pub fn sha256_file(path: &Path) -> Result<String, String> {
    let file = fs::File::open(path).map_err(|e| format!("无法读取 {}：{e}", path.display()))?;
    sha256_regular(file).map_err(|e| format!("无法读取 {}：{e}", path.display()))
}

fn payload_id() -> Option<&'static str> {
    #[cfg(feature = "portable")]
    {
        Some(crate::portable_runtime::PAYLOAD_ID)
    }
    #[cfg(not(feature = "portable"))]
    {
        None
    }
}

/// One line of JSON describing this EXE: what a packaging script compares against the file it
/// just built. Deliberately ignores the data directory and single-instance plugin.
pub fn build_info_json() -> Result<String, String> {
    let exe = std::env::current_exe().map_err(|e| format!("无法定位当前程序：{e}"))?;
    let sha = sha256_file(&exe)?;
    let mut info = json!({
        "version": env!("CARGO_PKG_VERSION"),
        "payload_id": payload_id(),
        "exe_sha256": sha,
        "portable": cfg!(feature = "portable"),
    });
    if cfg!(feature = "portable") {
        info["update_plan_versions"] = json!([UPDATE_PLAN_VERSION]);
        info["update_boot_protocol"] = json!(UPDATE_BOOT_PROTOCOL);
    }
    Ok(info.to_string())
}

/// Writes the build info to stdout and returns the process exit code.
pub fn print_build_info() -> i32 {
    match build_info_json() {
        Ok(text) => {
            let mut out = std::io::stdout();
            let _ = writeln!(out, "{text}");
            let _ = out.flush();
            0
        }
        Err(error) => {
            let _ = writeln!(std::io::stderr(), "{error}");
            1
        }
    }
}

fn wide(text: &str) -> Vec<u16> {
    text.encode_utf16().chain(std::iter::once(0)).collect()
}

#[cfg(feature = "portable")]
fn com_apartment() {
    use windows_sys::Win32::System::Com::{CoInitializeEx, COINIT_APARTMENTTHREADED};
    // SAFETY: apartment-threaded COM init; a failure (already initialised, or a different mode)
    // leaves ShellExecuteW working as before.
    unsafe {
        let _ = CoInitializeEx(std::ptr::null(), COINIT_APARTMENTTHREADED as u32);
    }
}

/// Starts `helper_exe --apply-update "<plan>"` outside this process tree. ShellExecuteW delegates
/// the start to the shell, so the helper is not a child of the exiting app and survives it.
#[cfg(feature = "portable")]
pub fn launch_detached_helper(helper_exe: &Path, plan_path: &Path) -> Result<(), String> {
    use windows_sys::Win32::UI::Shell::ShellExecuteW;
    use windows_sys::Win32::UI::WindowsAndMessaging::SW_SHOWNORMAL;

    if !helper_exe.is_file() {
        return Err(format!("升级助手不存在：{}", helper_exe.display()));
    }
    com_apartment();
    let verb = wide("open");
    let file = wide_path(helper_exe);
    let params = wide(&format!("--apply-update \"{}\"", plan_path.display()));
    let directory = wide_path(helper_exe.parent().unwrap_or_else(|| Path::new(".")));
    // SAFETY: NUL-terminated buffers outlive the call; a null owner window is allowed.
    let result = unsafe {
        ShellExecuteW(
            std::ptr::null_mut(),
            verb.as_ptr(),
            file.as_ptr(),
            params.as_ptr(),
            directory.as_ptr(),
            SW_SHOWNORMAL,
        )
    };
    if (result as isize) <= 32 {
        return Err(format!(
            "无法启动升级助手：ShellExecuteW 返回 {}（错误码 {}）",
            result as isize,
            std::io::Error::last_os_error().raw_os_error().unwrap_or(0)
        ));
    }
    Ok(())
}

/// How long the helper waits for the old WebView2 processes to release the profile singleton lock.
const WEBVIEW_EXIT_WAIT: Duration = Duration::from_secs(8);
const WEBVIEW_EXIT_POLL: Duration = Duration::from_millis(200);

/// `%LOCALAPPDATA%\<identifier>\EBWebView`: the WebView2 user-data folder Tauri hands to WebView2
/// for this build. `None` when the environment has no `LOCALAPPDATA` to resolve.
pub fn webview_user_data_dir() -> Option<PathBuf> {
    let local_app_data = std::env::var_os("LOCALAPPDATA").map(PathBuf::from)?;
    // Tauri derives the folder from the app identifier, which is `APP_USER_MODEL_ID` in both the
    // installed and the portable configuration.
    Some(webview_user_data_dir_in(
        &local_app_data,
        crate::desktop_toast::APP_USER_MODEL_ID,
    ))
}

/// The WebView2 user-data folder for one identifier. Split out so the layout is unit-tested
/// (`%LOCALAPPDATA%\<identifier>\EBWebView`).
pub fn webview_user_data_dir_in(local_app_data: &Path, identifier: &str) -> PathBuf {
    local_app_data.join(identifier).join("EBWebView")
}

/// Compare paths Windows-style: lowercase, `/` as `\`, no quotes, no `\\?\` prefix. WebView2 writes
/// the profile in whichever form the parent process chose.
fn normalize_windows_path(text: &str) -> String {
    let mut normalized = String::with_capacity(text.len());
    for character in text.chars() {
        match character {
            '"' => {}
            '/' => normalized.push('\\'),
            other => normalized.extend(other.to_lowercase()),
        }
    }
    normalized.replace("\\\\?\\", "")
}

/// True when `command_line` is an `msedgewebview2.exe` invocation that uses *this* app's WebView2
/// profile. That is exactly the process holding the profile's singleton lock across an upgrade, so
/// matching the full `...\<identifier>\EBWebView` path never matches an unrelated WebView2 host
/// (Edge's browser, another Tauri app).
pub fn command_line_uses_profile(command_line: &str, profile: &Path) -> bool {
    let profile = normalize_windows_path(&profile.to_string_lossy());
    let profile = profile.trim_end_matches('\\');
    if profile.is_empty() {
        return false;
    }
    normalize_windows_path(command_line).contains(profile)
}

/// What the wait for the old WebView2 processes did.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct ProfileWait {
    /// The most matching processes seen at once (0 when there was nothing to wait for).
    pub processes: usize,
    pub waited_ms: u64,
    pub timed_out: bool,
    /// Process snapshots that failed outright. Each one was retried, never reported as "nothing
    /// running".
    pub snapshot_errors: u32,
    /// `msedgewebview2.exe` processes that were seen but could not be inspected (access denied, or
    /// they exited between the snapshot and the query). While this is > 0, "no matching process"
    /// proves nothing.
    pub uninspectable_count: usize,
    /// True when the wait ended without a single clean snapshot: the process table could not be
    /// read, so the "nothing is holding the profile" answer is unproven.
    pub inspection_incomplete: bool,
    /// The last snapshot failure, so the warn line and the result file say what went wrong.
    pub last_snapshot_error: Option<String>,
}

/// The outcome of one look at the WebView2 processes that hold `profile`.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct ProfileProbe {
    /// Live `msedgewebview2.exe` PIDs whose command line uses this profile.
    pub pids: Vec<u32>,
    /// `msedgewebview2.exe` processes that could not be inspected for this profile.
    pub uninspectable: usize,
    /// Set when the process snapshot itself failed; `pids` / `uninspectable` are then meaningless.
    pub snapshot_error: Option<String>,
}

impl ProfileProbe {
    pub fn is_clean(&self) -> bool {
        self.snapshot_error.is_none() && self.uninspectable == 0
    }

    /// A clean answer of "nothing of ours is left".
    pub fn is_clean_and_empty(&self) -> bool {
        self.is_clean() && self.pids.is_empty()
    }
}

/// Inspect every `msedgewebview2.exe` process for this app's WebView2 profile, keeping the
/// distinction between "gone", "not ours" and "could not be inspected".
pub fn probe_webview_processes(profile: &Path) -> ProfileProbe {
    let processes = match windows_process::list_processes() {
        Ok(processes) => processes,
        Err(error) => {
            return ProfileProbe {
                snapshot_error: Some(error.to_string()),
                ..ProfileProbe::default()
            }
        }
    };
    let mut probe = ProfileProbe::default();
    for process in processes
        .into_iter()
        .filter(|process| process.exe.eq_ignore_ascii_case("msedgewebview2.exe"))
    {
        match windows_process::process_command_line_result(process.pid) {
            Ok(command_line) => {
                if command_line_uses_profile(&command_line, profile) {
                    probe.pids.push(process.pid);
                }
            }
            // Exited between the snapshot and the query: it cannot be holding the profile any more.
            Err(error) if error.is_gone() => {}
            Err(_) => probe.uninspectable += 1,
        }
    }
    probe
}

/// Wait for the old WebView2 processes to let go of the profile before the new app starts.
///
/// WebView2 keeps the user-data folder's singleton lock for up to ~65 s after its browser process
/// went away; launching the new app inside that window makes its first `CreateCoreWebView2` block
/// and the console opens blank, which looks exactly like the bug the user upgraded to fix. Bounded
/// by `WEBVIEW_EXIT_WAIT`: a hung helper must never turn into a failed upgrade.
pub fn wait_for_webview_exit(profile: &Path) -> ProfileWait {
    wait_for_webview_probes(
        || probe_webview_processes(profile),
        WEBVIEW_EXIT_WAIT,
        WEBVIEW_EXIT_POLL,
    )
}

/// The wait loop behind [`wait_for_webview_exit`], driven by `probe` so the retry / timeout
/// behaviour is unit-tested without inspecting the real process table.
///
/// Only a **clean** snapshot that finds no matching process ends the wait early. A failed snapshot
/// is retried (it proves nothing), and an uninspectable `msedgewebview2.exe` keeps the wait going: it
/// might be the one holding the profile, so the answer "gone" is unproven.
fn wait_for_webview_probes<P>(mut probe: P, wait: Duration, poll: Duration) -> ProfileWait
where
    P: FnMut() -> ProfileProbe,
{
    let start = Instant::now();
    let mut most_seen = 0usize;
    let mut snapshot_errors = 0u32;
    let mut uninspectable_count = 0usize;
    let mut last_snapshot_error: Option<String> = None;
    loop {
        let attempt = probe();
        if let Some(error) = attempt.snapshot_error.clone() {
            snapshot_errors += 1;
            last_snapshot_error = Some(error);
        } else {
            most_seen = most_seen.max(attempt.pids.len());
            uninspectable_count = uninspectable_count.max(attempt.uninspectable);
            if attempt.is_clean_and_empty() {
                return ProfileWait {
                    processes: most_seen,
                    waited_ms: start.elapsed().as_millis() as u64,
                    timed_out: false,
                    snapshot_errors,
                    uninspectable_count,
                    inspection_incomplete: false,
                    last_snapshot_error,
                };
            }
        }
        if start.elapsed() >= wait {
            // Ending here is honest: either processes were still there, or the process table could
            // not be read well enough to say they were gone.
            return ProfileWait {
                processes: most_seen,
                waited_ms: start.elapsed().as_millis() as u64,
                timed_out: true,
                snapshot_errors,
                uninspectable_count,
                inspection_incomplete: !attempt.is_clean(),
                last_snapshot_error,
            };
        }
        std::thread::sleep(poll);
    }
}

/// The `webview2_wait` block of `restart_plan.result.json`.
pub fn webview_wait_report(wait: Option<&ProfileWait>) -> serde_json::Value {
    match wait {
        Some(wait) => json!({
            "processes": wait.processes,
            "waited_ms": wait.waited_ms,
            "timed_out": wait.timed_out,
            "snapshot_errors": wait.snapshot_errors,
            "uninspectable_count": wait.uninspectable_count,
            "inspection_incomplete": wait.inspection_incomplete,
            "last_snapshot_error": wait.last_snapshot_error,
        }),
        None => json!({
            "processes": 0,
            "waited_ms": 0,
            "timed_out": false,
            "snapshot_errors": 0,
            "uninspectable_count": 0,
            "inspection_incomplete": false,
            "last_snapshot_error": serde_json::Value::Null,
        }),
    }
}

/// `wait_for_webview_exit` against the profile this build actually uses, logging the outcome. Returns
/// `None` when the profile directory cannot be resolved (nothing to wait for, nothing to report).
fn release_webview_profile() -> Option<ProfileWait> {
    let profile = webview_user_data_dir()?;
    let report = wait_for_webview_exit(&profile);
    if report.processes == 0 && report.snapshot_errors == 0 && report.uninspectable_count == 0 {
        // The common case: nothing of the old app's WebView2 was left behind.
        return Some(report);
    }
    let _ = writeln!(
        std::io::stderr(),
        "apply-update: waited {} ms for WebView2 to release {} ({} process{}, {})",
        report.waited_ms,
        profile.display(),
        report.processes,
        if report.processes == 1 { "" } else { "es" },
        if report.timed_out {
            "timed out, launching anyway"
        } else {
            "gone"
        }
    );
    if report.inspection_incomplete {
        // An empty answer we could not prove is not the same as a clean exit: say so, instead of
        // letting a blank first window look like a mystery.
        let _ = writeln!(
            std::io::stderr(),
            "apply-update: WARNING the WebView2 process inspection was incomplete ({} failed snapshot(s), {} uninspectable msedgewebview2.exe process(es){})",
            report.snapshot_errors,
            report.uninspectable_count,
            report
                .last_snapshot_error
                .as_deref()
                .map(|error| format!(", last error: {error}"))
                .unwrap_or_default()
        );
    } else if report.snapshot_errors > 0 || report.uninspectable_count > 0 {
        let _ = writeln!(
            std::io::stderr(),
            "apply-update: WARNING {} failed snapshot(s) and {} uninspectable msedgewebview2.exe process(es) were retried before the profile was verified free",
            report.snapshot_errors,
            report.uninspectable_count
        );
    }
    Some(report)
}

/// Best-effort cleanup of `%TEMP%\hub-update-helper-*.exe` older than an hour. A running helper
/// cannot be deleted on Windows, so an in-flight upgrade is never disturbed.
pub fn cleanup_stale_helpers() {
    let Ok(entries) = fs::read_dir(std::env::temp_dir()) else {
        return;
    };
    let own = std::env::current_exe().ok();
    let now = SystemTime::now();
    for entry in entries.flatten() {
        let name = entry.file_name().to_string_lossy().to_string();
        if !name.starts_with(HELPER_PREFIX) || !name.ends_with(".exe") {
            continue;
        }
        let path = entry.path();
        if own.as_deref() == Some(path.as_path()) {
            continue;
        }
        let old = entry
            .metadata()
            .and_then(|meta| meta.modified())
            .ok()
            .and_then(|modified| now.duration_since(modified).ok())
            .map(|age| age > HELPER_STALE_AGE)
            .unwrap_or(false);
        if old {
            let _ = fs::remove_file(&path);
        }
    }
}

// ============================================================================
// Minimal blocking HTTP (the helper runs before the Tauri runtime exists)
// ============================================================================

fn decode_chunked(body: &[u8]) -> Result<Vec<u8>, String> {
    let mut out = Vec::new();
    let mut at = 0usize;
    loop {
        let Some(line_end) = body[at..]
            .windows(2)
            .position(|w| w == b"\r\n")
            .map(|i| at + i)
        else {
            return Err("chunked 响应缺少长度行".into());
        };
        let size_text = std::str::from_utf8(&body[at..line_end])
            .unwrap_or("")
            .trim();
        let size = usize::from_str_radix(size_text.split(';').next().unwrap_or("").trim(), 16)
            .map_err(|_| format!("chunked 长度无法解析：{size_text}"))?;
        at = line_end + 2;
        if size == 0 {
            return Ok(out);
        }
        if size > body.len() - at {
            return Err("chunked 响应被截断".into());
        }
        out.extend_from_slice(&body[at..at + size]);
        at += size;
        if !body[at..].starts_with(b"\r\n") {
            return Err("chunked 响应缺少结束标记".into());
        }
        at += 2;
    }
}

fn parse_http_json(raw: &[u8]) -> Result<Value, String> {
    let split = raw
        .windows(4)
        .position(|w| w == b"\r\n\r\n")
        .ok_or_else(|| "响应缺少头部结束标记".to_string())?;
    let head = std::str::from_utf8(&raw[..split]).map_err(|e| e.to_string())?;
    let status: u16 = head
        .split_whitespace()
        .nth(1)
        .and_then(|s| s.parse().ok())
        .ok_or_else(|| "无法解析 HTTP 状态行".to_string())?;
    let body = if head
        .to_ascii_lowercase()
        .contains("transfer-encoding: chunked")
    {
        decode_chunked(&raw[split + 4..])?
    } else {
        raw[split + 4..].to_vec()
    };
    if !(200..300).contains(&status) {
        return Err(format!(
            "HTTP {status} {}",
            String::from_utf8_lossy(&body).trim()
        ));
    }
    serde_json::from_slice(&body).map_err(|e| format!("响应不是 JSON：{e}"))
}

fn http_get_json(port: u16, path: &str, timeout: Duration) -> Result<Value, String> {
    let deadline = Instant::now() + timeout;
    let addr = SocketAddr::from(([127u8, 0, 0, 1], port));
    let mut stream =
        TcpStream::connect_timeout(&addr, timeout).map_err(|e| format!("连接失败：{e}"))?;
    let _ = stream.set_read_timeout(Some(timeout));
    let _ = stream.set_write_timeout(Some(timeout));
    let request = format!(
        "GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nAccept: application/json\r\nConnection: close\r\n\r\n"
    );
    stream
        .write_all(request.as_bytes())
        .map_err(|e| format!("写入失败：{e}"))?;
    let mut raw = Vec::new();
    let mut buf = [0u8; 4096];
    loop {
        let remaining = deadline.saturating_duration_since(Instant::now());
        if remaining.is_zero() {
            return Err("update_hub_http_timeout".into());
        }
        stream
            .set_read_timeout(Some(remaining))
            .map_err(|e| e.to_string())?;
        match stream.read(&mut buf) {
            Ok(0) => break,
            Ok(n) => {
                raw.extend_from_slice(&buf[..n]);
                if raw.len() > 4 * 1024 * 1024 {
                    break;
                }
            }
            Err(error)
                if error.kind() == std::io::ErrorKind::WouldBlock
                    || error.kind() == std::io::ErrorKind::TimedOut =>
            {
                if raw.is_empty() {
                    return Err(error.to_string());
                }
                break;
            }
            Err(error) => {
                if raw.is_empty() {
                    return Err(error.to_string());
                }
                break;
            }
        }
    }
    parse_http_json(&raw)
}

// ============================================================================
// apply-update
// ============================================================================

struct UpdatePaths {
    target: PathBuf,
    staged: PathBuf,
    backup: PathBuf,
}

fn reserved_windows_name(part: &str) -> bool {
    let name = part
        .split('.')
        .next()
        .unwrap_or_default()
        .trim_end_matches(' ')
        .to_ascii_uppercase();
    matches!(
        name.as_str(),
        "CON" | "PRN" | "AUX" | "NUL" | "CONIN$" | "CONOUT$"
    ) || name
        .strip_prefix("COM")
        .or_else(|| name.strip_prefix("LPT"))
        .is_some_and(|suffix| {
            matches!(
                suffix,
                "1" | "2" | "3" | "4" | "5" | "6" | "7" | "8" | "9" | "¹" | "²" | "³"
            )
        })
}

fn validate_local_path(path: &Path) -> Result<(), String> {
    validate_local_path_syntax(path)?;
    update_store::safe_metadata(path)?;
    Ok(())
}

fn validate_local_path_syntax(path: &Path) -> Result<(), String> {
    use std::path::{Component, Prefix};
    use windows_sys::Win32::Storage::FileSystem::GetDriveTypeW;

    let text = path.to_str().ok_or("invalid_windows_path")?;
    let mut components = path.components();
    let Some(Component::Prefix(prefix)) = components.next() else {
        return Err("nonlocal_update_path".into());
    };
    let Prefix::Disk(letter) = prefix.kind() else {
        return Err("nonlocal_update_path".into());
    };
    if components.next() != Some(Component::RootDir)
        || text[2..].split(['\\', '/']).any(|part| {
            part == "."
                || part == ".."
                || part.ends_with(['.', ' '])
                || reserved_windows_name(part)
                || part
                    .chars()
                    .any(|c| c.is_control() || matches!(c, ':' | '*' | '?' | '"' | '<' | '>' | '|'))
        })
    {
        return Err("invalid_windows_path".into());
    }
    let root = [u16::from(letter), b':' as u16, b'\\' as u16, 0];
    // DRIVE_REMOVABLE, DRIVE_FIXED and DRIVE_RAMDISK are local volumes.
    if !matches!(unsafe { GetDriveTypeW(root.as_ptr()) }, 2 | 3 | 6) {
        return Err("nonlocal_update_volume".into());
    }
    Ok(())
}

fn validate_plan_fields(plan: &RestartPlanV2) -> Result<(), String> {
    if plan.version != UPDATE_PLAN_VERSION || plan.mode != "replace-exe" {
        return Err("unsupported_update_plan".into());
    }
    if !is_id(&plan.restart_id) || plan.stage_id.as_deref().is_some_and(|id| !is_id(id)) {
        return Err("invalid_update_plan_id".into());
    }
    if plan.port == 0 {
        return Err("invalid_update_port".into());
    }
    if (plan.app_pid == 0) != (plan.app_creation_time == 0)
        || (plan.hub_pid == 0) != (plan.hub_creation_time == 0)
    {
        return Err("invalid_update_process_identity".into());
    }
    if !is_digest(plan.old_hash()) {
        return Err("invalid_old_exe_sha256".into());
    }
    if !is_digest(plan.new_hash())
        || plan.old_hash() == plan.new_hash()
        || !(1..=MAX_EXE_BYTES).contains(&plan.new_exe_bytes)
        || plan.expected_payload_id.trim().is_empty()
        || plan.expected_payload_id.len() > 512
    {
        return Err("invalid_replacement_build".into());
    }
    semver::Version::parse(&plan.from_version).map_err(|_| "invalid_from_version")?;
    semver::Version::parse(&plan.to_version).map_err(|_| "invalid_to_version")?;
    Ok(())
}

fn target_exe(plan: &RestartPlanV2) -> Result<&Path, String> {
    let target = plan.target_exe.as_ref().ok_or("missing_target_exe")?;
    validate_local_path(target)?;
    let target_name = target
        .file_name()
        .and_then(|name| name.to_str())
        .ok_or("invalid_target_basename")?;
    if !target
        .extension()
        .and_then(|ext| ext.to_str())
        .is_some_and(|ext| ext.eq_ignore_ascii_case("exe"))
        || target_name.to_ascii_lowercase().starts_with(STAGED_PREFIX)
    {
        return Err("invalid_update_basename".into());
    }
    Ok(target)
}

fn plan_paths(plan: &RestartPlanV2) -> Result<UpdatePaths, String> {
    let target = target_exe(plan)?;
    let staged = plan.staged_exe.as_ref().ok_or("missing_staged_exe")?;
    let backup = plan.backup_exe.as_ref().ok_or("missing_backup_exe")?;
    for path in [staged, backup] {
        validate_local_path(path)?;
    }
    let target_name = target
        .file_name()
        .and_then(|name| name.to_str())
        .ok_or("invalid_target_basename")?;
    if staged.file_name().and_then(|name| name.to_str())
        != Some(&format!("{STAGED_PREFIX}{}.exe", plan.restart_id))
        || backup.file_name().and_then(|name| name.to_str()) != Some(&format!("{target_name}.bak"))
    {
        return Err("invalid_update_basename".into());
    }
    let canonical_parent = |path: &Path| {
        fs::canonicalize(path.parent().ok_or("missing_update_parent")?)
            .map_err(|_| "invalid_update_parent")
    };
    let parent = canonical_parent(target)?;
    if parent != canonical_parent(staged)? || parent != canonical_parent(backup)? {
        return Err("mismatched_update_parents".into());
    }
    let mut files = Vec::new();
    for path in [target, staged, backup] {
        if safe_metadata(path)?.is_some() {
            let identity = file_identity(path)?;
            if files.contains(&identity) {
                return Err("aliased_update_file".into());
            }
            files.push(identity);
        }
    }
    Ok(UpdatePaths {
        target: target.to_owned(),
        staged: staged.clone(),
        backup: backup.clone(),
    })
}

fn validate_update_plan(plan: &RestartPlanV2, now: f64) -> Result<UpdatePaths, String> {
    validate_plan_fields(plan)?;
    if !plan.requested_at.is_finite()
        || !plan.expires_at.is_finite()
        || plan.requested_at > now
        || plan.expires_at <= now
        || plan.expires_at - plan.requested_at > RESTART_PLAN_TTL_SECS
    {
        return Err("expired_update_plan".into());
    }
    for path in [&plan.new_exe, &plan.data_dir].into_iter().flatten() {
        validate_local_path(path)?;
    }
    let paths = plan_paths(plan)?;
    if safe_metadata(&paths.backup)?.is_some() {
        return Err("unowned_update_backup".into());
    }
    if digest_at(&paths.target)?.as_deref() != Some(plan.old_hash()) {
        return Err("old_exe_sha256_mismatch".into());
    }
    let staged = safe_metadata(&paths.staged)?.ok_or("missing_staged_exe")?;
    if staged.len() != plan.new_exe_bytes
        || digest_at(&paths.staged)?.as_deref() != Some(plan.new_hash())
    {
        return Err("staged_exe_mismatch".into());
    }
    Ok(paths)
}

fn digest_at(path: &Path) -> Result<Option<String>, String> {
    if safe_metadata(path)?.is_none() {
        return Ok(None);
    }
    sha256_reader(open_regular(path, false)?)
        .map(Some)
        .map_err(|_| "update_hash_read_failed".into())
}

fn flush_exe(path: &Path) -> Result<(), String> {
    open_regular(path, true)?
        .sync_all()
        .map_err(|_| "update_exe_flush_failed".into())
}

fn replace_file(target: &Path, staged: &Path, backup: &Path) -> std::io::Result<()> {
    use windows_sys::Win32::Storage::FileSystem::ReplaceFileW;
    let (target, staged, backup) = (wide_path(target), wide_path(staged), wide_path(backup));
    if unsafe {
        ReplaceFileW(
            target.as_ptr(),
            staged.as_ptr(),
            backup.as_ptr(),
            0,
            std::ptr::null(),
            std::ptr::null(),
        )
    } == 0
    {
        return Err(std::io::Error::last_os_error());
    }
    Ok(())
}

fn swap(plan: &RestartPlanV2, paths: &UpdatePaths) -> Result<(), String> {
    let deadline = Instant::now() + REPLACE_RETRY_WINDOW;
    loop {
        if safe_metadata(&paths.backup)?.is_some() {
            return Err("unowned_update_backup".into());
        }
        let result = replace_file(&paths.target, &paths.staged, &paths.backup);
        let target = digest_at(&paths.target)?;
        let staged = digest_at(&paths.staged)?;
        let backup = digest_at(&paths.backup)?;
        if target.as_deref() == Some(plan.new_hash())
            && staged.is_none()
            && backup.as_deref() == Some(plan.old_hash())
        {
            flush_exe(&paths.target)?;
            flush_exe(&paths.backup)?;
            return Ok(());
        }
        let intact = target.as_deref() == Some(plan.old_hash())
            && staged.as_deref() == Some(plan.new_hash())
            && backup.is_none();
        if !intact
            || !result
                .as_ref()
                .is_err_and(update_store::is_transient_file_error)
            || Instant::now() >= deadline
        {
            return Err(if intact {
                "replace_exe_failed"
            } else {
                "ambiguous_exe_swap"
            }
            .into());
        }
        std::thread::sleep(
            Duration::from_millis(400).min(deadline.saturating_duration_since(Instant::now())),
        );
        if Instant::now() >= deadline {
            return Err("replace_exe_failed".into());
        }
    }
}

fn restore_backup(plan: &RestartPlanV2, paths: &UpdatePaths) -> Result<(), String> {
    if digest_at(&paths.backup)?.as_deref() != Some(plan.old_hash()) {
        return Err("update_backup_sha256_mismatch".into());
    }
    if digest_at(&paths.target)?.as_deref() == Some(plan.old_hash()) {
        return Ok(());
    }
    // Keep the only known-good copy until the restored name and the rollback are both durable.
    let temp = paths.backup.with_file_name(format!(
        ".hub-restore-{}.tmp",
        windows_process::random_token().map_err(|_| "update_rng_failed")?
    ));
    let mut file = fs::OpenOptions::new()
        .write(true)
        .create_new(true)
        .open(&temp)
        .map_err(|_| "update_restore_create_failed")?;
    let result = (|| {
        let mut backup = open_regular(&paths.backup, false)?;
        std::io::copy(&mut backup, &mut file).map_err(|_| "update_restore_copy_failed")?;
        file.sync_all().map_err(|_| "update_restore_flush_failed")?;
        drop(file);
        if digest_at(&temp)?.as_deref() != Some(plan.old_hash()) {
            return Err("update_restore_sha256_mismatch".into());
        }
        move_file(&temp, &paths.target, true)?;
        flush_exe(&paths.target)?;
        if digest_at(&paths.target)?.as_deref() != Some(plan.old_hash()) {
            return Err("update_restore_sha256_mismatch".into());
        }
        Ok(())
    })();
    if result.is_err() {
        let _ = fs::remove_file(temp);
    }
    result
}

fn wait_for_identity_exit(identity: ProcessIdentity, deadline: Instant) -> bool {
    while Instant::now() < deadline {
        if !windows_process::process_is_alive(identity) {
            return true;
        }
        std::thread::sleep(CMD_POLL);
    }
    !windows_process::process_is_alive(identity)
}

fn wait_for_old_processes(plan: &RestartPlanV2) -> bool {
    let deadline = Instant::now() + OLD_PROCESS_WAIT;
    plan.identities()
        .all(|identity| wait_for_identity_exit(identity, deadline))
}

struct TrialProcess {
    process: std::os::windows::io::OwnedHandle,
    thread: std::os::windows::io::OwnedHandle,
    job: std::os::windows::io::OwnedHandle,
    identity: ProcessIdentity,
}

impl TrialProcess {
    fn spawn(exe: &Path, restart_id: &str) -> Result<Self, String> {
        use std::os::windows::io::{AsRawHandle, FromRawHandle, OwnedHandle};
        use windows_sys::Win32::System::JobObjects::{AssignProcessToJobObject, CreateJobObjectW};
        use windows_sys::Win32::System::Threading::{
            CreateProcessW, TerminateProcess, CREATE_NEW_PROCESS_GROUP, CREATE_SUSPENDED,
            PROCESS_INFORMATION, STARTUPINFOW,
        };
        let job = unsafe { CreateJobObjectW(std::ptr::null(), std::ptr::null()) };
        if job.is_null() {
            return Err("update_trial_job_failed".into());
        }
        let job = unsafe { OwnedHandle::from_raw_handle(job) };
        Self::set_job_policy(&job, true)?;
        let program = wide_path(exe);
        let directory = wide_path(exe.parent().ok_or("missing_update_parent")?);
        let mut args = wide(&format!("\"{}\" --update-boot {restart_id}", exe.display()));
        let startup = STARTUPINFOW {
            cb: std::mem::size_of::<STARTUPINFOW>() as u32,
            ..Default::default()
        };
        let mut info = PROCESS_INFORMATION::default();
        if unsafe {
            CreateProcessW(
                program.as_ptr(),
                args.as_mut_ptr(),
                std::ptr::null(),
                std::ptr::null(),
                0,
                CREATE_SUSPENDED | CREATE_NEW_PROCESS_GROUP,
                std::ptr::null(),
                directory.as_ptr(),
                &startup,
                &mut info,
            )
        } == 0
        {
            return Err("update_trial_launch_failed".into());
        }
        let process = unsafe { OwnedHandle::from_raw_handle(info.hProcess) };
        let thread = unsafe { OwnedHandle::from_raw_handle(info.hThread) };
        if unsafe { AssignProcessToJobObject(job.as_raw_handle(), process.as_raw_handle()) } == 0 {
            unsafe { TerminateProcess(process.as_raw_handle(), 1) };
            return Err("update_trial_job_failed".into());
        }
        let identity = windows_process::process_identity(info.dwProcessId)
            .ok_or("update_trial_identity_failed")?;
        Ok(Self {
            process,
            thread,
            job,
            identity,
        })
    }

    fn set_job_policy(
        job: &std::os::windows::io::OwnedHandle,
        kill_on_close: bool,
    ) -> Result<(), String> {
        use std::os::windows::io::AsRawHandle;
        use windows_sys::Win32::System::JobObjects::{
            JobObjectExtendedLimitInformation, SetInformationJobObject,
            JOBOBJECT_EXTENDED_LIMIT_INFORMATION, JOB_OBJECT_LIMIT_BREAKAWAY_OK,
            JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE,
        };
        let mut limits = JOBOBJECT_EXTENDED_LIMIT_INFORMATION::default();
        limits.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_BREAKAWAY_OK
            | if kill_on_close {
                JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            } else {
                0
            };
        if unsafe {
            SetInformationJobObject(
                job.as_raw_handle(),
                JobObjectExtendedLimitInformation,
                (&limits as *const JOBOBJECT_EXTENDED_LIMIT_INFORMATION).cast(),
                std::mem::size_of_val(&limits) as u32,
            )
        } == 0
        {
            return Err("update_trial_job_failed".into());
        }
        Ok(())
    }

    fn owns(&self, pid: u32) -> bool {
        use std::os::windows::io::{AsRawHandle, FromRawHandle, OwnedHandle};
        use windows_sys::Win32::System::{
            JobObjects::IsProcessInJob,
            Threading::{OpenProcess, PROCESS_QUERY_INFORMATION},
        };
        let process = unsafe { OpenProcess(PROCESS_QUERY_INFORMATION, 0, pid) };
        if process.is_null() {
            return false;
        }
        let process = unsafe { OwnedHandle::from_raw_handle(process) };
        let mut inside = 0;
        let queried = unsafe {
            IsProcessInJob(
                process.as_raw_handle(),
                self.job.as_raw_handle(),
                &mut inside,
            )
        };
        queried != 0 && inside != 0
    }

    fn resume(&self) -> Result<(), String> {
        use std::os::windows::io::AsRawHandle;
        use windows_sys::Win32::System::Threading::ResumeThread;
        if unsafe { ResumeThread(self.thread.as_raw_handle()) } != 1 {
            return Err("update_trial_resume_failed".into());
        }
        Ok(())
    }

    fn terminate(self) -> Result<(), String> {
        use std::os::windows::io::AsRawHandle;
        use windows_sys::Win32::Foundation::WAIT_OBJECT_0;
        use windows_sys::Win32::System::{
            JobObjects::TerminateJobObject, Threading::WaitForSingleObject,
        };
        let _ = unsafe { TerminateJobObject(self.job.as_raw_handle(), 1) };
        drop(self.job); // Kill on close also covers descendants if the desktop app already exited.
        if unsafe { WaitForSingleObject(self.process.as_raw_handle(), 15_000) } != WAIT_OBJECT_0 {
            return Err("update_trial_termination_failed".into());
        }
        Ok(())
    }

    fn commit(self) -> Result<(), String> {
        Self::set_job_policy(&self.job, false)
    }
}

pub fn trial_progress_path(store: &UpdateStore, id: &str) -> Result<PathBuf, String> {
    Ok(store.attempt_dir(id)?.join("bootstrap-progress.json"))
}

fn ready_matches(plan: &RestartPlanV2, trial: ProcessIdentity, receipt: &ReadyReceipt) -> bool {
    receipt.schema_version == 1
        && receipt.restart_id == plan.restart_id
        && receipt.app == trial
        && receipt.version == plan.to_version
        && receipt.exe_sha256 == plan.new_hash()
        && receipt.payload_id == plan.expected_payload_id
        && receipt.port == plan.port
        && receipt.hub != trial
        && receipt.hub.pid != 0
        && receipt.hub.creation_time != 0
        && timestamp_seconds(&receipt.ready_at).is_some()
}

fn hub_matches(receipt: &ReadyReceipt, info: &Value) -> bool {
    info["service"] == "mcp-agent-hub"
        && info["pid"].as_u64() == Some(u64::from(receipt.hub.pid))
        && info["port"].as_u64() == Some(u64::from(receipt.port))
        && info["version"] == receipt.version
}

fn restart_matches(plan: &RestartPlanV2, status: Option<&Value>) -> bool {
    plan.source == UpdateSource::Cold
        || status.is_some_and(|status| status["restart_id"] == plan.restart_id)
}

fn verify_ready(
    store: &UpdateStore,
    plan: &RestartPlanV2,
    trial: &TrialProcess,
    timeout: Duration,
) -> bool {
    let Ok(Some(receipt)) = store.read_ready(&plan.restart_id) else {
        return false;
    };
    let listener =
        || windows_process::listening_pid(plan.port).and_then(windows_process::process_identity);
    if !ready_matches(plan, trial.identity, &receipt)
        || listener() != Some(receipt.hub)
        || !trial.owns(receipt.hub.pid)
    {
        return false;
    }
    let started = Instant::now();
    let Ok(info) = http_get_json(plan.port, "/api/hub/info", timeout.min(HTTP_TIMEOUT)) else {
        return false;
    };
    if !hub_matches(&receipt, &info) {
        return false;
    }
    let remaining = timeout.saturating_sub(started.elapsed());
    let status = if plan.source == UpdateSource::Cold || remaining.is_zero() {
        None
    } else {
        http_get_json(
            plan.port,
            "/api/hub/restart-status",
            remaining.min(HTTP_TIMEOUT),
        )
        .ok()
    };
    restart_matches(plan, status.as_ref())
        && listener() == Some(receipt.hub)
        && windows_process::process_is_alive(trial.identity)
}

fn wait_for_ready(
    store: &UpdateStore,
    plan: &RestartPlanV2,
    trial: &TrialProcess,
    boot_started: SystemTime,
) -> Result<(), String> {
    let started = Instant::now();
    let progress = trial_progress_path(store, &plan.restart_id)?;
    let mut deadline = started + HUB_READY_WAIT;
    let cap = started + HUB_READY_WAIT_WHILE_BOOTSTRAPPING;
    while windows_process::process_is_alive(trial.identity) {
        let now = Instant::now();
        if now >= deadline {
            return Err("update_trial_ready_timeout".into());
        }
        if let Some(modified) = safe_metadata(&progress)?.and_then(|meta| meta.modified().ok()) {
            if modified >= boot_started {
                if let Ok(age) = modified.elapsed() {
                    if age <= PROGRESS_FRESH_WINDOW {
                        deadline = deadline.max((now + PROGRESS_FRESH_WINDOW - age).min(cap));
                    }
                }
            }
        }
        if verify_ready(store, plan, trial, deadline.saturating_duration_since(now)) {
            return Ok(());
        }
        std::thread::sleep(CMD_POLL.min(deadline.saturating_duration_since(Instant::now())));
    }
    Err("update_trial_exited".into())
}

fn update_phase(
    store: &UpdateStore,
    journal: &mut AttemptJournal,
    phase: AttemptPhase,
    error: Option<&str>,
) -> Result<(), String> {
    let mut updated = journal.clone();
    updated.phase = phase;
    updated.updated_at = now_timestamp();
    updated.error = error.map(str::to_owned);
    store.write_journal(&updated)?;
    *journal = updated;
    Ok(())
}

fn record_failure(store: &UpdateStore, plan: &RestartPlanV2, code: &str) -> Result<(), String> {
    let version = semver::Version::parse(&plan.to_version).map_err(|_| "invalid_to_version")?;
    let failed_version = strip_build_metadata(&version);
    store.modify_state(|state| {
        require_active(state, plan)?;
        let now = now_timestamp();
        state.failed_versions.insert(
            failed_version.clone(),
            FailedVersionRecord {
                sha256: plan.new_hash().into(),
                code: code.into(),
                restart_id: Some(plan.restart_id.clone()),
                failed_at: now.clone(),
            },
        );
        if state
            .discovered
            .as_ref()
            .and_then(|m| semver::Version::parse(&m.version).ok())
            .is_some_and(|v| strip_build_metadata(&v) == failed_version)
        {
            state.discovered = None;
        }
        state.last_error = Some(UpdateErrorRecord {
            code: code.into(),
            at: now,
        });
        Ok(())
    })
}

fn require_active(state: &UpdateState, plan: &RestartPlanV2) -> Result<(), String> {
    if state.active_attempt.as_deref() != Some(&plan.restart_id) {
        return Err("update_attempt_not_active".into());
    }
    Ok(())
}

fn finish_attempt(
    store: &UpdateStore,
    journal: &mut AttemptJournal,
    outcome: UpdateOutcome,
    error: Option<&str>,
) -> Result<(), String> {
    let (activity, phase) = match outcome {
        UpdateOutcome::Committed => (UpdateActivity::Idle, AttemptPhase::Committed),
        UpdateOutcome::Failed => (UpdateActivity::Failed, AttemptPhase::Failed),
        UpdateOutcome::RolledBack => (UpdateActivity::RolledBack, AttemptPhase::RolledBack),
        UpdateOutcome::RecoveryRequired => (
            UpdateActivity::RecoveryRequired,
            AttemptPhase::RecoveryRequired,
        ),
    };
    let plan = &journal.plan;
    store.modify_state(|state| {
        require_active(state, plan)?;
        let now = now_timestamp();
        state.activity = activity;
        state.progress = None;
        state.last_error = error.map(|code| UpdateErrorRecord {
            code: code.into(),
            at: now.clone(),
        });
        state.last_result = Some(UpdateOutcomeRecord {
            restart_id: plan.restart_id.clone(),
            outcome,
            from_version: plan.from_version.clone(),
            to_version: plan.to_version.clone(),
            at: now,
        });
        Ok(())
    })?;
    update_phase(store, journal, phase, error)
}

fn clear_attempt(
    store: &UpdateStore,
    plan: &RestartPlanV2,
    clear_stage: bool,
) -> Result<(), String> {
    store.modify_state(|state| {
        require_active(state, plan)?;
        if clear_stage
            && state
                .staged
                .as_ref()
                .is_some_and(|stage| Some(&stage.id) == plan.stage_id.as_ref())
        {
            state.staged = None;
        }
        state.active_attempt = None;
        Ok(())
    })
}

fn launch_rollback(exe: &Path, restart_id: &str) -> Result<(), String> {
    use std::os::windows::process::CommandExt;
    use windows_sys::Win32::System::Threading::CREATE_NEW_PROCESS_GROUP;
    let mut child = Command::new(exe);
    child
        .args(["--update-rollback", restart_id])
        .creation_flags(CREATE_NEW_PROCESS_GROUP);
    child
        .spawn()
        .map(|_| ())
        .map_err(|_| "update_rollback_launch_failed".into())
}

fn rollback(
    store: &UpdateStore,
    journal: &mut AttemptJournal,
    paths: &UpdatePaths,
    code: &str,
    candidate_failed: bool,
) -> Result<(), String> {
    if candidate_failed {
        record_failure(store, &journal.plan, code)?;
    }
    update_phase(store, journal, AttemptPhase::RollingBack, Some(code))?;
    let result = (|| {
        let data = update_store::lock_exclusive(
            &store.portable_root().join("data.lock"),
            OLD_PROCESS_WAIT,
        )?;
        let paths = plan_paths(&journal.plan).and_then(|rechecked| {
            if rechecked.target == paths.target {
                Ok(rechecked)
            } else {
                Err("changed_update_paths".into())
            }
        })?;
        let has_backup = safe_metadata(&paths.backup)?.is_some();
        let old_intact = digest_at(&paths.target)?.as_deref() == Some(journal.plan.old_hash());
        if has_backup {
            restore_backup(&journal.plan, &paths)?;
        } else if !old_intact {
            return Err("missing_verified_backup".into());
        }
        let outcome = if has_backup && (!old_intact || candidate_failed) {
            UpdateOutcome::RolledBack
        } else {
            UpdateOutcome::Failed
        };
        finish_attempt(store, journal, outcome, Some(code))?;
        if has_backup {
            let _ = fs::remove_file(&paths.backup);
        }
        drop(data);
        Ok(())
    })();
    if let Err(error) = result {
        finish_attempt(
            store,
            journal,
            UpdateOutcome::RecoveryRequired,
            Some("update_recovery_required"),
        )?;
        return Err(error);
    }
    clear_attempt(store, &journal.plan, candidate_failed)?;
    launch_rollback(&paths.target, &journal.restart_id)
}

fn authorized_attempt(
    store: &UpdateStore,
    plan: &RestartPlanV2,
) -> Result<(AttemptJournal, UpdateState), String> {
    let journal = store
        .read_journal(&plan.restart_id)?
        .ok_or("missing_update_journal")?;
    if journal.phase != AttemptPhase::Authorized
        || journal.plan != *plan
        || journal.replacement.is_some()
        || journal
            .helper
            .is_some_and(windows_process::process_is_alive)
    {
        return Err("update_journal_not_authorized".into());
    }
    let state = store.load_state()?;
    require_active(&state, plan)?;
    Ok((journal, state))
}

fn authorize(store: &UpdateStore, plan: &RestartPlanV2) -> Result<AttemptJournal, String> {
    let (journal, state) = authorized_attempt(store, plan)?;
    let version = semver::Version::parse(&plan.to_version).map_err(|_| "invalid_to_version")?;
    if state.activity == UpdateActivity::RecoveryRequired
        || state
            .failed_versions
            .contains_key(&strip_build_metadata(&version))
    {
        return Err("update_plan_no_longer_eligible".into());
    }
    if let Some(id) = &plan.stage_id {
        if update_store::is_excluded(&version, &state.failed_versions, &state.skipped_versions)
            || !state.staged.as_ref().is_some_and(|stage| {
                stage.id == *id
                    && stage.manifest.version == plan.to_version
                    && stage.manifest.exe.sha256 == plan.new_hash()
                    && stage.manifest.exe.bytes == plan.new_exe_bytes
            })
        {
            return Err("update_stage_no_longer_matches".into());
        }
    }
    Ok(journal)
}

fn prepare_swap(
    store: &UpdateStore,
    journal: &mut AttemptJournal,
    plan: &RestartPlanV2,
) -> Result<(fs::File, UpdatePaths), String> {
    validate_update_plan(plan, now_secs())?;
    if !wait_for_old_processes(plan) {
        return Err("old_process_exit_timeout".into());
    }
    let _ = release_webview_profile();
    let data =
        update_store::lock_exclusive(&store.portable_root().join("data.lock"), OLD_PROCESS_WAIT)?;
    let paths = validate_update_plan(plan, now_secs())?;
    authorize(store, plan)?;
    flush_exe(&paths.target)?;
    flush_exe(&paths.staged)?;
    journal.helper = Some(
        windows_process::process_identity(std::process::id())
            .ok_or("update_helper_identity_failed")?,
    );
    store.modify_state(|state| {
        require_active(state, plan)?;
        state.activity = UpdateActivity::Applying;
        Ok(())
    })?;
    update_phase(store, journal, AttemptPhase::Swapping, None)?;
    Ok((data, paths))
}

fn recover_before_swap(
    store: &UpdateStore,
    journal: &mut AttemptJournal,
    code: &str,
    launch: impl FnOnce(&Path, &str) -> Result<(), String>,
) -> Result<(), String> {
    let exited = wait_for_old_processes(&journal.plan);
    let candidate_failed = code == "staged_exe_mismatch";
    let recorded = (|| {
        if candidate_failed {
            record_failure(store, &journal.plan, code)?;
        }
        finish_attempt(store, journal, UpdateOutcome::Failed, Some(code))?;
        clear_attempt(store, &journal.plan, candidate_failed)
    })();
    // Even a failed journal or state write must not strand an otherwise bootable old EXE.
    let relaunched = (|| {
        if !exited {
            return Err("old_process_exit_timeout".into());
        }
        let target = target_exe(&journal.plan)?;
        if digest_at(target)?.as_deref() != Some(journal.plan.old_hash()) {
            return Err("old_exe_sha256_mismatch".into());
        }
        launch(target, &journal.restart_id)
    })();
    recorded.and(relaunched)
}

fn apply_v2(
    store: &UpdateStore,
    plan_path: &Path,
    plan: RestartPlanV2,
    relaunch_old: impl FnOnce(&Path, &str) -> Result<(), String>,
) -> Result<(), String> {
    let _apply = store.lock_apply_for(APPLY_LOCK_WAIT)?;
    let (mut journal, _) = authorized_attempt(store, &plan)?;
    let (data, paths) = match prepare_swap(store, &mut journal, &plan) {
        Ok(prepared) => prepared,
        Err(error) => {
            recover_before_swap(store, &mut journal, &error, relaunch_old)?;
            return Err(error);
        }
    };
    let swapped = swap(&plan, &paths);
    drop(data);
    if let Err(error) = swapped {
        if matches!(
            error.as_str(),
            "replace_exe_failed" | "unowned_update_backup"
        ) || (matches!(digest_at(&paths.backup), Ok(None))
            && digest_at(&paths.target).ok().flatten().as_deref() == Some(plan.old_hash()))
        {
            recover_before_swap(store, &mut journal, &error, relaunch_old)?;
        } else {
            rollback(store, &mut journal, &paths, &error, false)?;
        }
        return Err(error);
    }
    if let Err(error) = update_phase(store, &mut journal, AttemptPhase::Booting, None) {
        rollback(store, &mut journal, &paths, &error, false)?;
        return Err(error);
    }
    let trial = match TrialProcess::spawn(&paths.target, &plan.restart_id) {
        Ok(trial) => trial,
        Err(error) => {
            rollback(store, &mut journal, &paths, &error, true)?;
            return Err(error);
        }
    };
    journal.replacement = Some(trial.identity);
    let boot_started = SystemTime::now();
    let mut candidate_failed = false;
    let commit = (|| {
        store.write_journal(&journal)?;
        candidate_failed = true;
        trial.resume()?;
        wait_for_ready(store, &plan, &trial, boot_started)?;
        candidate_failed = false;
        if digest_at(&paths.target)?.as_deref() != Some(plan.new_hash()) {
            candidate_failed = true;
            return Err("committing_exe_sha256_mismatch".into());
        }
        finish_attempt(store, &mut journal, UpdateOutcome::Committed, None)
    })();
    if let Err(error) = commit {
        if let Err(termination_error) = trial.terminate() {
            if candidate_failed {
                record_failure(store, &plan, &error)?;
            }
            finish_attempt(
                store,
                &mut journal,
                UpdateOutcome::RecoveryRequired,
                Some(&termination_error),
            )?;
            return Err(termination_error);
        }
        rollback(store, &mut journal, &paths, &error, candidate_failed)?;
        return Err(error);
    }
    trial.commit()?;
    remove_owned_backup(&plan, &paths);
    let _ = fs::remove_file(plan_path);
    clear_attempt(store, &plan, true)
}

fn remove_owned_backup(plan: &RestartPlanV2, paths: &UpdatePaths) {
    if digest_at(&paths.backup).ok().flatten().as_deref() == Some(plan.old_hash()) {
        let _ = fs::remove_file(&paths.backup);
    }
}

/// Recover with an explicit journal ID. The v2 startup entry point can call this directly.
pub fn recover_update(restart_id: &str) -> i32 {
    let result = crate::hub_config::resolved_portable_root()
        .and_then(|root| recover_v2(&UpdateStore::from_resolved_root(&root), restart_id));
    match result {
        Ok(()) => 0,
        Err(error) => {
            eprintln!("recover-update: {error}");
            1
        }
    }
}

fn recover_v2(store: &UpdateStore, restart_id: &str) -> Result<(), String> {
    let _apply = store.lock_apply_for(APPLY_LOCK_WAIT)?;
    let mut journal = store
        .read_journal(restart_id)?
        .ok_or("missing_update_journal")?;
    validate_plan_fields(&journal.plan)?;
    let state = store.load_state()?;
    require_active(&state, &journal.plan)?;
    let version =
        semver::Version::parse(&journal.plan.to_version).map_err(|_| "invalid_to_version")?;
    let already_failed = state
        .failed_versions
        .contains_key(&strip_build_metadata(&version));
    let paths = plan_paths(&journal.plan)?;
    if journal.phase == AttemptPhase::Committed {
        if digest_at(&paths.target)?.as_deref() != Some(journal.plan.new_hash()) {
            return Err("committing_exe_sha256_mismatch".into());
        }
        remove_owned_backup(&journal.plan, &paths);
        return clear_attempt(store, &journal.plan, true);
    }
    if matches!(
        journal.phase,
        AttemptPhase::RolledBack | AttemptPhase::Failed
    ) {
        if digest_at(&paths.target)?.as_deref() != Some(journal.plan.old_hash()) {
            return Err("update_restore_sha256_mismatch".into());
        }
        let rolled_back = journal.phase == AttemptPhase::RolledBack;
        if rolled_back {
            remove_owned_backup(&journal.plan, &paths);
        }
        return clear_attempt(store, &journal.plan, already_failed);
    }
    if journal.error.as_deref() == Some("unowned_update_backup") {
        return Err("unowned_update_backup".into());
    }
    if !matches!(
        journal.phase,
        AttemptPhase::Swapping
            | AttemptPhase::Booting
            | AttemptPhase::RollingBack
            | AttemptPhase::RecoveryRequired
    ) || journal
        .helper
        .is_some_and(windows_process::process_is_alive)
        || journal
            .replacement
            .is_some_and(windows_process::process_is_alive)
    {
        return Err("update_recovery_not_authorized".into());
    }
    let candidate_failed = already_failed || journal.phase == AttemptPhase::Booting;
    rollback(
        store,
        &mut journal,
        &paths,
        "interrupted_update",
        candidate_failed,
    )
}

pub fn apply_update(plan_path: &Path) -> i32 {
    // The current main routes --apply-update early. Also accept the recovery operation through
    // this entry point until Wave 2A wires the direct --recover-update switch.
    if plan_path == Path::new("--recover-update") {
        let args: Vec<String> = std::env::args().collect();
        return args
            .iter()
            .position(|arg| arg == "--apply-update")
            .and_then(|i| args.get(i + 2))
            .map_or(2, |id| recover_update(id));
    }
    let result = (|| {
        validate_local_path_syntax(plan_path)?;
        let root = crate::hub_config::resolved_portable_root()?;
        let alias = crate::hub_config::portable_root_path();
        let plan_path = plan_path
            .ancestors()
            .find(|ancestor| ancestor.as_os_str().eq_ignore_ascii_case(alias.as_os_str()))
            .and_then(|ancestor| plan_path.strip_prefix(ancestor).ok())
            .map_or_else(|| plan_path.to_owned(), |suffix| root.join(suffix));
        let plan =
            update_store::read_json::<RestartPlanV2>(&plan_path, update_store::MAX_MANIFEST_BYTES)?
                .ok_or("missing_update_plan")?;
        validate_plan_fields(&plan)?;
        apply_v2(
            &UpdateStore::from_resolved_root(&root),
            &plan_path,
            plan,
            launch_rollback,
        )
    })();
    match result {
        Ok(()) => 0,
        Err(error) => {
            eprintln!("apply-update: {error}");
            1
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn temp_dir() -> tempfile::TempDir {
        tempfile::tempdir().unwrap()
    }

    fn write(path: &Path, bytes: &[u8]) {
        std::fs::write(path, bytes).unwrap();
    }

    #[test]
    fn the_webview_profile_lives_under_local_app_data_beside_the_identifier() {
        let local = Path::new(r"C:\Users\someone\AppData\Local");
        let profile = webview_user_data_dir_in(local, "local.mcp-agent-hub.portable");
        assert_eq!(
            profile,
            Path::new(r"C:\Users\someone\AppData\Local\local.mcp-agent-hub.portable\EBWebView")
        );
        // The folder Tauri names after the identifier, never after the package.
        assert!(profile.ends_with("EBWebView"));
    }

    #[test]
    fn only_this_apps_webview2_command_lines_match_the_profile() {
        let profile = webview_user_data_dir_in(
            Path::new(r"C:\Users\someone\AppData\Local"),
            "local.mcp-agent-hub.desktop",
        );
        let ours = r#""C:\Program Files (x86)\Microsoft\EdgeWebView\Application\120.0.0.0\msedgewebview2.exe" --embedded-browser-webview=1 --user-data-dir="C:\Users\someone\AppData\Local\local.mcp-agent-hub.desktop\EBWebView" --no-sandbox"#;
        assert!(command_line_uses_profile(ours, &profile));
        // WebView2 accepts both separators and any casing; quotes may be absent.
        assert!(command_line_uses_profile(
            "msedgewebview2.exe --user-data-dir=c:/USERS/SOMEONE/appdata/local/LOCAL.MCP-AGENT-HUB.DESKTOP/ebwebview",
            &profile
        ));
        // A verbatim path and a trailing separator on the argument.
        assert!(command_line_uses_profile(
            r"msedgewebview2.exe --user-data-dir=\\?\C:\Users\someone\AppData\Local\local.mcp-agent-hub.desktop\EBWebView\",
            &profile
        ));
        // Another app's profile, even one whose identifier starts the same.
        assert!(!command_line_uses_profile(
            r"msedgewebview2.exe --user-data-dir=C:\Users\someone\AppData\Local\local.mcp-agent-hub.desktop-preview\EBWebView",
            &profile
        ));
        assert!(!command_line_uses_profile(
            r"msedgewebview2.exe --user-data-dir=C:\Users\someone\AppData\Local\local.other-app.desktop\EBWebView",
            &profile
        ));
        // Edge itself, and a WebView2 host that never names a profile.
        assert!(!command_line_uses_profile(
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe --profile-directory=Default",
            &profile
        ));
        assert!(!command_line_uses_profile(
            "msedgewebview2.exe --embedded-browser-webview=1",
            &profile
        ));
        // The identifier folder alone is not the profile: the lock is on the EBWebView folder.
        assert!(!command_line_uses_profile(
            r"msedgewebview2.exe --user-data-dir=C:\Users\someone\AppData\Local\local.mcp-agent-hub.desktop",
            &profile
        ));
        assert!(!command_line_uses_profile("anything", Path::new("")));
    }

    #[test]
    fn the_profile_wait_reports_nothing_to_wait_for_without_matches() {
        // A profile path no process can be using: the wait must return immediately, not consume its
        // timeout, and must report "no processes" so the upgrade log stays quiet.
        let profile = webview_user_data_dir_in(
            Path::new(r"C:\definitely-not-a-profile"),
            "no-such-identifier-for-tests",
        );
        let wait = wait_for_webview_exit(&profile);
        assert_eq!(wait.processes, 0);
        assert!(!wait.timed_out);
        assert!(wait.waited_ms < WEBVIEW_EXIT_WAIT.as_millis() as u64);
    }

    #[test]
    fn a_clean_empty_snapshot_means_the_profile_is_free() {
        let wait = wait_for_webview_probes(
            ProfileProbe::default,
            Duration::from_millis(200),
            Duration::from_millis(1),
        );
        assert!(!wait.timed_out);
        assert_eq!(wait.processes, 0);
        assert_eq!(wait.snapshot_errors, 0);
        assert_eq!(wait.uninspectable_count, 0);
        assert!(!wait.inspection_incomplete);
        assert_eq!(wait.last_snapshot_error, None);
    }

    #[test]
    fn a_failed_snapshot_is_retried_and_never_reported_as_a_clean_exit() {
        let attempts = std::cell::Cell::new(0u32);
        let wait = wait_for_webview_probes(
            || {
                attempts.set(attempts.get() + 1);
                if attempts.get() <= 2 {
                    ProfileProbe {
                        snapshot_error: Some("CreateToolhelp32Snapshot failed (error 5)".into()),
                        ..ProfileProbe::default()
                    }
                } else {
                    ProfileProbe::default()
                }
            },
            Duration::from_millis(500),
            Duration::from_millis(1),
        );
        assert!(
            !wait.timed_out,
            "the transient failure is retried until it clears"
        );
        assert_eq!(wait.snapshot_errors, 2, "both failures stay on the record");
        assert_eq!(
            wait.last_snapshot_error.as_deref(),
            Some("CreateToolhelp32Snapshot failed (error 5)")
        );
        assert_eq!(wait.processes, 0);
        assert!(
            !wait.inspection_incomplete,
            "a clean snapshot ended the wait, so the answer is proven"
        );
    }

    #[test]
    fn a_persistent_snapshot_failure_times_out_instead_of_claiming_a_clean_exit() {
        let wait = wait_for_webview_probes(
            || ProfileProbe {
                snapshot_error: Some("CreateToolhelp32Snapshot failed (error 1450)".into()),
                ..ProfileProbe::default()
            },
            Duration::from_millis(20),
            Duration::from_millis(1),
        );
        assert!(wait.timed_out);
        assert!(wait.snapshot_errors >= 1);
        assert_eq!(wait.processes, 0);
        assert!(
            wait.inspection_incomplete,
            "an unreadable process table can never prove the profile is free"
        );
        assert_eq!(
            wait.last_snapshot_error.as_deref(),
            Some("CreateToolhelp32Snapshot failed (error 1450)")
        );
    }

    #[test]
    fn an_uninspectable_webview2_process_is_not_treated_as_gone() {
        let wait = wait_for_webview_probes(
            || ProfileProbe {
                pids: Vec::new(),
                uninspectable: 1,
                snapshot_error: None,
            },
            Duration::from_millis(20),
            Duration::from_millis(1),
        );
        assert!(
            wait.timed_out,
            "it might be the process holding the profile"
        );
        assert_eq!(wait.uninspectable_count, 1);
        assert!(wait.inspection_incomplete);
        assert_eq!(wait.snapshot_errors, 0);
    }

    #[test]
    fn a_profile_holder_is_waited_for_and_reported() {
        let attempts = std::cell::Cell::new(0u32);
        let wait = wait_for_webview_probes(
            || {
                attempts.set(attempts.get() + 1);
                if attempts.get() <= 2 {
                    ProfileProbe {
                        pids: vec![1234, 5678],
                        uninspectable: 0,
                        snapshot_error: None,
                    }
                } else {
                    ProfileProbe::default()
                }
            },
            Duration::from_millis(500),
            Duration::from_millis(1),
        );
        assert!(!wait.timed_out);
        assert_eq!(wait.processes, 2);
        assert_eq!(wait.snapshot_errors, 0);
        assert_eq!(wait.uninspectable_count, 0);
    }

    #[test]
    fn the_wait_report_carries_the_inspection_diagnostics() {
        let wait = ProfileWait {
            processes: 2,
            waited_ms: 400,
            timed_out: true,
            snapshot_errors: 3,
            uninspectable_count: 1,
            inspection_incomplete: true,
            last_snapshot_error: Some("snapshot failed".into()),
        };
        let report = webview_wait_report(Some(&wait));
        assert_eq!(report["processes"], 2);
        assert_eq!(report["waited_ms"], 400);
        assert_eq!(report["timed_out"], true);
        assert_eq!(report["snapshot_errors"], 3);
        assert_eq!(report["uninspectable_count"], 1);
        assert_eq!(report["inspection_incomplete"], true);
        assert_eq!(report["last_snapshot_error"], "snapshot failed");

        // No profile to resolve still writes the block, and it never claims a verified exit.
        let absent = webview_wait_report(None);
        assert_eq!(absent["processes"], 0);
        assert_eq!(absent["timed_out"], false);
        assert_eq!(absent["inspection_incomplete"], false);
        assert!(absent["last_snapshot_error"].is_null());
    }

    #[test]
    fn sha256_matches_the_fips_vectors() {
        assert_eq!(
            sha256_hex(b""),
            "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
        );
        assert_eq!(
            sha256_hex(b"abc"),
            "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
        );
        assert_eq!(
            sha256_hex(b"abcdbcdecdefdefgefghfghighijhijkijkljklmklmnlmnomnopnopq"),
            "248d6a61d20638b8e5c026930c3e6039a33ce45964ff2167f6ecedd419db06c1"
        );
        // Two-block and multi-block inputs through the streaming path.
        assert_eq!(
            sha256_hex(
                b"abcdefghbcdefghicdefghijdefghijkefghijklfghijklmghijklmnhijklmnoijklmnopjklmnopqklmnopqrlmnopqrsmnopqrstnopqrstu"
            ),
            "cf5b16a778af8380036ce59e7b0492370b249b11e8f07a51afac45037afee9d1"
        );
        assert_eq!(
            sha256_hex(&vec![b'a'; 600]),
            "ba35c170729417f1499e0886e7e12fcdb4ab00ad411110ae1e888c766d4ed70d"
        );
    }

    #[test]
    fn build_info_is_one_line_json_with_a_real_hash() {
        let text = build_info_json().unwrap();
        assert!(!text.contains('\n'), "{text}");
        let value: Value = serde_json::from_str(&text).unwrap();
        let sha = value["exe_sha256"].as_str().unwrap();
        assert_eq!(sha.len(), 64, "{sha}");
        assert!(sha.chars().all(|c| c.is_ascii_hexdigit()), "{sha}");
        let current = sha256_file(&std::env::current_exe().unwrap()).unwrap();
        assert_eq!(sha, current);
        assert_eq!(value["version"].as_str(), Some(env!("CARGO_PKG_VERSION")));
        assert_eq!(
            value["portable"].as_bool(),
            Some(cfg!(feature = "portable"))
        );
        if cfg!(feature = "portable") {
            assert!(value["payload_id"].is_string(), "{text}");
            assert_eq!(value["update_plan_versions"], json!([2]));
            assert_eq!(value["update_boot_protocol"], 1);
        } else {
            assert!(value["payload_id"].is_null(), "{text}");
        }
    }

    const RESTART_ID: &str = "0123456789abcdef0123456789abcdef";

    fn plan_in(dir: &Path) -> RestartPlanV2 {
        let target = dir.join("app.exe");
        let staged = dir.join(format!(".hub-update-{RESTART_ID}.exe"));
        write(&target, b"OLD");
        write(&staged, b"NEW");
        // Match the whole-second timestamps used in the persisted desktop handoff.
        let now = now_secs().floor();
        RestartPlanV2 {
            version: 2,
            restart_id: RESTART_ID.into(),
            mode: "replace-exe".into(),
            requested_at: now,
            expires_at: now + RESTART_PLAN_TTL_SECS,
            port: 4444,
            app_pid: 0,
            app_creation_time: 0,
            hub_pid: 0,
            hub_creation_time: 0,
            data_dir: None,
            target_exe: Some(target),
            old_exe_sha256: Some(sha256_hex(b"OLD")),
            new_exe: None,
            new_exe_sha256: Some(sha256_hex(b"NEW")),
            staged_exe: Some(staged),
            backup_exe: Some(dir.join("app.exe.bak")),
            source: UpdateSource::Cold,
            from_version: "1.0.0".into(),
            to_version: "2.0.0+trial".into(),
            stage_id: None,
            new_exe_bytes: 3,
            expected_payload_id: "payload".into(),
        }
    }

    fn journal_for(plan: &RestartPlanV2) -> AttemptJournal {
        AttemptJournal {
            schema_version: 1,
            restart_id: plan.restart_id.clone(),
            phase: AttemptPhase::Authorized,
            plan: plan.clone(),
            helper: None,
            replacement: None,
            updated_at: now_timestamp(),
            error: None,
        }
    }

    fn stage_attempt(store: &UpdateStore, plan: &mut RestartPlanV2) -> (AttemptJournal, PathBuf) {
        use update_store::{ManifestExe, ManifestV1, UpdateChannel};
        let stage_id = "a".repeat(32);
        let (part, exe) = store.download_paths(&stage_id).unwrap();
        write(&part, b"NEW");
        store
            .promote_download(
                &stage_id,
                ManifestV1 {
                    schema_version: 1,
                    version: plan.to_version.clone(),
                    tag: format!("v{}", plan.to_version),
                    channel: UpdateChannel::Stable,
                    platform: "windows-x64-portable".into(),
                    published_at: now_timestamp(),
                    exe: ManifestExe {
                        name: format!("mcp-agent-hub-{}-windows-x64-portable.exe", plan.to_version),
                        url: "https://example.invalid/app.exe".into(),
                        bytes: plan.new_exe_bytes,
                        sha256: plan.new_hash().into(),
                    },
                },
            )
            .unwrap();
        plan.stage_id = Some(stage_id);
        let journal = journal_for(plan);
        store.write_journal(&journal).unwrap();
        store
            .modify_state(|state| {
                state.active_attempt = Some(plan.restart_id.clone());
                Ok(())
            })
            .unwrap();
        (journal, exe)
    }

    #[test]
    fn replace_file_atomic_swaps_and_keeps_the_old_bytes() {
        let dir = temp_dir();
        let plan = plan_in(dir.path());
        let paths = validate_update_plan(&plan, now_secs()).unwrap();
        swap(&plan, &paths).unwrap();
        assert_eq!(fs::read(&paths.target).unwrap(), b"NEW");
        assert_eq!(fs::read(&paths.backup).unwrap(), b"OLD");
        assert!(!paths.staged.exists());
    }

    #[test]
    fn replace_file_atomic_refuses_an_existing_backup() {
        let dir = temp_dir();
        let plan = plan_in(dir.path());
        let backup = plan.backup_exe.as_ref().unwrap();
        write(backup, b"UNOWNED");
        assert_eq!(
            validate_update_plan(&plan, now_secs()).err().unwrap(),
            "unowned_update_backup"
        );
        assert_eq!(fs::read(backup).unwrap(), b"UNOWNED");
    }

    #[test]
    fn rollback_from_backup_restores_the_old_bytes() {
        let dir = temp_dir();
        let plan = plan_in(dir.path());
        let paths = validate_update_plan(&plan, now_secs()).unwrap();
        swap(&plan, &paths).unwrap();
        restore_backup(&plan, &paths).unwrap();
        assert_eq!(fs::read(&paths.target).unwrap(), b"OLD");
        assert_eq!(fs::read(&paths.backup).unwrap(), b"OLD");
    }

    #[test]
    fn apply_update_refuses_a_hash_mismatch_and_keeps_the_target() {
        let dir = temp_dir();
        let mut plan = plan_in(dir.path());
        plan.new_exe_sha256 = Some("0".repeat(64));
        assert_eq!(
            validate_update_plan(&plan, now_secs()).err().unwrap(),
            "staged_exe_mismatch"
        );
        assert_eq!(fs::read(plan.target_exe.unwrap()).unwrap(), b"OLD");
    }

    #[test]
    fn apply_update_rejects_an_expired_plan() {
        let dir = temp_dir();
        let mut plan = plan_in(dir.path());
        assert_eq!(
            validate_update_plan(&plan, plan.expires_at).err().unwrap(),
            "expired_update_plan"
        );
        plan.expires_at += 600.0;
        assert_eq!(
            validate_update_plan(&plan, now_secs()).err().unwrap(),
            "expired_update_plan"
        );
    }

    #[test]
    fn apply_update_refuses_a_plan_without_a_port() {
        let dir = temp_dir();
        let mut plan = plan_in(dir.path());
        plan.port = 0;
        assert_eq!(
            validate_update_plan(&plan, now_secs()).err().unwrap(),
            "invalid_update_port"
        );
    }

    #[test]
    fn apply_update_refuses_a_target_that_is_not_the_planned_build() {
        let dir = temp_dir();
        let plan = plan_in(dir.path());
        write(plan.target_exe.as_ref().unwrap(), b"OTHER");
        assert_eq!(
            validate_update_plan(&plan, now_secs()).err().unwrap(),
            "old_exe_sha256_mismatch"
        );
    }

    #[test]
    fn apply_update_refuses_an_unsupported_plan_version() {
        let dir = temp_dir();
        let mut plan = plan_in(dir.path());
        plan.version = 1;
        let path = dir.path().join("restart_plan.json");
        write_restart_plan_v2(&path, &plan).unwrap();
        assert!(read_restart_plan(&path).is_none());
        assert_eq!(apply_update(&path), 1);
        assert_eq!(fs::read(plan.target_exe.unwrap()).unwrap(), b"OLD");
    }

    #[test]
    fn a_malformed_or_empty_old_exe_sha256_is_refused() {
        let dir = temp_dir();
        let mut plan = plan_in(dir.path());
        for bad in ["".to_string(), "not-a-hash".to_string(), "A".repeat(64)] {
            plan.old_exe_sha256 = Some(bad);
            assert_eq!(
                validate_update_plan(&plan, now_secs()).err().unwrap(),
                "invalid_old_exe_sha256"
            );
        }
    }

    #[test]
    fn swap_requires_an_authorized_journal_and_matching_active_attempt() {
        let dir = temp_dir();
        let plan = plan_in(dir.path());
        let store = UpdateStore::new(dir.path()).unwrap();
        assert!(authorize(&store, &plan).is_err());
        let mut journal = journal_for(&plan);
        store.write_journal(&journal).unwrap();
        assert!(authorize(&store, &plan).is_err());
        store
            .modify_state(|state| {
                state.active_attempt = Some(plan.restart_id.clone());
                Ok(())
            })
            .unwrap();
        authorize(&store, &plan).unwrap();
        journal.phase = AttemptPhase::Prepared;
        store.write_journal(&journal).unwrap();
        assert!(authorize(&store, &plan).is_err());
    }

    #[test]
    fn a_failed_swap_retains_the_only_copy_of_the_old_build() {
        let dir = temp_dir();
        let plan = plan_in(dir.path());
        let paths = validate_update_plan(&plan, now_secs()).unwrap();
        swap(&plan, &paths).unwrap();
        fs::remove_file(&paths.target).unwrap();
        assert!(swap(&plan, &paths).is_err());
        assert_eq!(fs::read(&paths.backup).unwrap(), b"OLD");
        restore_backup(&plan, &paths).unwrap();
        assert_eq!(fs::read(&paths.target).unwrap(), b"OLD");
    }

    #[test]
    fn path_validation_rejects_nonlocal_paths_ads_aliases_and_other_parents() {
        let dir = temp_dir();
        let plan = plan_in(dir.path());
        for bad in [
            r"\\server\share\app.exe",
            r"\\?\C:\app.exe",
            r"\\.\C:\app.exe",
            r"C:app.exe",
            r"C:\app.exe:stream",
            r"C:\x\..\app.exe",
        ] {
            assert!(validate_local_path(Path::new(bad)).is_err(), "{bad}");
        }
        let mut elsewhere = plan.clone();
        let other = dir.path().join("different");
        fs::create_dir(&other).unwrap();
        elsewhere.staged_exe =
            Some(other.join(plan.staged_exe.as_ref().unwrap().file_name().unwrap()));
        assert_eq!(
            plan_paths(&elsewhere).err().unwrap(),
            "mismatched_update_parents"
        );
        let staged = plan.staged_exe.as_ref().unwrap();
        fs::remove_file(staged).unwrap();
        fs::hard_link(plan.target_exe.as_ref().unwrap(), staged).unwrap();
        assert_eq!(
            plan_paths(&plan).err().unwrap(),
            "unsafe_update_file_identity"
        );
    }

    #[test]
    fn pre_swap_validation_failure_waits_for_the_old_app_and_relaunches() {
        use std::process::Stdio;
        let dir = temp_dir();
        let store = UpdateStore::new(dir.path()).unwrap();
        let mut plan = plan_in(store.portable_root());
        let mut old_app = Command::new("cmd.exe")
            .args(["/D", "/Q", "/K"])
            .stdin(Stdio::piped())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
            .unwrap();
        let identity = windows_process::process_identity(old_app.id()).unwrap();
        plan.app_pid = identity.pid;
        plan.app_creation_time = identity.creation_time;
        plan.expires_at = plan.requested_at;
        let (_, stage_exe) = stage_attempt(&store, &mut plan);
        let exit = std::thread::spawn(move || {
            std::thread::sleep(Duration::from_millis(150));
            if old_app.try_wait().unwrap().is_none() {
                old_app.kill().unwrap();
            }
            old_app.wait().unwrap();
        });
        let target = plan.target_exe.clone().unwrap();
        let mut relaunched = false;
        let result = apply_v2(&store, &dir.path().join("plan.json"), plan, |exe, id| {
            assert!(!windows_process::process_is_alive(identity));
            assert_eq!(exe, target);
            assert_eq!(id, RESTART_ID);
            relaunched = true;
            Ok(())
        });
        exit.join().unwrap();
        assert_eq!(result.unwrap_err(), "expired_update_plan");
        assert!(relaunched);
        assert!(stage_exe.is_file());
    }

    #[test]
    fn pre_swap_data_lock_error_also_relaunches_the_old_exe() {
        let dir = temp_dir();
        let store = UpdateStore::new(dir.path()).unwrap();
        let mut plan = plan_in(store.portable_root());
        let target = plan.target_exe.clone().unwrap();
        stage_attempt(&store, &mut plan);
        fs::create_dir(store.portable_root().join("data.lock")).unwrap();
        let mut relaunched = false;
        let error = apply_v2(&store, &dir.path().join("plan.json"), plan, |exe, _| {
            assert_eq!(exe, target);
            relaunched = true;
            Ok(())
        })
        .unwrap_err();
        assert!(error.starts_with("update_io_"), "{error}");
        assert!(relaunched);
        assert!(store.load_state().unwrap().active_attempt.is_none());
    }

    #[test]
    fn pre_swap_replace_failure_records_failure_and_keeps_the_verified_stage() {
        let dir = temp_dir();
        let store = UpdateStore::new(dir.path()).unwrap();
        let mut plan = plan_in(store.portable_root());
        let (mut journal, stage_exe) = stage_attempt(&store, &mut plan);
        let previous = store.load_state().unwrap();
        update_phase(&store, &mut journal, AttemptPhase::Swapping, None).unwrap();
        recover_before_swap(&store, &mut journal, "replace_exe_failed", |exe, id| {
            assert_eq!(fs::read(exe).unwrap(), b"OLD");
            assert_eq!(id, RESTART_ID);
            let state = store.load_state().unwrap();
            assert_eq!(state.last_error.unwrap().code, "replace_exe_failed");
            assert_eq!(state.last_result.unwrap().outcome, UpdateOutcome::Failed);
            assert!(state.active_attempt.is_none());
            assert_eq!(state.staged, previous.staged);
            assert_eq!(state.failed_versions.len(), previous.failed_versions.len());
            Ok(())
        })
        .unwrap();
        assert_eq!(journal.phase, AttemptPhase::Failed);
        assert_eq!(fs::read(stage_exe).unwrap(), b"NEW");
    }

    #[test]
    fn pre_swap_candidate_digest_failure_disqualifies_the_release() {
        let dir = temp_dir();
        let store = UpdateStore::new(dir.path()).unwrap();
        let mut plan = plan_in(store.portable_root());
        stage_attempt(&store, &mut plan);
        write(plan.staged_exe.as_ref().unwrap(), b"BAD");
        let error = apply_v2(&store, &dir.path().join("plan.json"), plan, |exe, _| {
            assert_eq!(fs::read(exe).unwrap(), b"OLD");
            Ok(())
        })
        .unwrap_err();
        assert_eq!(error, "staged_exe_mismatch");
        let state = store.load_state().unwrap();
        assert_eq!(state.failed_versions["2.0.0"].code, error);
        assert!(state.staged.is_none());
        assert!(state.active_attempt.is_none());
    }

    #[test]
    fn a_trial_failure_is_persisted_before_any_relaunch() {
        let dir = temp_dir();
        let store = UpdateStore::new(dir.path()).unwrap();
        let mut plan = plan_in(store.portable_root());
        let (mut journal, _) = stage_attempt(&store, &mut plan);
        let paths = validate_update_plan(&plan, now_secs()).unwrap();
        swap(&plan, &paths).unwrap();
        update_phase(&store, &mut journal, AttemptPhase::Booting, None).unwrap();
        // OLD stands in for an executable. Relaunch fails after the durable rollback.
        assert_eq!(
            rollback(
                &store,
                &mut journal,
                &paths,
                "update_trial_ready_timeout",
                true,
            )
            .unwrap_err(),
            "update_rollback_launch_failed"
        );
        assert_eq!(fs::read(&paths.target).unwrap(), b"OLD");
        assert_eq!(
            store.read_journal(&plan.restart_id).unwrap().unwrap().phase,
            AttemptPhase::RolledBack
        );
        let state = store.load_state().unwrap();
        assert!(state.staged.is_none());
        assert!(state.active_attempt.is_none());
        assert_eq!(
            state.failed_versions["2.0.0"].restart_id.as_deref(),
            Some(RESTART_ID)
        );
        assert_eq!(
            state.last_result.unwrap().outcome,
            UpdateOutcome::RolledBack
        );
        assert!(!update_store::is_eligible(
            &"2.0.0+other".parse().unwrap(),
            &"1.0.0".parse().unwrap(),
            update_store::UpdateChannel::Stable,
            &state.failed_versions,
            &[],
        ));
    }

    #[test]
    fn rollback_keeps_an_unverified_backup_for_recovery() {
        let dir = temp_dir();
        let plan = plan_in(dir.path());
        let paths = validate_update_plan(&plan, now_secs()).unwrap();
        swap(&plan, &paths).unwrap();
        write(&paths.backup, b"WRONG");
        let store = UpdateStore::new(dir.path()).unwrap();
        let mut journal = journal_for(&plan);
        store
            .modify_state(|state| {
                state.active_attempt = Some(plan.restart_id.clone());
                Ok(())
            })
            .unwrap();
        assert!(rollback(&store, &mut journal, &paths, "trial_failed", true).is_err());
        assert_eq!(journal.phase, AttemptPhase::RecoveryRequired);
        assert_eq!(
            store.load_state().unwrap().active_attempt.as_deref(),
            Some(RESTART_ID)
        );
        assert_eq!(fs::read(&paths.backup).unwrap(), b"WRONG");
    }

    #[test]
    fn explicit_recovery_restores_a_missing_target_from_the_authorized_journal() {
        let dir = temp_dir();
        let plan = plan_in(dir.path());
        let paths = validate_update_plan(&plan, now_secs()).unwrap();
        let store = UpdateStore::new(dir.path()).unwrap();
        let mut journal = journal_for(&plan);
        journal.phase = AttemptPhase::Swapping;
        store.write_journal(&journal).unwrap();
        store
            .modify_state(|state| {
                state.active_attempt = Some(plan.restart_id.clone());
                Ok(())
            })
            .unwrap();
        swap(&plan, &paths).unwrap();
        fs::remove_file(&paths.target).unwrap();
        assert_eq!(
            recover_v2(&store, &plan.restart_id).unwrap_err(),
            "update_rollback_launch_failed"
        );
        assert_eq!(fs::read(&paths.target).unwrap(), b"OLD");
        assert_eq!(
            store.load_state().unwrap().last_result.unwrap().outcome,
            UpdateOutcome::RolledBack
        );
    }

    #[test]
    fn ready_and_restart_correlation_require_the_exact_trial_and_hub() {
        let dir = temp_dir();
        let mut plan = plan_in(dir.path());
        plan.source = UpdateSource::Tray;
        let trial = ProcessIdentity {
            pid: 10,
            creation_time: 11,
        };
        let mut receipt = ReadyReceipt {
            schema_version: 1,
            restart_id: plan.restart_id.clone(),
            app: trial,
            hub: ProcessIdentity {
                pid: 20,
                creation_time: 21,
            },
            version: plan.to_version.clone(),
            exe_sha256: plan.new_hash().into(),
            payload_id: plan.expected_payload_id.clone(),
            port: plan.port,
            ready_at: now_timestamp(),
        };
        let store = UpdateStore::new(dir.path()).unwrap();
        store.write_ready(&receipt).unwrap();
        let found = store.read_ready(&plan.restart_id).unwrap().unwrap();
        assert!(ready_matches(&plan, trial, &found));
        assert!(hub_matches(
            &receipt,
            &json!({"service":"mcp-agent-hub","pid":20,"port":plan.port,"version":plan.to_version})
        ));
        assert!(!hub_matches(
            &receipt,
            &json!({"service":"mcp-agent-hub","pid":21,"port":plan.port,"version":plan.to_version})
        ));
        assert!(!restart_matches(
            &plan,
            Some(&json!({"restart_id":"other"}))
        ));
        assert!(restart_matches(
            &plan,
            Some(&json!({"restart_id":RESTART_ID,"state":"resuming"}))
        ));
        receipt.app.creation_time += 1;
        assert!(!ready_matches(&plan, trial, &receipt));
        receipt.app = trial;
        receipt.app.pid += 1;
        assert!(!ready_matches(&plan, trial, &receipt));
        receipt.app = trial;
        receipt.version = "2.0.0".into();
        assert!(!ready_matches(&plan, trial, &receipt));
        receipt.version = plan.to_version.clone();
        receipt.restart_id = "other".into();
        assert!(!ready_matches(&plan, trial, &receipt));
    }

    #[test]
    fn restart_plan_round_trips_and_reports_expiry() {
        let dir = temp_dir();
        let path = dir.path().join("restart_plan.json");
        let plan = RestartPlan {
            version: PLAN_VERSION,
            restart_id: "abc".into(),
            mode: "hub".into(),
            requested_at: 1795470000.0,
            expires_at: 1795470600.0,
            port: 4444,
            app_pid: 11648,
            app_creation_time: 134399000000000000,
            hub_pid: 73584,
            hub_creation_time: 134399000000000000,
            data_dir: Some(PathBuf::from(r"C:\hub\portable\data")),
            target_exe: None,
            old_exe_sha256: None,
            new_exe: None,
            new_exe_sha256: None,
            staged_exe: None,
            backup_exe: None,
        };
        write_restart_plan(&path, &plan).unwrap();
        let read = read_restart_plan(&path).unwrap();
        assert_eq!(read, plan);
        assert!(!read.is_expired(1795470500.0));
        assert!(read.is_expired(1795470600.0));
        assert_eq!(read.app_identity().map(|i| i.pid), Some(11648));
        assert_eq!(
            read.hub_identity().map(|i| i.creation_time),
            Some(134399000000000000)
        );
        remove_restart_plan(&path);
        assert!(read_restart_plan(&path).is_none());
    }
}
