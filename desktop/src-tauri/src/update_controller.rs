//! Coordinates the portable shell, its owned Hub, and the detached update helper.

use std::collections::HashMap;
use std::fs::{self, File};
use std::future::Future;
use std::io::Read;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use semver::Version;
use serde::{Deserialize, Serialize};
use tauri::{AppHandle, Manager};
use tauri_plugin_dialog::DialogExt;

use crate::console_desktop_api::{Reply, UpdateRequest};
use crate::desktop_toast;
use crate::hub_api::{HubApi, HubInfo, RestartError};
use crate::hub_config::{self, FileConfig};
use crate::hub_supervisor::{confirm, show_restart_error, HubShell, Settled};
use crate::owned_hub::{port_occupier, RestartRequest, StopReport};
use crate::tray_menu::{self, UpdateMenuState};
use crate::update_feed::{self, BuildInfo, FeedPolicy, UpdateFeed};
use crate::update_helper::{self, PinnedExe, RestartPlanV2, UpdateSource};
use crate::update_store::{
    self as store, AttemptJournal, AttemptPhase, ManifestV1, ReadyReceipt, StagedUpdate,
    UpdateActivity, UpdateErrorRecord, UpdateOutcome, UpdateOutcomeRecord, UpdateState,
    UpdateStore,
};
use crate::windows_process::{self, ProcessIdentity};

pub(crate) mod requests;

const CURRENT: &str = env!("CARGO_PKG_VERSION");
/// How `productName` starts in both tauri*.conf.json files. Windows shows it as the EXE's product.
const PRODUCT_NAME: &str = "MCP Agent Hub";
const WATCH_INTERVAL: Duration = Duration::from_millis(250);
const STATUS_POLL_INTERVAL: Duration = Duration::from_secs(1);
const FIRST_CHECK: Duration = Duration::from_secs(30);

#[derive(Debug, PartialEq, Eq)]
pub enum Boot {
    Normal,
    Trial(String),
    Rollback,
}

impl Boot {
    pub fn parse(args: &[String]) -> Result<Self, String> {
        let mut boot = Self::Normal;
        for (index, arg) in args.iter().enumerate().skip(1) {
            if !matches!(arg.as_str(), "--update-boot" | "--update-rollback") {
                continue;
            }
            let id = args
                .get(index + 1)
                .filter(|id| store::is_id(id))
                .ok_or("更新启动参数缺少有效的重启 ID")?;
            if boot != Self::Normal {
                return Err("更新启动参数重复或冲突".into());
            }
            boot = if arg == "--update-boot" {
                Self::Trial(id.clone())
            } else {
                Self::Rollback
            };
        }
        Ok(boot)
    }
}

/// A normal launch during the handoff must leave the singleton available for the trial boot.
pub fn handoff_in_progress(boot: &Boot) -> bool {
    *boot == Boot::Normal
        && hub_config::resolved_portable_root()
            .is_ok_and(|root| active_helper(&UpdateStore::from_resolved_root(&root)))
}

fn active_helper(store: &UpdateStore) -> bool {
    let Ok(state) = store.load_state() else {
        return false;
    };
    let Some(id) = state.active_attempt else {
        return false;
    };
    // ShellExecute can return before the helper reaches its lock acquisition.
    store.attempt_dir(&id).ok().is_some_and(|dir| {
        windows_process::find_process_by_image(&dir.join("helper.exe")).is_some()
    }) || matches!(store.lock_apply(), Err(error) if error == "update_lock_busy")
}

#[derive(Clone)]
pub struct UpdateHub {
    pub bridge_id: String,
    pub port: u16,
    pub api: HubApi,
    pub process: ProcessIdentity,
}

#[derive(Clone, Debug, Deserialize, PartialEq, Eq)]
pub struct StageRef {
    pub stage_id: String,
    pub version: String,
}

impl StageRef {
    pub fn parse(value: &str) -> Option<Self> {
        let (stage_id, version) = value.split_once(':')?;
        if !store::is_id(stage_id) || Version::parse(version).is_err() {
            return None;
        }
        Some(Self {
            stage_id: stage_id.into(),
            version: version.into(),
        })
    }
}

impl From<&StagedUpdate> for StageRef {
    fn from(stage: &StagedUpdate) -> Self {
        Self {
            stage_id: stage.id.clone(),
            version: stage.manifest.version.clone(),
        }
    }
}

struct TrialBoot {
    ready: ReadyReceipt,
    /// The upgrade stopped a running hub, so this trial has a restart to carry through.
    restarts_hub: bool,
    reported: AtomicBool,
}

impl TrialBoot {
    fn validate(store: &UpdateStore, id: &str) -> Result<Self, String> {
        let app = windows_process::process_identity(std::process::id())
            .ok_or("missing_trial_app_identity")?;
        // The helper persists the suspended replacement's identity before resuming it.
        let journal = store.read_journal(id)?.ok_or("missing_trial_journal")?;
        let plan = journal.plan;
        let current = current_exe()?;
        if journal.phase != AttemptPhase::Booting
            || journal.replacement != Some(app)
            || store.load_state()?.active_attempt.as_deref() != Some(id)
            || plan.target_exe.as_deref() != Some(&current)
            || plan.to_version != CURRENT
            || plan.expected_payload_id != crate::portable_runtime::PAYLOAD_ID
        {
            return Err("invalid_trial_journal".into());
        }
        let exe_sha256 = update_helper::sha256_file(&current)?;
        if plan.new_exe_sha256.as_deref() != Some(&exe_sha256) {
            return Err("trial_exe_sha256_mismatch".into());
        }
        Ok(Self {
            restarts_hub: plan.hub_pid != 0,
            ready: ReadyReceipt {
                schema_version: 1,
                restart_id: id.into(),
                app,
                hub: app, // Replaced after the listener is verified against the owned job.
                version: CURRENT.into(),
                exe_sha256,
                payload_id: plan.expected_payload_id,
                port: plan.port,
                ready_at: String::new(),
            },
            reported: AtomicBool::new(false),
        })
    }
}

pub struct UpdateController {
    store: UpdateStore,
    config: FileConfig,
    current: Version,
    feed: Option<UpdateFeed>,
    admission: Mutex<Option<Admission>>,
    projection: Mutex<Projection>,
    console: Mutex<Console>,
    trial: Option<TrialBoot>,
    requests: Mutex<requests::Requests>,
}

pub fn controller(app: &AppHandle) -> Option<Arc<UpdateController>> {
    app.try_state::<Arc<UpdateController>>()
        .map(|s| s.inner().clone())
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum Admission {
    Discovery,
    Download,
    NativeConfirmation,
    Skip,
    Clear,
}

struct Flight(Arc<UpdateController>);

impl Drop for Flight {
    fn drop(&mut self) {
        let mut admission = self.0.admission.lock().unwrap_or_else(|e| e.into_inner());
        *admission = None;
    }
}

#[derive(Default)]
struct Projection {
    bridge_id: String,
    console_results: Vec<ConsoleResult>,
}

/// What the window's thread may use. Nothing holds this lock while it changes a menu or a dialog,
/// because those wait for that same thread.
#[derive(Default)]
struct Console {
    status: Option<serde_json::Value>,
    last_requests: HashMap<&'static str, Instant>,
}

impl Projection {
    fn owns_bridge(&self, shell: &HubShell, bridge: &str) -> bool {
        shell
            .update_hub()
            .map_or(self.bridge_id == bridge, |hub| hub.bridge_id == bridge)
    }

    fn use_bridge(&mut self, bridge: &str) {
        if self.bridge_id != bridge {
            *self = Self {
                bridge_id: bridge.into(),
                ..Self::default()
            };
        }
    }

    fn prune_results(&mut self, now: i64) {
        self.console_results.retain(|result| {
            store::timestamp_seconds(&result.at).is_some_and(|at| (0..120).contains(&(now - at)))
        });
    }
}

#[derive(Serialize)]
struct ConsoleResult {
    request_id: Option<String>,
    action: &'static str,
    phase: &'static str,
    error_code: Option<&'static str>,
    at: String,
}

enum Action {
    Check {
        manual: bool,
    },
    Download(String),
    Apply(Selection, UpdateSource),
    Skip {
        version: String,
        stage_id: Option<String>,
    },
    Clear,
}

impl Action {
    fn name(&self) -> &'static str {
        match self {
            Self::Check { .. } => "check",
            Self::Download(_) => "download",
            Self::Apply(Selection::Pick, _) => "choose_local",
            Self::Apply(..) => "apply",
            Self::Skip { .. } => "skip_version",
            Self::Clear => "clear_skipped_versions",
        }
    }

    fn admission(&self) -> Admission {
        match self {
            Self::Check { .. } => Admission::Discovery,
            Self::Download(_) => Admission::Download,
            Self::Apply(..) => Admission::NativeConfirmation,
            Self::Skip { .. } => Admission::Skip,
            Self::Clear => Admission::Clear,
        }
    }
}

enum OperationOutcome {
    Completed,
    Cancelled,
    Handoff,
}

#[derive(Debug)]
enum OperationError {
    Rejected(&'static str),
    Failed(&'static str, String),
}

impl From<&'static str> for OperationError {
    fn from(code: &'static str) -> Self {
        Self::Rejected(code)
    }
}

fn require_idle(state: &UpdateState) -> Result<(), &'static str> {
    if state.activity == UpdateActivity::RecoveryRequired {
        return Err("update_recovery_required");
    }
    if state.active_attempt.is_some() {
        return Err("update_busy");
    }
    Ok(())
}

fn require_bridge(shell: &HubShell, bridge: &str) -> Result<(), &'static str> {
    if shell.update_hub().is_none_or(|hub| hub.bridge_id != bridge) {
        return Err("stale_bridge");
    }
    Ok(())
}

impl UpdateController {
    pub fn new(shell: &HubShell, boot: &Boot) -> Result<Arc<Self>, String> {
        let root = hub_config::resolved_portable_root()?;
        let store = UpdateStore::from_resolved_root(&root);
        let config = hub_config::load_file().unwrap_or_else(|error| {
            let mut config = FileConfig::default();
            config.updater_config_error = Some(error);
            config
        });
        if let Some(error) = &config.updater_config_error {
            shell.log(&format!("update config: {error}"));
        }
        let trial = if let Boot::Trial(id) = boot {
            Some(TrialBoot::validate(&store, id)?)
        } else {
            if let Err(error) = reconcile_startup(&store, &root) {
                shell.log(&format!("update startup reconciliation: {error}"));
            }
            if let Err(error) = store.startup_hygiene() {
                shell.log(&format!("update startup hygiene: {error}"));
            }
            None
        };
        let feed = UpdateFeed::new(FeedPolicy::production())
            .map_err(|error| {
                shell.log(&format!("update feed: {error}"));
            })
            .ok();
        Ok(Arc::new(Self {
            requests: Mutex::new(requests::Requests::load(&store)),
            store,
            config,
            feed,
            trial,
            current: Version::parse(CURRENT).expect("Cargo package SemVer"),
            admission: Mutex::new(None),
            projection: Mutex::new(Projection::default()),
            console: Mutex::new(Console::default()),
        }))
    }

    pub fn start(self: &Arc<Self>, app: &AppHandle, shell: &Arc<HubShell>) {
        let (updater, app_handle, hub_shell) = (self.clone(), app.clone(), shell.clone());
        tauri::async_runtime::spawn(async move { updater.watch(app_handle, hub_shell).await });
        let (updater, app_handle, hub_shell) = (self.clone(), app.clone(), shell.clone());
        tauri::async_runtime::spawn(
            async move { updater.watch_results(app_handle, hub_shell).await },
        );
        let (updater, app_handle, hub_shell) = (self.clone(), app.clone(), shell.clone());
        tauri::async_runtime::spawn(async move { updater.serve(app_handle, hub_shell).await });
    }

    pub fn allow_hub_start(&self) -> Result<(), String> {
        if self
            .trial
            .as_ref()
            .is_none_or(|trial| trial.reported.load(Ordering::Acquire))
        {
            if let Ok(state) = self.store.load_state() {
                if let Some(id) = state.active_attempt {
                    return Err(format!(
                        "更新尝试 {id} 尚未完成。需要恢复时，请使用该尝试目录里的 helper.exe 运行 --recover-update {id}。"
                    ));
                }
            }
        }
        Ok(())
    }

    /// Tell the helper that this trial works. A healthy hub alone does not show that: one that was
    /// stopped for this upgrade must have come back with its restart settled.
    pub async fn trial_ready(&self, info: &HubInfo, api: &HubApi) -> Result<(), String> {
        let Some(trial) = &self.trial else {
            return Ok(());
        };
        if trial.reported.load(Ordering::Acquire) {
            return Ok(());
        }
        let mut ready = trial.ready.clone();
        if info.port != ready.port || windows_process::listening_pid(info.port) != Some(info.pid) {
            return Err("试运行 Hub 的监听端口不匹配".into());
        }
        if trial.restarts_hub && settled(api, &ready.restart_id).await.is_none() {
            return Err("试运行 Hub 没有确认本次重启".into());
        }
        ready.hub =
            windows_process::process_identity(info.pid).ok_or("missing_trial_hub_identity")?;
        ready.ready_at = store::now_timestamp();
        self.store.write_ready(&ready)?;
        trial.reported.store(true, Ordering::Release);
        Ok(())
    }

    fn stage(&self, state: &UpdateState) -> Option<StagedUpdate> {
        self.checked_stage(state).ok().flatten().cloned()
    }

    fn checked_stage<'a>(
        &self,
        state: &'a UpdateState,
    ) -> Result<Option<&'a StagedUpdate>, String> {
        if self.config.updater_config_error.is_some() || require_idle(state).is_err() {
            return Ok(None);
        }
        if stage_usable(
            &self.store,
            state,
            &self.current,
            self.config.updater.update_channel,
        )? {
            return Ok(state.staged.as_ref());
        }
        Ok(None)
    }

    fn available(&self, state: &UpdateState) -> Option<ManifestV1> {
        self.available_with_stage(state, self.checked_stage(state).ok()?)
    }

    fn available_with_stage(
        &self,
        state: &UpdateState,
        stage: Option<&StagedUpdate>,
    ) -> Option<ManifestV1> {
        let manifest = state.discovered.as_ref()?;
        let version = manifest.validate().ok()?;
        if !store::is_eligible(
            &version,
            &self.current,
            self.config.updater.update_channel,
            &state.failed_versions,
            &state.skipped_versions,
        ) || stage.is_some_and(|stage| {
            stage
                .manifest
                .validate()
                .is_ok_and(|staged| !version.cmp_precedence(&staged).is_gt())
        }) {
            return None;
        }
        Some(manifest.clone())
    }

    fn reserve(self: &Arc<Self>, kind: Admission) -> Result<Flight, &'static str> {
        let mut admission = self.admission.lock().unwrap();
        if admission.is_some() {
            return Err("update_busy");
        }
        *admission = Some(kind);
        Ok(Flight(self.clone()))
    }

    fn view(
        &self,
        state: &UpdateState,
        stage: Option<&StagedUpdate>,
        available: Option<&str>,
    ) -> UpdateMenuState {
        let admission = *self.admission.lock().unwrap();
        let busy =
            admission.is_some() || state.active_attempt.is_some() || busy_activity(state.activity);
        let can_mutate = !busy && require_idle(state).is_ok();
        let backoff_blocked = backoff_pending(state);
        let can_check = can_mutate
            && self.config.updater_config_error.is_none()
            && self.feed.is_some()
            && !backoff_blocked;
        let mut enabled_actions = Vec::new();
        if can_check {
            enabled_actions.push("check".into());
            if available.is_some() {
                enabled_actions.push("download".into());
            }
        }
        if can_mutate {
            if stage.is_some() {
                enabled_actions.push("apply".into());
            }
            if stage.is_some_and(|s| store::version_key(&s.manifest.version).is_some())
                || available.and_then(store::version_key).is_some()
            {
                enabled_actions.push("skip_version".into());
            }
            enabled_actions.push("clear_skipped_versions".into());
            enabled_actions.push("choose_local".into());
        }
        let activity = match (state.activity, admission) {
            (UpdateActivity::RecoveryRequired, _) => UpdateActivity::RecoveryRequired,
            (_, Some(Admission::Discovery)) if !busy_activity(state.activity) => {
                UpdateActivity::Checking
            }
            (_, Some(Admission::Download)) if !busy_activity(state.activity) => {
                UpdateActivity::Downloading
            }
            (UpdateActivity::Staged | UpdateActivity::Available, _) => {
                if stage.is_some() {
                    UpdateActivity::Staged
                } else if available.is_some() {
                    UpdateActivity::Available
                } else {
                    UpdateActivity::Idle
                }
            }
            (activity, _) => activity,
        };
        UpdateMenuState {
            activity,
            current_version: CURRENT.into(),
            staged_version: stage.map(|s| s.manifest.version.clone()),
            stage_id: stage.map(|s| s.id.clone()),
            available_version: available.map(str::to_owned),
            received_bytes: state.progress.as_ref().map_or(0, |p| p.received_bytes),
            total_bytes: state.progress.as_ref().map_or(0, |p| p.total_bytes),
            auto_apply_eligible: self.config.updater.auto_apply_on_restart && stage.is_some(),
            busy,
            native_confirmation: admission == Some(Admission::NativeConfirmation),
            backoff_blocked,
            enabled_actions,
            checked_at: state.last_check_at.clone(),
            last_check_result: state.last_check_result,
        }
    }

    pub fn menu_state(&self) -> UpdateMenuState {
        let state = self.store.status_state();
        let (stage, available) = self.menu_candidates(&state);
        self.view(
            &state,
            stage,
            available.as_ref().map(|m| m.version.as_str()),
        )
    }

    fn menu_candidates<'a>(
        &self,
        state: &'a UpdateState,
    ) -> (Option<&'a StagedUpdate>, Option<ManifestV1>) {
        match self.checked_stage(state) {
            Ok(stage) => (stage, self.available_with_stage(state, stage)),
            Err(_) => (None, None),
        }
    }

    fn project(
        &self,
        projection: &mut Projection,
        shell: &HubShell,
        bridge: &str,
        state: &UpdateState,
        stage: Option<&StagedUpdate>,
        view: &UpdateMenuState,
    ) {
        if !projection.owns_bridge(shell, bridge) {
            return;
        }
        projection.use_bridge(bridge);
        projection.prune_results(epoch_now());
        let mut status = state.status_fields(
            bridge,
            CURRENT,
            view.available_version.as_deref(),
            stage,
            view.auto_apply_eligible,
        );
        status["activity"] = serde_json::json!(view.activity);
        status["busy"] = view.busy.into();
        status["enabled_actions"] = serde_json::json!(view.enabled_actions);
        status["console_results"] = serde_json::json!(projection.console_results);
        self.console().status = Some(status);
    }

    fn console(&self) -> std::sync::MutexGuard<'_, Console> {
        self.console.lock().unwrap_or_else(|e| e.into_inner())
    }

    /// The newest projection. Safe on the window's thread.
    pub fn console_status(&self) -> serde_json::Value {
        self.console().status.clone().unwrap_or_else(|| {
            let mut status = UpdateState::default().status_fields("", CURRENT, None, None, false);
            status["busy"] = true.into();
            status["enabled_actions"] = serde_json::json!([]);
            status["console_results"] = serde_json::json!([]);
            status
        })
    }

    /// Accept one action of the page and answer with its receipt ID. Safe on the window's thread:
    /// the live state is compared, and the work done, in a task.
    pub fn console_request(
        self: &Arc<Self>,
        app: &AppHandle,
        shell: &Arc<HubShell>,
        request: UpdateRequest,
    ) -> Result<String, Reply> {
        let action = console_action(request)
            .ok_or_else(|| Reply::error(400, "invalid_request", "更新请求无效"))?;
        let id = self.admit_console(&action, Instant::now())?;
        let (updater, app, shell, request_id) =
            (self.clone(), app.clone(), shell.clone(), id.clone());
        tauri::async_runtime::spawn(async move {
            updater.handle_console(&app, &shell, action, &request_id);
        });
        Ok(id)
    }

    fn admit_console(&self, action: &Action, now: Instant) -> Result<String, Reply> {
        let name = action.name();
        let mut console = self.console();
        let enabled = console.status.as_ref().is_some_and(|status| {
            status["enabled_actions"]
                .as_array()
                .is_some_and(|actions| actions.iter().any(|action| action == name))
        });
        if !enabled {
            return Err(Reply::error(
                409,
                "update_unavailable",
                "当前不能执行这个更新操作",
            ));
        }
        let interval = Duration::from_secs(if name == "check" { 30 } else { 5 });
        if let Some(wait) = console
            .last_requests
            .get(name)
            .and_then(|last| interval.checked_sub(now.saturating_duration_since(*last)))
            .filter(|wait| !wait.is_zero())
        {
            return Err(Reply::rate_limited(wait.as_millis().div_ceil(1000) as u64));
        }
        let id =
            store::new_update_id().map_err(|code| Reply::error(503, &code, "无法生成请求编号"))?;
        console.last_requests.insert(name, now);
        Ok(id)
    }

    fn record_console(
        &self,
        shell: &HubShell,
        bridge: &str,
        request_id: Option<&str>,
        action: &'static str,
        phase: &'static str,
        error_code: Option<&'static str>,
    ) {
        let mut projection = self.projection.lock().unwrap();
        if !projection.owns_bridge(shell, bridge) {
            return;
        }
        projection.use_bridge(bridge);
        projection.prune_results(epoch_now());
        projection
            .console_results
            .retain(|result| result.request_id.as_deref() != request_id);
        projection.console_results.push(ConsoleResult {
            request_id: request_id.map(str::to_owned),
            action,
            phase,
            error_code,
            at: store::now_timestamp(),
        });
        if projection.console_results.len() > 32 {
            projection.console_results.remove(0);
        }
    }

    fn publish(&self, app: &AppHandle, shell: &HubShell, bridge: &str) {
        self.refresh_status(app, shell, Some(bridge), false);
        tray_menu::refresh_tooltip(app);
    }

    fn refresh_status(
        &self,
        app: &AppHandle,
        shell: &HubShell,
        bridge: Option<&str>,
        poll_autostart: bool,
    ) -> (UpdateState, Option<i64>) {
        let mut projection = self.projection.lock().unwrap();
        let state = self.store.status_state();
        let (stage, available) = self.menu_candidates(&state);
        let view = self.view(
            &state,
            stage,
            available.as_ref().map(|m| m.version.as_str()),
        );
        if let Some(bridge) = bridge {
            self.project(&mut projection, shell, bridge, &state, stage, &view);
        }
        let label_expiry = view.up_to_date_expiry(tray_menu::now_millis());
        tray_menu::refresh_update_menu(app, view, poll_autostart);
        (state, label_expiry)
    }

    async fn watch(self: Arc<Self>, app: AppHandle, shell: Arc<HubShell>) {
        let mut first_due = None;
        let mut first_check = true;
        let mut next_poll = Instant::now();
        let mut label_expiry = None;
        let mut last_revision = self.store.revision();
        loop {
            let hub = shell.update_hub();
            if hub.is_none() && first_check {
                first_due = None;
            }
            let now = Instant::now();
            let periodic = now >= next_poll;
            let revision = self.store.revision();
            if periodic
                || revision != last_revision
                || label_expiry.is_some_and(|at| at <= tray_menu::now_millis())
            {
                if periodic {
                    next_poll = now + STATUS_POLL_INTERVAL;
                }
                let (state, expiry) = self.refresh_status(
                    &app,
                    &shell,
                    hub.as_ref().map(|hub| hub.bridge_id.as_str()),
                    periodic,
                );
                label_expiry = expiry;
                last_revision = revision;
                if let Some(hub) = hub {
                    let due = *first_due.get_or_insert_with(|| Instant::now() + FIRST_CHECK);
                    let scheduled = if first_check {
                        Instant::now() >= due && !backoff_pending(&state)
                    } else {
                        state
                            .next_check_at
                            .as_deref()
                            .and_then(store::timestamp_seconds)
                            .is_none_or(|at| at <= epoch_now())
                    };
                    if self.config.updater.auto_update
                        && scheduled
                        && self
                            .start_action(&app, &shell, &hub, Action::Check { manual: false }, None)
                            .is_ok()
                    {
                        first_check = false;
                    }
                }
            }
            let until_expiry = label_expiry.map_or(WATCH_INTERVAL, |at| {
                Duration::from_millis(at.saturating_sub(tray_menu::now_millis()).max(0) as u64)
            });
            tokio::time::sleep(WATCH_INTERVAL.min(until_expiry)).await;
        }
    }

    fn handle_console(
        self: &Arc<Self>,
        app: &AppHandle,
        shell: &Arc<HubShell>,
        action: Action,
        request_id: &str,
    ) {
        // Without a hub the page has been replaced by the splash, so nobody waits for a receipt.
        let Some(hub) = shell.update_hub() else {
            return;
        };
        let name = action.name();
        if let Err(code) = self.start_action(app, shell, &hub, action, Some(request_id)) {
            self.record_console(
                shell,
                &hub.bridge_id,
                Some(request_id),
                name,
                "rejected",
                Some(code),
            );
            self.publish(app, shell, &hub.bridge_id);
        }
    }

    pub fn check(self: &Arc<Self>, app: &AppHandle, shell: &Arc<HubShell>) {
        self.start_tray_action(app, shell, Action::Check { manual: true });
    }

    pub fn download(self: &Arc<Self>, app: &AppHandle, shell: &Arc<HubShell>, version: String) {
        self.start_tray_action(app, shell, Action::Download(version));
    }

    fn start_tray_action(self: &Arc<Self>, app: &AppHandle, shell: &Arc<HubShell>, action: Action) {
        if let Some(hub) = shell.update_hub() {
            if let Err(error) = self.start_action(app, shell, &hub, action, None) {
                shell.log(&format!("update action rejected: {error}"));
            }
        }
    }

    fn start_action(
        self: &Arc<Self>,
        app: &AppHandle,
        shell: &Arc<HubShell>,
        hub: &UpdateHub,
        action: Action,
        request_id: Option<&str>,
    ) -> Result<(), &'static str> {
        let flight = self.reserve(action.admission())?;
        require_bridge(shell, &hub.bridge_id)?;
        let state = self
            .store
            .load_state()
            .map_err(|_| "update_state_unavailable")?;
        require_idle(&state)?;
        let candidate = match &action {
            Action::Check { .. } | Action::Download(_) => {
                if self.config.updater_config_error.is_some() || self.feed.is_none() {
                    return Err("update_feed_unavailable");
                }
                if backoff_pending(&state) {
                    return Err("update_backoff");
                }
                if let Action::Download(version) = &action {
                    Some(
                        self.available(&state)
                            .filter(|m| m.version == *version)
                            .ok_or("stale_candidate")?,
                    )
                } else {
                    None
                }
            }
            Action::Apply(Selection::Stage(stage), _) => {
                match_stage(self.stage(&state), stage)?;
                None
            }
            Action::Skip { version, stage_id } => {
                self.skip_binding(&state, version, stage_id.as_deref())?;
                None
            }
            _ => None,
        };
        let name = action.name();
        if let Some(id) = request_id {
            self.record_console(shell, &hub.bridge_id, Some(id), name, "started", None);
        }
        self.publish(app, shell, &hub.bridge_id);
        let (updater, app, shell, hub) = (self.clone(), app.clone(), shell.clone(), hub.clone());
        let request_id = request_id.map(str::to_owned);
        tauri::async_runtime::spawn(async move {
            let operation = updater
                .run_action(&app, &shell, &hub, action, candidate)
                .await;
            let (phase, code) = match &operation {
                Ok(OperationOutcome::Cancelled) => ("cancelled", None),
                Ok(_) => ("completed", None),
                Err(OperationError::Rejected(code)) => ("rejected", Some(*code)),
                Err(OperationError::Failed(code, detail)) => {
                    shell.log(&format!("update {name}: {detail}"));
                    ("failed", Some(*code))
                }
            };
            let handoff = matches!(operation, Ok(OperationOutcome::Handoff));
            let active = shell.update_hub();
            let same_bridge = active
                .as_ref()
                .is_some_and(|active| active.bridge_id == hub.bridge_id);
            if let Some(id) = request_id.filter(|_| handoff || same_bridge) {
                updater.record_console(&shell, &hub.bridge_id, Some(&id), name, phase, code);
            }
            drop(flight);
            if handoff {
                updater.publish(&app, &shell, &hub.bridge_id);
            } else if let Some(active) = active {
                updater.publish(&app, &shell, &active.bridge_id);
            } else {
                tray_menu::refresh(&app);
            }
            if handoff {
                app.exit(0);
            }
        });
        Ok(())
    }

    async fn run_action(
        self: &Arc<Self>,
        app: &AppHandle,
        shell: &Arc<HubShell>,
        hub: &UpdateHub,
        action: Action,
        candidate: Option<ManifestV1>,
    ) -> Result<OperationOutcome, OperationError> {
        require_bridge(shell, &hub.bridge_id)?;
        match action {
            Action::Check { manual } => self.check_once(app, shell, manual).await?,
            Action::Download(_) => {
                self.download_candidate(app, candidate.ok_or("stale_candidate")?)
                    .await?;
            }
            Action::Apply(selection, source) => {
                let result = self
                    .confirm_and_apply(app, shell, hub, selection, source)
                    .await;
                if let Err(OperationError::Failed(_, detail)) = &result {
                    show_restart_error(app, "升级已中止", explain(detail));
                }
                return result;
            }
            change @ (Action::Skip { .. } | Action::Clear) => {
                let _ops = shell.ops.lock().await;
                let (updater, shell, bridge) = (self.clone(), shell.clone(), hub.bridge_id.clone());
                tokio::task::spawn_blocking(move || {
                    updater.change_skipped(
                        change,
                        || require_bridge(&shell, &bridge),
                        |error| {
                            shell.log(&format!("skipped stage cleanup deferred: {error}"));
                        },
                    )
                })
                .await
                .map_err(|error| {
                    OperationError::Failed("update_state_write_failed", error.to_string())
                })??;
            }
        }
        Ok(OperationOutcome::Completed)
    }

    fn skip_binding(
        &self,
        state: &UpdateState,
        version: &str,
        stage_id: Option<&str>,
    ) -> Result<(), &'static str> {
        if let Some(id) = stage_id {
            if !self.stage(state).is_some_and(|stage| {
                stage.id == id
                    && store::version_key(&stage.manifest.version).as_deref() == Some(version)
            }) {
                return Err("stale_stage");
            }
        } else if !self.available(state).is_some_and(|manifest| {
            store::version_key(&manifest.version).as_deref() == Some(version)
        }) {
            return Err("stale_candidate");
        }
        Ok(())
    }

    fn change_skipped(
        &self,
        action: Action,
        check_bridge: impl FnOnce() -> Result<(), &'static str>,
        log_cleanup_error: impl FnOnce(String),
    ) -> Result<(), OperationError> {
        let lock_error = |error: String| {
            if error == "update_lock_busy" {
                OperationError::Rejected("update_busy")
            } else {
                OperationError::Failed("update_state_write_failed", error)
            }
        };
        let _apply = self.store.lock_apply().map_err(lock_error)?;
        let _download = self.store.lock_download().map_err(lock_error)?;
        // Keep the stage stable while hashing without blocking readers and writers of state.json.
        let verified_stage = if let Action::Skip {
            version,
            stage_id: Some(id),
        } = &action
        {
            let state = self.store.load_state().map_err(lock_error)?;
            require_idle(&state)?;
            let stage = self
                .stage(&state)
                .filter(|stage| {
                    stage.id == *id
                        && store::version_key(&stage.manifest.version).as_deref()
                            == Some(version.as_str())
                })
                .ok_or("stale_stage")?;
            let path = self.store.staged_exe_path(id).map_err(lock_error)?;
            if !store::open_regular(&path, false)
                .and_then(update_helper::sha256_regular)
                .is_ok_and(|digest| digest == stage.manifest.exe.sha256)
            {
                return Err("stale_stage".into());
            }
            Some((stage.id, stage.manifest.exe.bytes))
        } else {
            None
        };
        self.store
            .modify_state_then(
                |state| {
                    check_bridge()?;
                    require_idle(state)?;
                    let Action::Skip { version, stage_id } = action else {
                        let changed = !state.skipped_versions.is_empty();
                        if changed {
                            state.skipped_versions.clear();
                            state.last_check_result = None;
                            state.next_check_at = None;
                        }
                        return Ok((None, changed));
                    };
                    if let Some((id, bytes)) = verified_stage {
                        if !state.staged.as_ref().is_some_and(|stage| {
                            stage.id == id
                                && stage.manifest.exe.bytes == bytes
                                && matches!(self.store.stage_matches_size(stage), Ok(true))
                        }) {
                            return Err("stale_stage".into());
                        }
                    } else {
                        self.skip_binding(state, &version, stage_id.as_deref())?;
                    }
                    let matching = |manifest: &ManifestV1| {
                        store::version_key(&manifest.version).as_deref() == Some(version.as_str())
                    };
                    let unlink = if state
                        .staged
                        .as_ref()
                        .is_some_and(|stage| matching(&stage.manifest))
                    {
                        state.staged.take().map(|stage| stage.id)
                    } else {
                        None
                    };
                    if state.discovered.as_ref().is_some_and(matching) {
                        state.discovered = None;
                    }
                    state.skipped_versions.push(version);
                    state.progress = None;
                    state.last_check_result = None;
                    if !matches!(
                        state.activity,
                        UpdateActivity::Backoff
                            | UpdateActivity::Failed
                            | UpdateActivity::RolledBack
                    ) {
                        state.activity = if self.stage(state).is_some() {
                            UpdateActivity::Staged
                        } else if self.available(state).is_some() {
                            UpdateActivity::Available
                        } else {
                            UpdateActivity::Idle
                        };
                    }
                    Ok((unlink, true))
                },
                |unlink| {
                    if let Some(id) = unlink {
                        if let Err(error) = self.store.remove_staged_download(&id) {
                            log_cleanup_error(error);
                        }
                    }
                },
            )
            .map_err(|error| match error.as_str() {
                "stale_bridge" => OperationError::Rejected("stale_bridge"),
                "stale_stage" => OperationError::Rejected("stale_stage"),
                "stale_candidate" => OperationError::Rejected("stale_candidate"),
                "update_busy" => OperationError::Rejected("update_busy"),
                "update_recovery_required" => OperationError::Rejected("update_recovery_required"),
                _ => lock_error(error),
            })
    }

    async fn check_once(
        &self,
        app: &AppHandle,
        shell: &HubShell,
        manual: bool,
    ) -> Result<(), OperationError> {
        let feed = self.feed.as_ref().ok_or("update_feed_unavailable")?;
        let config = &self.config.updater;
        let result = match feed
            .check_for_updates(
                &self.store,
                &self.current,
                config,
                manual,
                |state| stage_usable(&self.store, state, &self.current, config.update_channel),
                |error| shell.log(&format!("unusable stage cleanup deferred: {error}")),
            )
            .await
        {
            Ok(Some(candidate))
                if config.auto_download
                    && self
                        .store
                        .load_state()
                        .ok()
                        .and_then(|state| self.available(&state))
                        .as_ref()
                        == Some(&candidate) =>
            {
                self.download_candidate(app, candidate).await
            }
            Ok(_) => Ok(()),
            Err(error) => Err(match error.code {
                "update_lock_busy" | "update_check_suspended" => "update_busy".into(),
                code => OperationError::Failed(code, error.to_string()),
            }),
        };
        if matches!(&result, Err(OperationError::Rejected("update_busy"))) {
            return result;
        }
        let scheduled = self.schedule_check();
        result.and(scheduled)
    }

    async fn download_candidate(
        &self,
        app: &AppHandle,
        candidate: ManifestV1,
    ) -> Result<(), OperationError> {
        let feed = self.feed.as_ref().ok_or("update_feed_unavailable")?;
        let state = self
            .store
            .load_state()
            .map_err(|_| "update_state_unavailable")?;
        require_idle(&state)?;
        if backoff_pending(&state) {
            return Err("update_backoff".into());
        }
        if self.available(&state).as_ref() != Some(&candidate) {
            return Err("stale_candidate".into());
        }
        let stage = feed
            .download_and_stage(
                &self.store,
                &candidate,
                &self.current,
                self.config.updater.update_channel,
            )
            .await
            .map_err(|error| match error.code {
                "download_no_longer_eligible" | "staging_no_longer_eligible" => {
                    "stale_candidate".into()
                }
                "update_lock_busy" => "update_busy".into(),
                code => OperationError::Failed(code, error.to_string()),
            })?;
        desktop_toast::update_staged(app, &stage.id, &stage.manifest.version);
        Ok(())
    }

    fn schedule_check(&self) -> Result<(), OperationError> {
        self.store
            .modify_state(|state| {
                if state.activity != UpdateActivity::Backoff && require_idle(state).is_ok() {
                    let interval =
                        u64::from(self.config.updater.update_check_interval_minutes) * 60;
                    let digest = update_helper::sha256_hex(
                        self.store.updates_dir().to_string_lossy().as_bytes(),
                    );
                    let seed = u64::from_str_radix(&digest[..8], 16).unwrap_or_default();
                    state.next_check_at = Some(store::timestamp_after(Duration::from_secs(
                        interval + seed % (interval / 10 + 1),
                    )));
                }
                Ok(())
            })
            .map_err(|error| OperationError::Failed("update_state_write_failed", error))
    }

    pub fn apply_at_cold_launch(&self, shell: &HubShell, boot: &Boot) {
        if !cold_enabled(boot, &self.config) {
            return;
        }
        let result: Result<(), String> = (|| {
            let state = self.store.load_state()?;
            let Some(stage) = self.stage(&state) else {
                return Ok(());
            };
            if state.last_result.is_some_and(|result| {
                result.outcome == UpdateOutcome::RolledBack
                    && Notifications::load(&self.store).update.as_deref()
                        != Some(&notification_key(&result))
            }) {
                // Show an outstanding rollback warning before another attempt can replace it.
                return Ok(());
            }
            let port = hub_config::configured_port(&self.config)?;
            let _data = cold_endpoint(self.store.portable_root(), port)?;
            let found = self.inspect(&Selection::Stage(StageRef::from(&stage)))?;
            let candidate = self.examine(found, probe)?;
            let mut attempt =
                Prepared::new(&self.store, candidate, port, None, UpdateSource::Cold)?;
            attempt.reserve()?;
            if let Err(error) = attempt.arm() {
                attempt.fail("helper_launch_failed");
                return Err(error);
            }
            shell.log("cold-launch update helper started");
            // Exit this process while still holding data.lock. Windows releases it on exit.
            std::process::exit(0);
        })();
        if let Err(error) = result {
            shell.log(&format!("cold-launch update deferred: {error}"));
        }
    }
}

/// What the hub says about the restart `id` it came up from, or `None` when it did not carry that
/// one through. It settles its restart before it answers anything.
async fn settled(api: &HubApi, id: &str) -> Option<Settled> {
    for _ in 0..5 {
        match api.receipt(id).await {
            Ok(receipt) => return Settled::read(&receipt),
            Err(_) => tokio::time::sleep(WATCH_INTERVAL).await,
        }
    }
    None
}

fn busy_activity(activity: UpdateActivity) -> bool {
    matches!(
        activity,
        UpdateActivity::Checking
            | UpdateActivity::Downloading
            | UpdateActivity::Verifying
            | UpdateActivity::Applying
    )
}

fn cold_enabled(boot: &Boot, config: &FileConfig) -> bool {
    *boot == Boot::Normal
        && config.updater_config_error.is_none()
        && config.updater.auto_apply_on_restart
}

fn stage_usable(
    store: &UpdateStore,
    state: &UpdateState,
    current: &Version,
    channel: store::UpdateChannel,
) -> Result<bool, String> {
    let Some(stage) = state.staged.as_ref() else {
        return Ok(false);
    };
    if !store::is_eligible(
        &stage.manifest.validate()?,
        current,
        channel,
        &state.failed_versions,
        &state.skipped_versions,
    ) {
        return Ok(false);
    }
    store.stage_matches_size(stage)
}

fn match_stage(
    stage: Option<StagedUpdate>,
    reference: &StageRef,
) -> Result<StagedUpdate, &'static str> {
    stage
        .filter(|stage| StageRef::from(stage) == *reference)
        .ok_or("stale_stage")
}

fn epoch_now() -> i64 {
    update_helper::now_secs() as i64
}

fn backoff_pending(state: &UpdateState) -> bool {
    state.activity == UpdateActivity::Backoff
        && state
            .next_check_at
            .as_deref()
            .and_then(store::timestamp_seconds)
            .is_some_and(|at| at > epoch_now())
}

/// Claim the data directory and check that nobody uses the port. The hub of another copy, or one
/// that an earlier run left behind, holds at least one of the two.
fn cold_endpoint(root: &Path, port: u16) -> Result<File, String> {
    let lock = store::lock_exclusive(&root.join("data.lock"), Duration::ZERO)?;
    std::net::TcpListener::bind((std::net::Ipv4Addr::LOCALHOST, port)).map_err(|_| {
        port_occupier(port).map_or("update_port_busy".into(), |occupier| {
            format!("端口 {port} 已被{occupier}占用")
        })
    })?;
    Ok(lock)
}

fn canonical_local(path: &Path) -> Result<PathBuf, String> {
    use std::path::{Component, Prefix};
    use windows_sys::Win32::Storage::FileSystem::GetDriveTypeW;

    // Check the original components before canonicalization can hide a junction.
    store::safe_metadata(path)?;
    let absolute = fs::canonicalize(path).map_err(|_| "update_path_unavailable")?;
    let text = absolute.to_str().ok_or("invalid_update_path")?;
    let path = PathBuf::from(text.strip_prefix(r"\\?\").unwrap_or(text));
    let Some(Component::Prefix(prefix)) = path.components().next() else {
        return Err("nonlocal_update_path".into());
    };
    let Prefix::Disk(drive) = prefix.kind() else {
        return Err("nonlocal_update_path".into());
    };
    if path.components().skip(2).any(|component| {
        let name = component.as_os_str().to_string_lossy();
        name.ends_with(['.', ' '])
            || name
                .chars()
                .any(|ch| ch.is_control() || matches!(ch, ':' | '*' | '?' | '"' | '<' | '>' | '|'))
    }) {
        return Err("invalid_update_path".into());
    }
    let drive_root = [u16::from(drive), b':' as u16, b'\\' as u16, 0];
    if !matches!(unsafe { GetDriveTypeW(drive_root.as_ptr()) }, 2 | 3 | 6) {
        return Err("nonlocal_update_path".into());
    }
    Ok(path)
}

fn current_exe() -> Result<PathBuf, String> {
    canonical_local(&std::env::current_exe().map_err(|_| "current_exe_unavailable")?)
}

fn validate_exe_name(path: &Path) -> Result<(), String> {
    if !path
        .extension()
        .and_then(|ext| ext.to_str())
        .is_some_and(|ext| ext.eq_ignore_ascii_case("exe"))
        || path
            .file_name()
            .and_then(|name| name.to_str())
            .is_none_or(|name| name.to_ascii_lowercase().starts_with(".hub-update-"))
    {
        return Err("invalid_update_exe_path".into());
    }
    Ok(())
}

fn is_dist(path: &Path) -> bool {
    let mut previous_is_desktop = false;
    for component in path.components() {
        let name = component.as_os_str().to_string_lossy();
        if previous_is_desktop && name.eq_ignore_ascii_case("dist") {
            return true;
        }
        previous_is_desktop = name.eq_ignore_ascii_case("desktop");
    }
    false
}

#[derive(Clone)]
enum Selection {
    Stage(StageRef),
    /// Ask for a file in a dialog this process opens.
    Pick,
    Local {
        path: PathBuf,
        sha256: Option<String>,
    },
}

enum Origin {
    /// Downloaded and checked against a release manifest.
    Staged(StageRef),
    /// Named by the user. `digest_checked`: a digest came with it and matched.
    Local { digest_checked: bool },
}

/// Everything known about an EXE without running it. It cannot change while this exists.
struct Inspected {
    exe: PinnedExe,
    bytes: u64,
    target: PathBuf,
    old_sha: String,
    /// What the file says about itself, for a person to read.
    file_version: String,
    origin: Origin,
}

/// An EXE that ran once and answered as a build this app can hand over to. Still the same bytes.
struct VerifiedCandidate {
    exe: PinnedExe,
    bytes: u64,
    target: PathBuf,
    old_sha: String,
    build: BuildInfo,
    stage_id: Option<String>,
}

type Probe = fn(&PinnedExe, Option<&str>) -> Result<BuildInfo, String>;

fn probe(exe: &PinnedExe, version: Option<&str>) -> Result<BuildInfo, String> {
    update_feed::probe_build_info(exe, version).map_err(|error| error.to_string())
}

/// What the common refusals of a candidate mean to the user.
fn explain(code: &str) -> &str {
    match code {
        "not_a_hub_exe" => "所选文件不是 MCP Agent Hub 便携版，没有运行它",
        "update_sha256_mismatch" => "文件的 SHA-256 与给出的摘要不符，没有运行它",
        "same_update_exe" => "所选文件与当前程序相同",
        "failed_update_version" => "这个版本上次升级失败，不会再次使用",
        other => other,
    }
}

/// An explicitly selected local EXE bypasses skipped versions and still honors failed versions.
fn validate_candidate_version(
    state: &UpdateState,
    version: &Version,
    staged: bool,
) -> Result<(), &'static str> {
    if state
        .failed_versions
        .contains_key(&store::strip_build_metadata(version))
    {
        return Err("failed_update_version");
    }
    if staged && store::is_excluded(version, &state.failed_versions, &state.skipped_versions) {
        return Err("stale_stage");
    }
    Ok(())
}

impl UpdateController {
    /// Find the EXE and look at it. Nothing runs it here.
    fn inspect(&self, selection: &Selection) -> Result<Inspected, String> {
        let target = current_exe()?;
        validate_exe_name(&target)?;
        if is_dist(&target) {
            return Err("update_target_in_desktop_dist".into());
        }
        let target_identity = store::file_identity(&target)?;
        let metadata = store::safe_metadata(&target)?.ok_or("current_exe_unavailable")?;
        if metadata.permissions().readonly() {
            return Err("update_target_read_only".into());
        }
        if store::safe_metadata(&update_helper::backup_exe_path(&target))?.is_some() {
            return Err("unowned_update_backup".into());
        }
        let state = self.store.load_state()?;
        if state.active_attempt.is_some() || state.activity == UpdateActivity::RecoveryRequired {
            return Err("update_attempt_in_progress".into());
        }
        let (path, stage, expected_sha) = match selection {
            Selection::Stage(reference) => {
                let stage = match_stage(self.stage(&state), reference)?;
                let (_, path) = self.store.download_paths(&stage.id)?;
                let sha = stage.manifest.exe.sha256.clone();
                (path, Some(stage), Some(sha))
            }
            Selection::Local { path, sha256 } => (path.clone(), None, sha256.clone()),
            Selection::Pick => return Err("missing_update_exe".into()),
        };
        let path = canonical_local(&path)?;
        validate_exe_name(&path)?;
        if is_dist(&path) {
            return Err("update_source_in_desktop_dist".into());
        }
        if store::file_identity(&path)? == target_identity {
            return Err("same_update_exe".into());
        }
        let size = store::safe_metadata(&path)?.map_or(0, |meta| meta.len());
        if !(1..=store::MAX_EXE_BYTES).contains(&size) {
            return Err("invalid_update_exe_size".into());
        }
        let exe = PinnedExe::open(&path)?;
        let bytes = exe.bytes()?;
        if stage
            .as_ref()
            .map_or(size, |stage| stage.manifest.exe.bytes)
            != bytes
        {
            return Err("invalid_update_exe_size".into());
        }
        let expected_sha = match expected_sha {
            None => local_sidecar_digest(&path)?,
            given => given,
        };
        if expected_sha
            .as_deref()
            .is_some_and(|expected| expected != exe.sha256())
        {
            return Err("update_sha256_mismatch".into());
        }
        let (origin, file_version) = match &stage {
            Some(stage) => (
                Origin::Staged(StageRef::from(stage)),
                stage.manifest.version.clone(),
            ),
            None => {
                let info = windows_process::version_info(&path)
                    .filter(|info| info.product.starts_with(PRODUCT_NAME))
                    .ok_or("not_a_hub_exe")?;
                let digest_checked = expected_sha.is_some();
                (Origin::Local { digest_checked }, info.file_version)
            }
        };
        let old_sha = update_helper::sha256_file(&target)?;
        if exe.sha256() == old_sha {
            return Err("same_update_exe".into());
        }
        Ok(Inspected {
            exe,
            bytes,
            target,
            old_sha,
            file_version,
            origin,
        })
    }

    /// Run the EXE to learn what it is. The caller answers for its origin.
    fn examine(&self, found: Inspected, probe: Probe) -> Result<VerifiedCandidate, String> {
        let stage = match found.origin {
            Origin::Staged(stage) => Some(stage),
            Origin::Local { .. } => None,
        };
        let build = probe(&found.exe, stage.as_ref().map(|s| s.version.as_str()))?;
        let version = Version::parse(&build.version).map_err(|_| "invalid_update_version")?;
        validate_candidate_version(&self.store.load_state()?, &version, stage.is_some())?;
        Ok(VerifiedCandidate {
            exe: found.exe,
            bytes: found.bytes,
            target: found.target,
            old_sha: found.old_sha,
            build,
            stage_id: stage.map(|stage| stage.stage_id),
        })
    }

    /// The only way to an EXE from outside a release: look, ask, and only then run it. `Ok(None)`
    /// when the user declined.
    async fn admit<F: Future<Output = Result<bool, OperationError>>>(
        self: &Arc<Self>,
        selection: Selection,
        ask: impl FnOnce(&Inspected) -> F,
        probe: Probe,
    ) -> Result<Option<VerifiedCandidate>, OperationError> {
        let updater = self.clone();
        let found = blocking(move || updater.inspect(&selection)).await?;
        if !ask(&found).await? {
            return Ok(None);
        }
        let updater = self.clone();
        blocking(move || updater.examine(found, probe))
            .await
            .map(Some)
    }
}

async fn blocking<T: Send + 'static>(
    work: impl FnOnce() -> Result<T, String> + Send + 'static,
) -> Result<T, OperationError> {
    tokio::task::spawn_blocking(work)
        .await
        .unwrap_or_else(|_| Err("update_preflight_failed".into()))
        .map_err(|detail| match detail.as_str() {
            "stale_stage" => OperationError::Rejected("stale_stage"),
            "update_lock_busy" | "update_attempt_in_progress" => {
                OperationError::Rejected("update_busy")
            }
            _ => OperationError::Failed("update_prepare_failed", detail),
        })
}

fn local_sidecar_digest(path: &Path) -> Result<Option<String>, String> {
    let sidecar = path.with_file_name(format!(
        "{}.sha256",
        path.file_name()
            .ok_or("invalid_update_exe_path")?
            .to_string_lossy(),
    ));
    if store::safe_metadata(&sidecar)?.is_none() {
        return Ok(None);
    }
    let mut text = String::new();
    store::open_regular(&sidecar, false)?
        .take(4097)
        .read_to_string(&mut text)
        .map_err(|_| "invalid_update_sha256_sidecar")?;
    let digest = text
        .split_whitespace()
        .next()
        .unwrap_or_default()
        .to_ascii_lowercase();
    if text.len() > 4096 || !store::is_digest(&digest) {
        return Err("invalid_update_sha256_sidecar".into());
    }
    Ok(Some(digest))
}

struct Prepared {
    store: UpdateStore,
    journal: AttemptJournal,
    dir: PathBuf,
    plan_path: PathBuf,
    helper: PathBuf,
    files: Vec<PathBuf>,
    locks: Option<(File, File)>,
}

impl Prepared {
    fn new(
        store: &UpdateStore,
        candidate: VerifiedCandidate,
        port: u16,
        hub: Option<ProcessIdentity>,
        source: UpdateSource,
    ) -> Result<Self, String> {
        let locks = (store.lock_apply()?, store.lock_download()?);
        let state = store.load_state()?;
        if state.active_attempt.is_some() || state.activity == UpdateActivity::RecoveryRequired {
            return Err("update_attempt_in_progress".into());
        }
        let version =
            Version::parse(&candidate.build.version).map_err(|_| "invalid_update_version")?;
        validate_candidate_version(&state, &version, candidate.stage_id.is_some())?;
        if candidate.stage_id.as_ref().is_some_and(|id| {
            !state.staged.as_ref().is_some_and(|stage| {
                stage.id == *id
                    && stage.manifest.version == candidate.build.version
                    && stage.manifest.exe.sha256 == candidate.build.exe_sha256
                    && stage.manifest.exe.bytes == candidate.bytes
            })
        }) {
            return Err("stale_stage".into());
        }
        let app = windows_process::process_identity(std::process::id())
            .ok_or("missing_update_app_identity")?;
        let restart_id = store::new_update_id()?;
        let dir = store.attempt_dir(&restart_id)?;
        let parent = dir.parent().ok_or("invalid_attempt_path")?;
        store::safe_metadata(parent)?;
        fs::create_dir_all(parent).map_err(|_| "update_attempt_create_failed")?;
        fs::create_dir(&dir).map_err(|_| "update_attempt_create_failed")?;
        let helper = dir.join("helper.exe");
        let plan_path = dir.join("restart_plan.json");
        let target = candidate.target;
        let staged = update_helper::staged_exe_path(&target, &restart_id);
        let backup = update_helper::backup_exe_path(&target);
        let now = update_helper::now_secs().floor();
        let plan = RestartPlanV2 {
            version: update_helper::UPDATE_PLAN_VERSION,
            restart_id: restart_id.clone(),
            mode: "replace-exe".into(),
            requested_at: now,
            expires_at: now + update_helper::RESTART_PLAN_TTL_SECS,
            port,
            app_pid: app.pid,
            app_creation_time: app.creation_time,
            hub_pid: hub.map_or(0, |p| p.pid),
            hub_creation_time: hub.map_or(0, |p| p.creation_time),
            data_dir: Some(store.portable_root().join("data")),
            target_exe: Some(target.clone()),
            old_exe_sha256: Some(candidate.old_sha.clone()),
            new_exe: Some(candidate.exe.path().to_owned()),
            new_exe_sha256: Some(candidate.build.exe_sha256.clone()),
            staged_exe: Some(staged.clone()),
            backup_exe: Some(backup.clone()),
            source,
            from_version: CURRENT.into(),
            to_version: candidate.build.version,
            stage_id: candidate.stage_id,
            new_exe_bytes: candidate.bytes,
            expected_payload_id: candidate.build.payload_id,
        };
        let mut attempt = Self {
            store: store.clone(),
            dir,
            plan_path,
            helper,
            files: Vec::new(),
            locks: Some(locks),
            journal: AttemptJournal {
                schema_version: 1,
                restart_id,
                phase: AttemptPhase::Prepared,
                plan,
                helper: None,
                replacement: None,
                updated_at: store::now_timestamp(),
                error: None,
            },
        };
        if store::safe_metadata(&backup)?.is_some() {
            return Err("unowned_update_backup".into());
        }
        attempt.copy(&candidate.exe, staged)?;
        let running = PinnedExe::expect(&target, &candidate.old_sha, "old_exe_sha256_mismatch")?;
        attempt.copy(&running, attempt.helper.clone())?;
        Ok(attempt)
    }

    fn copy(&mut self, exe: &PinnedExe, to: PathBuf) -> Result<(), String> {
        // Only a file made here is ours to remove: the copy fails when one already exists.
        let copied = exe.copy_to(&to);
        if copied != Err("update_copy_create_failed".into()) {
            self.files.push(to);
        }
        copied
    }

    fn reserve(&mut self) -> Result<(), String> {
        self.store.write_journal(&self.journal)?;
        self.files.push(self.dir.join("journal.json"));
        update_helper::write_restart_plan_v2(&self.plan_path, &self.journal.plan)?;
        self.files.push(self.plan_path.clone());
        self.store.modify_state(|state| {
            if state.active_attempt.is_some() || state.activity == UpdateActivity::RecoveryRequired
            {
                return Err("update_attempt_in_progress".into());
            }
            if self.journal.plan.stage_id.is_some() {
                let version = Version::parse(&self.journal.plan.to_version)
                    .map_err(|_| "invalid_update_version")?;
                if store::is_excluded(&version, &state.failed_versions, &state.skipped_versions) {
                    return Err("stale_stage".into());
                }
            }
            state.active_attempt = Some(self.journal.restart_id.clone());
            state.activity = UpdateActivity::Applying;
            state.progress = None;
            state.last_error = None;
            Ok(())
        })
    }

    fn authorize(&mut self) -> Result<(), String> {
        self.journal.phase = AttemptPhase::Authorized;
        self.journal.updated_at = store::now_timestamp();
        self.store.write_journal(&self.journal)
    }

    fn launch(&mut self) -> Result<(), String> {
        let helper = PinnedExe::expect(
            &self.helper,
            self.journal
                .plan
                .old_exe_sha256
                .as_deref()
                .unwrap_or_default(),
            "update_helper_sha256_mismatch",
        )?;
        // The detached helper acquires apply.lock as soon as it starts.
        self.locks.take();
        update_helper::launch_detached_helper(&helper, &self.plan_path)?;
        self.files.clear();
        Ok(())
    }

    fn arm(&mut self) -> Result<(), String> {
        self.authorize()?;
        self.launch()
    }

    fn release_reservation(&self) -> Result<(), String> {
        self.store.modify_state(|state| {
            if state.active_attempt.as_deref() == Some(&self.journal.restart_id) {
                state.active_attempt = None;
                state.activity = resting_activity(state);
            }
            Ok(())
        })
    }

    fn fail(&mut self, code: &str) {
        self.journal.phase = AttemptPhase::Failed;
        self.journal.error = Some(code.into());
        self.journal.updated_at = store::now_timestamp();
        let _ = self.store.write_journal(&self.journal);
        self.files.retain(|p| p != &self.dir.join("journal.json"));
        let _ = record_outcome(
            &self.store,
            &self.journal,
            UpdateOutcome::Failed,
            code,
            false,
        );
    }
}

impl Drop for Prepared {
    fn drop(&mut self) {
        for file in self.files.iter().rev() {
            let _ = fs::remove_file(file);
        }
        let _ = fs::remove_dir(&self.dir);
    }
}

fn resting_activity(state: &UpdateState) -> UpdateActivity {
    if state.staged.is_some() {
        UpdateActivity::Staged
    } else if state.discovered.is_some() {
        UpdateActivity::Available
    } else {
        UpdateActivity::Idle
    }
}

fn record_outcome(
    store: &UpdateStore,
    journal: &AttemptJournal,
    outcome: UpdateOutcome,
    code: &str,
    keep_active: bool,
) -> Result<(), String> {
    store.modify_state(|state| {
        if state.active_attempt.as_deref() != Some(&journal.restart_id) {
            return Ok(());
        }
        if !keep_active {
            state.active_attempt = None;
        }
        state.activity = match outcome {
            UpdateOutcome::Committed => UpdateActivity::Idle,
            UpdateOutcome::Failed => UpdateActivity::Failed,
            UpdateOutcome::RolledBack => UpdateActivity::RolledBack,
            UpdateOutcome::RecoveryRequired => UpdateActivity::RecoveryRequired,
        };
        let candidate_failed = Version::parse(&journal.plan.to_version).is_ok_and(|version| {
            state
                .failed_versions
                .contains_key(&store::strip_build_metadata(&version))
        });
        if (outcome == UpdateOutcome::Committed || candidate_failed)
            && outcome != UpdateOutcome::RecoveryRequired
            && state
                .staged
                .as_ref()
                .is_some_and(|s| Some(&s.id) == journal.plan.stage_id.as_ref())
        {
            state.staged = None;
        }
        state.progress = None;
        let now = store::now_timestamp();
        state.last_error = (!code.is_empty()).then(|| UpdateErrorRecord {
            code: code.into(),
            at: now.clone(),
        });
        state.last_result = Some(UpdateOutcomeRecord {
            restart_id: journal.restart_id.clone(),
            outcome,
            from_version: journal.plan.from_version.clone(),
            to_version: journal.plan.to_version.clone(),
            at: now,
        });
        Ok(())
    })
}

fn reconcile_startup(store: &UpdateStore, root: &Path) -> Result<(), String> {
    let _apply = store.lock_apply()?;
    let _data = store::lock_exclusive(&root.join("data.lock"), Duration::ZERO)?;
    let state = store.load_state()?;
    let Some(id) = state.active_attempt else {
        if matches!(
            state.activity,
            UpdateActivity::Checking | UpdateActivity::Downloading | UpdateActivity::Verifying
        ) {
            let _download = store.lock_download()?;
            store.modify_state(|state| {
                state.activity = resting_activity(state);
                state.progress = None;
                Ok(())
            })?;
        }
        return Ok(());
    };
    let mut journal = store.read_journal(&id)?.ok_or("missing_update_journal")?;
    let plan = &journal.plan;
    let owner = ProcessIdentity {
        pid: plan.app_pid,
        creation_time: plan.app_creation_time,
    };
    if [Some(owner), journal.helper, journal.replacement]
        .into_iter()
        .flatten()
        .any(windows_process::process_is_alive)
    {
        return Err("update_owner_running".into());
    }
    let target = current_exe()?;
    if plan.target_exe.as_deref() != Some(&target) {
        return Err("update_target_mismatch".into());
    }
    let staged = update_helper::staged_exe_path(&target, &id);
    let backup = update_helper::backup_exe_path(&target);
    let hash = update_helper::sha256_file(&target)?;
    let old_intact = plan.old_exe_sha256.as_deref() == Some(&hash);
    let outcome = match journal.phase {
        AttemptPhase::Prepared | AttemptPhase::Authorized | AttemptPhase::Swapping
            if old_intact && store::safe_metadata(&backup)?.is_none() =>
        {
            UpdateOutcome::Failed
        }
        AttemptPhase::Failed if old_intact => UpdateOutcome::Failed,
        AttemptPhase::RolledBack if old_intact => UpdateOutcome::RolledBack,
        AttemptPhase::Committed if plan.new_exe_sha256.as_deref() == Some(&hash) => {
            UpdateOutcome::Committed
        }
        _ => {
            let cause = journal.error.as_deref().unwrap_or("interrupted_update");
            record_outcome(
                store,
                &journal,
                UpdateOutcome::RecoveryRequired,
                cause,
                true,
            )?;
            return Err("update_recovery_required".into());
        }
    };
    let code = if outcome == UpdateOutcome::Failed {
        journal.phase = AttemptPhase::Failed;
        journal.updated_at = store::now_timestamp();
        journal
            .error
            .get_or_insert_with(|| "interrupted_update".into())
            .clone()
    } else {
        journal.error.clone().unwrap_or_default()
    };
    store.write_journal(&journal)?;
    if update_helper::sha256_file(&staged).ok().as_ref() == journal.plan.new_exe_sha256.as_ref() {
        let _ = fs::remove_file(staged);
    }
    if matches!(
        outcome,
        UpdateOutcome::Committed | UpdateOutcome::RolledBack
    ) && update_helper::sha256_file(&backup).ok().as_ref()
        == journal.plan.old_exe_sha256.as_ref()
    {
        let _ = fs::remove_file(backup);
    }
    record_outcome(store, &journal, outcome, &code, false)
}

/// Decode an action of the page. It can name a version or a stage, never a file.
fn console_action(request: UpdateRequest) -> Option<Action> {
    match (request.action.as_str(), request.stage_id, request.version) {
        ("check", None, None) => Some(Action::Check { manual: true }),
        ("download", None, Some(version)) if Version::parse(&version).is_ok() => {
            Some(Action::Download(version))
        }
        ("apply", Some(stage_id), Some(version))
            if store::is_id(&stage_id) && Version::parse(&version).is_ok() =>
        {
            Some(Action::Apply(
                Selection::Stage(StageRef { stage_id, version }),
                UpdateSource::Console,
            ))
        }
        ("choose_local", None, None) => Some(Action::Apply(Selection::Pick, UpdateSource::Console)),
        ("skip_version", stage_id, Some(version))
            if stage_id.as_deref().is_none_or(store::is_id) =>
        {
            Some(Action::Skip {
                version: store::version_key(&version)?,
                stage_id,
            })
        }
        ("clear_skipped_versions", None, None) => Some(Action::Clear),
        _ => None,
    }
}

async fn pick_local_exe(app: &AppHandle) -> Option<PathBuf> {
    let (tx, rx) = tokio::sync::oneshot::channel();
    app.dialog()
        .file()
        .set_title("选择新版本的 MCP Agent Hub 程序")
        .add_filter("可执行文件", &["exe"])
        .pick_file(move |path| {
            let _ = tx.send(path);
        });
    rx.await.ok()??.into_path().ok()
}

enum ApplyError {
    Prepare(String),
    Restart(RestartError),
    /// The hub is gone, but not verifiably through this restart.
    Stopped(StopReport),
    Helper(String),
}

impl ApplyError {
    fn code(&self) -> &'static str {
        match self {
            Self::Prepare(_) => "update_prepare_failed",
            Self::Restart(RestartError::SessionCountChanged) => "live_session_count_changed",
            Self::Restart(RestartError::Unconfirmed) => "restart_unconfirmed",
            Self::Restart(RestartError::Refused(_)) => "restart_refused",
            Self::Stopped(_) => "hub_restart_incomplete",
            Self::Helper(_) => "helper_launch_failed",
        }
    }

    fn message(&self) -> String {
        match self {
            Self::Prepare(error) => format!("无法准备更新：{error}"),
            Self::Restart(error) => error.to_string(),
            Self::Stopped(report) => {
                format!("Hub 已停止，但没有确认本次重启（{report}）。程序没有替换，当前版本将重新启动 Hub")
            }
            Self::Helper(error) => format!("升级助手未启动，当前版本将恢复 Hub：{error}"),
        }
    }
}

impl UpdateController {
    pub fn prompt_stage(
        self: &Arc<Self>,
        app: &AppHandle,
        shell: &Arc<HubShell>,
        stage: StageRef,
        source: UpdateSource,
    ) {
        self.start_tray_action(app, shell, Action::Apply(Selection::Stage(stage), source));
    }

    /// Upgrade offline to an EXE the user picks.
    pub fn choose_local(self: &Arc<Self>, app: &AppHandle, shell: &Arc<HubShell>) {
        self.start_tray_action(
            app,
            shell,
            Action::Apply(Selection::Pick, UpdateSource::Tray),
        );
    }

    async fn confirm_and_apply(
        self: &Arc<Self>,
        app: &AppHandle,
        shell: &Arc<HubShell>,
        hub: &UpdateHub,
        selection: Selection,
        source: UpdateSource,
    ) -> Result<OperationOutcome, OperationError> {
        let selection = match selection {
            Selection::Pick => match pick_local_exe(app).await {
                Some(path) => Selection::Local { path, sha256: None },
                None => return Ok(OperationOutcome::Cancelled),
            },
            chosen => chosen,
        };
        self.upgrade(app, shell, hub, selection, source, true, |_| Ok(()))
            .await
    }

    /// Check, ask, prepare, stop the hub and hand over to the helper. `note` hears of each step
    /// before it happens and can still stop it.
    #[allow(clippy::too_many_arguments)]
    async fn upgrade(
        self: &Arc<Self>,
        app: &AppHandle,
        shell: &Arc<HubShell>,
        hub: &UpdateHub,
        selection: Selection,
        source: UpdateSource,
        consent: bool,
        note: impl Fn(Step<'_>) -> Result<(), OperationError>,
    ) -> Result<OperationOutcome, OperationError> {
        let live = async || {
            hub.api
                .summary(None)
                .await
                .map(|summary| summary.counts.live)
                .map_err(|error| {
                    OperationError::Failed(
                        "restart_preview_failed",
                        format!("无法获取活跃会话数量：{error}"),
                    )
                })
        };
        let count = live().await?;
        let ask = |found: &Inspected| {
            let question = consent.then(|| replacement_question(found, count));
            let noted = question.as_ref().map_or(Ok(()), |_| note(Step::Confirming));
            async move {
                noted?;
                Ok(match question {
                    Some(text) => confirm(app, "优雅重启并升级", &text, "重启并升级").await,
                    None => true,
                })
            }
        };
        let Some(candidate) = self.admit(selection, ask, probe).await? else {
            return Ok(OperationOutcome::Cancelled);
        };
        let _ops = shell.ops.lock().await;
        require_bridge(shell, &hub.bridge_id)?;
        let mut attempt = self.prepare(candidate, hub, source).await?;
        let id = attempt.journal.restart_id.clone();
        note(Step::Applying(&id))?;
        let request = RestartRequest {
            id: &id,
            expected_live_session_count: consent.then_some(count),
        };
        self.apply_prepared(app, shell, hub, &mut attempt, &request)
            .await
            .map_err(|error| OperationError::Failed(error.code(), error.message()))?;
        Ok(OperationOutcome::Handoff)
    }

    async fn prepare(
        &self,
        candidate: VerifiedCandidate,
        hub: &UpdateHub,
        source: UpdateSource,
    ) -> Result<Prepared, OperationError> {
        let (store, port, process) = (self.store.clone(), hub.port, hub.process);
        blocking(move || Prepared::new(&store, candidate, port, Some(process), source)).await
    }

    /// The caller holds the shell operation lock across preflight, Hub stop, and helper handoff.
    async fn apply_prepared(
        &self,
        app: &AppHandle,
        shell: &Arc<HubShell>,
        hub: &UpdateHub,
        attempt: &mut Prepared,
        request: &RestartRequest<'_>,
    ) -> Result<(), ApplyError> {
        attempt.reserve().map_err(ApplyError::Prepare)?;
        self.publish(app, shell, &hub.bridge_id);
        shell.set_restarting(
            app,
            "正在重启并升级…",
            &format!("v{}", attempt.journal.plan.to_version),
        );
        let stopped = shell.stop_owned_for_restart(request).await;
        if let Err(error) = &stopped {
            if let Err(error) = attempt.release_reservation() {
                shell.log(&format!("could not clear refused update attempt: {error}"));
                // Keep the journal available for reconciliation.
                attempt
                    .files
                    .retain(|p| p != &attempt.dir.join("journal.json"));
            }
            shell.abort_planned_stop(Some(app), &error.to_string());
        }
        let report = stopped.map_err(ApplyError::Restart)?;
        if let Err(error) = hand_over(&report, || attempt.arm()) {
            attempt.fail(error.code());
            shell.start_locked(app).await;
            shell.settle_restart(request.id).await;
            return Err(error);
        }
        shell.log("update helper launched");
        Ok(())
    }
}

/// A replacement starts only from a hub that verifiably stopped for it: accepted, exited with the
/// restart code by itself, and gone from its port.
fn hand_over(
    report: &StopReport,
    arm: impl FnOnce() -> Result<(), String>,
) -> Result<(), ApplyError> {
    if !report.restarting() {
        return Err(ApplyError::Stopped(report.clone()));
    }
    arm().map_err(ApplyError::Helper)
}

/// The steps of an upgrade somebody else may want to know about.
enum Step<'a> {
    Confirming,
    /// From here on the attempt's journal says how it ends.
    Applying(&'a str),
}

fn replacement_question(found: &Inspected, count: usize) -> String {
    let what = match &found.origin {
        Origin::Staged(stage) => format!(
            "将升级到 v{}（SHA-256 {}…）。",
            stage.version,
            &found.exe.sha256()[..12]
        ),
        Origin::Local { digest_checked } => format!(
            "将运行并替换为这个文件：\n{}\n文件版本：{}\nSHA-256：\n{}\n{}\n\n只有信任它的来源时才继续。",
            found.exe.path().display(),
            if found.file_version.is_empty() { "未注明" } else { &found.file_version },
            sha256_confirmation_lines(found.exe.sha256()),
            if *digest_checked { "与随附或给出的摘要一致。" } else { "没有可核对的摘要。" }
        ),
    };
    format!("{what}当前有 {count} 个活跃会话。仍有未结束的轮次时，Hub 会拒绝重启。是否继续？")
}

/// A digest as the upgrade confirmation shows it: the 64 hex characters split across two fixed
/// 32-character lines. Win11's TaskDialog draws its message in a proportional font and a single
/// 64-character line is wider than the dialog, so Windows cuts its tail with an ellipsis; two
/// half-width lines always fit. Anything that is not a 64-character ASCII digest (defensive: no
/// SHA-256 we compute is anything else) is shown whole on one line instead of being shortened.
fn sha256_confirmation_lines(digest: &str) -> String {
    if digest.len() == 64 && digest.is_ascii() {
        format!("{}\n{}", &digest[..32], &digest[32..])
    } else {
        digest.to_string()
    }
}

#[derive(Default, Deserialize, Serialize)]
struct Notifications {
    update: Option<String>,
}

impl Notifications {
    fn load(store: &UpdateStore) -> Self {
        store::read_json(
            &store.updates_dir().join("notifications.json"),
            store::MAX_MANIFEST_BYTES,
        )
        .ok()
        .flatten()
        .unwrap_or_default()
    }
}

fn notification_key(outcome: &UpdateOutcomeRecord) -> String {
    format!("{}:{:?}", outcome.restart_id, outcome.outcome)
}

impl UpdateController {
    async fn watch_results(&self, app: AppHandle, shell: Arc<HubShell>) {
        let mut seen = Notifications::load(&self.store);
        loop {
            self.notify_results(&app, &shell, &mut seen).await;
            tokio::time::sleep(Duration::from_secs(2)).await;
        }
    }

    async fn notify_results(&self, app: &AppHandle, shell: &HubShell, seen: &mut Notifications) {
        let outcome = self
            .store
            .load_state()
            .ok()
            .and_then(|state| state.last_result);
        if let Some(result) = &outcome {
            self.clean_terminal_files(result);
            let key = notification_key(result);
            if seen.update.as_ref() != Some(&key) {
                if result.outcome == UpdateOutcome::Committed && self.restarted_hub(result) {
                    if shell.update_hub().is_none() {
                        return; // Ask the new hub first which sessions came back.
                    }
                    let settled = shell.settle_restart(&result.restart_id).await;
                    if let Some(loss) = settled.and_then(|settled| settled.loss()) {
                        show_restart_error(app, "部分会话没有恢复", &loss);
                    }
                }
                match result.outcome {
                    UpdateOutcome::Committed => desktop_toast::update_committed(
                        app,
                        &result.from_version,
                        &result.to_version,
                    ),
                    UpdateOutcome::RolledBack => {
                        desktop_toast::update_rolled_back(app, Some(&result.from_version))
                    }
                    UpdateOutcome::Failed => desktop_toast::update_failed(app, false),
                    UpdateOutcome::RecoveryRequired => desktop_toast::update_failed(app, true),
                }
                seen.update = Some(key);
                self.save_notifications(shell, seen);
            }
        }
    }

    fn restarted_hub(&self, result: &UpdateOutcomeRecord) -> bool {
        let journal = self.store.read_journal(&result.restart_id);
        journal.is_ok_and(|journal| journal.is_some_and(|journal| journal.plan.hub_pid != 0))
    }

    fn clean_terminal_files(&self, result: &UpdateOutcomeRecord) {
        if result.outcome == UpdateOutcome::RecoveryRequired
            || self
                .store
                .load_state()
                .is_ok_and(|state| state.active_attempt.is_some())
        {
            return;
        }
        let Ok(dir) = self.store.attempt_dir(&result.restart_id) else {
            return;
        };
        // A running helper's image will not be deletable until Windows releases it. Retry next tick.
        let Ok(Some(journal)) = self.store.read_journal(&result.restart_id) else {
            return;
        };
        if !matches!(
            journal.phase,
            AttemptPhase::Committed | AttemptPhase::Failed | AttemptPhase::RolledBack
        ) || journal
            .helper
            .is_some_and(windows_process::process_is_alive)
        {
            return;
        }
        for name in ["helper.exe", "restart_plan.json"] {
            let path = dir.join(name);
            if store::safe_metadata(&path).is_ok_and(|meta| meta.is_some_and(|meta| meta.is_file()))
            {
                let _ = fs::remove_file(path);
            }
        }
    }

    fn save_notifications(&self, shell: &HubShell, notifications: &Notifications) {
        if let Err(error) = store::write_json(
            &self.store.updates_dir().join("notifications.json"),
            notifications,
        ) {
            shell.log(&format!("save update notifications: {error}"));
        }
    }
}

#[cfg(test)]
pub(crate) mod tests {
    use std::sync::atomic::AtomicUsize;

    use super::*;
    use crate::hub_api::api_for_test;
    use crate::owned_hub::tests::FakeHub;

    pub const STAGE_ID: &str = "fedcba9876543210fedcba9876543210";

    pub fn controller_in(root: &Path) -> UpdateController {
        let store = UpdateStore::new(root).unwrap();
        UpdateController {
            requests: Mutex::new(requests::Requests::load(&store)),
            store,
            config: FileConfig::default(),
            current: Version::new(1, 0, 0),
            feed: None,
            admission: Mutex::new(None),
            projection: Mutex::new(Projection::default()),
            console: Mutex::new(Console::default()),
            trial: None,
        }
    }

    pub fn stage() -> StagedUpdate {
        StagedUpdate {
            id: STAGE_ID.into(),
            manifest: ManifestV1 {
                schema_version: 1,
                version: "2.0.0".into(),
                tag: "v2.0.0".into(),
                channel: store::UpdateChannel::Stable,
                platform: "windows-x64-portable".into(),
                published_at: store::now_timestamp(),
                exe: store::ManifestExe {
                    name: "mcp-agent-hub-2.0.0-windows-x64-portable.exe".into(),
                    url: "https://example.invalid/app.exe".into(),
                    bytes: 3,
                    sha256: update_helper::sha256_hex(b"NEW"),
                },
            },
            verified_at: store::now_timestamp(),
        }
    }

    fn page(body: serde_json::Value) -> UpdateRequest {
        serde_json::from_value(body).unwrap()
    }

    #[test]
    fn the_page_names_a_version_or_stage_and_nothing_else() {
        use serde_json::json;
        let action = |body| console_action(page(body));
        assert!(matches!(
            action(json!({"action":"check","stage_id":null,"version":null})),
            Some(Action::Check { manual: true })
        ));
        assert!(matches!(
            action(json!({"action":"choose_local"})),
            Some(Action::Apply(Selection::Pick, UpdateSource::Console))
        ));
        let apply = json!({"action":"apply","stage_id":STAGE_ID,"version":"2.0.0"});
        let Some(Action::Apply(Selection::Stage(reference), UpdateSource::Console)) = action(apply)
        else {
            panic!("a valid request targets the stage");
        };
        assert!(match_stage(Some(stage()), &reference).is_ok());
        assert_eq!(match_stage(None, &reference), Err("stale_stage"));
        for body in [
            json!({"action":"apply"}),
            json!({"action":"apply","stage_id":"../x","version":"2.0.0"}),
            json!({"action":"apply","stage_id":STAGE_ID,"version":"latest"}),
            json!({"action":"download"}),
            json!({"action":"check","version":"2.0.0"}),
            json!({"action":"choose_local","version":"C:/x.exe"}),
            json!({"action":"replace_exe"}),
        ] {
            assert!(action(body.clone()).is_none(), "{body}");
        }
    }

    #[test]
    fn console_actions_must_be_enabled_and_are_rate_limited() {
        let root = tempfile::tempdir().unwrap();
        let updater = controller_in(root.path());
        let check = Action::Check { manual: true };
        let start = Instant::now();
        let refused = |action: &Action, now| updater.admit_console(action, now).unwrap_err();
        let disabled = refused(&check, start);
        // Before the first projection nothing is enabled.
        assert_eq!(
            updater.console_status()["enabled_actions"],
            serde_json::json!([])
        );
        assert_eq!(updater.console_status()["busy"], true);
        updater.console().status =
            Some(serde_json::json!({"enabled_actions": ["check", "choose_local"]}));
        assert!(store::is_id(&updater.admit_console(&check, start).unwrap()));
        assert_eq!(
            refused(&check, start + Duration::from_millis(500)),
            Reply::rate_limited(30)
        );
        assert!(updater
            .admit_console(&check, start + Duration::from_secs(30))
            .is_ok());
        // Each action has its own limit.
        let pick = Action::Apply(Selection::Pick, UpdateSource::Console);
        assert!(updater.admit_console(&pick, start).is_ok());
        assert_eq!(
            refused(&pick, start + Duration::from_secs(1)),
            Reply::rate_limited(4)
        );
        assert_eq!(refused(&Action::Clear, start), disabled);
    }

    #[test]
    fn only_one_operation_can_hold_admission() {
        let root = tempfile::tempdir().unwrap();
        let updater = Arc::new(controller_in(root.path()));
        let discovery = updater.reserve(Admission::Discovery).unwrap();
        for kind in [
            Admission::NativeConfirmation,
            Admission::Download,
            Admission::Skip,
            Admission::Clear,
        ] {
            assert!(matches!(updater.reserve(kind), Err("update_busy")));
        }
        drop(discovery);
        assert!(updater.reserve(Admission::NativeConfirmation).is_ok());
    }

    fn build_of(sha256: &str) -> BuildInfo {
        BuildInfo {
            portable: true,
            version: "2.0.0".into(),
            exe_sha256: sha256.into(),
            payload_id: "payload-test".into(),
            update_plan_versions: vec![2],
            update_boot_protocol: 2,
        }
    }

    /// An upgrade from `known-good.exe` to `new.exe`, both plain files in the data root.
    pub(super) fn prepared(store: &UpdateStore) -> Prepared {
        let root = store.portable_root();
        let (target, replacement) = (root.join("known-good.exe"), root.join("new.exe"));
        fs::write(&target, b"OLD").unwrap();
        fs::write(&replacement, b"NEW").unwrap();
        let exe = PinnedExe::open(&replacement).unwrap();
        let candidate = VerifiedCandidate {
            bytes: 3,
            target,
            old_sha: update_helper::sha256_hex(b"OLD"),
            build: build_of(exe.sha256()),
            exe,
            stage_id: None,
        };
        Prepared::new(store, candidate, 4444, None, UpdateSource::Tray).unwrap()
    }

    #[test]
    fn a_prepared_upgrade_cleans_up_and_leaves_the_installed_exe_alone() {
        let root = tempfile::tempdir().unwrap();
        let updater = controller_in(root.path());
        let attempt = prepared(&updater.store);
        let dir = attempt.dir.clone();
        let staged = attempt.journal.plan.staged_exe.clone().unwrap();
        assert_eq!(fs::read(&staged).unwrap(), b"NEW");
        assert_eq!(fs::read(&attempt.helper).unwrap(), b"OLD");
        drop(attempt);
        assert!(!staged.exists() && !dir.exists());
        let root = updater.store.portable_root();
        assert_eq!(fs::read(root.join("known-good.exe")).unwrap(), b"OLD");
        assert_eq!(fs::read(root.join("new.exe")).unwrap(), b"NEW");
        assert!(updater.store.load_state().unwrap().active_attempt.is_none());
    }

    #[test]
    fn a_helper_that_changed_since_the_copy_is_not_started() {
        let root = tempfile::tempdir().unwrap();
        let updater = controller_in(root.path());
        let mut attempt = prepared(&updater.store);
        fs::write(&attempt.helper, b"BAD").unwrap();
        assert_eq!(
            attempt.launch().unwrap_err(),
            "update_helper_sha256_mismatch"
        );
        assert!(attempt.locks.is_some(), "nothing was handed over");
    }

    #[test]
    fn a_replacement_needs_the_whole_evidence_of_its_own_restart() {
        let good = StopReport {
            accepted: true,
            exit: Some(75),
            port_released: true,
        };
        let armed = |report: &StopReport| {
            let armed = std::cell::Cell::new(false);
            let result = hand_over(report, || {
                armed.set(true);
                Ok(())
            });
            assert_eq!(armed.get(), result.is_ok());
            result.err().map(|error| error.code())
        };
        assert_eq!(armed(&good), None);
        for weak in [
            StopReport {
                accepted: false,
                ..good.clone()
            },
            StopReport {
                exit: Some(1),
                ..good.clone()
            },
            StopReport {
                exit: None,
                ..good.clone()
            },
            StopReport {
                port_released: false,
                ..good.clone()
            },
        ] {
            assert_eq!(armed(&weak), Some("hub_restart_incomplete"), "{weak}");
        }
        let failed = hand_over(&good, || Err("no process".into())).err().unwrap();
        assert_eq!(failed.code(), "helper_launch_failed");
    }

    #[test]
    fn a_trial_is_ready_only_once_its_hub_settled_the_restart() {
        for (receipt, restarts_hub, ready) in [
            (r#"{"v":1,"state":"restarted","sessions":[]}"#, true, true),
            (r#"{"v":1,"state":"restarted"}"#, true, false),
            (r#"{"v":1,"state":"restarting","sessions":[]}"#, true, false),
            ("", true, false),
            // A cold start has stopped no hub.
            ("", false, true),
        ] {
            let hub = FakeHub::new(move |_, path| {
                assert_eq!(path, format!("/api/commands/{STAGE_ID}"));
                match receipt {
                    "" => (404, "{}".into()),
                    _ => (200, receipt.into()),
                }
            });
            let root = tempfile::tempdir().unwrap();
            let mut updater = controller_in(root.path());
            let app = windows_process::process_identity(std::process::id()).unwrap();
            updater.trial = Some(TrialBoot {
                restarts_hub,
                ready: ReadyReceipt {
                    schema_version: 1,
                    restart_id: STAGE_ID.into(),
                    app,
                    hub: app,
                    version: CURRENT.into(),
                    exe_sha256: update_helper::sha256_hex(b"NEW"),
                    payload_id: "payload-test".into(),
                    port: hub.port,
                    ready_at: String::new(),
                },
                reported: AtomicBool::new(false),
            });
            fs::create_dir_all(updater.store.attempt_dir(STAGE_ID).unwrap()).unwrap();
            let info = HubInfo {
                pid: app.pid,
                port: hub.port,
            };
            let api = api_for_test(hub.port, "synthetic-token-0001");
            let result = tauri::async_runtime::block_on(updater.trial_ready(&info, &api));
            assert_eq!(
                result.is_ok(),
                ready,
                "{receipt} {restarts_hub}: {result:?}"
            );
            let written = updater.store.read_ready(STAGE_ID).unwrap();
            assert_eq!(written.is_some(), ready);
        }
    }

    pub fn system_program() -> PathBuf {
        let system = PathBuf::from(std::env::var_os("SystemRoot").unwrap());
        system.join("System32").join("where.exe")
    }

    /// A real program whose version resource names this product. It is not ours: it would only
    /// complain about its arguments if it ran.
    pub fn synthetic_candidate(path: &Path) {
        let wide = |text: &str| {
            text.encode_utf16()
                .flat_map(u16::to_le_bytes)
                .collect::<Vec<u8>>()
        };
        let mut bytes = fs::read(system_program()).unwrap();
        let key = wide("ProductName");
        let at = bytes.windows(key.len()).position(|w| w == key).unwrap() + key.len();
        let value = at + bytes[at..].iter().position(|b| *b != 0).unwrap();
        let end = value + bytes[value..].chunks(2).position(|c| c == [0, 0]).unwrap() * 2;
        let name = wide(PRODUCT_NAME);
        assert!(name.len() <= end - value);
        bytes[value..end].fill(0);
        bytes[value..value + name.len()].copy_from_slice(&name);
        fs::write(path, bytes).unwrap();
    }

    fn local(path: &Path, sha256: Option<String>) -> Selection {
        Selection::Local {
            path: path.into(),
            sha256,
        }
    }

    #[test]
    fn a_missing_or_foreign_local_exe_is_refused_before_anybody_is_asked() {
        let root = tempfile::tempdir().unwrap();
        let updater = controller_in(root.path());
        let refused = |path: &Path| updater.inspect(&local(path, None)).err().expect("accepted");
        refused(&root.path().join("missing.exe"));
        // A real Windows program that is not ours: its version resource gives it away.
        let foreign = root.path().join("foreign.exe");
        fs::copy(system_program(), &foreign).unwrap();
        assert!(windows_process::version_info(&foreign).is_some());
        assert_eq!(refused(&foreign), "not_a_hub_exe");
        let plain = root.path().join("plain.exe");
        fs::write(&plain, b"MZ").unwrap();
        assert_eq!(refused(&plain), "not_a_hub_exe");
        assert!(updater.store.load_state().unwrap().active_attempt.is_none());
    }

    #[test]
    fn a_local_exe_runs_only_after_consent_and_only_as_the_file_that_was_shown() {
        static RUNS: AtomicUsize = AtomicUsize::new(0);
        fn counted(exe: &PinnedExe, version: Option<&str>) -> Result<BuildInfo, String> {
            RUNS.fetch_add(1, Ordering::SeqCst);
            assert_eq!(version, None);
            Ok(build_of(exe.sha256()))
        }
        let root = tempfile::tempdir().unwrap();
        let updater = Arc::new(controller_in(root.path()));
        let path = root.path().join("candidate.exe");
        synthetic_candidate(&path);
        let sha = update_helper::sha256_file(&path).unwrap();
        let admit = |sha256: Option<String>, answer: Option<bool>| {
            let ask = |found: &Inspected| {
                assert_eq!(RUNS.load(Ordering::SeqCst), 0, "it ran before the question");
                let question = replacement_question(found, 2);
                for shown in [
                    found.exe.path().to_str().unwrap(),
                    &format!("SHA-256：\n{}\n{}\n", &sha[..32], &sha[32..]),
                    "2 个活跃会话",
                ] {
                    assert!(question.contains(shown), "{question}");
                }
                assert!(
                    !question.contains(&sha),
                    "the digest is never one long line"
                );
                assert_eq!(question.contains("没有可核对的摘要"), sha256.is_none());
                // Whatever is behind the open dialog cannot be exchanged.
                assert!(fs::write(&path, b"BAD").is_err());
                assert!(fs::remove_file(&path).is_err());
                let answer = answer.expect("nobody may be asked about this file");
                async move { Ok(answer) }
            };
            let selection = local(&path, sha256.clone());
            tauri::async_runtime::block_on(updater.admit(selection, ask, counted))
        };
        assert!(admit(None, Some(false)).unwrap().is_none());
        assert!(matches!(
            admit(Some("0".repeat(64)), None),
            Err(OperationError::Failed(_, code)) if code == "update_sha256_mismatch"
        ));
        fs::write(root.path().join("candidate.exe.sha256"), "0".repeat(64)).unwrap();
        assert!(
            admit(None, None).is_err(),
            "the digest beside it counts too"
        );
        assert_eq!(RUNS.load(Ordering::SeqCst), 0);
        let admitted = admit(Some(sha.clone()), Some(true)).unwrap().unwrap();
        assert_eq!(RUNS.load(Ordering::SeqCst), 1);
        assert_eq!(admitted.exe.sha256(), sha);
        assert!(
            fs::write(&path, b"BAD").is_err(),
            "held until it was copied"
        );
        drop(admitted);
        fs::write(&path, b"free again").unwrap();
    }

    #[test]
    fn the_upgrade_confirmation_shows_all_64_sha256_characters_on_two_32_char_lines() {
        let root = tempfile::tempdir().unwrap();
        let path = root.path().join("candidate.exe");
        fs::write(
            &path,
            b"a candidate EXE whose digest is split for the dialog",
        )
        .unwrap();
        let sha = update_helper::sha256_file(&path).unwrap();
        assert_eq!(sha.len(), 64);
        assert!(sha.bytes().all(|byte| byte.is_ascii_hexdigit()));
        let found = Inspected {
            exe: PinnedExe::expect(&path, &sha, "update_sha256_mismatch").unwrap(),
            bytes: fs::metadata(&path).unwrap().len(),
            target: path.clone(),
            old_sha: String::new(),
            file_version: "1.3.8".into(),
            origin: Origin::Local {
                digest_checked: true,
            },
        };
        let question = replacement_question(&found, 1);
        let lines: Vec<&str> = question.lines().collect();
        let at = lines
            .iter()
            .position(|line| *line == "SHA-256：")
            .expect("the digest has its own label line");
        assert_eq!(lines[at + 1], &sha[..32], "{question}");
        assert_eq!(lines[at + 2], &sha[32..], "{question}");
        assert_eq!(lines[at + 1].len(), 32);
        assert_eq!(lines[at + 2].len(), 32);
        assert_eq!(format!("{}{}", lines[at + 1], lines[at + 2]), sha);
        assert!(question.contains("与随附或给出的摘要一致。"), "{question}");
        assert!(!question.contains(&sha), "never one 64-character line");
        assert!(
            !question.contains('…') && !question.contains("..."),
            "{question}"
        );
        // Defensive: a digest that is not 64 ASCII characters is shown whole, never cut.
        assert_eq!(sha256_confirmation_lines(&sha[..40]), sha[..40]);
        assert_eq!(sha256_confirmation_lines("not-a-digest"), "not-a-digest");
        assert_eq!(sha256_confirmation_lines(""), "");
    }

    #[test]
    fn an_interrupted_upgrade_keeps_the_cause_it_recorded() {
        let root = tempfile::tempdir().unwrap();
        let updater = controller_in(root.path());
        let store = &updater.store;
        for cause in [Some("replace_exe_failed"), None] {
            let mut attempt = prepared(store);
            attempt.reserve().unwrap();
            let mut journal = attempt.journal.clone();
            drop(attempt);
            // An earlier process of this very EXE, which is neither the old nor the new build now.
            journal.plan.target_exe = Some(current_exe().unwrap());
            journal.plan.app_creation_time = 1;
            journal.phase = AttemptPhase::Swapping;
            journal.error = cause.map(str::to_owned);
            fs::create_dir_all(store.attempt_dir(&journal.restart_id).unwrap()).unwrap();
            store.write_journal(&journal).unwrap();
            let error = reconcile_startup(store, store.portable_root()).unwrap_err();
            assert_eq!(error, "update_recovery_required");
            let state = store.load_state().unwrap();
            assert_eq!(state.activity, UpdateActivity::RecoveryRequired);
            let recorded = state.last_error.unwrap().code;
            assert_eq!(recorded, cause.unwrap_or("interrupted_update"));
            store
                .modify_state(|state| Ok(*state = UpdateState::default()))
                .unwrap();
        }
    }

    #[test]
    fn cold_gate_suppresses_trial_rollback_disabled_and_failed_stage() {
        let root = tempfile::tempdir().unwrap();
        let updater = controller_in(root.path());
        let mut config = FileConfig::default();
        assert!(cold_enabled(&Boot::Normal, &config));
        let args = |flag: &str| vec!["hub.exe".into(), flag.into(), STAGE_ID.into()];
        for flag in ["--update-boot", "--update-rollback"] {
            assert!(!cold_enabled(&Boot::parse(&args(flag)).unwrap(), &config));
        }
        config.updater.auto_apply_on_restart = false;
        assert!(!cold_enabled(&Boot::Normal, &config));

        let stage = stage();
        let (_, path) = updater.store.download_paths(STAGE_ID).unwrap();
        fs::write(path, b"NEW").unwrap();
        let mut state = UpdateState {
            staged: Some(stage.clone()),
            ..UpdateState::default()
        };
        assert!(updater.stage(&state).is_some());
        state.failed_versions.insert(
            "2.0.0".into(),
            store::FailedVersionRecord {
                sha256: stage.manifest.exe.sha256,
                code: "trial_failed".into(),
                restart_id: None,
                failed_at: store::now_timestamp(),
            },
        );
        assert!(updater.stage(&state).is_none());
    }

    #[test]
    fn explicit_local_exe_bypasses_skipped_versions_but_honors_failed_versions() {
        let version = Version::parse("2.0.0+build.7").unwrap();
        let mut state = UpdateState {
            skipped_versions: vec!["2.0.0".into()],
            ..UpdateState::default()
        };
        assert_eq!(validate_candidate_version(&state, &version, false), Ok(()));
        assert_eq!(
            validate_candidate_version(&state, &version, true),
            Err("stale_stage")
        );
        state.failed_versions.insert(
            "2.0.0".into(),
            store::FailedVersionRecord {
                sha256: stage().manifest.exe.sha256,
                code: "trial_failed".into(),
                restart_id: None,
                failed_at: store::now_timestamp(),
            },
        );
        assert_eq!(
            validate_candidate_version(&state, &version, false),
            Err("failed_update_version")
        );
    }

    #[test]
    fn normal_launch_yields_to_active_update_helper() {
        let root = tempfile::tempdir().unwrap();
        let updater = controller_in(root.path());
        let lock = updater.store.lock_apply().unwrap();
        assert!(!active_helper(&updater.store));
        updater
            .store
            .modify_state(|state| {
                state.active_attempt = Some(STAGE_ID.into());
                Ok(())
            })
            .unwrap();
        assert!(active_helper(&updater.store));
        drop(lock);
        assert!(!active_helper(&updater.store));
    }

    #[test]
    fn cold_endpoint_yields_to_busy_port_and_held_data_lock() {
        let root = tempfile::tempdir().unwrap();
        let root = store::resolve_real_root(root.path()).unwrap();
        let probe = |port| cold_endpoint(&root, port);
        let listener = std::net::TcpListener::bind(("127.0.0.1", 0)).unwrap();
        let port = listener.local_addr().unwrap().port();
        let busy = probe(port).unwrap_err();
        assert!(
            busy == "update_port_busy" || busy.contains(&format!("端口 {port}")),
            "{busy}"
        );

        // Port 0 lets the OS allocate a free port on each probe.
        let owner = probe(0).unwrap();
        assert_eq!(probe(0).unwrap_err(), "update_lock_busy");
        drop(owner);
        assert!(probe(0).is_ok());
    }

    #[test]
    fn skipping_ready_stage_preserves_other_discovery_and_diagnostics() {
        let root = tempfile::tempdir().unwrap();
        let updater = controller_in(root.path());
        let staged = stage();
        let (part, exe) = updater.store.download_paths(STAGE_ID).unwrap();
        fs::write(part, b"NEW").unwrap();
        updater
            .store
            .promote_download(STAGE_ID, staged.manifest.clone())
            .unwrap();
        let mut newer = staged.manifest.clone();
        newer.version = "3.0.0".into();
        newer.tag = "v3.0.0".into();
        newer.exe.name = "mcp-agent-hub-3.0.0-windows-x64-portable.exe".into();
        let checked = store::now_timestamp();
        updater
            .store
            .modify_state(|state| {
                state.activity = UpdateActivity::Backoff;
                state.discovered = Some(newer.clone());
                state.last_check_at = Some(checked.clone());
                state.next_check_at = Some(checked.clone());
                state.last_check_result = Some(store::CheckResult::Failed);
                state.last_error = Some(UpdateErrorRecord {
                    code: "timeout".into(),
                    at: checked.clone(),
                });
                Ok(())
            })
            .unwrap();
        let skip = || Action::Skip {
            version: "2.0.0".into(),
            stage_id: Some(STAGE_ID.into()),
        };
        fs::write(&exe, b"BAD").unwrap();
        let rejected = updater.change_skipped(skip(), || Ok(()), |e| panic!("{e}"));
        assert!(matches!(
            rejected,
            Err(OperationError::Rejected("stale_stage"))
        ));
        assert!(updater.store.load_state().unwrap().staged.is_some());
        fs::write(&exe, b"NEW").unwrap();
        updater
            .change_skipped(skip(), || Ok(()), |e| panic!("{e}"))
            .unwrap();
        let state = updater.store.load_state().unwrap();
        assert!(state.staged.is_none());
        assert!(!exe.exists());
        assert_eq!(state.activity, UpdateActivity::Backoff);
        assert_eq!(state.skipped_versions, ["2.0.0"]);
        assert_eq!(state.discovered, Some(newer));
        assert_eq!(state.last_check_at, Some(checked.clone()));
        assert_eq!(state.next_check_at, Some(checked));
        assert!(state.last_check_result.is_none());
        assert_eq!(state.last_error.unwrap().code, "timeout");
        updater
            .change_skipped(Action::Clear, || Ok(()), |e| panic!("{e}"))
            .unwrap();
        let state = updater.store.load_state().unwrap();
        assert!(state.skipped_versions.is_empty());
        assert!(state.next_check_at.is_none());
    }

    #[test]
    fn tray_update_actions_follow_auto_apply_and_availability() {
        let root = tempfile::tempdir().unwrap();
        let mut updater = controller_in(root.path());
        updater.config.updater.auto_download = false;
        let stage = stage();
        let (part, _) = updater.store.download_paths(STAGE_ID).unwrap();
        fs::write(part, b"NEW").unwrap();
        assert!(updater.menu_state().available_version.is_none());
        updater
            .store
            .modify_state(|state| {
                state.activity = UpdateActivity::Available;
                state.discovered = Some(stage.manifest.clone());
                Ok(())
            })
            .unwrap();
        let menu = updater.menu_state();
        assert_eq!(menu.available_version.as_deref(), Some("2.0.0"));
        assert!(!menu.auto_apply_eligible);
        updater
            .store
            .promote_download(STAGE_ID, stage.manifest.clone())
            .unwrap();
        let menu = updater.menu_state();
        assert!(menu.available_version.is_none());
        assert_eq!(menu.stage_id.as_deref(), Some(STAGE_ID));
        assert!(menu.auto_apply_eligible);
        updater.config.updater.auto_apply_on_restart = false;
        assert!(!updater.menu_state().auto_apply_eligible);
    }
}
