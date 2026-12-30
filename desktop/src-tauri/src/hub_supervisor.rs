//! The app owns the hub: start it, wait until it answers, show the splash / error view or the
//! console, stop it gracefully, restart it, relaunch one that asked for a supervised restart, and
//! watch for one that died. A hub this app did not start is never talked to and never ended.

use std::collections::VecDeque;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex, MutexGuard};
use std::time::{Duration, Instant};

use serde::Serialize;
use tauri::{AppHandle, Manager, Url};
use tauri_plugin_dialog::{DialogExt, MessageDialogButtons, MessageDialogKind};

use crate::console_desktop_api::Access;
use crate::desktop_app_bridge::{DesktopApp, HubPaths};
use crate::console_access;
use crate::hub_api::{HubApi, RestartError};
use crate::hub_config::{self, HubConfig};
use crate::hub_log;
use crate::hub_wire::{self, Counts};
use crate::owned_hub::{
    self, OwnedHub, ReadyError, RestartRequest, StopReport, RESTART_EXIT_CODE,
};
#[cfg(feature = "portable")]
use crate::owned_hub::{Claim, HubRequest};
use crate::tray_menu;
use crate::webview_recovery::{self, PendingRecovery, Trigger};

/// How soon an exited hub is noticed; everything else is checked every `STATUS_TICKS` of these.
const EXIT_INTERVAL: Duration = Duration::from_secs(1);
const STATUS_TICKS: u32 = 5;
const STARTUP_REVEAL_TIMEOUT: Duration = Duration::from_secs(3);
/// Checks in a row an owned hub may run without listening on its port before the error view.
const NOT_LISTENING_BEFORE_ERROR: u32 = 3;
/// Requests of the hub that nobody has looked at yet.
#[cfg(feature = "portable")]
const REQUEST_QUEUE: usize = 8;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum HubMode {
    Starting,
    Owned,
    Failed,
    Stopping,
    /// 优雅重启 / 重启并升级: a planned stop is in flight and the hub is expected to go away. A child
    /// exit here is never an error, and the splash / tray say so instead of "Hub 未运行".
    Restarting,
}

/// Back-to-back supervised restarts are a crash loop in disguise: a hub that keeps asking for one
/// ends in the error view instead of starting forever.
#[derive(Default)]
struct RestartBudget(VecDeque<Instant>);

impl RestartBudget {
    const WINDOW: Duration = Duration::from_secs(60);
    const LIMIT: usize = 3;

    fn allows(&mut self, now: Instant) -> bool {
        self.0.retain(|at| now.duration_since(*at) < Self::WINDOW);
        let allowed = self.0.len() < Self::LIMIT;
        if allowed {
            self.0.push_back(now);
        }
        allowed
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

fn endpoint_text(config: &HubConfig) -> String {
    format!("127.0.0.1:{} · {}", config.port, config.data_dir.display())
}

struct ShellState {
    mode: HubMode,
    config: Option<HubConfig>,
    owned: Option<OwnedHub>,
    splash: SplashView,
    counts: Counts,
    pending_session: PendingConsoleSession,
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

/// The live sessions of one hub generation, as far as the hub says.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
struct Live {
    generation: u64,
    count: LiveCount,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum LiveCount {
    /// No hub runs, or it runs none.
    None,
    Known(usize),
    /// A hub runs and does not say. It is never taken for an idle one.
    Unknown,
}

impl Live {
    fn needs_consent(self) -> bool {
        self.count != LiveCount::None
    }

    /// Whether the user, who agreed to end `self`, has thereby agreed to end what runs `now`.
    fn covers(self, now: Self) -> bool {
        !now.needs_consent()
            || self.generation == now.generation
                && (self.count == now.count || self.count == LiveCount::Unknown)
    }

    fn text(self) -> String {
        match self.count {
            LiveCount::Known(n) => format!("当前有 {n} 个活跃会话。"),
            _ => "无法确认 Hub 里是否还有活跃会话。".into(),
        }
    }
}

/// What the new hub says about the restart that brought it up.
pub(crate) struct Settled {
    pub kept: usize,
    pub lost: Vec<String>,
}

impl Settled {
    /// `None` unless the receipt says that the restart is complete and what became of each session.
    pub fn read(receipt: &serde_json::Value) -> Option<Self> {
        let (kept, lost) = hub_wire::lost(receipt).filter(|_| receipt["state"] == "restarted")?;
        Some(Self { kept, lost })
    }

    /// What to tell the user when some sessions did not come back.
    pub fn loss(&self) -> Option<String> {
        let Self { kept, lost } = self;
        (!lost.is_empty()).then(|| {
            format!(
                "Hub 已重启，恢复了 {kept} 个会话，以下 {} 个没有恢复：\n{}",
                lost.len(),
                lost.join("\n")
            )
        })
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
    desktop_app: Mutex<DesktopApp>,
    #[cfg(feature = "portable")]
    requests: tokio::sync::mpsc::Sender<HubRequest>,
    #[cfg(feature = "portable")]
    inbox: Mutex<Option<tokio::sync::mpsc::Receiver<HubRequest>>>,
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
    // Never reveal the window below the bottom of its monitor's work area (behind the Win11
    // taskbar, which would hide the sidebar footer's 新建 / 归档 buttons).
    webview_recovery::fit_existing_window_to_work_area(w);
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
        #[cfg(feature = "portable")]
        let (requests, inbox) = tokio::sync::mpsc::channel(REQUEST_QUEUE);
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
                    console_url: None,
                },
                counts: Counts::default(),
                pending_session: PendingConsoleSession::new(),
            }),
            ops: tokio::sync::Mutex::new(()),
            generation,
            cancel_start: AtomicBool::new(false),
            close_hint_shown: AtomicBool::new(false),
            splash_url: Mutex::new(None),
            surface: Mutex::new(SurfaceState::default()),
            desktop_app: Mutex::new(DesktopApp::new(
                crate::update_store::new_update_id().unwrap_or_default(),
                hub_config::saved_update_preferences(),
            )),
            #[cfg(feature = "portable")]
            requests,
            #[cfg(feature = "portable")]
            inbox: Mutex::new(Some(inbox)),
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

    pub fn desktop_app(&self) -> MutexGuard<'_, DesktopApp> {
        self.desktop_app.lock().unwrap_or_else(|e| e.into_inner())
    }

    /// The exact program, profile and data directory of the hub this app supervises, and the origin
    /// it serves on, while it owns that hub. `None` while starting, after a failure or when stopped.
    pub fn hub_paths(&self) -> Option<HubPaths> {
        let st = self.st();
        let cfg = st.config.as_ref().filter(|_| st.mode == HubMode::Owned)?;
        Some(HubPaths {
            hub_exe: cfg.hub_exe.clone(),
            profile: cfg.profile.clone(),
            data_dir: cfg.data_dir.clone(),
            hub_url: cfg.origin(),
        })
    }

    /// The only page `console_desktop_api` answers, and the hub it forwards to.
    pub fn console_access(&self) -> Option<Access> {
        let st = self.st();
        let owned = st.owned.as_ref().filter(|_| st.mode == HubMode::Owned)?;
        Some(Access {
            origin: st.config.as_ref()?.origin(),
            capability: owned.capability().clone(),
            api: owned.api(),
        })
    }

    /// What the hubs of this app ask for. There is one reader.
    #[cfg(feature = "portable")]
    pub fn take_requests(&self) -> Option<tokio::sync::mpsc::Receiver<HubRequest>> {
        self.inbox.lock().unwrap_or_else(|e| e.into_inner()).take()
    }

    /// Tell the running hub about a request. `false` when there is none that takes it now.
    #[cfg(feature = "portable")]
    pub fn report(&self, report: &hub_wire::Report) -> bool {
        self.st().owned.as_ref().is_some_and(|hub| hub.report(report))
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

    pub fn tray_state(&self) -> (HubMode, Counts) {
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
        let owned = st.owned.as_ref().filter(|_| st.mode == HubMode::Owned)?;
        Some(ReadyTarget {
            generation: *self.generation.borrow(),
            api: owned.api(),
        })
    }

    fn ready_config(&self) -> Option<HubConfig> {
        let st = self.st();
        st.config.clone().filter(|_| st.mode == HubMode::Owned)
    }

    /// The main window shows the bundled splash and the console of the hub this app talks to right
    /// now, nothing else. A program that took the port after our hub exited is not that hub.
    pub fn allows_navigation(&self, url: &Url) -> bool {
        if is_splash_url(url) || url.as_str() == "about:blank" {
            return true;
        }
        let st = self.st();
        let Some(cfg) = st.config.as_ref() else {
            return false;
        };
        url.origin().ascii_serialization() == cfg.origin()
            && st.mode == HubMode::Owned
            && st.owned.as_ref().is_some_and(OwnedHub::is_listening)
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
        let capability = self.console_access().map(|access| access.capability);
        let ready = self.ready_config().zip(capability);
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
            if ready.is_none() {
                // The WebView recovered while the Hub is still starting or showing its own error.
                surface.recovery = false;
                return;
            }
            surface.handed_off = true;
            (surface.generation, surface.attempt, surface.recovery_console_url.clone())
        };
        let (cfg, capability) = ready.expect("a Hub is ready at handoff");
        let session = self.st().pending_session.take();
        let target = console_handoff_target(&cfg, session.as_deref(), recovery_url);
        let shell = app.state::<Arc<HubShell>>().inner().clone();
        let done = {
            let shell = shell.clone();
            move |result: Result<(), String>| {
                let Err(error) = result else {
                    return shell.log("console opened");
                };
                let mut surface = shell.surface();
                if (surface.generation, surface.attempt) == (generation, attempt) {
                    surface.handed_off = false;
                    surface.failed = surface.recovery;
                }
                drop(surface);
                shell.restore_pending_session(session.as_deref());
                shell.log(&format!("console handoff failed: {error}"));
            }
        };
        match target {
            Some(url) => {
                let console = url.clone();
                let still_ready = move || shell.allows_navigation(&console);
                console_access::open(&window, &cfg, &capability, url, still_ready, done);
            }
            None => done(Err("invalid console URL".into())),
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
        st.splash.console_url = None;
    }

    fn set_starting_state(&self, message: &str, detail: &str) {
        self.set_phase_state(HubMode::Starting, "starting", message, detail);
    }

    /// The hub answers: switch the mode and the splash view in one step, so the splash page can
    /// send the window to the console itself even when the shell's own navigation is not applied.
    fn mark_ready_state(&self, cfg: &HubConfig) {
        let mut st = self.st();
        st.mode = HubMode::Owned;
        st.splash.phase = "ready".into();
        st.splash.message = "Hub 已就绪，正在打开总控台…".into();
        st.splash.detail = endpoint_text(cfg);
        st.splash.log_tail.clear();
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
        st.counts = Counts::default();
        st.splash.phase = "error".into();
        st.splash.message = message.into();
        st.splash.detail.clear();
        st.splash.log_tail = tail;
        st.splash.console_url = None;
    }

    fn owned_exit(&self) -> Option<std::process::ExitStatus> {
        self.st().owned.as_mut()?.exit_status()
    }

    /// End what is left of the owned hub without a graceful stop. The next start verifies the rest.
    fn drop_owned(&self) {
        let owned = self.st().owned.take();
        if let Some(owned) = owned {
            owned.terminate();
        }
    }

    pub async fn start(self: &Arc<Self>, app: &AppHandle) {
        let _guard = self.ops.lock().await;
        self.start_locked(app).await;
    }

    /// The 重试 button: start again from the error view the user clicked it in. A second click, or one
    /// that waited while something else brought the hub up, starts nothing.
    pub fn retry(self: &Arc<Self>, app: &AppHandle) {
        let clicked = *self.generation.borrow();
        if self.mode() != HubMode::Failed {
            return;
        }
        self.log("retry requested");
        let shell = self.clone();
        let app = app.clone();
        tauri::async_runtime::spawn(async move {
            if let Some(_guard) = shell.claim_retry(clicked).await {
                shell.start_locked(&app).await;
            }
        });
    }

    async fn claim_retry(&self, clicked: u64) -> Option<tokio::sync::MutexGuard<'_, ()>> {
        let guard = self.ops.lock().await;
        (self.mode() == HubMode::Failed && *self.generation.borrow() == clicked).then_some(guard)
    }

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
        let cfg = match hub_config::load() {
            Ok(cfg) => cfg,
            Err(e) => return self.fail(app, &e.to_string(), false),
        };
        #[cfg(feature = "portable")]
        let (cfg, claim) = {
            let progress = |message: &str, detail: &str| self.set_starting(app, message, detail);
            match crate::portable_runtime::prepare(progress, &self.cancel_start).await {
                Ok(prepared) => {
                    if let Some(pid) = prepared.ended {
                        self.log(&format!("ended the leftover hub of an earlier run (pid {pid})"));
                    }
                    let requests = self.requests.clone();
                    (prepared.config, Claim { data_lock: prepared.data_lock, requests })
                }
                Err(e) => return self.fail(app, &e.to_string(), false),
            }
        };
        self.st().config = Some(cfg.clone());
        if let Err(e) = hub_config::validate(&cfg) {
            return self.fail(app, &e, false);
        }
        self.set_starting(
            app,
            "正在启动 Hub…",
            &endpoint_text(&cfg),
        );
        #[cfg(not(feature = "portable"))]
        if let Some(occupier) = owned_hub::port_occupier(cfg.port) {
            return self.fail(
                app,
                &format!(
                    "端口 {} 已被{occupier}占用。本应用不会连接或结束它，请关闭它，或用 AGENT_HUB_PORT / config.json 换一个端口。",
                    cfg.port
                ),
                false,
            );
        }
        let log = |line: &str| self.log(line);
        let launched = OwnedHub::launch(
            &cfg,
            &self.log_dir,
            #[cfg(feature = "portable")]
            claim,
            &log,
        );
        let (api, announced) = match launched {
            Ok(owned) => {
                let access = (owned.api(), owned.announcement());
                self.st().owned = Some(owned);
                access
            }
            Err(e) => return self.fail(app, &format!("无法启动 Hub：{e}"), true),
        };
        let exited = || self.owned_exit().map(owned_hub::exit_text);
        match owned_hub::wait_ready(&api, &announced, &self.cancel_start, exited).await {
            Ok(info) => {
                #[cfg(feature = "portable")]
                if let Some(updater) = crate::update_controller::controller(app) {
                    if let Err(error) = updater.trial_ready(&info, &api).await {
                        self.drop_owned();
                        return self.fail(app, &error, false);
                    }
                }
                self.mark_ready_state(&cfg);
                self.bump_generation();
                self.log(&format!("hub ready on port {} (hub pid {})", cfg.port, info.pid));
                self.reconcile_console_if_ready(app);
                tray_menu::refresh(app);
            }
            Err(ReadyError::Cancelled) => self.log("start cancelled by a stop"),
            Err(ReadyError::Failed(msg)) => {
                self.drop_owned();
                self.fail(app, &msg, true);
            }
        }
    }

    /// Graceful stop of an owned hub (owned_hub::OwnedHub::stop_gracefully): close its stdin, up to
    /// 10 s for the process to exit, then terminate the job.
    async fn stop_owned_locked(&self, app: &AppHandle) {
        let Some(owned) = self.st().owned.take() else {
            return;
        };
        {
            let mut st = self.st();
            st.mode = HubMode::Stopping;
            st.counts = Counts::default();
        }
        // Ends the notifier's long-poll, so the hub has no open request holding up its shutdown.
        self.bump_generation();
        tray_menu::refresh(app);
        let log = |line: &str| self.log(line);
        owned.stop_gracefully(&log).await;
    }

    /// Ask the running hub itself, also in the error view: a hub that lost its port still holds its
    /// sessions.
    async fn live(&self) -> Live {
        let (generation, api) = {
            let st = self.st();
            (*self.generation.borrow(), st.owned.as_ref().map(OwnedHub::api))
        };
        let count = match api {
            None => LiveCount::None,
            Some(api) => match api.summary(None).await {
                Ok(summary) if summary.counts.live == 0 => LiveCount::None,
                Ok(summary) => LiveCount::Known(summary.counts.live),
                Err(_) if self.owned_exit().is_some() => LiveCount::None,
                Err(_) => LiveCount::Unknown,
            },
        };
        Live { generation, count }
    }

    /// The operation lock, once the user agreed to interrupt what runs at that very moment. `ask`
    /// opens the dialog. `before_lock` runs after each consent.
    async fn consented<F: std::future::Future<Output = bool>>(
        &self,
        before_lock: impl Fn(),
        ask: impl Fn(Live) -> F,
    ) -> Option<tokio::sync::MutexGuard<'_, ()>> {
        let mut agreed = self.live().await;
        loop {
            if agreed.needs_consent() && !ask(agreed).await {
                return None;
            }
            before_lock();
            let guard = self.ops.lock().await;
            // The dialog may have been open while a turn started or the hub was replaced.
            let now = self.live().await;
            if agreed.covers(now) {
                return Some(guard);
            }
            agreed = now;
        }
    }

    /// Tray 退出: confirm unless the hub says that nothing runs, stop it gracefully, then exit.
    pub async fn quit(self: &Arc<Self>, app: &AppHandle) {
        let ask = |live: Live| async move {
            let message = format!("{}退出会停止 Hub 和其中的会话。确定退出？", live.text());
            confirm(app, "退出 MCP Agent Hub", &message, "退出").await
        };
        // A start in progress holds the lock, so it is told to give up.
        let cancel_start = || self.cancel_start.store(true, Ordering::SeqCst);
        let Some(_guard) = self.consented(cancel_start, ask).await else {
            self.log("quit cancelled");
            if self.mode() == HubMode::Starting && self.cancel_start.load(Ordering::SeqCst) {
                self.start(app).await;
            }
            return;
        };
        self.log("quit");
        self.stop_owned_locked(app).await;
        app.exit(0);
    }

    /// Tray 优雅重启 Hub（保留会话）: the hub accepts only when no turn is unfinished, exits with the
    /// supervised-restart code, and the hub started here settles the same receipt.
    pub async fn restart(self: &Arc<Self>, app: &AppHandle) {
        if !matches!(self.mode(), HubMode::Owned | HubMode::Failed) {
            return;
        }
        let ask = |live: Live| async move {
            let message = format!(
                "{}仍有未结束的轮次时，Hub 会拒绝重启。是否继续？",
                live.text()
            );
            confirm(app, "优雅重启 Hub", &message, "优雅重启").await
        };
        let Some(_guard) = self.consented(|| (), ask).await else {
            self.log("restart cancelled");
            return;
        };
        // The confirmation dialog may have run while a start was finishing.
        if !matches!(self.mode(), HubMode::Owned | HubMode::Failed) {
            return;
        }
        if self.mode() == HubMode::Failed && self.st().owned.is_none() {
            self.start_locked(app).await;
            return;
        }
        let restart_id = match crate::update_store::new_update_id() {
            Ok(id) => id,
            Err(error) => return show_restart_error(app, "优雅重启已中止", &error),
        };
        let request = RestartRequest::new(&restart_id);
        match self.restart_hub_locked(app, &request).await {
            Err(error) => show_restart_error(app, "优雅重启已中止", &error.to_string()),
            // The error view already says that no hub came up.
            Ok(None) if self.mode() == HubMode::Failed => {}
            Ok(None) => show_restart_error(
                app,
                "无法确认优雅重启",
                "Hub 已重新启动，但没有确认这次重启已完成。请在控制台核对各个会话的状态。",
            ),
            Ok(Some(settled)) => {
                if let Some(loss) = settled.loss() {
                    show_restart_error(app, "部分会话没有恢复", &loss);
                }
            }
        }
    }

    /// `Ok(None)`: the hub is gone and was started again, but nothing proves that the new one
    /// carried this restart through.
    pub(crate) async fn restart_hub_locked(
        self: &Arc<Self>,
        app: &AppHandle,
        request: &RestartRequest<'_>,
    ) -> Result<Option<Settled>, RestartError> {
        self.log("graceful restart requested");
        self.set_restarting(app, "正在优雅重启…", "");
        let report = match self.stop_owned_for_restart(request).await {
            Ok(report) => report,
            Err(error) => {
                self.abort_planned_stop(Some(app), &error.to_string());
                return Err(error);
            }
        };
        self.start_locked(app).await;
        let settled = self.settle_restart(request.id).await;
        tray_menu::refresh(app);
        Ok(settled.filter(|_| report.restarting()))
    }

    #[cfg(feature = "portable")]
    pub(crate) fn update_hub(&self) -> Option<crate::update_controller::UpdateHub> {
        let st = self.st();
        if st.mode != HubMode::Owned {
            return None;
        }
        let owned = st.owned.as_ref()?;
        Some(crate::update_controller::UpdateHub {
            bridge_id: owned.run_id.clone(),
            port: st.config.as_ref()?.port,
            api: owned.api(),
            process: owned.hub_identity()?,
        })
    }

    /// Stop an owned hub as part of a planned restart: the same wait / terminate / port release as
    /// 退出, but the hub itself exits after accepting the restart command.
    ///
    /// **Fail-closed**: when the hub does not confirm the graceful restart, this puts the untouched
    /// hub back into the shell state (mode `Owned`, so this app keeps supervising it) and returns
    /// the reason. The caller must then abort the restart / upgrade and leave the live hub alone.
    pub(crate) async fn stop_owned_for_restart(
        &self,
        request: &RestartRequest<'_>,
    ) -> Result<StopReport, RestartError> {
        let owned = {
            let mut st = self.st();
            let Some(owned) = st.owned.take() else {
                return Err(RestartError::Refused("当前没有应用托管的 Hub".into()));
            };
            st.mode = HubMode::Restarting;
            st.counts = Counts::default();
            owned
        };
        self.bump_generation();
        let log = |line: &str| self.log(line);
        match owned
            .stop_for_graceful_restart(request, &log)
            .await
        {
            Ok(report) => Ok(report),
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
            self.mark_ready_state(&cfg);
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

    /// Whether the hub that runs now settled the receipt the previous one accepted, and what became
    /// of the sessions.
    pub(crate) async fn settle_restart(&self, id: &str) -> Option<Settled> {
        let target = self.ready_target()?;
        let receipt = target.api.receipt(id).await;
        let state = receipt.as_ref().map(|receipt| receipt["state"].to_string());
        self.log(&format!("restart receipt: {state:?}"));
        let settled = Settled::read(&receipt.ok()?)?;
        if let Some(loss) = settled.loss() {
            self.log(&loss);
        }
        (*self.generation.borrow() == target.generation).then_some(settled)
    }

    /// An owned hub that exited: the supervised-restart code (asked for through the API or the CLI)
    /// starts a fresh one, anything else is a crash → error view. Every 5 s also: an owned hub that
    /// runs but no longer listens on its port → error view (its sessions keep running until 重试).
    pub async fn watch(self: Arc<Self>, app: AppHandle) {
        let mut not_listening = 0u32;
        let mut restarts = RestartBudget::default();
        for tick in 1u32.. {
            tokio::time::sleep(EXIT_INTERVAL).await;
            if self.mode() == HubMode::Owned && self.settle_owned_exit(&app, &mut restarts).await {
                not_listening = 0;
                continue;
            }
            if tick % STATUS_TICKS != 0 {
                continue;
            }
            match self.mode() {
                HubMode::Restarting | HubMode::Stopping => {
                    // A planned stop is in flight: the child is supposed to exit. Whoever started the
                    // restart owns the transition out of this mode; the watch must not react at all.
                    not_listening = 0;
                }
                HubMode::Owned => {
                    if let Ok(_guard) = self.ops.try_lock() {
                        // Connections that were already open keep working, so session counts
                        // alone would not notice; the port itself says whether new ones can come in.
                        let (port, listening) = {
                            let st = self.st();
                            (
                                st.config.as_ref().map_or(0, |c| c.port),
                                st.owned.as_ref().is_none_or(OwnedHub::is_listening),
                            )
                        };
                        not_listening = if listening { 0 } else { not_listening + 1 };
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
                _ => {}
            }
            tray_menu::refresh_tooltip(&app);
        }
    }

    /// `true` when the owned hub had exited and was replaced or reported.
    async fn settle_owned_exit(self: &Arc<Self>, app: &AppHandle, restarts: &mut RestartBudget) -> bool {
        // Whoever holds the operation lock is starting or stopping this hub and owns the outcome.
        let Ok(_guard) = self.ops.try_lock() else {
            return false;
        };
        let Some(status) = self.owned_exit().filter(|_| self.mode() == HubMode::Owned) else {
            return false;
        };
        self.drop_owned();
        let code = owned_hub::exit_text(status);
        if status.code() == Some(RESTART_EXIT_CODE) && restarts.allows(Instant::now()) {
            self.log("the hub exited for a supervised restart; starting a new one");
            self.bump_generation();
            self.set_restarting(app, "正在优雅重启…", "");
            self.start_locked(app).await;
        } else {
            self.fail(app, &format!("Hub 进程意外退出了（退出码 {code}）。"), true);
        }
        true
    }

    pub fn publish_counts(&self, app: &AppHandle, generation: u64, counts: Counts) {
        let mut state = self.st();
        if *self.generation.borrow() != generation
            || state.mode != HubMode::Owned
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
    use crate::owned_hub::tests::{owned_for_test, summary, FakeHub, STAYS};

    fn cfg(port: u16) -> HubConfig {
        HubConfig {
            hub_exe: PathBuf::from("C:/hub/hub.exe"),
            assets: PathBuf::from("C:/hub/static"),
            profile: PathBuf::from("C:/hub/private/hub-profile.json"),
            data_dir: PathBuf::from("C:/hub/data"),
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
    fn the_account_login_paths_are_the_owned_hubs_own_files() {
        let dir = tempfile::tempdir().unwrap();
        let shell = HubShell::new(dir.path().to_path_buf());
        assert_eq!(shell.hub_paths(), None, "no hub yet");
        shell.st().config = Some(cfg(4444));
        assert_eq!(shell.hub_paths(), None, "still starting");
        shell.st().mode = HubMode::Owned;
        let paths = shell.hub_paths().unwrap();
        assert_eq!(
            paths,
            HubPaths {
                hub_exe: PathBuf::from("C:/hub/hub.exe"),
                profile: PathBuf::from("C:/hub/private/hub-profile.json"),
                data_dir: PathBuf::from("C:/hub/data"),
                hub_url: "http://127.0.0.1:4444".into(),
            }
        );
        // `--hub-url` carries the origin only: no path, query, credential or token.
        assert_eq!(paths.hub_url, shell.st().config.as_ref().unwrap().origin());
        assert_eq!(paths.hub_url, "http://127.0.0.1:4444");
        assert!(!paths.hub_url.contains('@') && !paths.hub_url.contains('?') && !paths.hub_url.contains('#'));
        shell.st().mode = HubMode::Failed;
        assert_eq!(shell.hub_paths(), None, "a failed shell owns no hub");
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
    fn splash_view_follows_the_hub_state() {
        let shell = HubShell::new(std::env::temp_dir());
        let starting = shell.splash_view();
        assert_eq!(starting.phase, "starting");
        assert_eq!(starting.console_url, None);

        shell.mark_ready_state(&cfg(4444));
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

        shell.mark_ready_state(&cfg(4465));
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
        shell.mark_ready_state(&cfg(4444));
        // A restart is not a failure: the mode, the splash message and the console target all change.
        let mut st = shell.st();
        st.mode = HubMode::Restarting;
        st.splash.phase = "starting".into();
        st.splash.message = "正在优雅重启…".into();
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
        shell.mark_ready_state(&cfg(4444));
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

    #[test]
    fn a_restart_loop_ends_in_the_error_view_and_recovers_later() {
        let start = Instant::now();
        let mut budget = RestartBudget::default();
        for second in 0..3 {
            assert!(budget.allows(start + Duration::from_secs(second)));
        }
        assert!(!budget.allows(start + Duration::from_secs(3)));
        assert!(budget.allows(start + Duration::from_secs(61)));
    }

    /// A shell whose hub is a stand-in process, answered for by `hub`.
    fn shell_with(hub: &FakeHub, dir: &Path, mode: HubMode) -> Arc<HubShell> {
        let shell = HubShell::new(dir.to_path_buf());
        let mut st = shell.st();
        st.owned = Some(owned_for_test(hub.port, dir, STAYS));
        st.mode = mode;
        drop(st);
        shell
    }

    fn summaries(answers: Vec<(u16, String)>) -> FakeHub {
        let answers = Mutex::new(answers.into_iter());
        let last = Mutex::new((503, "{}".to_string()));
        FakeHub::new(move |_, path| {
            if path != "/api/desktop/summary" {
                return (404, "{}".into());
            }
            let mut last = last.lock().unwrap();
            if let Some(next) = answers.lock().unwrap().next() {
                *last = next;
            }
            last.clone()
        })
    }

    /// Ask for consent with scripted answers. Returns whether the lock was granted, and what each
    /// question was about.
    fn consent(shell: &Arc<HubShell>, answers: &[bool]) -> (bool, Vec<LiveCount>) {
        let asked = Arc::new(Mutex::new(Vec::new()));
        let granted = tauri::async_runtime::block_on(async {
            let ask = |live: Live| {
                let mut asked = asked.lock().unwrap();
                asked.push(live.count);
                let answer = answers[asked.len() - 1];
                async move { answer }
            };
            shell.consented(|| (), ask).await.is_some()
        });
        let asked = asked.lock().unwrap().clone();
        (granted, asked)
    }

    fn still_runs(shell: &HubShell) -> bool {
        shell.owned_exit().is_none() && shell.st().owned.is_some()
    }

    #[test]
    fn a_hub_that_does_not_say_what_it_runs_is_never_taken_for_idle() {
        // The error view keeps the hub of a lost port, and that hub answers 503 here.
        for mode in [HubMode::Owned, HubMode::Failed, HubMode::Starting] {
            let hub = summaries(vec![(503, "{}".into())]);
            let dir = tempfile::tempdir().unwrap();
            let shell = shell_with(&hub, dir.path(), mode);
            assert_eq!(consent(&shell, &[false]), (false, vec![LiveCount::Unknown]));
            assert!(still_runs(&shell), "declining ends nothing");
            assert!(shell.ops.try_lock().is_ok(), "and holds nothing");
            // Agreeing to the unknown covers whatever that same hub runs.
            assert_eq!(consent(&shell, &[true]), (true, vec![LiveCount::Unknown]));
            shell.terminate_on_exit();
            assert_eq!(consent(&shell, &[]), (true, vec![]), "no hub, no question");
        }
        let idle = summaries(vec![(200, summary(0))]);
        let dir = tempfile::tempdir().unwrap();
        let shell = shell_with(&idle, dir.path(), HubMode::Owned);
        assert_eq!(consent(&shell, &[]), (true, vec![]));
    }

    #[test]
    fn consent_is_asked_again_when_something_else_runs_by_then() {
        use LiveCount::Known;
        let answer = |live| (200, summary(live));
        let dir = tempfile::tempdir().unwrap();
        // One session when asked, two once the lock is held.
        let hub = summaries(vec![answer(1), answer(2)]);
        let shell = shell_with(&hub, dir.path(), HubMode::Owned);
        assert_eq!(consent(&shell, &[true, false]), (false, vec![Known(1), Known(2)]));
        assert!(still_runs(&shell));
        // None when asked, one once the lock is held.
        let hub = summaries(vec![answer(0), answer(1)]);
        let dir = tempfile::tempdir().unwrap();
        let shell = shell_with(&hub, dir.path(), HubMode::Owned);
        assert_eq!(consent(&shell, &[true]), (true, vec![Known(1)]));
        // The same number, but another run of the hub.
        let hub = summaries(vec![answer(1)]);
        let dir = tempfile::tempdir().unwrap();
        let shell = shell_with(&hub, dir.path(), HubMode::Owned);
        let asked = AtomicBool::new(false);
        let granted = tauri::async_runtime::block_on(async {
            let ask = |_| {
                let again = asked.swap(true, Ordering::SeqCst);
                shell.bump_generation();
                async move { !again }
            };
            shell.consented(|| (), ask).await.is_some()
        });
        assert!(!granted, "the second question was declined");
    }

    #[test]
    fn of_two_queued_retries_only_the_first_starts_a_hub() {
        let dir = tempfile::tempdir().unwrap();
        let shell = HubShell::new(dir.path().to_path_buf());
        shell.set_failed_state("x", String::new());
        shell.bump_generation();
        let clicked = *shell.generation.borrow();
        tauri::async_runtime::block_on(async {
            assert!(shell.claim_retry(clicked).await.is_some());
            // That start failed too: a new error view, which the second click never saw.
            shell.bump_generation();
            assert!(shell.claim_retry(clicked).await.is_none());
            let shown = *shell.generation.borrow();
            shell.mark_ready_state(&cfg(4444));
            assert!(shell.claim_retry(shown).await.is_none(), "a hub runs by now");
        });
    }

    #[test]
    fn the_console_gets_its_own_token_while_the_hub_is_ready() {
        let hub = summaries(vec![]);
        let dir = tempfile::tempdir().unwrap();
        let shell = shell_with(&hub, dir.path(), HubMode::Owned);
        shell.st().config = Some(cfg(hub.port));
        let access = shell.console_access().unwrap();
        assert_eq!(access.origin, format!("http://127.0.0.1:{}", hub.port));
        assert_eq!(access.capability.as_str(), "synthetic-window-0001");
        shell.st().mode = HubMode::Failed;
        assert!(shell.console_access().is_none());
    }

    #[test]
    fn the_window_may_only_visit_the_splash_and_the_live_hub() {
        let shell = HubShell::new(std::env::temp_dir());
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        let console = Url::parse(&format!("http://127.0.0.1:{port}/?session=a")).unwrap();
        let allows = |url: &str| shell.allows_navigation(&Url::parse(url).unwrap());
        assert!(allows("http://tauri.localhost/") && allows("about:blank"));
        assert!(!shell.allows_navigation(&console), "no hub is ready");
        shell.st().config = Some(cfg(port));
        shell.mark_ready_state(&cfg(port));
        assert!(!shell.allows_navigation(&console), "the listener is not our hub process");
        for url in ["https://example.com/", "http://localhost:4455/", "file:///C:/x", "data:text/html,x"] {
            assert!(!allows(url), "{url}");
        }
    }
}
