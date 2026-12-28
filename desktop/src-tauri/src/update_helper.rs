//! Portable executable verification and journaled Windows replacement.

use std::fs;
use std::io::{Read, Write};
use std::net::{Ipv4Addr, TcpStream};
use std::path::{Path, PathBuf};
use std::process::Command;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use serde::{Deserialize, Serialize};
use serde_json::json;
use sha2::{Digest, Sha256};

use crate::update_store::{
    self, file_identity, is_digest, is_id, move_file, now_timestamp, open_regular, safe_metadata,
    strip_build_metadata, timestamp_seconds, wide_path, AttemptJournal, AttemptPhase,
    FailedVersionRecord, ReadyReceipt, UpdateActivity, UpdateErrorRecord, UpdateOutcome,
    UpdateOutcomeRecord, UpdateState, UpdateStore, MAX_EXE_BYTES,
};
use crate::windows_process::{self, ProcessIdentity};

/// How long a written plan authorizes the replacement.
pub const RESTART_PLAN_TTL_SECS: f64 = 600.0;
const OLD_PROCESS_WAIT: Duration = Duration::from_secs(30);
const APPLY_LOCK_WAIT: Duration = Duration::from_secs(10);
const REPLACE_RETRY_WINDOW: Duration = Duration::from_secs(30);
const HUB_READY_WAIT: Duration = Duration::from_secs(120);
const HTTP_TIMEOUT: Duration = Duration::from_millis(2500);
const CMD_POLL: Duration = Duration::from_millis(500);
const STAGED_PREFIX: &str = ".hub-update-";

/// `<target dir>\.hub-update-<nonce>.exe` — same volume and directory as the EXE it will replace.
#[cfg(feature = "portable")]
pub fn staged_exe_path(target: &Path, nonce: &str) -> PathBuf {
    target.with_file_name(format!("{STAGED_PREFIX}{nonce}.exe"))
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

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum UpdateSource {
    Cold,
    Tray,
    Toast,
    Console,
    /// The owner's `hub restart` command.
    Cli,
}

pub const UPDATE_PLAN_VERSION: u32 = 2;
/// 2: the trial runs the Rust hub. Protocol 1 checked the Python hub, and neither edition can verify
/// or roll back the other, so each refuses the other's EXE before anything is replaced.
pub const UPDATE_BOOT_PROTOCOL: u32 = 2;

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

/// An EXE that no program can change, move or delete while this is held. Hold it from the check
/// until Windows created the process or the copy is done: what was hashed is what runs.
pub struct PinnedExe {
    path: PathBuf,
    #[cfg_attr(not(feature = "portable"), allow(dead_code))]
    file: fs::File,
    sha256: String,
}

impl PinnedExe {
    pub fn open(path: &Path) -> Result<Self, String> {
        let file = update_store::open_unchanging(path)?;
        Ok(Self {
            path: path.to_owned(),
            sha256: sha256_reader(&file).map_err(|_| "update_hash_read_failed")?,
            file,
        })
    }

    /// Fails with `mismatch` unless the file is exactly the expected one.
    pub fn expect(path: &Path, sha256: &str, mismatch: &str) -> Result<Self, String> {
        let exe = Self::open(path)?;
        if exe.sha256 != sha256 {
            return Err(mismatch.into());
        }
        Ok(exe)
    }

    pub fn path(&self) -> &Path {
        &self.path
    }

    pub fn sha256(&self) -> &str {
        &self.sha256
    }

    #[cfg(feature = "portable")]
    pub fn bytes(&self) -> Result<u64, String> {
        let meta = self.file.metadata();
        Ok(meta.map_err(|_| "missing_update_exe")?.len())
    }

    /// Copy it to a new file and check the copy.
    #[cfg(feature = "portable")]
    pub fn copy_to(&self, target: &Path) -> Result<(), String> {
        use std::io::Seek;
        let mut input = &self.file;
        input.rewind().map_err(|_| "update_copy_failed")?;
        let mut output = fs::OpenOptions::new()
            .write(true)
            .create_new(true)
            .open(target)
            .map_err(|_| "update_copy_create_failed")?;
        std::io::copy(&mut input, &mut output).map_err(|_| "update_copy_failed")?;
        output.sync_all().map_err(|_| "update_copy_flush_failed")?;
        drop(output);
        Self::expect(target, &self.sha256, "update_copy_sha256_mismatch").map(drop)
    }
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

/// Starts `helper --apply-update "<plan>"` outside this process tree: the shell starts it, so it is
/// not a child of the exiting app and survives it. Returns once the process exists, so the pinned
/// file is the image it runs.
#[cfg(feature = "portable")]
pub fn launch_detached_helper(helper: &PinnedExe, plan_path: &Path) -> Result<(), String> {
    use std::os::windows::io::{FromRawHandle, OwnedHandle};
    use windows_sys::Win32::UI::Shell::{
        ShellExecuteExW, SEE_MASK_FLAG_NO_UI, SEE_MASK_NOASYNC, SEE_MASK_NOCLOSEPROCESS,
        SHELLEXECUTEINFOW,
    };
    use windows_sys::Win32::UI::WindowsAndMessaging::SW_SHOWNORMAL;

    com_apartment();
    let helper_exe = helper.path();
    let verb = wide("open");
    let file = wide_path(helper_exe);
    let params = wide(&format!("--apply-update \"{}\"", plan_path.display()));
    let directory = wide_path(helper_exe.parent().unwrap_or_else(|| Path::new(".")));
    let mut info = SHELLEXECUTEINFOW {
        cbSize: std::mem::size_of::<SHELLEXECUTEINFOW>() as u32,
        fMask: SEE_MASK_NOCLOSEPROCESS | SEE_MASK_NOASYNC | SEE_MASK_FLAG_NO_UI,
        lpVerb: verb.as_ptr(),
        lpFile: file.as_ptr(),
        lpParameters: params.as_ptr(),
        lpDirectory: directory.as_ptr(),
        nShow: SW_SHOWNORMAL,
        ..Default::default()
    };
    // SAFETY: NUL-terminated buffers outlive the call; a null owner window is allowed.
    if unsafe { ShellExecuteExW(&mut info) } == 0 {
        let error = std::io::Error::last_os_error();
        return Err(format!("无法启动升级助手：{error}"));
    }
    if info.hProcess.is_null() {
        return Err("无法启动升级助手：Windows 没有报告它的进程".into());
    }
    // SAFETY: the call above handed this handle over.
    drop(unsafe { OwnedHandle::from_raw_handle(info.hProcess) });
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

// ============================================================================
// Minimal blocking HTTP (the helper runs before the Tauri runtime exists)
// ============================================================================

/// The hub answers, and refuses a caller without its token. The helper holds no credential, so this
/// is the whole of what it may see; who the listener is was settled by identity and job.
fn refuses_anonymous(port: u16, timeout: Duration) -> bool {
    let ask = || -> std::io::Result<bool> {
        let mut stream = TcpStream::connect_timeout(&(Ipv4Addr::LOCALHOST, port).into(), timeout)?;
        stream.set_read_timeout(Some(timeout))?;
        stream.set_write_timeout(Some(timeout))?;
        // One write: a peer that answers and closes between two would reset the connection.
        let request =
            format!("GET /health HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\n\r\n");
        stream.write_all(request.as_bytes())?;
        let mut status = [0u8; 12];
        stream.read_exact(&mut status)?;
        Ok(status == *b"HTTP/1.1 401")
    };
    ask().unwrap_or(false)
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
    /// The process exists, suspended, when this returns.
    fn spawn(exe: &PinnedExe, restart_id: &str) -> Result<Self, String> {
        use std::os::windows::io::{AsRawHandle, FromRawHandle, OwnedHandle};
        use windows_sys::Win32::System::JobObjects::{AssignProcessToJobObject, CreateJobObjectW};
        use windows_sys::Win32::System::Threading::{
            CreateProcessW, TerminateProcess, CREATE_NEW_PROCESS_GROUP, CREATE_SUSPENDED,
            PROCESS_INFORMATION, STARTUPINFOW,
        };
        let exe = exe.path();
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
    refuses_anonymous(plan.port, timeout.min(HTTP_TIMEOUT))
        && listener() == Some(receipt.hub)
        && windows_process::process_is_alive(trial.identity)
}

fn wait_for_ready(
    store: &UpdateStore,
    plan: &RestartPlanV2,
    trial: &TrialProcess,
) -> Result<(), String> {
    let deadline = Instant::now() + HUB_READY_WAIT;
    while windows_process::process_is_alive(trial.identity) {
        let remaining = deadline.saturating_duration_since(Instant::now());
        if remaining.is_zero() {
            return Err("update_trial_ready_timeout".into());
        }
        if verify_ready(store, plan, trial, remaining) {
            return Ok(());
        }
        std::thread::sleep(CMD_POLL.min(remaining));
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

fn launch_rollback(exe: &PinnedExe, restart_id: &str) -> Result<(), String> {
    use std::os::windows::process::CommandExt;
    use windows_sys::Win32::System::Threading::CREATE_NEW_PROCESS_GROUP;
    let mut child = Command::new(exe.path());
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
    launch_rollback(
        &old_build(&paths.target, &journal.plan)?,
        &journal.restart_id,
    )
}

fn old_build(target: &Path, plan: &RestartPlanV2) -> Result<PinnedExe, String> {
    PinnedExe::expect(target, plan.old_hash(), "old_exe_sha256_mismatch")
}

const TRIAL_MISMATCH: &str = "trial_exe_sha256_mismatch";

/// The swap checked the new build, and then its name was free for others again until here.
fn launch_trial(target: &Path, plan: &RestartPlanV2) -> Result<TrialProcess, String> {
    let exe = PinnedExe::expect(target, plan.new_hash(), TRIAL_MISMATCH)?;
    TrialProcess::spawn(&exe, &plan.restart_id)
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
    launch: impl FnOnce(&PinnedExe, &str) -> Result<(), String>,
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
        let old = old_build(target_exe(&journal.plan)?, &journal.plan)?;
        launch(&old, &journal.restart_id)
    })();
    recorded.and(relaunched)
}

fn apply_v2(
    store: &UpdateStore,
    plan_path: &Path,
    plan: RestartPlanV2,
    relaunch_old: impl FnOnce(&PinnedExe, &str) -> Result<(), String>,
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
    let trial = match launch_trial(&paths.target, &plan) {
        Ok(trial) => trial,
        Err(error) => {
            // Somebody else's file at that name says nothing about the release.
            rollback(store, &mut journal, &paths, &error, error != TRIAL_MISMATCH)?;
            return Err(error);
        }
    };
    journal.replacement = Some(trial.identity);
    let mut candidate_failed = false;
    let commit = (|| {
        store.write_journal(&journal)?;
        candidate_failed = true;
        trial.resume()?;
        wait_for_ready(store, &plan, &trial)?;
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
    let line = match &result {
        Ok(()) => "recover-update: done".to_owned(),
        Err(error) => format!("recover-update: {error}"),
    };
    // A release build started by double-click has no console to print to.
    eprintln!("{line}");
    crate::hub_log::desktop_log(&crate::hub_config::log_dir(), &line);
    i32::from(result.is_err())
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
    let cause = journal.error.clone();
    let cause = cause.as_deref().unwrap_or("interrupted_update");
    rollback(store, &mut journal, &paths, cause, candidate_failed)
}

pub fn apply_update(plan_path: &Path) -> i32 {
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
        let value: serde_json::Value = serde_json::from_str(&text).unwrap();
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
            assert_eq!(value["update_boot_protocol"], 2);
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
        assert_eq!(
            validate_update_plan(&plan, now_secs()).err().unwrap(),
            "unsupported_update_plan"
        );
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
            assert_eq!(exe.path(), target);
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
            assert_eq!(exe.path(), target);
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
            assert_eq!(fs::read(exe.path()).unwrap(), b"OLD");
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
            assert_eq!(fs::read(exe.path()).unwrap(), b"OLD");
            Ok(())
        })
        .unwrap_err();
        assert_eq!(error, "staged_exe_mismatch");
        let state = store.load_state().unwrap();
        assert_eq!(state.failed_versions["2.0.0"].code, error);
        assert!(state.staged.is_none());
        assert!(state.active_attempt.is_none());
    }

    /// `System32\where.exe` exits at once and stands in for a build.
    fn real_program() -> Vec<u8> {
        let system = PathBuf::from(std::env::var_os("SystemRoot").unwrap());
        fs::read(system.join("System32").join("where.exe")).unwrap()
    }

    #[test]
    fn a_pinned_exe_stays_what_was_hashed_until_its_process_exists() {
        let dir = temp_dir();
        let exe = dir.path().join("app.exe");
        write(&exe, b"OLD");
        let writer = fs::OpenOptions::new().write(true).open(&exe).unwrap();
        assert!(PinnedExe::open(&exe).is_err(), "somebody may still write");
        drop(writer);
        assert_eq!(
            PinnedExe::expect(&exe, &sha256_hex(b"NEW"), "other").err(),
            Some("other".into())
        );
        write(&exe, &real_program());
        let pinned = PinnedExe::open(&exe).unwrap();
        for changed in [
            fs::write(&exe, b"BAD"),
            fs::remove_file(&exe),
            fs::rename(&exe, dir.path().join("moved.exe")),
            fs::rename(dir.path(), dir.path().with_extension("moved")),
            fs::copy(std::env::current_exe().unwrap(), &exe).map(drop),
        ] {
            assert!(changed.is_err());
        }
        // Windows can still load it.
        let trial = TrialProcess::spawn(&pinned, RESTART_ID).unwrap();
        assert_eq!(
            windows_process::process_image_path(trial.identity.pid),
            Some(exe.clone())
        );
        assert!(trial.owns(trial.identity.pid));
        trial.terminate().unwrap();
        assert_eq!(sha256_file(&exe).unwrap(), pinned.sha256());
    }

    #[test]
    fn a_file_swapped_in_before_the_trial_never_runs_and_the_old_build_returns() {
        let dir = temp_dir();
        let store = UpdateStore::new(dir.path()).unwrap();
        let mut plan = plan_in(store.portable_root());
        let (mut journal, _) = stage_attempt(&store, &mut plan);
        let paths = validate_update_plan(&plan, now_secs()).unwrap();
        swap(&plan, &paths).unwrap();
        update_phase(&store, &mut journal, AttemptPhase::Booting, None).unwrap();
        write(&paths.target, &real_program());
        // A process of it would run, so only the check can be what stops it.
        let other = PinnedExe::open(&paths.target).unwrap();
        let runs = TrialProcess::spawn(&other, RESTART_ID).unwrap();
        runs.terminate().unwrap();
        drop(other);
        let error = launch_trial(&paths.target, &plan).err().unwrap();
        assert_eq!(error, TRIAL_MISMATCH);
        // OLD is no program, so only its relaunch fails.
        let relaunch = rollback(&store, &mut journal, &paths, &error, false).unwrap_err();
        assert_eq!(relaunch, "update_rollback_launch_failed");
        assert_eq!(fs::read(&paths.target).unwrap(), b"OLD");
        let state = store.load_state().unwrap();
        assert_eq!(state.last_error.unwrap().code, TRIAL_MISMATCH);
        assert!(state.failed_versions.is_empty() && state.active_attempt.is_none());
    }

    #[test]
    fn a_swapped_old_build_is_not_relaunched() {
        let dir = temp_dir();
        let store = UpdateStore::new(dir.path()).unwrap();
        let mut plan = plan_in(store.portable_root());
        let (mut journal, _) = stage_attempt(&store, &mut plan);
        write(plan.target_exe.as_ref().unwrap(), b"BAD");
        let launched = recover_before_swap(&store, &mut journal, "replace_exe_failed", |_, _| {
            panic!("started an unknown file")
        });
        assert_eq!(launched.unwrap_err(), "old_exe_sha256_mismatch");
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
    fn a_ready_receipt_must_name_the_exact_trial() {
        let dir = temp_dir();
        let plan = plan_in(dir.path());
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
    fn the_trial_hub_must_refuse_an_anonymous_caller() {
        let answer = |response: &'static [u8]| {
            let server = std::net::TcpListener::bind((Ipv4Addr::LOCALHOST, 0)).unwrap();
            let port = server.local_addr().unwrap().port();
            let peer = std::thread::spawn(move || {
                let (mut connection, _) = server.accept().unwrap();
                let mut request = [0u8; 512];
                let read = connection.read(&mut request).unwrap();
                connection.write_all(response).unwrap();
                String::from_utf8_lossy(&request[..read]).into_owned()
            });
            let refused = refuses_anonymous(port, Duration::from_secs(5));
            let request = peer.join().unwrap();
            assert!(request.starts_with("GET /health ") && !request.contains("uthorization"));
            refused
        };
        assert!(answer(
            b"HTTP/1.1 401 Unauthorized\r\nContent-Length: 0\r\n\r\n"
        ));
        assert!(!answer(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n"));
        assert!(!answer(b"HTTP/1.1 4"));
    }
}
