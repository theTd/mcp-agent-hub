//! The app owns the hub: start it (or attach to one already on the port), wait until it answers,
//! show the splash / error view or the console, stop it gracefully, restart it, take over an
//! external one, and keep a 5 s watch for the tray and for a hub that died.

use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex, MutexGuard};
use std::time::{Duration, Instant};

use serde::Serialize;
use tauri::{AppHandle, Manager, Url};
use tauri_plugin_dialog::{DialogExt, MessageDialogButtons, MessageDialogKind};

use crate::desktop_app_bridge::{DesktopAppBridge, UpdatePreferences};
use crate::desktop_toast;
#[cfg(not(feature = "portable"))]
use crate::hub_api::HubInfo;
use crate::hub_api::{
    count_sessions, HubApi, RestartConsoleResult, RestartError, RestartRequest, RestartStatus, SessionCounts,
};
use crate::hub_config::{self, HubConfig};
use crate::hub_log;
#[cfg(not(feature = "portable"))]
use crate::owned_hub::PortProbe;
use crate::owned_hub::{self, OwnedHub, ReadyError, PORT_RELEASE_WAIT};
use crate::tray_menu;
use crate::update_helper::{self, RestartPlan};
use crate::webview_recovery::{self, PendingRecovery, Trigger};
use crate::windows_process;

const STATUS_INTERVAL: Duration = Duration::from_secs(5);
const STARTUP_REVEAL_TIMEOUT: Duration = Duration::from_secs(3);
const EXTERNAL_MISSES_BEFORE_ERROR: u32 = 3;
/// Checks in a row an owned hub may run without listening on its port before the error view.
const NOT_LISTENING_BEFORE_ERROR: u32 = 3;
/// How long the shell waits for the restarted hub to report `ready` / `failed`.
const RESTART_STATUS_TIMEOUT: Duration = Duration::from_secs(45);

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum HubMode {
    Starting,
    Owned,
    External,
    Failed,
    Stopping,
    /// 优雅重启 / 重启并升级: a planned stop is in flight and the hub is expected to go away. A child
    /// exit here is never an error, and the splash / tray say so instead of "Hub 未运行".
    Restarting,
}

/// What an owned hub's exit means, decided from `restart_plan.json`. A stop this app (or an external
/// CLI hitting the same hub) asked for must never surface as "Hub 进程意外退出".
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum PlannedExit {
    /// mode `hub`: restart the hub here and let it resume the archived sessions.
    Restart,
    /// mode `replace-exe`: exit so the detached helper can swap the EXE.
    ExitForUpgrade,
    /// No plan, an expired plan, a plan for another app instance, or an unknown mode.
    UnexpectedFailure,
}

pub fn classify_owned_exit(
    plan: Option<&RestartPlan>,
    app_pid: u32,
    app_creation_time: Option<u64>,
    now: f64,
) -> PlannedExit {
    let Some(plan) = plan else {
        return PlannedExit::UnexpectedFailure;
    };
    if plan.is_expired(now) || plan.app_pid == 0 || plan.app_pid != app_pid {
        return PlannedExit::UnexpectedFailure;
    }
    // Windows reuses PIDs within minutes. A plan left behind by an older app instance whose PID
    // this app happens to own must never excuse a real crash of this app's hub — and must never
    // make this app exit "for an upgrade" it never staged.
    if plan.app_creation_time != 0 {
        match app_creation_time {
            Some(current) if current == plan.app_creation_time => {}
            _ => return PlannedExit::UnexpectedFailure,
        }
    }
    match plan.mode.as_str() {
        "hub" => PlannedExit::Restart,
        "replace-exe" => PlannedExit::ExitForUpgrade,
        _ => PlannedExit::UnexpectedFailure,
    }
}

fn new_restart_id() -> String {
    windows_process::random_token()
        .map(|token| token.chars().take(16).collect())
        .unwrap_or_else(|_| format!("restart-{}", std::process::id()))
}

/// A `replace-exe` hand-off is only safe when the build the helper is going to swap in really
/// exists: either the staged copy with its planned hash, or a target that already carries the new
/// bytes (the helper finished the swap while this app was still running).
fn upgrade_handoff_is_ready(plan: &RestartPlan) -> bool {
    let expected = plan
        .new_exe_sha256
        .as_deref()
        .map(str::trim)
        .filter(|sha| sha.len() == 64 && sha.chars().all(|c| c.is_ascii_hexdigit()));
    let Some(expected) = expected else {
        return false;
    };
    if let Some(target) = plan.target_exe.as_deref() {
        if update_helper::sha256_file(target).is_ok_and(|sha| sha.eq_ignore_ascii_case(expected)) {
            return true;
        }
    }
    match plan.staged_exe.as_deref() {
        Some(staged) if staged.is_file() => {
            update_helper::sha256_file(staged).is_ok_and(|sha| sha.eq_ignore_ascii_case(expected))
        }
        _ => false,
    }
}

/// What the bundled splash page shows (it polls this through the `splash_state` command).
#[derive(Debug, Clone, Serialize)]
pub struct SplashView {
    pub surface: &'static str,
    pub window_generation: u64,
    pub recovery_attempt: u64,
    pub variant: &'static str,
    pub progress: Option<SplashProgress>,
    pub phase: String,
    pub message: String,
    pub detail: String,
    pub log_tail: String,
    pub log_path: String,
    pub can_recover: bool,
    pub recovery_detail: String,
    /// Set while the hub answers: the splash page sends the window here itself, so a window that
    /// came back to the splash never stays on it.
    pub console_url: Option<String>,
}

#[derive(Debug, Clone, Serialize)]
pub struct SplashProgress {
    pub done: u64,
    pub total: u64,
}

#[derive(Default)]
struct SurfaceState {
    generation: u64,
    attempt: u64,
    recovery: bool,
    failed: bool,
    reveal: bool,
    painted: Option<Instant>,
    handed_off: bool,
    startup_reveal_expired: bool,
    recovery_console_url: Option<Url>,
}

impl SurfaceState {
    fn accepts(&self, label: &str, url: &Url, generation: u64, attempt: u64) -> bool {
        label == webview_recovery::MAIN_LABEL
            && is_splash_url(url)
            && generation != 0
            && self.generation == generation
            && self.attempt == attempt
            && !self.handed_off
    }

    fn waiting_for_paint(&self) -> bool {
        !self.handed_off && self.painted.is_none() && !self.startup_reveal_expired
    }

    fn expire_startup_reveal(&mut self, generation: u64) -> bool {
        if self.generation != generation || self.recovery || !self.waiting_for_paint() {
            return false;
        }
        self.startup_reveal_expired = true;
        std::mem::take(&mut self.reveal)
    }
}

fn console_handoff_target(
    config: &HubConfig,
    requested_session: Option<&str>,
    recovery_url: Option<Url>,
) -> Option<Url> {
    let target = Url::parse(&config.console_url(requested_session)).ok()?;
    if requested_session.is_none() {
        if let Some(url) = recovery_url.filter(|url| {
            url.origin() == target.origin() && url.username().is_empty() && url.password().is_none()
        }) {
            return Some(url);
        }
    }
    Some(target)
}

struct ShellState {
    mode: HubMode,
    config: Option<HubConfig>,
    owned: Option<OwnedHub>,
    splash: SplashView,
    counts: SessionCounts,
    pending_session: PendingConsoleSession,
    reported_restart: Option<(u64, String)>,
}

/// The console session a `"main"` window should open next.
///
/// The *latest* request wins, and the request is **consumed** by whoever navigates the window. That
/// is what keeps a stale session from being replayed: a rebuild for session A that is overtaken by a
/// request for session B navigates the new window to B, and a later "just open the console" cannot
/// resurrect A out of a snapshot nobody consumed.
#[derive(Debug, Default, Clone, PartialEq, Eq)]
pub struct PendingConsoleSession {
    session: Option<String>,
}

impl PendingConsoleSession {
    pub fn new() -> Self {
        Self::default()
    }

    /// Remember the session a window should open. Only a real session id overwrites; a plain
    /// "open the console" (`None`) must not erase a session that is still waiting for its window.
    pub fn request(&mut self, session: Option<&str>) {
        if let Some(session) = session {
            self.session = Some(session.to_string());
        }
    }

    /// Consume the session: the window that navigates now owns it.
    pub fn take(&mut self) -> Option<String> {
        self.session.take()
    }

    pub fn peek(&self) -> Option<&str> {
        self.session.as_deref()
    }
}

/// A hub that answers: who to talk to, and the generation the caller's cursor belongs to.
pub struct ReadyTarget {
    pub generation: u64,
    pub api: HubApi,
}

#[derive(Clone, Copy, PartialEq, Eq)]
struct RestartTarget {
    generation: u64,
    launcher: windows_process::ProcessIdentity,
    listener: windows_process::ProcessIdentity,
}

fn matching_restart_result<'a>(status: &'a RestartStatus, id: &str) -> Option<&'a RestartConsoleResult> {
    let result = status.console_result.as_ref()?;
    (matches!(status.phase.as_str(), "ready" | "failed")
        && status.mode.as_deref() == Some("hub")
        && status.restart_id.as_deref() == Some(id)
        && result.restart_id == id)
        .then_some(result)
}

fn restart_result_message(result: Option<&RestartConsoleResult>) -> String {
    match result {
        Some(result) => format!(
            "已恢复 {} / {} 个会话 · {} 个失败 · {} 个跳过",
            result.restored_count, result.target_count, result.failed_count, result.skipped_count
        ),
        None => "会话恢复状态未知".into(),
    }
}

pub struct HubShell {
    state: Mutex<ShellState>,
    pub(crate) ops: tokio::sync::Mutex<()>,
    generation: tokio::sync::watch::Sender<u64>,
    cancel_start: AtomicBool,
    close_hint_shown: AtomicBool,
    splash_url: Mutex<Option<Url>>,
    surface: Mutex<SurfaceState>,
    effective_preferences: std::sync::OnceLock<UpdatePreferences>,
    log_dir: PathBuf,
}

/// The bundled splash page's URL: the app's own origin, on either platform form.
pub fn is_splash_url(url: &Url) -> bool {
    matches!((url.scheme(), url.host_str()),
        ("tauri", Some("localhost")) | ("http" | "https", Some("tauri.localhost")))
        && url.port().is_none()
        && url.username().is_empty()
        && url.password().is_none()
        && matches!(url.path(), "/" | "/index.html")
        && url.query().is_none()
        && url.fragment().is_none()
}

pub fn log_from(app: &AppHandle, line: &str) {
    if let Some(shell) = app.try_state::<Arc<HubShell>>() {
        shell.log(line);
    }
}

/// Bring the `"main"` window back — and repair its WebView2 surface on the way, because a window
/// that was merely shown again after a GPU/renderer crash stays blank forever.
///
/// Order matters: a pending `Rebuild` (or a missing window) is rebuilt instead of revealed; a
/// pending `Reload` reloads the page first and escalates to a rebuild when WebView2 refuses it.
/// Returns `false` when a rebuild was started, so the caller knows there is no live window to
/// navigate right now — the rebuilt one loads the console itself.
pub fn reveal_main_window(app: &AppHandle) -> bool {
    if webview_recovery::is_rebuilding() {
        // The rebuild reveals the window when it is done; nothing to do on this path.
        return false;
    }
    match webview_recovery::take_pending() {
        PendingRecovery::Rebuild => {
            log_from(
                app,
                "reveal: a WebView2 failure still needs a rebuild; rebuilding \"main\"",
            );
            webview_recovery::rebuild_main_window(
                app,
                true,
                Trigger::Manual,
                "reveal_pending_rebuild",
            );
            return false;
        }
        PendingRecovery::Reload => {
            if let Some(window) = app.get_webview_window("main") {
                log_from(
                    app,
                    "reveal: reloading \"main\" for a pending renderer recovery",
                );
                match webview_recovery::reload_webview(app, &window, true) {
                    Ok(()) => {
                        return false;
                    }
                    Err(error) => {
                        // The reload could not even be started: a rebuild is the only repair left.
                        log_from(
                            app,
                            &format!("reveal: reloading \"main\" failed ({error}); rebuilding it"),
                        );
                        webview_recovery::record_reload_failure(app);
                        webview_recovery::rebuild_main_window(
                            app,
                            true,
                            Trigger::Manual,
                            "reveal_reload_failed",
                        );
                        return false;
                    }
                }
            }
            log_from(
                app,
                "reveal: pending reload but \"main\" is gone; rebuilding it",
            );
            webview_recovery::rebuild_main_window(
                app,
                true,
                Trigger::Manual,
                "reveal_reload_without_window",
            );
            return false;
        }
        PendingRecovery::None => {}
    }
    let Some(window) = app.get_webview_window("main") else {
        log_from(app, "reveal: \"main\" does not exist; rebuilding it");
        webview_recovery::rebuild_main_window(app, true, Trigger::Manual, "reveal_missing_window");
        return false;
    };
    if let Some(shell) = app.try_state::<Arc<HubShell>>() {
        let mut surface = shell.surface();
        if surface.waiting_for_paint() {
            surface.reveal = true;
            return false;
        }
    }
    show_main_window(&window);
    // Re-create the D3D surface and re-apply the host rect: the repair a wedged compositor needs.
    webview_recovery::resync_surface(app, &window);
    true
}

/// Show, restore and raise the window. Raw Win32 on top of the Tauri calls so a minimized window
/// really comes back in front of whatever the user was looking at.
fn show_main_window(w: &tauri::WebviewWindow) {
    let _ = w.show();
    let _ = w.unminimize();
    let _ = w.set_focus();
    if let Ok(hwnd) = w.hwnd() {
        let raw = hwnd.0;
        // SAFETY: `raw` is the live main window HWND; restore if minimized and pulse topmost
        // so Windows brings the window in front of other windows when activated from a toast/tray.
        unsafe {
            use windows_sys::Win32::UI::WindowsAndMessaging::{
                BringWindowToTop, IsIconic, SetForegroundWindow, SetWindowPos, ShowWindow,
                HWND_NOTOPMOST, HWND_TOPMOST, SWP_NOMOVE, SWP_NOSIZE, SWP_SHOWWINDOW, SW_RESTORE,
                SW_SHOW,
            };
            if IsIconic(raw) != 0 {
                ShowWindow(raw, SW_RESTORE);
            } else {
                ShowWindow(raw, SW_SHOW);
            }
            let flags = SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW;
            SetWindowPos(raw, HWND_TOPMOST, 0, 0, 0, 0, flags);
            SetForegroundWindow(raw);
            BringWindowToTop(raw);
            SetWindowPos(raw, HWND_NOTOPMOST, 0, 0, 0, 0, flags);
        }
    }
}

pub(crate) async fn confirm(app: &AppHandle, title: &str, message: &str, ok_label: &str) -> bool {
    let (tx, rx) = tokio::sync::oneshot::channel();
    app.dialog()
        .message(message)
        .title(title)
        .kind(MessageDialogKind::Warning)
        .buttons(MessageDialogButtons::OkCancelCustom(
            ok_label.to_string(),
            "取消".to_string(),
        ))
        .show(move |answer| {
            let _ = tx.send(answer);
        });
    rx.await.unwrap_or(false)
}

pub(crate) fn show_restart_error(app: &AppHandle, title: &str, reason: &str) {
    app.dialog()
        .message(reason)
        .title(title)
        .kind(MessageDialogKind::Error)
        .buttons(MessageDialogButtons::Ok)
        .show(|_| {});
}

impl HubShell {
    pub fn new(log_dir: PathBuf) -> Arc<Self> {
        let (generation, _) = tokio::sync::watch::channel(0u64);
        let log_path = hub_log::hub_log_path(&log_dir).display().to_string();
        Arc::new(HubShell {
            state: Mutex::new(ShellState {
                mode: HubMode::Starting,
                config: None,
                owned: None,
                splash: SplashView {
                    surface: "startup",
                    window_generation: 0,
                    recovery_attempt: 0,
                    variant: "start",
                    progress: None,
                    phase: "starting".into(),
                    message: "正在启动 Hub…".into(),
                    detail: String::new(),
                    log_tail: String::new(),
                    log_path,
                    can_recover: false,
                    recovery_detail: String::new(),
                    console_url: None,
                },
                counts: SessionCounts::default(),
                pending_session: PendingConsoleSession::new(),
                reported_restart: None,
            }),
            ops: tokio::sync::Mutex::new(()),
            generation,
            cancel_start: AtomicBool::new(false),
            close_hint_shown: AtomicBool::new(false),
            splash_url: Mutex::new(None),
            surface: Mutex::new(SurfaceState::default()),
            effective_preferences: std::sync::OnceLock::new(),
            log_dir,
        })
    }

    fn st(&self) -> MutexGuard<'_, ShellState> {
        self.state.lock().unwrap_or_else(|e| e.into_inner())
    }

    pub fn log(&self, line: &str) {
        hub_log::desktop_log(&self.log_dir, line);
    }

    pub fn log_dir(&self) -> &Path {
        &self.log_dir
    }

    pub(crate) fn poll_desktop_app(&self) -> Result<(), String> {
        let mut state = self.st();
        if state.mode == HubMode::Owned {
            if let Some(bridge) = state.owned.as_mut().and_then(|owned| owned.app_bridge.as_mut()) {
                bridge.poll(&self.log_dir)?;
            }
        }
        Ok(())
    }

    pub fn subscribe_generation(&self) -> tokio::sync::watch::Receiver<u64> {
        self.generation.subscribe()
    }

    fn bump_generation(&self) {
        self.generation.send_modify(|g| *g += 1);
    }

    pub fn mode(&self) -> HubMode {
        self.st().mode
    }

    pub fn tray_state(&self) -> (HubMode, SessionCounts) {
        let state = self.st();
        (state.mode, state.counts)
    }

    fn surface(&self) -> MutexGuard<'_, SurfaceState> {
        self.surface.lock().unwrap_or_else(|error| error.into_inner())
    }

    pub fn begin_surface(&self, generation: u64, recovery: bool, reveal: bool) -> u64 {
        self.replace_surface(generation, recovery, reveal, None)
    }

    pub fn begin_renderer_reload(&self, generation: u64, reveal: bool, current: Option<Url>) -> u64 {
        let console_url = self.ready_config()
            .and_then(|config| Url::parse(&config.console_url(None)).ok())
            .and_then(|console| current.filter(|url| url.origin() == console.origin()));
        self.replace_surface(generation, true, reveal, console_url)
    }

    fn replace_surface(
        &self,
        generation: u64,
        recovery: bool,
        reveal: bool,
        console_url: Option<Url>,
    ) -> u64 {
        let mut surface = self.surface();
        let attempt = surface.attempt + if recovery { 1 } else { 0 };
        let recovery_console_url = console_url.or_else(|| {
            if recovery && !surface.handed_off {
                surface.recovery_console_url.take()
            } else {
                None
            }
        });
        *surface = SurfaceState {
            generation, attempt, recovery, reveal, recovery_console_url, ..SurfaceState::default()
        };
        attempt
    }

    pub fn arm_startup_reveal_watchdog(&self, app: &AppHandle, generation: u64) {
        {
            let surface = self.surface();
            if surface.generation != generation || surface.recovery {
                return;
            }
        }
        let handle = app.clone();
        tauri::async_runtime::spawn(async move {
            tokio::time::sleep(STARTUP_REVEAL_TIMEOUT).await;
            let app = handle.clone();
            let _ = handle.run_on_main_thread(move || {
                if !webview_recovery::generation_is_current(generation) {
                    return;
                }
                let shell = app.state::<Arc<HubShell>>();
                let reveal = shell.surface().expire_startup_reveal(generation);
                if reveal {
                    if let Some(window) = app.get_webview_window(webview_recovery::MAIN_LABEL) {
                        show_main_window(&window);
                    }
                }
                shell.reconcile_console_if_ready(&app);
            });
        });
    }

    pub fn hide_surface(&self) {
        self.surface().reveal = false;
    }

    pub fn splash_navigation_started(&self) {
        let mut surface = self.surface();
        if surface.handed_off {
            surface.recovery = false;
            surface.failed = false;
            surface.painted = None;
            surface.handed_off = false;
            surface.recovery_console_url = None;
        }
    }

    pub fn splash_view(&self) -> SplashView {
        let mut view = self.st().splash.clone();
        let surface = self.surface();
        view.window_generation = surface.generation;
        view.recovery_attempt = surface.attempt;
        if surface.recovery {
            view.surface = "webview_recovery";
            view.variant = "webview";
            view.phase = if surface.failed { "error" } else { "starting" }.into();
            view.message = if surface.failed {
                "控制台窗口恢复失败，Hub 与会话不受影响"
            } else {
                "正在恢复控制台窗口…"
            }.into();
            view.detail = "Hub 与会话不受影响".into();
            view.recovery_detail.clear();
            view.progress = None;
            view.console_url = None;
        }
        view
    }

    pub fn is_local_splash(&self, window: &tauri::WebviewWindow) -> bool {
        window.label() == webview_recovery::MAIN_LABEL
            && window.url().ok().is_some_and(|url| {
                is_splash_url(&url)
                    && self.splash_destination().is_some_and(|bundled| {
                        bundled.scheme() == url.scheme() && bundled.host_str() == url.host_str()
                    })
            })
    }

    pub fn surface_ready(
        &self,
        window: &tauri::WebviewWindow,
        generation: u64,
        attempt: u64,
    ) -> Result<(), &'static str> {
        let url = window.url().map_err(|_| "invalid_splash_origin")?;
        if !self.is_local_splash(window) || !webview_recovery::generation_is_current(generation) {
            return Err("invalid_splash_origin");
        }
        let reveal = {
            let mut surface = self.surface();
            if !surface.accepts(window.label(), &url, generation, attempt) {
                return Err("stale_splash_surface");
            }
            let first = surface.painted.is_none();
            surface.painted.get_or_insert_with(Instant::now);
            first && std::mem::take(&mut surface.reveal)
        };
        if reveal {
            show_main_window(window);
            webview_recovery::resync_surface(window.app_handle(), window);
        }
        self.reconcile_console_if_ready(window.app_handle());
        Ok(())
    }

    pub fn fail_recovery_surface(&self, generation: u64, attempt: u64) -> Option<bool> {
        let mut surface = self.surface();
        if surface.generation != generation || surface.attempt != attempt
            || !surface.recovery || surface.handed_off || surface.painted.is_some()
        {
            return None;
        }
        surface.failed = true;
        Some(surface.reveal)
    }

    pub fn splash_destination(&self) -> Option<Url> {
        self.splash_url.lock().unwrap_or_else(|error| error.into_inner()).clone()
    }

    pub fn set_splash_url(&self, url: Url) {
        // A fresh WebView can still report about:blank during setup. Never save it as
        // the splash destination, or progress updates will navigate away from the UI.
        if !is_splash_url(&url) {
            return;
        }
        *self.splash_url.lock().unwrap_or_else(|e| e.into_inner()) = Some(url);
    }

    /// True only the first time the window is closed to the tray.
    pub fn first_close_hint(&self) -> bool {
        !self.close_hint_shown.swap(true, Ordering::SeqCst)
    }

    pub fn ready_target(&self) -> Option<ReadyTarget> {
        let st = self.st();
        match (st.mode, &st.config) {
            (HubMode::Owned | HubMode::External, Some(cfg)) => Some(ReadyTarget {
                generation: *self.generation.borrow(),
                api: HubApi::new(cfg.port),
            }),
            _ => None,
        }
    }

    fn ready_config(&self) -> Option<HubConfig> {
        let st = self.st();
        match st.mode {
            HubMode::Owned | HubMode::External => st.config.clone(),
            _ => None,
        }
    }

    /// Reveal the main window or defer the session to the active surface handoff.
    pub fn open_console(&self, app: &AppHandle, session_id: Option<&str>) {
        self.st().pending_session.request(session_id);
        if !reveal_main_window(app) {
            return;
        }
        let Some(window) = app.get_webview_window(webview_recovery::MAIN_LABEL) else {
            return;
        };
        if self.is_local_splash(&window) {
            self.reconcile_console_if_ready(app);
        } else {
            self.deliver_pending_session(&window);
        }
    }

    pub fn deliver_pending_session(&self, window: &tauri::WebviewWindow) {
        if !self.surface().handed_off {
            return;
        }
        let Some(cfg) = self.ready_config() else {
            return;
        };
        let Ok(origin) = Url::parse(&cfg.console_url(None)) else {
            return;
        };
        if !window.url().is_ok_and(|current| current.origin() == origin.origin()) {
            return;
        }
        let Some(session) = self.st().pending_session.take() else {
            return;
        };
        let target = cfg.console_url(Some(&session));
        let sid = serde_json::to_string(&session).expect("serialize session ID");
        let url = serde_json::to_string(&target).expect("serialize console URL");
        let script = format!(
            "if (typeof window.openHubSession === 'function') {{ window.openHubSession({sid}); }} else {{ location.href = {url}; }}"
        );
        if window.eval(&script).is_err() {
            self.restore_pending_session(Some(&session));
        }
    }

    fn restore_pending_session(&self, session: Option<&str>) {
        let mut state = self.st();
        if state.pending_session.peek().is_none() {
            state.pending_session.request(session);
        }
    }

    /// Resolve a console target in the handoff tests.
    #[cfg(test)]
    pub fn take_console_target(&self) -> Option<Url> {
        let cfg = self.ready_config()?;
        let session = self.st().pending_session.take();
        Url::parse(&cfg.console_url(session.as_deref())).ok()
    }

    /// Tray 重建控制台窗口 / the 1-click escape hatch for a blank window: throw the WebView2 host
    /// away, build a fresh `"main"` window pointed at the current state, and reveal it.
    ///
    /// The hub backend, its sessions and the owned process are never touched — a running subagent
    /// keeps running while the window heals.
    pub fn rebuild_console_window(&self, app: &AppHandle, reason: &str) {
        self.log(&format!("rebuild console window requested ({reason})"));
        // Informational: the worker consumes the request once the new window exists, so a session
        // asked for in the meantime replaces this one.
        if let Some(session) = self.st().pending_session.peek() {
            self.log(&format!(
                "rebuild console window: the new window will open session {session} unless a newer one arrives"
            ));
        }
        let scheduled = webview_recovery::rebuild_main_window(app, true, Trigger::Manual, reason);
        if !scheduled {
            self.log("rebuild console window: another rebuild is already in flight");
        }
    }

    /// Page-load callbacks and the IPC acknowledgement share this paint-gated handoff.
    pub fn reconcile_console_if_ready(&self, app: &AppHandle) {
        let Some(window) = app.get_webview_window(webview_recovery::MAIN_LABEL) else {
            return;
        };
        if !self.is_local_splash(&window) {
            return;
        }
        let cfg = self.ready_config();
        let (generation, attempt, recovery_url) = {
            let mut surface = self.surface();
            if surface.handed_off || surface.failed
                || !webview_recovery::generation_is_current(surface.generation)
                || !(surface.startup_reveal_expired || surface.painted.is_some_and(|painted| {
                    !surface.recovery || painted.elapsed() >= Duration::from_millis(150)
                }))
            {
                return;
            }
            if cfg.is_none() {
                // The WebView recovered while the Hub is still starting or showing its own error.
                surface.recovery = false;
                return;
            }
            surface.handed_off = true;
            (surface.generation, surface.attempt, surface.recovery_console_url.clone())
        };
        let cfg = cfg.expect("a Hub is ready at handoff");
        let session = self.st().pending_session.take();
        let result = console_handoff_target(&cfg, session.as_deref(), recovery_url)
            .ok_or_else(|| "invalid console URL".to_string())
            .and_then(|url| window.navigate(url).map_err(|error| error.to_string()));
        if let Err(error) = result {
            let mut surface = self.surface();
            if (surface.generation, surface.attempt) == (generation, attempt) {
                surface.handed_off = false;
                surface.failed = surface.recovery;
            }
            drop(surface);
            self.restore_pending_session(session.as_deref());
            self.log(&format!("console handoff failed: {error}"));
        }
    }

    fn navigate_splash(&self, app: &AppHandle) {
        let Some(splash) = self.splash_destination() else {
            return;
        };
        if let Some(window) = app.get_webview_window(webview_recovery::MAIN_LABEL) {
            if !self.is_local_splash(&window) {
                let _ = window.navigate(splash);
            }
        }
    }

    fn set_starting(&self, app: &AppHandle, message: &str, detail: &str) {
        self.set_starting_state(message, detail);
        self.navigate_splash(app);
        tray_menu::refresh(app);
    }

    /// 优雅重启 / 重启并升级: the splash keeps its "starting" phase (the page knows how to render a
    /// spinner) while the message, the tray tooltip and the tray menu say restart.
    pub(crate) fn set_restarting(&self, app: &AppHandle, message: &str, detail: &str) {
        self.set_phase_state(HubMode::Restarting, "starting", message, detail);
        self.navigate_splash(app);
        tray_menu::refresh(app);
    }

    fn set_phase_state(&self, mode: HubMode, phase: &str, message: &str, detail: &str) {
        let mut st = self.st();
        st.mode = mode;
        st.splash.phase = phase.into();
        st.splash.variant = match mode {
            HubMode::Restarting if message.contains("升级") => "upgrade",
            HubMode::Restarting => "restart",
            _ => "start",
        };
        st.splash.progress = None;
        st.splash.message = message.into();
        st.splash.detail = detail.into();
        st.splash.log_tail.clear();
        st.splash.can_recover = false;
        st.splash.recovery_detail.clear();
        st.splash.console_url = None;
    }

    fn set_starting_state(&self, message: &str, detail: &str) {
        self.set_phase_state(HubMode::Starting, "starting", message, detail);
    }

    /// The hub answers: switch the mode and the splash view in one step, so the splash page can
    /// send the window to the console itself even when the shell's own navigation is not applied.
    fn mark_ready_state(&self, mode: HubMode, cfg: &HubConfig) {
        let mut st = self.st();
        st.mode = mode;
        st.splash.phase = "ready".into();
        st.splash.message = "Hub 已就绪，正在打开总控台…".into();
        st.splash.detail = format!("127.0.0.1:{} · {}", cfg.port, cfg.repo_dir.display());
        st.splash.log_tail.clear();
        st.splash.can_recover = false;
        st.splash.recovery_detail.clear();
        st.splash.console_url = Some(cfg.console_url(None));
    }

    fn fail(&self, app: &AppHandle, message: &str, with_log: bool) {
        self.log(&format!("error view: {message}"));
        let tail = if with_log {
            hub_log::tail_lines(
                &hub_log::hub_log_path(&self.log_dir),
                hub_log::ERROR_TAIL_LINES,
            )
        } else {
            String::new()
        };
        self.set_failed_state(message, tail);
        self.bump_generation();
        self.navigate_splash(app);
        reveal_main_window(app);
        tray_menu::refresh(app);
    }

    fn set_failed_state(&self, message: &str, tail: String) {
        let mut st = self.st();
        st.mode = HubMode::Failed;
        st.counts = SessionCounts::default();
        st.splash.phase = "error".into();
        st.splash.message = message.into();
        st.splash.detail.clear();
        st.splash.log_tail = tail;
        st.splash.console_url = None;
        #[cfg(feature = "portable")]
        {
            st.splash.can_recover = message.contains("占用") || message.contains("残留 Hub");
            st.splash.recovery_detail = if st.splash.can_recover {
                "仅会结束已验证属于本便携版的残留 Hub；无法验证归属的进程不会被结束".into()
            } else {
                String::new()
            };
        }
    }

    fn owned_exit(&self) -> Option<String> {
        self.st().owned.as_mut()?.exit_text()
    }

    pub async fn start(self: &Arc<Self>, app: &AppHandle) {
        let _guard = self.ops.lock().await;
        self.start_locked(app).await;
    }

    /// The 重试 button: start again from the error view.
    pub fn retry(self: &Arc<Self>, app: &AppHandle) {
        if self.mode() != HubMode::Failed {
            return;
        }
        self.log("retry requested");
        let shell = self.clone();
        let app = app.clone();
        tauri::async_runtime::spawn(async move { shell.start(&app).await });
    }

    #[cfg(feature = "portable")]
    pub fn recover_stale(self: &Arc<Self>, app: &AppHandle) {
        if self.mode() != HubMode::Failed {
            return;
        }
        let shell = self.clone();
        let app = app.clone();
        tauri::async_runtime::spawn(async move {
            let _guard = shell.ops.lock().await;
            shell.set_starting(
                &app,
                "正在清理已验证的残留 Hub…",
                "不会结束无法验证归属的进程",
            );
            match crate::portable_runtime::recover_stale().await {
                Ok(report) => {
                    shell.log(&format!(
                        "stale hub recovery: live_peer={:?}, stopped={:?}",
                        report.live_peer, report.stopped
                    ));
                    if report.live_peer.is_some() {
                        shell.fail(&app, "另一个便携版实例仍在运行，请先关闭它", false);
                        return;
                    }
                    let payload = crate::hub_config::portable_root()
                        .join("resources")
                        .join(crate::portable_runtime::PAYLOAD_ID);
                    let holders = crate::portable_runtime::payload_holders(&payload);
                    match crate::portable_runtime::stop_holders(&holders).await {
                        Ok(_) => shell.start_locked(&app).await,
                        Err(error) => shell.fail(&app, &error.to_string(), false),
                    }
                }
                Err(error) => shell.fail(&app, &error.to_string(), false),
            }
        });
    }

    #[cfg(not(feature = "portable"))]
    pub fn recover_stale(self: &Arc<Self>, _app: &AppHandle) {}

    pub(crate) async fn start_locked(self: &Arc<Self>, app: &AppHandle) {
        #[cfg(feature = "portable")]
        if let Some(updater) = crate::update_controller::controller(app) {
            if let Err(error) = updater.allow_hub_start() {
                return self.fail(app, &error, false);
            }
        }
        self.cancel_start.store(false, Ordering::SeqCst);
        // An owned hub can still be running here (the error view for a hub that stopped listening
        // keeps it, and its sessions, until 重试). Stop it first: a second hub would take the free
        // port and share its database.
        if self.st().owned.is_some() {
            self.stop_owned_locked(app).await;
        }
        self.set_starting(app, "正在启动 Hub…", "");
        #[cfg(not(feature = "portable"))]
        let config_result = hub_config::load();
        #[cfg(feature = "portable")]
        let config_result = crate::portable_runtime::prepare_detailed(
            |message, detail| self.set_starting(app, message, detail),
            &self.cancel_start,
        )
        .await;
        let cfg = match config_result {
            Ok(cfg) => cfg,
            Err(e) => return self.fail(app, &e.to_string(), false),
        };
        self.st().config = Some(cfg.clone());
        if let Err(e) = hub_config::validate(&cfg) {
            return self.fail(app, &e, false);
        }
        self.set_starting(
            app,
            "正在启动 Hub…",
            &format!("127.0.0.1:{} · {}", cfg.port, cfg.repo_dir.display()),
        );
        let api = HubApi::new(cfg.port);
        #[cfg(not(feature = "portable"))]
        match owned_hub::probe_port(&api, cfg.port).await {
            PortProbe::ExternalHub(info) => return self.attach_external(app, &cfg, &info).await,
            PortProbe::Busy { pid, name } => {
                let name = name.map(|n| format!("（{n}）")).unwrap_or_default();
                return self.fail(
                    app,
                    &format!(
                        "端口 {} 已被另一个程序占用：PID {pid}{name}，它不是 MCP Agent Hub。请关闭它，或用 AGENT_HUB_PORT / config.json 换一个端口。",
                        cfg.port
                    ),
                    false,
                );
            }
            PortProbe::Free => {}
        }
        let log = |line: &str| self.log(line);
        let saved = UpdatePreferences::from(&hub_config::load_file().unwrap_or_default().updater);
        let effective = *self.effective_preferences.get_or_init(|| {
            #[cfg(feature = "portable")]
            if let Some(updater) = crate::update_controller::controller(app) {
                return updater.effective_preferences();
            }
            saved
        });
        let bridge = match DesktopAppBridge::create(effective, saved) {
            Ok(bridge) => Some(bridge),
            Err(error) => {
                self.log(&format!("desktop app bridge unavailable: {error}"));
                None
            }
        };
        match OwnedHub::launch_with_bridge(&cfg, &self.log_dir, &log, bridge) {
            Ok(owned) => self.st().owned = Some(owned),
            Err(e) => return self.fail(app, &format!("无法启动 Hub：{e}"), true),
        }
        match owned_hub::wait_ready(&api, &self.cancel_start, || self.owned_exit()).await {
            Ok(info) => {
                if !self
                    .st()
                    .owned
                    .as_ref()
                    .is_some_and(|owned| owned.owns_server(info.pid))
                {
                    if let Some(owned) = self.st().owned.take() {
                        owned.terminate();
                    }
                    return self.fail(
                        app,
                        "启动期间端口被其他 Hub 占用，请重试。",
                        false,
                    );
                }
                #[cfg(feature = "portable")]
                if let Some(updater) = crate::update_controller::controller(app) {
                    if let Err(error) = updater.trial_ready(&info) {
                        if let Some(owned) = self.st().owned.take() {
                            owned.terminate();
                        }
                        return self.fail(app, &error, false);
                    }
                }
                self.mark_ready_state(HubMode::Owned, &cfg);
                self.bump_generation();
                self.log(&format!(
                    "hub ready on port {} (hub pid {}, repo {}, started {})",
                    cfg.port, info.pid, info.repo, info.started_at
                ));
                self.reconcile_console_if_ready(app);
                tray_menu::refresh(app);
            }
            Err(ReadyError::Cancelled) => self.log("start cancelled by a stop"),
            Err(ReadyError::Failed(msg)) => {
                if let Some(owned) = self.st().owned.take() {
                    owned.terminate();
                }
                self.fail(app, &msg, true);
            }
        }
    }

    #[cfg(not(feature = "portable"))]
    async fn attach_external(&self, app: &AppHandle, cfg: &HubConfig, info: &HubInfo) {
        self.mark_ready_state(HubMode::External, cfg);
        self.bump_generation();
        self.log(&format!(
            "attached to an external hub on port {} (pid {}, repo {}, started {}, shutdown_enabled {})",
            cfg.port, info.pid, info.repo, info.started_at, info.shutdown_enabled
        ));
        self.reconcile_console_if_ready(app);
        tray_menu::refresh(app);
    }

    /// Graceful stop of an owned hub (owned_hub::OwnedHub::stop_gracefully): shutdown request with
    /// the token, up to 10 s for the process to exit, then terminate the job.
    async fn stop_owned_locked(&self, app: &AppHandle) {
        let Some(owned) = self.st().owned.take() else {
            return;
        };
        {
            let mut st = self.st();
            st.mode = HubMode::Stopping;
            st.counts = SessionCounts::default();
        }
        // Ends the notifier's long-poll, so the hub has no open request holding up its shutdown.
        self.bump_generation();
        tray_menu::refresh(app);
        let log = |line: &str| self.log(line);
        let report = owned.stop_gracefully(&log).await;
        self.log(&format!(
            "stop finished: graceful={}, exit={}",
            report.graceful,
            report.exit.as_deref().unwrap_or("terminated by the job")
        ));
    }

    async fn live_session_count(&self) -> usize {
        let Some(target) = self.ready_target() else {
            return 0;
        };
        match target.api.sessions().await {
            Ok(list) => count_sessions(&list).live,
            Err(_) => 0,
        }
    }

    /// Tray 退出: confirm if sessions are live, stop an owned hub gracefully, then exit. An external
    /// hub is left running.
    pub async fn quit(self: &Arc<Self>, app: &AppHandle) {
        if self.mode() != HubMode::External {
            let n = self.live_session_count().await;
            if n > 0
                && !confirm(
                    app,
                    "退出 MCP Agent Hub",
                    &format!("有 {n} 个会话正在运行。退出会停止 Hub 和这些会话。确定退出？"),
                    "退出",
                )
                .await
            {
                self.log(&format!("quit cancelled ({n} live sessions)"));
                return;
            }
        }
        self.cancel_start.store(true, Ordering::SeqCst);
        let _guard = self.ops.lock().await;
        self.log("quit");
        self.stop_owned_locked(app).await;
        app.exit(0);
    }

    /// Tray 优雅重启 Hub（保留会话）: write `restart_plan.json`, ask the hub to stop with
    /// `/api/hub/graceful-restart` (it archives the live sessions and plans to resume them), start a
    /// new hub, then wait until it reports how many sessions it resumed.
    pub async fn restart(self: &Arc<Self>, app: &AppHandle) {
        if !matches!(self.mode(), HubMode::Owned | HubMode::Failed) {
            return;
        }
        let n = self.live_session_count().await;
        if n > 0
            && !confirm(
                app,
                "优雅重启 Hub",
                &format!(
                    "当前有 {n} 个活跃会话。优雅重启会重启 Hub 并自动恢复这些会话，是否继续？"
                ),
                "优雅重启",
            )
            .await
        {
            self.log(&format!("restart cancelled ({n} live sessions)"));
            return;
        }
        let _guard = self.ops.lock().await;
        // The confirmation dialog may have run while a start was finishing.
        if !matches!(self.mode(), HubMode::Owned | HubMode::Failed) {
            return;
        }
        if self.mode() == HubMode::Failed && self.st().owned.is_none() {
            self.start_locked(app).await;
            return;
        }
        let restart_id = new_restart_id();
        let request = RestartRequest::new("hub", Some(&restart_id));
        if let Err(error) = self.restart_hub_locked(app, &request, |_| {}).await {
            show_restart_error(app, "优雅重启已中止", &error.to_string());
        }
    }

    pub(crate) async fn restart_hub_locked(
        self: &Arc<Self>,
        app: &AppHandle,
        request: &RestartRequest<'_>,
        accepted: impl FnOnce(usize),
    ) -> Result<bool, RestartError> {
        let restart_id = request.restart_id.expect("shell restart ID");
        self.log("graceful restart requested");
        self.set_restarting(app, "正在优雅重启并恢复会话…", "");
        let port = self.write_restart_plan(restart_id, "hub");
        if let Err(error) = self.stop_owned_for_restart(request, accepted).await {
            update_helper::remove_restart_plan(&update_helper::restart_plan_path());
            self.abort_planned_stop(Some(app), &error.to_string());
            return Err(error);
        }
        self.start_locked(app).await;
        let completed =
            self.mode() == HubMode::Owned && self.settle_restart(app, restart_id, port).await;
        update_helper::remove_restart_plan(&update_helper::restart_plan_path());
        tray_menu::refresh(app);
        Ok(completed)
    }

    #[cfg(feature = "portable")]
    pub(crate) fn update_hub(&self) -> Option<crate::update_controller::UpdateHub> {
        let st = self.st();
        if st.mode != HubMode::Owned {
            return None;
        }
        let owned = st.owned.as_ref()?;
        let (port, token) = owned.restart_endpoint();
        Some(crate::update_controller::UpdateHub {
            bridge_id: owned.bridge_id.clone(),
            port,
            token,
            process: owned.hub_identity()?,
        })
    }

    /// `restart_plan.json` for an in-place restart. Returns the port the new hub will listen on.
    fn write_restart_plan(&self, restart_id: &str, mode: &str) -> u16 {
        let (port, hub) = {
            let st = self.st();
            (
                st.config.as_ref().map(|c| c.port).unwrap_or(0),
                st.owned.as_ref().and_then(|owned| owned.hub_identity()),
            )
        };
        let app_pid = std::process::id();
        let now = update_helper::now_secs();
        let plan = RestartPlan {
            version: update_helper::PLAN_VERSION,
            restart_id: restart_id.to_string(),
            mode: mode.to_string(),
            requested_at: now,
            expires_at: now + update_helper::RESTART_PLAN_TTL_SECS,
            port,
            app_pid,
            app_creation_time: windows_process::creation_time(app_pid).unwrap_or(0),
            hub_pid: hub.map(|identity| identity.pid).unwrap_or(0),
            hub_creation_time: hub.map(|identity| identity.creation_time).unwrap_or(0),
            data_dir: self.data_dir_for_plan(),
            target_exe: None,
            old_exe_sha256: None,
            new_exe: None,
            new_exe_sha256: None,
            staged_exe: None,
            backup_exe: None,
        };
        let path = update_helper::restart_plan_path();
        match update_helper::write_restart_plan(&path, &plan) {
            Ok(()) => self.log(&format!(
                "restart plan written: {} (mode {mode}, restart_id {restart_id}, port {port})",
                path.display()
            )),
            Err(error) => self.log(&format!("restart plan write failed: {error}")),
        }
        port
    }

    fn data_dir_for_plan(&self) -> Option<PathBuf> {
        #[cfg(feature = "portable")]
        {
            Some(hub_config::portable_root().join("data"))
        }
        #[cfg(not(feature = "portable"))]
        {
            None
        }
    }

    /// Stop an owned hub as part of a planned restart: the same wait / terminate / port release as
    /// 退出, but the request goes to the graceful-restart endpoint so sessions are archived first.
    ///
    /// **Fail-closed**: when the hub does not confirm the graceful restart, this puts the untouched
    /// hub back into the shell state (mode `Owned`, so this app keeps supervising it) and returns
    /// the reason. The caller must then abort the restart / upgrade and leave the live hub alone.
    pub(crate) async fn stop_owned_for_restart(
        &self,
        request: &RestartRequest<'_>,
        accepted: impl FnOnce(usize),
    ) -> Result<(), RestartError> {
        let owned = {
            let mut st = self.st();
            let Some(owned) = st.owned.take() else {
                return Err(RestartError::Refused("当前没有应用托管的 Hub".into()));
            };
            st.mode = HubMode::Restarting;
            st.counts = SessionCounts::default();
            owned
        };
        self.bump_generation();
        let log = |line: &str| self.log(line);
        match owned
            .stop_for_graceful_restart(request, accepted, &log)
            .await
        {
            Ok(report) => {
                self.log(&format!(
                    "planned stop finished: graceful={}, restart_endpoint={}, exit={}",
                    report.graceful,
                    report.graceful_restart_supported,
                    report.exit.as_deref().unwrap_or("terminated by the job")
                ));
                Ok(())
            }
            Err((owned, error)) => {
                self.st().owned = Some(owned);
                Err(error)
            }
        }
    }

    pub(crate) fn abort_planned_stop(&self, app: Option<&AppHandle>, reason: &str) {
        self.log(&format!("planned stop aborted: {reason}"));
        self.bump_generation();
        let config = { self.st().config.clone() };
        if let Some(cfg) = config {
            self.mark_ready_state(HubMode::Owned, &cfg);
            if let Some(app) = app {
                self.reconcile_console_if_ready(app);
            }
        } else {
            self.set_starting_state("正在启动 Hub…", "");
        }
        if let Some(app) = app {
            tray_menu::refresh(app);
        }
    }

    /// Finish an in-place restart with the result from the new owned Hub.
    pub(crate) async fn settle_restart(&self, app: &AppHandle, restart_id: &str, port: u16) -> bool {
        let Some(target) = self.restart_target(port) else {
            return false;
        };
        let api = HubApi::new(port);
        let deadline = Instant::now() + RESTART_STATUS_TIMEOUT;
        let result = loop {
            if self.restart_target(port) != Some(target) {
                return false;
            }
            let status = api.restart_status(Duration::from_secs(2)).await;
            if self.restart_target(port) != Some(target) {
                return false;
            }
            if let Ok(status) = status {
                if let Some(result) = matching_restart_result(&status, restart_id) {
                    self.log(&format!(
                        "restart phase {}: {} target, {} restored, {} failed, {} skipped",
                        status.phase, result.target_count, result.restored_count,
                        result.failed_count, result.skipped_count
                    ));
                    break Some((status.phase == "ready", restart_result_message(Some(result))));
                }
            }
            if Instant::now() >= deadline {
                break None;
            }
            tokio::time::sleep(Duration::from_secs(1)).await;
        };
        if result.is_none() {
            let confirmed = api.info(Duration::from_secs(2)).await.is_ok_and(|info| {
                info.is_agent_hub() && info.pid == target.listener.pid && info.port == port
            });
            if !confirmed || self.restart_target(port) != Some(target) {
                return false;
            }
            self.log("restart phase unknown");
        }
        let (ready, message) = result.unwrap_or_else(|| (false, restart_result_message(None)));
        let key = (target.generation, restart_id.to_owned());
        let mut state = self.st();
        if state.mode != HubMode::Owned || *self.generation.borrow() != target.generation {
            return false;
        }
        if state.reported_restart.as_ref() != Some(&key) {
            state.reported_restart = Some(key);
            drop(state);
            desktop_toast::show_counts_if_away(app, &message);
        }
        ready
    }

    fn restart_target(&self, port: u16) -> Option<RestartTarget> {
        let state = self.st();
        if state.mode != HubMode::Owned || state.config.as_ref()?.port != port || port == 0 {
            return None;
        }
        let owned = state.owned.as_ref()?;
        let pid = windows_process::listening_pid(port)?;
        if !owned.owns_server(pid) {
            return None;
        }
        Some(RestartTarget {
            generation: *self.generation.borrow(),
            launcher: owned.hub_identity()?,
            listener: windows_process::process_identity(pid)?,
        })
    }

    /// Tray 接管 Hub: stop the external hub (its pid from /api/hub/info and its process tree) and
    /// start one this app owns.
    pub async fn takeover(self: &Arc<Self>, app: &AppHandle) {
        if self.mode() != HubMode::External {
            return;
        }
        let Some(target) = self.ready_target() else {
            return;
        };
        let info = match target.api.info(Duration::from_secs(3)).await {
            Ok(info) if info.is_agent_hub() => info,
            _ => {
                self.log("takeover: the external hub no longer answers; starting an owned hub");
                let _guard = self.ops.lock().await;
                return self.start_locked(app).await;
            }
        };
        let n = self.live_session_count().await;
        if n > 0
            && !confirm(
                app,
                "接管 Hub",
                &format!("外部 Hub 有 {n} 个会话正在运行。接管会停止这个 Hub 和这些会话，再由应用重新启动 Hub。确定接管？"),
                "接管",
            )
            .await
        {
            self.log(&format!("takeover cancelled ({n} live sessions)"));
            return;
        }
        let _guard = self.ops.lock().await;
        self.log(&format!(
            "takeover: stopping external hub pid {} and its process tree",
            info.pid
        ));
        self.set_starting(
            app,
            "正在接管 Hub…",
            &format!("停止外部 Hub（PID {}）", info.pid),
        );
        self.bump_generation();
        match windows_process::kill_process_tree(info.pid) {
            Ok(n) => self.log(&format!("takeover: terminated {n} process(es)")),
            Err(e) => self.log(&format!("takeover: kill failed: {e}")),
        }
        let port = info.port;
        let port = if port == 0 {
            self.st().config.as_ref().map(|c| c.port).unwrap_or(0)
        } else {
            port
        };
        if port != 0 && !owned_hub::wait_port_free(port, PORT_RELEASE_WAIT).await {
            let holder = windows_process::listening_pid(port)
                .map(|p| p.to_string())
                .unwrap_or_default();
            return self.fail(
                app,
                &format!(
                    "外部 Hub（PID {}）已结束，但端口 {port} 仍被 PID {holder} 占用。",
                    info.pid
                ),
                false,
            );
        }
        self.start_locked(app).await;
    }

    /// Every 5 s: session counts for the tray, a crashed owned hub → error view, an owned hub that
    /// runs but no longer listens on its port → error view (its sessions keep running until 重试),
    /// an external hub that stopped answering → error view (重试 then starts an owned one).
    ///
    /// A hub that exited because `restart_plan.json` says so was *not* a crash: `mode="hub"` restarts
    /// it here (the sessions were archived and the new hub resumes them), `mode="replace-exe"` exits
    /// the shell so the detached helper can swap the EXE.
    pub async fn watch(self: Arc<Self>, app: AppHandle) {
        let mut external_misses = 0u32;
        let mut not_listening = 0u32;
        loop {
            tokio::time::sleep(STATUS_INTERVAL).await;
            match self.mode() {
                HubMode::Restarting | HubMode::Stopping => {
                    // A planned stop is in flight: the child is supposed to exit. Whoever started the
                    // restart owns the transition out of this mode; the watch must not react at all.
                    external_misses = 0;
                    not_listening = 0;
                }
                HubMode::Owned => {
                    external_misses = 0;
                    let mut planned = false;
                    if let Ok(_guard) = self.ops.try_lock() {
                        if let Some(code) = self.owned_exit() {
                            not_listening = 0;
                            let plan = update_helper::read_restart_plan(
                                &update_helper::restart_plan_path(),
                            );
                            match classify_owned_exit(
                                plan.as_ref(),
                                std::process::id(),
                                // The plan names a process *instance*: a reused PID is another app.
                                windows_process::process_identity(std::process::id())
                                    .map(|identity| identity.creation_time),
                                update_helper::now_secs(),
                            ) {
                                PlannedExit::Restart => {
                                    let restart_id = plan
                                        .as_ref()
                                        .map(|p| p.restart_id.clone())
                                        .unwrap_or_default();
                                    let port =
                                        self.st().config.as_ref().map(|c| c.port).unwrap_or(0);
                                    self.log(&format!(
                                        "planned restart detected via restart_plan.json (hub exited with {code}); starting a new hub"
                                    ));
                                    self.bump_generation();
                                    if let Some(owned) = self.st().owned.take() {
                                        owned.terminate();
                                    }
                                    #[cfg(feature = "portable")]
                                    let _ = std::fs::remove_file(
                                        hub_config::portable_root().join("launch.json"),
                                    );
                                    self.set_restarting(&app, "正在优雅重启并恢复会话…", "");
                                    self.start_locked(&app).await;
                                    self.settle_restart(&app, &restart_id, port).await;
                                    update_helper::remove_restart_plan(
                                        &update_helper::restart_plan_path(),
                                    );
                                    tray_menu::refresh(&app);
                                    planned = true;
                                }
                                PlannedExit::ExitForUpgrade => {
                                    // Only hand the EXE over when the staged build really exists (or
                                    // the swap already happened). A plan whose staged file is missing
                                    // or whose hash does not match must not make this app exit and
                                    // leave the desktop with no shell and no hub.
                                    let handoff_ready =
                                        plan.as_ref().is_some_and(upgrade_handoff_is_ready);
                                    if !handoff_ready {
                                        self.log("planned EXE upgrade is incomplete: staged build missing or hash mismatch; keeping the shell");
                                        update_helper::remove_restart_plan(
                                            &update_helper::restart_plan_path(),
                                        );
                                        if let Some(owned) = self.st().owned.take() {
                                            owned.terminate();
                                        }
                                        self.fail(
                                            &app,
                                            "升级计划不完整（暂存文件缺失或哈希不一致），已取消升级并保留当前程序。\
                                             点「重试」可重新启动 Hub。",
                                            false,
                                        );
                                        continue;
                                    }
                                    self.log(&format!(
                                        "planned EXE upgrade detected (hub exited with {code}); exiting shell cleanly so the helper can replace it"
                                    ));
                                    if let Some(owned) = self.st().owned.take() {
                                        owned.terminate();
                                    }
                                    #[cfg(feature = "portable")]
                                    let _ = std::fs::remove_file(
                                        hub_config::portable_root().join("launch.json"),
                                    );
                                    planned = true;
                                    app.exit(0);
                                }
                                PlannedExit::UnexpectedFailure => {
                                    if let Some(owned) = self.st().owned.take() {
                                        owned.terminate();
                                    }
                                    self.fail(
                                        &app,
                                        &format!("Hub 进程意外退出了（退出码 {code}）。"),
                                        true,
                                    );
                                    continue;
                                }
                            }
                        }
                        if planned {
                            tray_menu::refresh_tooltip(&app);
                            continue;
                        }
                        // Connections that were already open keep working, so session counts
                        // alone would not notice; the port itself says whether new ones can come in.
                        let port = self.st().config.as_ref().map(|c| c.port).unwrap_or(0);
                        if port != 0 && windows_process::listening_pid(port).is_none() {
                            not_listening += 1;
                        } else {
                            not_listening = 0;
                        }
                        if not_listening >= NOT_LISTENING_BEFORE_ERROR {
                            not_listening = 0;
                            self.fail(
                                &app,
                                &format!(
                                    "Hub 进程仍在运行，但已不再接受新连接（端口 {port} 没有在监听）。\
                                     点「重试」会重启 Hub：运行中的会话会中断，之后可在「归档」里恢复。"
                                ),
                                true,
                            );
                            continue;
                        }
                    }
                }
                HubMode::External => {
                    if let Some(target) = self.ready_target() {
                        if target.api.info(Duration::from_secs(2)).await.is_ok_and(|info| info.is_agent_hub())
                            || *self.generation.borrow() != target.generation
                        {
                            external_misses = 0;
                            continue;
                        }
                        external_misses += 1;
                        if external_misses >= EXTERNAL_MISSES_BEFORE_ERROR {
                            external_misses = 0;
                            if let Ok(_guard) = self.ops.try_lock() {
                                let port = self.st().config.as_ref().map(|c| c.port).unwrap_or(0);
                                self.fail(
                                    &app,
                                    &format!("外部 Hub（端口 {port}）已停止响应。点「重试」由应用启动并托管 Hub。"),
                                    false,
                                );
                                continue;
                            }
                        }
                    }
                }
                _ => external_misses = 0,
            }
            tray_menu::refresh_tooltip(&app);
        }
    }

    pub fn publish_counts(&self, app: &AppHandle, generation: u64, counts: SessionCounts) {
        let mut state = self.st();
        if *self.generation.borrow() != generation
            || !matches!(state.mode, HubMode::Owned | HubMode::External)
            || state.counts == counts
        {
            return;
        }
        state.counts = counts;
        drop(state);
        tray_menu::refresh_counts(app);
    }

    /// The process is exiting by some other path than 退出: end the owned hub now (no wait).
    pub fn terminate_on_exit(&self) {
        if let Some(owned) = self.st().owned.take() {
            self.log("app exit: terminating the owned hub's job");
            owned.terminate();
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn cfg(port: u16) -> HubConfig {
        HubConfig {
            repo_dir: PathBuf::from("C:/repo"),
            python: PathBuf::from("C:/repo/.venv/Scripts/python.exe"),
            port,
        }
    }

    #[test]
    fn abort_planned_stop_with_config_releases_state_lock() {
        let dir = tempfile::tempdir().unwrap();
        let shell = HubShell::new(dir.path().to_path_buf());
        shell.st().config = Some(cfg(4444));
        shell.st().mode = HubMode::Restarting;
        let (send, receive) = std::sync::mpsc::channel();
        let worker = shell.clone();
        std::thread::spawn(move || {
            worker.abort_planned_stop(None, "test refusal");
            send.send(worker.mode()).unwrap();
        });
        assert_eq!(
            receive.recv_timeout(Duration::from_secs(2)).unwrap(),
            HubMode::Owned
        );
    }

    #[test]
    fn splash_surface_validates_label_origin_path_generation_and_attempt() {
        let surface = SurfaceState { generation: 8, attempt: 2, ..SurfaceState::default() };
        for url in ["tauri://localhost/index.html", "http://tauri.localhost/", "https://tauri.localhost/index.html"] {
            assert!(surface.accepts("main", &Url::parse(url).unwrap(), 8, 2), "{url}");
        }
        for url in ["http://127.0.0.1:4444/", "http://tauri.localhost:4444/index.html",
            "tauri://other/index.html", "http://tauri.localhost/other.html",
            "http://tauri.localhost/index.html?other=1", "https://tauri.localhost.example/index.html",
            "https://user@tauri.localhost/index.html"] {
            assert!(!surface.accepts("main", &Url::parse(url).unwrap(), 8, 2), "{url}");
        }
        let url = Url::parse("http://tauri.localhost/index.html").unwrap();
        assert!(!surface.accepts("other", &url, 8, 2));
        assert!(!surface.accepts("main", &url, 7, 2));
        assert!(!surface.accepts("main", &url, 8, 1));
        let consumed = SurfaceState { handed_off: true, ..surface };
        assert!(!consumed.accepts("main", &url, 8, 2));
    }

    #[test]
    fn startup_watchdog_reveals_once_if_paint_is_missing() {
        let mut surface = SurfaceState { generation: 8, reveal: true, ..SurfaceState::default() };
        assert!(!surface.expire_startup_reveal(7));
        assert!(surface.waiting_for_paint());
        assert!(surface.expire_startup_reveal(8));
        assert!(!surface.waiting_for_paint());
        assert!(!surface.expire_startup_reveal(8));

        let mut hidden = SurfaceState { generation: 8, ..SurfaceState::default() };
        assert!(!hidden.expire_startup_reveal(8));
        assert!(!hidden.waiting_for_paint(), "a later tray reveal can proceed");

        let mut painted = SurfaceState {
            generation: 8, painted: Some(Instant::now()), ..SurfaceState::default()
        };
        assert!(!painted.expire_startup_reveal(8));
        assert!(!painted.startup_reveal_expired);

        let mut recovery = SurfaceState {
            generation: 8, recovery: true, reveal: true, ..SurfaceState::default()
        };
        assert!(!recovery.expire_startup_reveal(8));
        assert!(recovery.waiting_for_paint());
    }

    #[test]
    fn renderer_reload_hands_off_to_the_original_console_deep_link() {
        let dir = tempfile::tempdir().unwrap();
        let shell = HubShell::new(dir.path().to_path_buf());
        let config = cfg(4444);
        shell.st().config = Some(config.clone());
        shell.st().mode = HubMode::Owned;
        let original = Url::parse("http://127.0.0.1:4444/?session=a%20b%26c#transcript").unwrap();
        shell.begin_renderer_reload(8, true, Some(original.clone()));
        let saved = shell.surface().recovery_console_url.clone();
        assert_eq!(console_handoff_target(&config, None, saved.clone()), Some(original));
        assert_eq!(
            console_handoff_target(&config, Some("new-session"), saved.clone()).unwrap().query(),
            Some("session=new-session")
        );
        assert_eq!(
            console_handoff_target(&cfg(4445), None, saved).unwrap().as_str(),
            "http://127.0.0.1:4445/"
        );
    }

    #[test]
    fn matching_restart_result_requires_terminal_hub_mode_and_both_ids() {
        let mut status: RestartStatus = serde_json::from_value(serde_json::json!({
            "phase":"ready", "mode":"hub", "restart_id":"original",
            "console_result":{"restart_id":"original","finished_at":"2026-01-01T00:00:00Z",
                "target_count":5,"restored_count":3,"failed_count":1,"skipped_count":1,
                "failed_sessions":[{"session_id":"private-id","code":"private-code"}]}
        })).unwrap();
        assert_eq!(restart_result_message(matching_restart_result(&status, "original")),
            "已恢复 3 / 5 个会话 · 1 个失败 · 1 个跳过");
        assert!(matching_restart_result(&status, "different").is_none());
        status.console_result.as_mut().unwrap().restart_id = "different".into();
        assert!(matching_restart_result(&status, "original").is_none());
        status.console_result.as_mut().unwrap().restart_id = "original".into();
        status.mode = Some("replace-exe".into());
        assert!(matching_restart_result(&status, "original").is_none());
        status.mode = Some("hub".into());
        status.phase = "resuming".into();
        assert!(matching_restart_result(&status, "original").is_none());
        assert_eq!(restart_result_message(None), "会话恢复状态未知");
    }

    #[test]
    fn splash_view_follows_the_hub_state() {
        let shell = HubShell::new(std::env::temp_dir());
        let starting = shell.splash_view();
        assert_eq!(starting.phase, "starting");
        assert_eq!(starting.console_url, None);

        shell.mark_ready_state(HubMode::Owned, &cfg(4444));
        let ready = shell.splash_view();
        assert_eq!(shell.mode(), HubMode::Owned);
        assert_eq!(ready.phase, "ready");
        assert_eq!(ready.console_url.as_deref(), Some("http://127.0.0.1:4444/"));
        assert!(ready.message.contains("总控台"));

        shell.set_starting_state("正在重启 Hub…", "");
        let restarted = shell.splash_view();
        assert_eq!(shell.mode(), HubMode::Starting);
        assert_eq!(restarted.phase, "starting");
        assert_eq!(restarted.console_url, None);

        shell.mark_ready_state(HubMode::External, &cfg(4465));
        assert_eq!(
            shell.splash_view().console_url.as_deref(),
            Some("http://127.0.0.1:4465/")
        );

        shell.set_failed_state("端口 4444 已被另一个程序占用", String::new());
        let failed = shell.splash_view();
        assert_eq!(shell.mode(), HubMode::Failed);
        assert_eq!(failed.phase, "error");
        assert_eq!(failed.console_url, None);
    }

    #[test]
    fn restarting_is_its_own_mode_with_a_restart_message() {
        let shell = HubShell::new(std::env::temp_dir());
        shell.mark_ready_state(HubMode::Owned, &cfg(4444));
        // A restart is not a failure: the mode, the splash message and the console target all change.
        let mut st = shell.st();
        st.mode = HubMode::Restarting;
        st.splash.phase = "starting".into();
        st.splash.message = "正在优雅重启并恢复会话…".into();
        st.splash.console_url = None;
        drop(st);
        assert_eq!(shell.mode(), HubMode::Restarting);
        assert_ne!(shell.mode(), HubMode::Failed);
        assert!(shell.splash_view().message.contains("优雅重启"));
        // No ready target while restarting: the notifier and the console must not talk to a hub
        // that is going away.
        assert!(shell.ready_target().is_none());
    }

    #[test]
    fn pending_session_is_consumed_by_the_window_that_navigates() {
        let mut pending = PendingConsoleSession::new();
        assert!(pending.peek().is_none());
        // "just open the console" never creates a request of its own.
        pending.request(None);
        assert_eq!(pending.take(), None);
        pending.request(Some("session-a"));
        assert_eq!(pending.peek(), Some("session-a"));
        // A rebuilt window navigates: it consumes the session, so a later open_console(None) has
        // nothing stale left to replay.
        assert_eq!(pending.take(), Some("session-a".to_string()));
        assert_eq!(pending.take(), None, "a stale session is never replayed");
        assert!(pending.peek().is_none());
    }

    #[test]
    fn a_session_that_arrives_in_flight_wins_over_the_one_being_rebuilt() {
        let mut pending = PendingConsoleSession::new();
        // A rebuild for session A starts and records its request ...
        pending.request(Some("session-a"));
        // ... and session B arrives while the window is still being rebuilt: the latest wins.
        pending.request(Some("session-b"));
        // The new window resolves its target *after* it exists and consumes B — never A.
        assert_eq!(pending.take(), Some("session-b".to_string()));
        assert_eq!(pending.take(), None);
        // A plain `None` never erases a session that is still waiting for its window.
        pending.request(Some("session-c"));
        pending.request(None);
        assert_eq!(pending.peek(), Some("session-c"));
        assert_eq!(pending.take(), Some("session-c".to_string()));
    }

    #[test]
    fn a_new_window_target_consumes_the_pending_session_exactly_once() {
        let shell = HubShell::new(std::env::temp_dir());
        shell.st().config = Some(cfg(4444));
        shell.mark_ready_state(HubMode::Owned, &cfg(4444));
        shell.st().pending_session.request(Some("session-a"));
        let target = shell.take_console_target().expect("the hub answers");
        assert_eq!(target.as_str(), "http://127.0.0.1:4444/?session=session-a");
        // Consumed: a second window would open the plain console, not session A again.
        let next = shell.take_console_target().expect("the hub still answers");
        assert_eq!(next.as_str(), "http://127.0.0.1:4444/");
        // While the hub does not answer there is no console URL, and the request is left alone.
        shell.set_starting_state("正在启动 Hub…", "");
        shell.st().pending_session.request(Some("session-b"));
        assert_eq!(shell.take_console_target(), None);
        assert_eq!(shell.st().pending_session.peek(), Some("session-b"));
    }

    fn plan(mode: &str, app_pid: u32, expires_at: f64) -> RestartPlan {
        RestartPlan {
            version: update_helper::PLAN_VERSION,
            restart_id: "r".into(),
            mode: mode.into(),
            requested_at: expires_at - 600.0,
            expires_at,
            port: 4444,
            app_pid,
            app_creation_time: 1,
            hub_pid: 2,
            hub_creation_time: 3,
            data_dir: None,
            target_exe: None,
            old_exe_sha256: None,
            new_exe: None,
            new_exe_sha256: None,
            staged_exe: None,
            backup_exe: None,
        }
    }

    #[test]
    fn a_planned_exit_is_told_apart_from_a_crash() {
        let me = std::process::id();
        let now = 1_795_470_500.0;

        // The plan this app wrote for itself: restart the hub, never an error.
        assert_eq!(
            classify_owned_exit(Some(&plan("hub", me, 1_795_470_600.0)), me, Some(1), now),
            PlannedExit::Restart
        );
        // The same for an EXE swap: exit so the helper can take over.
        assert_eq!(
            classify_owned_exit(
                Some(&plan("replace-exe", me, 1_795_471_800.0)),
                me,
                Some(1),
                now
            ),
            PlannedExit::ExitForUpgrade
        );
        // Expired plan, another app instance, no plan, unknown mode: all real failures.
        assert_eq!(
            classify_owned_exit(Some(&plan("hub", me, now - 10.0)), me, Some(1), now),
            PlannedExit::UnexpectedFailure
        );
        assert_eq!(
            classify_owned_exit(
                Some(&plan("hub", me + 1, 1_795_470_600.0)),
                me,
                Some(1),
                now
            ),
            PlannedExit::UnexpectedFailure
        );
        assert_eq!(
            classify_owned_exit(Some(&plan("hub", 0, 1_795_470_600.0)), me, Some(1), now),
            PlannedExit::UnexpectedFailure
        );
        assert_eq!(
            classify_owned_exit(None, me, Some(1), now),
            PlannedExit::UnexpectedFailure
        );
        assert_eq!(
            classify_owned_exit(
                Some(&plan("shutdown", me, 1_795_470_600.0)),
                me,
                Some(1),
                now
            ),
            PlannedExit::UnexpectedFailure
        );
        // A plan with no deadline at all can never justify skipping the error view.
        assert_eq!(
            classify_owned_exit(Some(&plan("hub", me, 0.0)), me, Some(1), now),
            PlannedExit::UnexpectedFailure
        );
    }

    #[test]
    fn a_reused_app_pid_never_turns_a_crash_into_a_planned_exit() {
        let me = std::process::id();
        let now = 1_795_470_500.0;
        let mut reuse = plan("replace-exe", me, now + 100.0);
        reuse.app_creation_time = 7;
        // Same PID, different process instance: the plan belongs to an app that is already gone,
        // so this app's hub exit is a real crash and this app must not exit "for the upgrade".
        assert_eq!(
            classify_owned_exit(Some(&reuse), me, Some(9), now),
            PlannedExit::UnexpectedFailure
        );
        assert_eq!(
            classify_owned_exit(Some(&reuse), me, Some(7), now),
            PlannedExit::ExitForUpgrade
        );
        // A plan that names an instance can never be honoured without our own creation time.
        assert_eq!(
            classify_owned_exit(Some(&reuse), me, None, now),
            PlannedExit::UnexpectedFailure
        );
    }

    #[test]
    fn an_upgrade_hand_off_needs_the_staged_build_it_promises() {
        let temp = tempfile::tempdir().unwrap();
        let target = temp.path().join("app.exe");
        let staged = temp.path().join(".hub-update-x.exe");
        std::fs::write(&target, b"OLD").unwrap();
        std::fs::write(&staged, b"NEW").unwrap();
        let mut handoff = plan("replace-exe", 1, 1_795_471_800.0);
        handoff.target_exe = Some(target.clone());
        handoff.staged_exe = Some(staged.clone());
        handoff.new_exe_sha256 = Some("0".repeat(64));
        assert!(!upgrade_handoff_is_ready(&handoff), "staged hash mismatch");

        handoff.new_exe_sha256 = Some(update_helper::sha256_file(&staged).unwrap());
        assert!(upgrade_handoff_is_ready(&handoff));

        std::fs::remove_file(&staged).unwrap();
        assert!(
            !upgrade_handoff_is_ready(&handoff),
            "the staged build is gone"
        );
        // The helper may have finished the swap already: a target with the new bytes is ready too.
        std::fs::write(&target, b"NEW").unwrap();
        assert!(upgrade_handoff_is_ready(&handoff));

        handoff.new_exe_sha256 = Some("zz".into());
        assert!(
            !upgrade_handoff_is_ready(&handoff),
            "a malformed hash never counts"
        );
    }
}
