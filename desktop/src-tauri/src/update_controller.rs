//! Coordinates the portable shell, its owned Hub, and the detached update helper.

use std::fs::{self, File, OpenOptions};
use std::io::Read;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use semver::Version;
use serde::{de::DeserializeOwned, Deserialize, Serialize};
use tauri::{AppHandle, Manager};

use crate::desktop_toast;
use crate::hub_api::{HubApi, HubInfo, RestartError, RestartRequest};
use crate::hub_config::{self, FileConfig};
use crate::hub_supervisor::{confirm, show_restart_error, HubShell};
use crate::tray_menu::{self, UpdateMenuState};
use crate::update_feed::{self, BuildInfo, FeedPolicy, UpdateFeed};
use crate::update_helper::{self, RestartPlanV2, UpdateSource};
use crate::update_store::{
    self as store, AttemptJournal, AttemptPhase, ManifestV1, ReadyReceipt, StagedUpdate,
    UpdateActivity, UpdateErrorRecord, UpdateOutcome, UpdateOutcomeRecord, UpdateState,
    UpdateStore,
};
use crate::windows_process::{self, HubJob, ProcessIdentity};

const CURRENT: &str = env!("CARGO_PKG_VERSION");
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
    pub token: String,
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
    progress: PathBuf,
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
        let progress = update_helper::trial_progress_path(store, id)?;
        store::write_json(&progress, &store::now_timestamp())?;
        let exe_sha256 = update_helper::sha256_file(&current)?;
        if plan.new_exe_sha256.as_deref() != Some(&exe_sha256) {
            return Err("trial_exe_sha256_mismatch".into());
        }
        Ok(Self {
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
            progress,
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
    trial: Option<TrialBoot>,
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
    Cli,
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
    last_written: Option<serde_json::Value>,
    console_results: Vec<ConsoleResult>,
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

impl OperationError {
    fn code(&self) -> &'static str {
        match self {
            Self::Rejected(code) | Self::Failed(code, _) => code,
        }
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
    pub(crate) fn effective_preferences(&self) -> crate::desktop_app_bridge::UpdatePreferences {
        (&self.config.updater).into()
    }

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
            store,
            config,
            feed,
            trial,
            current: Version::parse(CURRENT).expect("Cargo package SemVer"),
            admission: Mutex::new(None),
            projection: Mutex::new(Projection::default()),
        }))
    }

    pub fn start(self: &Arc<Self>, app: &AppHandle, shell: &Arc<HubShell>) {
        let (updater, app_handle, hub_shell) = (self.clone(), app.clone(), shell.clone());
        tauri::async_runtime::spawn(async move { updater.watch(app_handle, hub_shell).await });
        let (updater, app_handle, hub_shell) = (self.clone(), app.clone(), shell.clone());
        tauri::async_runtime::spawn(async move { updater.watch_cli(app_handle, hub_shell).await });
        let (updater, app_handle, hub_shell) = (self.clone(), app.clone(), shell.clone());
        tauri::async_runtime::spawn(
            async move { updater.watch_results(app_handle, hub_shell).await },
        );
        if let Some(trial) = &self.trial {
            let updater = self.clone();
            let path = trial.progress.clone();
            tauri::async_runtime::spawn(async move {
                let trial = updater.trial.as_ref().expect("trial boot");
                while !trial.reported.load(Ordering::Acquire) {
                    if !path.exists() {
                        let _ = store::write_json(&path, &store::now_timestamp());
                    } else if let Ok(file) = store::open_regular(&path, true) {
                        let _ = file.set_modified(std::time::SystemTime::now());
                    }
                    tokio::time::sleep(Duration::from_secs(5)).await;
                }
            });
        }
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

    pub fn trial_ready(&self, info: &HubInfo) -> Result<(), String> {
        let Some(trial) = &self.trial else {
            return Ok(());
        };
        if trial.reported.load(Ordering::Acquire) {
            return Ok(());
        }
        let mut ready = trial.ready.clone();
        if info.version.as_deref() != Some(CURRENT)
            || info.port != ready.port
            || windows_process::listening_pid(info.port) != Some(info.pid)
        {
            return Err("试运行 Hub 的版本或监听端口不匹配".into());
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
    ) -> Result<(), String> {
        if !projection.owns_bridge(shell, bridge) {
            return Ok(());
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
        status["resume_failed_count"] =
            serde_json::json!(state.last_result.as_ref().and_then(|result| {
                let seen = Notifications::load(&self.store);
                (seen.resume.as_deref() == Some(result.restart_id.as_str()))
                    .then_some(seen.resume_failed_count)
                    .flatten()
            }));
        if projection.last_written.as_ref() != Some(&status) {
            self.store.write_status(&status)?;
            projection.last_written = Some(status);
        }
        Ok(())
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
        let (_, _, result) = self.refresh_status(app, shell, Some(bridge), false);
        if let Err(error) = result {
            shell.log(&format!("update status: {error}"));
        }
        tray_menu::refresh_tooltip(app);
    }

    fn refresh_status(
        &self,
        app: &AppHandle,
        shell: &HubShell,
        bridge: Option<&str>,
        poll_autostart: bool,
    ) -> (UpdateState, Option<i64>, Result<(), String>) {
        let mut projection = self.projection.lock().unwrap();
        let state = self.store.status_state();
        let (stage, available) = self.menu_candidates(&state);
        let view = self.view(
            &state,
            stage,
            available.as_ref().map(|m| m.version.as_str()),
        );
        let result = bridge.map_or(Ok(()), |bridge| {
            self.project(&mut projection, shell, bridge, &state, stage, &view)
        });
        let label_expiry = view.up_to_date_expiry(tray_menu::now_millis());
        tray_menu::refresh_update_menu(app, view, poll_autostart);
        (state, label_expiry, result)
    }

    async fn watch(self: Arc<Self>, app: AppHandle, shell: Arc<HubShell>) {
        let mut first_due = None;
        let mut first_check = true;
        let mut status_error = None;
        let mut next_poll = Instant::now();
        let mut label_expiry = None;
        let mut last_revision = self.store.revision();
        loop {
            let hub = shell.update_hub();
            if let Some(hub) = &hub {
                if let Ok(Some(request)) =
                    claim::<ConsoleRequest>(&self.store, "console-request.json")
                {
                    self.handle_console(&app, &shell, hub, request);
                }
            } else if first_check {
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
                let (state, expiry, result) = self.refresh_status(
                    &app,
                    &shell,
                    hub.as_ref().map(|hub| hub.bridge_id.as_str()),
                    periodic,
                );
                label_expiry = expiry;
                last_revision = revision;
                match result {
                    Ok(()) => status_error = None,
                    Err(error) if status_error.as_ref() != Some(&error) => {
                        shell.log(&format!("update status: {error}"));
                        status_error = Some(error);
                    }
                    Err(_) => {}
                }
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
        hub: &UpdateHub,
        request: ConsoleRequest,
    ) {
        let name = request.canonical_name().unwrap_or("unknown");
        // Only correlate a receipt with IDs that are valid for this bridge.
        let request_id = (request.envelope.bridge_id == hub.bridge_id
            && request_id_valid(&request.envelope.request_id))
        .then(|| request.envelope.request_id.clone());
        let result = request
            .validated_action(&hub.bridge_id, epoch_now())
            .and_then(|action| self.start_action(app, shell, hub, action, request_id.as_deref()));
        if let Err(code) = result {
            self.record_console(
                shell,
                &hub.bridge_id,
                request_id.as_deref(),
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
                    show_restart_error(app, "升级已中止", detail);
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
            let port = hub_config::select_port(&self.config)?;
            let _data = cold_endpoint(self.store.portable_root(), port)?;
            let candidate =
                self.verify_candidate(&Selection::Stage(StageRef::from(&stage)), None)?;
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

fn cold_endpoint(root: &Path, port: u16) -> Result<File, String> {
    cold_endpoint_with_peer_probe(root, port, same_image_peer)
}

fn cold_endpoint_with_peer_probe(
    root: &Path,
    port: u16,
    peer_running: impl FnOnce() -> Result<bool, String>,
) -> Result<File, String> {
    let record = hub_config::recover_launch_record(&root.join("launch.json"))?;
    if record
        .as_ref()
        .and_then(|record| record.owner_app_identity())
        .is_some_and(|id| id.pid != std::process::id() && windows_process::process_is_alive(id))
    {
        return Err("portable_peer_running".into());
    }
    if peer_running()? {
        return Err("portable_peer_running".into());
    }
    let lock = store::lock_exclusive(&root.join("data.lock"), Duration::ZERO)?;
    hub_config::require_free_port(port)?;
    std::net::TcpListener::bind((std::net::Ipv4Addr::LOCALHOST, port))
        .map_err(|_| "update_port_busy")?;
    Ok(lock)
}

fn same_image_peer() -> Result<bool, String> {
    let exe = current_exe()?;
    let basename = exe.file_name().ok_or("invalid_update_exe_path")?;
    Ok(windows_process::list_processes()
        .map_err(|_| "portable_peer_probe_failed")?
        .into_iter()
        .filter(|entry| {
            entry.pid != std::process::id()
                && basename.eq_ignore_ascii_case(std::ffi::OsStr::new(&entry.exe))
        })
        .any(|entry| {
            let same_image = windows_process::process_image_path(entry.pid)
                .and_then(|path| canonical_local(&path).ok())
                .is_some_and(|path| path.as_os_str().eq_ignore_ascii_case(exe.as_os_str()));
            same_image
                && !windows_process::process_command_line(entry.pid).is_some_and(|command| {
                    command
                        .split_whitespace()
                        .any(|arg| arg == "--portable-prepare-only")
                })
        }))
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
    Local {
        path: PathBuf,
        sha256: Option<String>,
    },
}

struct VerifiedCandidate {
    path: PathBuf,
    target: PathBuf,
    old_sha: String,
    build: BuildInfo,
    bytes: u64,
    stage_id: Option<String>,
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
    fn verify_candidate(
        &self,
        selection: &Selection,
        requested_target: Option<&Path>,
    ) -> Result<VerifiedCandidate, String> {
        let target = current_exe()?;
        validate_exe_name(&target)?;
        if is_dist(&target) {
            return Err("update_target_in_desktop_dist".into());
        }
        let target_identity = store::file_identity(&target)?;
        if let Some(requested) = requested_target {
            if store::file_identity(&canonical_local(requested)?)? != target_identity {
                return Err("update_target_mismatch".into());
            }
        }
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
        let (path, expected_version, expected_size, expected_sha, stage_id) = match selection {
            Selection::Stage(reference) => {
                let stage = match_stage(self.stage(&state), reference)?;
                let (_, path) = self.store.download_paths(&stage.id)?;
                (
                    path,
                    Some(stage.manifest.version),
                    Some(stage.manifest.exe.bytes),
                    Some(stage.manifest.exe.sha256),
                    Some(stage.id),
                )
            }
            Selection::Local { path, sha256 } => (
                path.clone(),
                None,
                None,
                sha256.as_ref().map(|sha| sha.to_ascii_lowercase()),
                None,
            ),
        };
        let path = canonical_local(&path)?;
        validate_exe_name(&path)?;
        if is_dist(&path) {
            return Err("update_source_in_desktop_dist".into());
        }
        if store::file_identity(&path)? == target_identity {
            return Err("same_update_exe".into());
        }
        let bytes = store::safe_metadata(&path)?
            .ok_or("missing_update_exe")?
            .len();
        if !(1..=store::MAX_EXE_BYTES).contains(&bytes)
            || expected_size.is_some_and(|size| size != bytes)
        {
            return Err("invalid_update_exe_size".into());
        }
        let sha = update_helper::sha256_file(&path)?;
        let expected_sha = if stage_id.is_none() && expected_sha.is_none() {
            local_sidecar_digest(&path)?
        } else {
            expected_sha
        };
        if expected_sha
            .as_deref()
            .is_some_and(|expected| expected != sha)
        {
            return Err("update_sha256_mismatch".into());
        }
        let old_sha = update_helper::sha256_file(&target)?;
        if sha == old_sha {
            return Err("same_update_exe".into());
        }
        let build = if let Some(version) = expected_version {
            update_feed::probe_build_info(&path, &version, &sha)
                .map_err(|error| error.to_string())?
        } else {
            probe_selected_exe(&path, &sha)?
        };
        let version = Version::parse(&build.version).map_err(|_| "invalid_update_version")?;
        validate_candidate_version(&state, &version, stage_id.is_some())?;
        if build.payload_id.len() > 512 {
            return Err("build_info_mismatch".into());
        }
        Ok(VerifiedCandidate {
            path,
            target,
            old_sha,
            build,
            bytes,
            stage_id,
        })
    }

    async fn verify(
        self: &Arc<Self>,
        selection: Selection,
        target: Option<PathBuf>,
    ) -> Result<VerifiedCandidate, String> {
        let updater = self.clone();
        tokio::task::spawn_blocking(move || updater.verify_candidate(&selection, target.as_deref()))
            .await
            .map_err(|_| "update_preflight_failed")?
    }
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

/// An explicitly selected EXE has no release manifest supplying its expected version.
fn probe_selected_exe(path: &Path, sha: &str) -> Result<BuildInfo, String> {
    let job = HubJob::new_kill_on_close().map_err(|_| "build_info_probe_failed")?;
    let mut command = Command::new(path);
    command
        .arg("--print-build-info")
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::null());
    let mut child = windows_process::spawn_in_job(&mut command, &job)
        .map_err(|_| "build_info_launch_failed")?;
    let stdout = child.stdout.take().ok_or("build_info_probe_failed")?;
    let (send, received) = std::sync::mpsc::sync_channel(1);
    std::thread::spawn(move || {
        let mut bytes = Vec::new();
        let result = stdout.take(8193).read_to_end(&mut bytes).map(|_| bytes);
        let _ = send.send(result);
    });
    let deadline = Instant::now() + Duration::from_secs(30);
    let success = loop {
        if let Some(status) = child.try_wait().map_err(|_| "build_info_probe_failed")? {
            break status.success();
        }
        if Instant::now() >= deadline {
            return Err("build_info_timeout".into());
        }
        std::thread::sleep(Duration::from_millis(25));
    };
    drop(job);
    let bytes = received
        .recv_timeout(deadline.saturating_duration_since(Instant::now()))
        .map_err(|_| "build_info_timeout")?
        .map_err(|_| "build_info_probe_failed")?;
    if !success || bytes.len() > 8192 {
        return Err("build_info_probe_failed".into());
    }
    let info: BuildInfo = serde_json::from_slice(&bytes).map_err(|_| "build_info_probe_failed")?;
    if !info.portable
        || info.exe_sha256 != sha
        || !info
            .update_plan_versions
            .contains(&update_helper::UPDATE_PLAN_VERSION)
        || info.update_boot_protocol != update_helper::UPDATE_BOOT_PROTOCOL
        || info.payload_id.trim().is_empty()
        || info.payload_id.len() > 512
    {
        return Err("build_info_mismatch".into());
    }
    Ok(info)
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

fn checked_copy(
    source: &Path,
    target: &Path,
    sha: &str,
    owned: &mut Vec<PathBuf>,
) -> Result<(), String> {
    let mut input = store::open_regular(source, false)?;
    let mut output = OpenOptions::new()
        .write(true)
        .create_new(true)
        .open(target)
        .map_err(|_| "update_copy_create_failed")?;
    owned.push(target.to_path_buf());
    std::io::copy(&mut input, &mut output).map_err(|_| "update_copy_failed")?;
    output.sync_all().map_err(|_| "update_copy_flush_failed")?;
    drop(output);
    if update_helper::sha256_file(target)? != sha {
        return Err("update_copy_sha256_mismatch".into());
    }
    Ok(())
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
            new_exe: Some(candidate.path.clone()),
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
        checked_copy(
            &candidate.path,
            &staged,
            &candidate.build.exe_sha256,
            &mut attempt.files,
        )?;
        checked_copy(
            &target,
            &attempt.helper,
            &candidate.old_sha,
            &mut attempt.files,
        )?;
        Ok(attempt)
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
        // The detached helper acquires apply.lock as soon as it starts.
        self.locks.take();
        update_helper::launch_detached_helper(&self.helper, &self.plan_path)?;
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
            record_outcome(
                store,
                &journal,
                UpdateOutcome::RecoveryRequired,
                "interrupted_update",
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

#[derive(Deserialize)]
struct Envelope {
    schema_version: u32,
    request_id: String,
    bridge_id: String,
    expires_at: String,
}

impl Envelope {
    fn valid_for(&self, bridge: &str, now: i64) -> bool {
        self.validate_for(bridge, now).is_ok()
    }

    fn validate_for(&self, bridge: &str, now: i64) -> Result<(), &'static str> {
        if self.bridge_id != bridge {
            return Err("stale_bridge");
        }
        if !request_id_valid(&self.request_id) {
            return Err("invalid_update_request_id");
        }
        if self.schema_version != 1 {
            return Err("invalid_update_request");
        }
        if store::timestamp_seconds(&self.expires_at).is_none_or(|expires| expires <= now) {
            return Err("expired_update_request");
        }
        Ok(())
    }
}

fn request_id_valid(id: &str) -> bool {
    (8..=64).contains(&id.len())
        && id
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b == b'_' || b == b'-')
}

#[derive(Deserialize)]
struct ConsoleRequest {
    #[serde(flatten)]
    envelope: Envelope,
    action: String,
    stage_id: Option<String>,
    version: Option<String>,
}

impl ConsoleRequest {
    fn validated_action(self, bridge: &str, now: i64) -> Result<Action, &'static str> {
        self.envelope.validate_for(bridge, now)?;
        self.canonical_name().ok_or("unknown_update_action")?;
        self.action().ok_or("invalid_update_request")
    }

    fn canonical_name(&self) -> Option<&'static str> {
        match self.action.as_str() {
            "check" => Some("check"),
            "download" => Some("download"),
            "apply" | "prompt" => Some("apply"),
            "skip_version" => Some("skip_version"),
            "clear_skipped_versions" => Some("clear_skipped_versions"),
            _ => None,
        }
    }

    fn action(self) -> Option<Action> {
        match (self.action.as_str(), self.stage_id, self.version) {
            ("check", None, None) => Some(Action::Check { manual: true }),
            ("download", None, Some(version)) if Version::parse(&version).is_ok() => {
                Some(Action::Download(version))
            }
            ("apply" | "prompt", Some(stage_id), Some(version))
                if store::is_id(&stage_id) && Version::parse(&version).is_ok() =>
            {
                Some(Action::Apply(
                    Selection::Stage(StageRef { stage_id, version }),
                    UpdateSource::Console,
                ))
            }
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
}

fn claim<T: DeserializeOwned>(store: &UpdateStore, name: &str) -> Result<Option<T>, String> {
    let slot = store.updates_dir().join(name);
    if !store::safe_metadata(&slot)?.is_some_and(|meta| meta.is_file()) {
        return Ok(None);
    }
    let claimed = slot.with_extension(format!("{}.claimed", store::new_update_id()?));
    store::move_file(&slot, &claimed, false)?;
    let result = store::read_json(&claimed, 32 * 1024);
    let _ = fs::remove_file(claimed);
    result
}

#[derive(Clone, Copy, PartialEq, Eq, Deserialize, Serialize)]
#[serde(rename_all = "kebab-case")]
enum CliOperation {
    Restart,
    ReplaceExe,
}

#[derive(Deserialize)]
struct CliRequest {
    #[serde(flatten)]
    envelope: Envelope,
    command: CliCommand,
}

#[derive(Deserialize)]
struct CliCommand {
    operation: CliOperation,
    no_auto_upgrade: bool,
    dry_run: bool,
    continue_unfinished_turns: bool,
    resume_crashed: bool,
    session_ids: Option<Vec<String>>,
    candidate: Option<StageRef>,
    local_exe: Option<PathBuf>,
    target_exe: Option<PathBuf>,
    sha256: Option<String>,
}

impl CliCommand {
    fn selection(
        &self,
        auto_apply: bool,
        stage: Option<StagedUpdate>,
    ) -> Result<Option<Selection>, &'static str> {
        match self.operation {
            CliOperation::Restart => {
                if self.local_exe.is_some() || self.target_exe.is_some() || self.sha256.is_some() {
                    return Err("invalid_restart_command");
                }
                if let Some(candidate) = &self.candidate {
                    match_stage(stage.clone(), candidate)?;
                }
                Ok(if auto_apply && !self.no_auto_upgrade {
                    stage
                        .as_ref()
                        .map(|stage| Selection::Stage(StageRef::from(stage)))
                } else {
                    None
                })
            }
            CliOperation::ReplaceExe => {
                // The CLI may include the stage shown in its status snapshot with a local EXE.
                // Explicit local selection still binds preflight to the file and requested digest.
                if let Some(path) = &self.local_exe {
                    return Ok(Some(Selection::Local {
                        path: path.clone(),
                        sha256: self.sha256.clone(),
                    }));
                }
                let reference = self
                    .candidate
                    .as_ref()
                    .ok_or("invalid_replacement_candidate")?;
                if self.sha256.is_some() {
                    return Err("invalid_replacement_candidate");
                }
                match_stage(stage, reference)?;
                Ok(Some(Selection::Stage(reference.clone())))
            }
        }
    }

    fn restart_request<'a>(&'a self, mode: &'a str, id: &'a str) -> RestartRequest<'a> {
        RestartRequest {
            mode,
            restart_id: Some(id),
            continue_unfinished_turns: self.continue_unfinished_turns,
            resume_crashed: self.resume_crashed,
            session_ids: self.session_ids.as_deref(),
            expected_live_session_count: None,
        }
    }
}

#[derive(Serialize, Deserialize)]
struct CliReceipt {
    schema_version: u32,
    request_id: String,
    ok: bool,
    mode: String,
    operation: CliOperation,
    dry_run: bool,
    auto_upgraded: Option<bool>,
    from_version: Option<String>,
    to_version: Option<String>,
    restart_id: Option<String>,
    stage_id: Option<String>,
    phase: String,
    rolled_back: bool,
    error_code: Option<String>,
    error: Option<String>,
    plan_path: Option<PathBuf>,
    target_exe: Option<PathBuf>,
    new_exe_sha256: Option<String>,
    session_count: usize,
    updated_at: String,
}

impl CliReceipt {
    fn new(id: String, command: &CliCommand) -> Self {
        let mode = if command.operation == CliOperation::Restart {
            "hub"
        } else {
            "replace-exe"
        };
        Self {
            schema_version: 1,
            request_id: id,
            mode: mode.into(),
            operation: command.operation,
            dry_run: command.dry_run,
            ok: false,
            auto_upgraded: Some(false),
            from_version: Some(CURRENT.into()),
            to_version: (mode == "hub").then(|| CURRENT.into()),
            restart_id: None,
            stage_id: None,
            phase: "rejected".into(),
            rolled_back: false,
            error_code: None,
            error: None,
            plan_path: None,
            target_exe: None,
            new_exe_sha256: None,
            session_count: 0,
            updated_at: store::now_timestamp(),
        }
    }

    fn replacement(&mut self, attempt: &Prepared) {
        let plan = &attempt.journal.plan;
        self.mode = "replace-exe".into();
        self.to_version = Some(plan.to_version.clone());
        self.stage_id = plan.stage_id.clone();
        self.target_exe = plan.target_exe.clone();
        self.new_exe_sha256 = plan.new_exe_sha256.clone();
        if !self.dry_run {
            self.restart_id = Some(plan.restart_id.clone());
            self.plan_path = Some(attempt.plan_path.clone());
        }
    }

    fn status(&mut self, phase: &str, error: Option<&str>) {
        self.phase = phase.into();
        self.ok = matches!(phase, "accepted" | "dry_run_ok" | "completed");
        self.error_code = error.map(str::to_owned);
        self.error = error.map(str::to_owned);
        self.updated_at = store::now_timestamp();
    }

    fn write(&self, store: &UpdateStore) -> Result<(), String> {
        store::write_json(&cli_path(store, &self.request_id), self)
    }
}

fn cli_path(store: &UpdateStore, id: &str) -> PathBuf {
    store
        .updates_dir()
        .join("cli")
        .join(format!("{id}.result.json"))
}

enum ApplyError {
    Prepare(String),
    Restart(RestartError),
    Helper(String),
}

impl ApplyError {
    fn code(&self) -> &'static str {
        match self {
            Self::Prepare(_) => "update_prepare_failed",
            Self::Restart(RestartError::SessionCountChanged) => "live_session_count_changed",
            Self::Restart(RestartError::Unconfirmed) => "restart_unconfirmed",
            Self::Restart(RestartError::Refused(_)) => "restart_refused",
            Self::Helper(_) => "helper_launch_failed",
        }
    }

    fn message(&self) -> String {
        match self {
            Self::Prepare(error) => format!("无法准备更新：{error}"),
            Self::Restart(error) => error.to_string(),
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

    pub fn prompt_local(self: &Arc<Self>, app: &AppHandle, shell: &Arc<HubShell>, path: PathBuf) {
        self.start_tray_action(
            app,
            shell,
            Action::Apply(Selection::Local { path, sha256: None }, UpdateSource::Tray),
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
        let preflight = |detail: String| match detail.as_str() {
            "stale_stage" => OperationError::Rejected("stale_stage"),
            "update_lock_busy" | "update_attempt_in_progress" => {
                OperationError::Rejected("update_busy")
            }
            _ => OperationError::Failed("update_prepare_failed", detail),
        };
        let candidate = self
            .verify(selection.clone(), None)
            .await
            .map_err(preflight)?;
        let version = &candidate.build.version;
        let digest = &candidate.build.exe_sha256;
        let details = match &selection {
            Selection::Stage(_) => format!("SHA-256 {}…", &digest[..12]),
            Selection::Local { .. } => candidate.path.display().to_string(),
        };
        let preview = HubApi::new(hub.port)
            .restart_preview(&hub.token)
            .await
            .map_err(|error| {
                OperationError::Failed(
                    "restart_preview_failed",
                    format!("无法获取活跃会话数量：{error}"),
                )
            })?;
        let count = preview.live_session_count;
        if !confirm(app, "优雅重启并升级", &format!(
            "将升级到 v{version}（{details}）。当前有 {count} 个活跃会话，Hub 将在重启后恢复会话。是否继续？"
        ), "重启并升级").await {
            return Ok(OperationOutcome::Cancelled);
        }
        let _ops = shell.ops.lock().await;
        require_bridge(shell, &hub.bridge_id)?;
        let selection = match selection {
            Selection::Local { path, .. } => Selection::Local {
                path,
                sha256: Some(digest.clone()),
            },
            staged => staged,
        };
        let verified = self.verify(selection, None).await.map_err(preflight)?;
        let mut attempt = self
            .prepare(verified, hub, source)
            .await
            .map_err(preflight)?;
        let id = attempt.journal.restart_id.clone();
        let request = RestartRequest {
            expected_live_session_count: Some(count),
            ..RestartRequest::new("replace-exe", Some(&id))
        };
        self.apply_prepared(app, shell, hub, &mut attempt, &request, |_, _| Ok(()))
            .await
            .map_err(|error| OperationError::Failed(error.code(), error.message()))?;
        Ok(OperationOutcome::Handoff)
    }

    async fn prepare(
        &self,
        candidate: VerifiedCandidate,
        hub: &UpdateHub,
        source: UpdateSource,
    ) -> Result<Prepared, String> {
        let (store, port, process) = (self.store.clone(), hub.port, hub.process);
        tokio::task::spawn_blocking(move || {
            Prepared::new(&store, candidate, port, Some(process), source)
        })
        .await
        .map_err(|_| "update_preflight_failed")?
    }

    /// The caller holds the shell operation lock across preflight, Hub stop, and helper handoff.
    async fn apply_prepared(
        &self,
        app: &AppHandle,
        shell: &Arc<HubShell>,
        hub: &UpdateHub,
        attempt: &mut Prepared,
        request: &RestartRequest<'_>,
        accepted: impl FnOnce(&Prepared, usize) -> Result<(), String>,
    ) -> Result<(), ApplyError> {
        attempt.reserve().map_err(ApplyError::Prepare)?;
        self.publish(app, shell, &hub.bridge_id);
        shell.set_restarting(
            app,
            "正在重启并升级…",
            &format!("v{}", attempt.journal.plan.to_version),
        );
        let mut count = 0;
        if let Err(error) = shell
            .stop_owned_for_restart(request, |value| count = value)
            .await
        {
            if let Err(error) = attempt.release_reservation() {
                shell.log(&format!("could not clear refused update attempt: {error}"));
                // Keep the journal available for reconciliation.
                attempt
                    .files
                    .retain(|p| p != &attempt.dir.join("journal.json"));
            }
            shell.abort_planned_stop(Some(app), &error.to_string());
            return Err(ApplyError::Restart(error));
        }
        let result = attempt
            .authorize()
            .and_then(|()| accepted(attempt, count))
            .and_then(|()| attempt.launch());
        if let Err(error) = result {
            attempt.fail("helper_launch_failed");
            shell.start_locked(app).await;
            if shell.update_hub().is_some() {
                shell
                    .settle_restart(app, &attempt.journal.restart_id, hub.port)
                    .await;
            }
            return Err(ApplyError::Helper(error));
        }
        shell.log("update helper launched");
        Ok(())
    }

    async fn watch_cli(self: Arc<Self>, app: AppHandle, shell: Arc<HubShell>) {
        loop {
            if let Some(hub) = shell.update_hub() {
                if let Ok(Some(request)) = claim::<CliRequest>(&self.store, "cli-request.json") {
                    if request.envelope.valid_for(&hub.bridge_id, epoch_now())
                        && !cli_path(&self.store, &request.envelope.request_id).exists()
                    {
                        self.handle_cli(&app, &shell, &hub, request).await;
                    }
                }
            }
            tokio::time::sleep(WATCH_INTERVAL).await;
        }
    }

    async fn handle_cli(
        self: &Arc<Self>,
        app: &AppHandle,
        shell: &Arc<HubShell>,
        hub: &UpdateHub,
        request: CliRequest,
    ) {
        let command = request.command;
        let mut receipt = CliReceipt::new(request.envelope.request_id, &command);
        if let Ok(operation) = self.reserve(Admission::Cli) {
            self.publish(app, shell, &hub.bridge_id);
            let _ops = shell.ops.lock().await;
            if require_bridge(shell, &hub.bridge_id).is_ok() {
                self.run_cli(app, shell, hub, &command, &mut receipt).await;
            } else {
                receipt.status("rejected", Some("stale_bridge"));
            }
            drop(operation);
        } else {
            receipt.status("rejected", Some("update_busy"));
        }
        if let Err(error) = receipt.write(&self.store) {
            shell.log(&format!("CLI update receipt: {error}"));
        }
        if let Some(active) = shell.update_hub() {
            self.publish(app, shell, &active.bridge_id);
        }
    }

    async fn run_cli(
        self: &Arc<Self>,
        app: &AppHandle,
        shell: &Arc<HubShell>,
        hub: &UpdateHub,
        command: &CliCommand,
        receipt: &mut CliReceipt,
    ) {
        let stage = self
            .store
            .load_state()
            .ok()
            .and_then(|state| self.stage(&state));
        let auto_apply = self.config.updater.auto_apply_on_restart;
        match command.selection(auto_apply, stage) {
            Ok(Some(selection)) => {
                let verified = match self.verify(selection, command.target_exe.clone()).await {
                    Ok(candidate) => candidate,
                    Err(error) => {
                        if command.operation == CliOperation::Restart && command.candidate.is_none()
                        {
                            shell.log(&format!("CLI automatic update deferred: {error}"));
                            return self
                                .restart_cli_hub(app, shell, hub, command, receipt)
                                .await;
                        }
                        receipt.status("rejected", Some(&error));
                        return;
                    }
                };
                let mut attempt = match self.prepare(verified, hub, UpdateSource::Cli).await {
                    Ok(attempt) => attempt,
                    Err(error) => {
                        receipt.status("rejected", Some(&error));
                        return;
                    }
                };
                receipt.replacement(&attempt);
                if command.dry_run {
                    let preview = HubApi::new(hub.port).restart_preview(&hub.token).await;
                    match preview {
                        Ok(preview) => {
                            receipt.session_count = preview.live_session_count;
                            receipt.status("dry_run_ok", None);
                        }
                        Err(_) => receipt.status("rejected", Some("restart_preview_failed")),
                    }
                    return;
                }
                let id = attempt.journal.restart_id.clone();
                let request = command.restart_request("replace-exe", &id);
                let result = self
                    .apply_prepared(app, shell, hub, &mut attempt, &request, |_, count| {
                        receipt.session_count = count;
                        receipt.auto_upgraded = None;
                        receipt.status("accepted", None);
                        receipt.write(&self.store)
                    })
                    .await;
                if let Err(error) = result {
                    receipt.auto_upgraded = Some(false);
                    let phase = if matches!(error, ApplyError::Helper(_)) {
                        "failed"
                    } else {
                        "rejected"
                    };
                    receipt.status(phase, Some(error.code()));
                } else {
                    app.exit(0);
                }
            }
            Ok(None) => {
                self.restart_cli_hub(app, shell, hub, command, receipt)
                    .await
            }
            Err(code) => receipt.status("rejected", Some(code)),
        }
    }

    async fn restart_cli_hub(
        &self,
        app: &AppHandle,
        shell: &Arc<HubShell>,
        hub: &UpdateHub,
        command: &CliCommand,
        receipt: &mut CliReceipt,
    ) {
        if command.dry_run {
            match HubApi::new(hub.port).restart_preview(&hub.token).await {
                Ok(preview) => {
                    receipt.session_count = preview.live_session_count;
                    receipt.status("dry_run_ok", None);
                }
                Err(_) => receipt.status("rejected", Some("restart_preview_failed")),
            }
            return;
        }
        let Ok(id) = store::new_update_id() else {
            receipt.status("rejected", Some("update_rng_failed"));
            return;
        };
        receipt.restart_id = Some(id.clone());
        let request = command.restart_request("hub", &id);
        let result = shell
            .restart_hub_locked(app, &request, |count| {
                receipt.session_count = count;
                receipt.status("accepted", None);
                if let Err(error) = receipt.write(&self.store) {
                    shell.log(&format!("CLI restart acceptance receipt: {error}"));
                }
            })
            .await;
        match result {
            Ok(true) => receipt.status("completed", None),
            Ok(false) => receipt.status("failed", Some("hub_restart_incomplete")),
            Err(error) => receipt.status("rejected", Some(ApplyError::Restart(error).code())),
        }
    }
}

#[derive(Default, Deserialize, Serialize)]
struct Notifications {
    update: Option<String>,
    legacy: Option<String>,
    resume: Option<String>,
    #[serde(default)]
    resume_failed_count: Option<u32>,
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

#[derive(Deserialize)]
struct LegacyResult {
    ok: bool,
    rolled_back: bool,
    restart_id: Option<String>,
    phase: Option<String>,
    from_version: Option<String>,
    to_version: Option<String>,
    updated_at: Option<f64>,
    #[serde(default)]
    resume_failed: u32,
}

#[derive(Deserialize)]
struct ResumeResult {
    completed: bool,
    restart_id: Option<String>,
    sessions: std::collections::BTreeMap<String, ResumeSession>,
}

#[derive(Deserialize)]
struct ResumeSession {
    ok: bool,
    #[serde(default)]
    skipped: bool,
}

impl UpdateController {
    async fn watch_results(&self, app: AppHandle, shell: Arc<HubShell>) {
        let mut seen = Notifications::load(&self.store);
        loop {
            self.notify_results(&app, &shell, &mut seen);
            if let Some(hub) = shell.update_hub() {
                self.notify_upgrade_resume(&app, &shell, &hub, &mut seen)
                    .await;
            }
            tokio::time::sleep(Duration::from_secs(2)).await;
        }
    }

    fn notify_results(&self, app: &AppHandle, shell: &HubShell, seen: &mut Notifications) {
        let mut changed = false;
        let outcome = self
            .store
            .load_state()
            .ok()
            .and_then(|state| state.last_result);
        if let Some(result) = &outcome {
            self.clean_terminal_files(result);
            let key = notification_key(result);
            if seen.update.as_ref() != Some(&key) {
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
                if let Err(error) = self.finish_cli_receipts(result) {
                    shell.log(&format!("complete CLI update receipt: {error}"));
                }
                seen.update = Some(key);
                changed = true;
            }
        }
        let path = self.store.portable_root().join("restart_plan.result.json");
        if let Ok(Some(result)) = store::read_json::<LegacyResult>(&path, 1024 * 1024) {
            let key = format!(
                "{:?}:{:?}:{:?}",
                result.restart_id, result.phase, result.updated_at
            );
            if seen.legacy.as_ref() != Some(&key) {
                if outcome
                    .as_ref()
                    .is_none_or(|current| Some(&current.restart_id) != result.restart_id.as_ref())
                {
                    if result.rolled_back {
                        desktop_toast::update_rolled_back(app, result.from_version.as_deref());
                    } else if result.ok {
                        if let (Some(from), Some(to)) = (&result.from_version, &result.to_version) {
                            desktop_toast::update_committed(app, from, to);
                        } else {
                            desktop_toast::update_started(app, CURRENT);
                        }
                    } else {
                        desktop_toast::update_failed(app, false);
                    }
                    if result.resume_failed > 0 {
                        desktop_toast::resume_failed(app, result.resume_failed);
                    }
                }
                seen.legacy = Some(key);
                changed = true;
            }
        }
        if changed {
            self.save_notifications(shell, seen);
        }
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

    async fn notify_upgrade_resume(
        &self,
        app: &AppHandle,
        shell: &HubShell,
        hub: &UpdateHub,
        seen: &mut Notifications,
    ) {
        let Ok(state) = self.store.load_state() else {
            return;
        };
        let Some(result) = state.last_result else {
            return;
        };
        let already_notified = seen.resume.as_deref() == Some(&result.restart_id);
        if already_notified && seen.resume_failed_count.is_some() {
            return;
        }
        let disk_result = self
            .store
            .portable_root()
            .join("data/resume_on_start.result.json");
        let count = store::read_json::<ResumeResult>(&disk_result, 4 * 1024 * 1024)
            .ok()
            .flatten()
            .filter(|resume| {
                resume.completed && resume.restart_id.as_deref() == Some(&result.restart_id)
            })
            .map(|resume| {
                resume
                    .sessions
                    .values()
                    .filter(|session| session.skipped || !session.ok)
                    .count()
            });
        let count = match count {
            Some(count) => count,
            None => {
                let api = HubApi::new(hub.port);
                let Ok(status) = api.restart_status(Duration::from_secs(2)).await else {
                    return;
                };
                if status.restart_id.as_deref() != Some(&result.restart_id) || !status.is_terminal()
                {
                    return;
                }
                status.failed_count.saturating_add(status.skipped_count) as usize
            }
        };
        let count = u32::try_from(count).unwrap_or(u32::MAX);
        if count > 0 && !already_notified {
            desktop_toast::resume_failed(app, count);
        }
        seen.resume = Some(result.restart_id);
        seen.resume_failed_count = Some(count);
        self.save_notifications(shell, seen);
    }

    fn save_notifications(&self, shell: &HubShell, notifications: &Notifications) {
        if let Err(error) = store::write_json(
            &self.store.updates_dir().join("notifications.json"),
            notifications,
        ) {
            shell.log(&format!("save update notifications: {error}"));
        }
    }

    fn finish_cli_receipts(&self, result: &UpdateOutcomeRecord) -> Result<(), String> {
        let dir = self.store.updates_dir().join("cli");
        if store::safe_metadata(&dir)?.is_none() {
            return Ok(());
        }
        for entry in fs::read_dir(dir).map_err(|e| e.to_string())?.flatten() {
            let path = entry.path();
            let Some(id) = path
                .file_name()
                .and_then(|name| name.to_str())
                .and_then(|name| name.strip_suffix(".result.json"))
                .filter(|id| request_id_valid(id))
            else {
                continue;
            };
            let Ok(Some(mut receipt)) =
                store::read_json::<CliReceipt>(&path, store::MAX_MANIFEST_BYTES)
            else {
                continue;
            };
            if receipt.schema_version != 1
                || receipt.request_id != id
                || receipt.mode != "replace-exe"
                || receipt.restart_id.as_deref() != Some(&result.restart_id)
                || !matches!(receipt.phase.as_str(), "accepted" | "recovery_required")
            {
                continue;
            }
            receipt.auto_upgraded = Some(result.outcome == UpdateOutcome::Committed);
            receipt.rolled_back = result.outcome == UpdateOutcome::RolledBack;
            match result.outcome {
                UpdateOutcome::Committed => receipt.status("completed", None),
                UpdateOutcome::Failed => receipt.status("failed", Some("update_failed")),
                UpdateOutcome::RolledBack => {
                    receipt.status("rolled_back", Some("update_rolled_back"))
                }
                UpdateOutcome::RecoveryRequired => {
                    receipt.status("recovery_required", Some("update_recovery_required"))
                }
            }
            receipt.write(&self.store)?;
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const BRIDGE: &str = "0123456789abcdef0123456789abcdef";
    const STAGE_ID: &str = "fedcba9876543210fedcba9876543210";

    fn controller_in(root: &Path) -> UpdateController {
        UpdateController {
            store: UpdateStore::new(root).unwrap(),
            config: FileConfig::default(),
            current: Version::new(1, 0, 0),
            feed: None,
            admission: Mutex::new(None),
            projection: Mutex::new(Projection::default()),
            trial: None,
        }
    }

    fn stage() -> StagedUpdate {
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

    #[test]
    fn console_claim_validates_expiry_bridge_and_stage() {
        let root = tempfile::tempdir().unwrap();
        let store = UpdateStore::new(root.path()).unwrap();
        let path = store.updates_dir().join("console-request.json");
        let now = store::timestamp_seconds("2026-01-01T00:00:00Z").unwrap();
        let mut body = serde_json::json!({
            "schema_version": 1, "request_id": STAGE_ID, "bridge_id": BRIDGE,
            "created_at": "2026-01-01T00:00:00Z", "expires_at": "2026-01-01T00:00:30.250Z",
            "action": "check", "stage_id": null, "version": null
        });
        store::write_json(&path, &body).unwrap();
        assert!(matches!(
            claim::<ConsoleRequest>(&store, "console-request.json")
                .unwrap()
                .unwrap()
                .action(),
            Some(Action::Check { manual: true })
        ));
        assert!(claim::<ConsoleRequest>(&store, "console-request.json")
            .unwrap()
            .is_none());
        for (bridge, time) in [(BRIDGE, now + 31), (STAGE_ID, now)] {
            let request: ConsoleRequest = serde_json::from_value(body.clone()).unwrap();
            assert!(!request.envelope.valid_for(bridge, time));
        }
        body["request_id"] = "request-AB_123".into();
        let request: ConsoleRequest = serde_json::from_value(body.clone()).unwrap();
        assert!(matches!(
            request.validated_action(BRIDGE, now),
            Ok(Action::Check { manual: true })
        ));
        body["action"] = "unknown-action".into();
        let request: ConsoleRequest = serde_json::from_value(body.clone()).unwrap();
        assert!(matches!(
            request.validated_action(BRIDGE, now),
            Err("unknown_update_action")
        ));
        body["request_id"] = "invalid id".into();
        let request: ConsoleRequest = serde_json::from_value(body.clone()).unwrap();
        assert!(matches!(
            request.validated_action(BRIDGE, now),
            Err("invalid_update_request_id")
        ));
        body["request_id"] = STAGE_ID.into();
        body["action"] = "prompt".into();
        body["stage_id"] = STAGE_ID.into();
        body["version"] = "2.0.0".into();
        let request: ConsoleRequest = serde_json::from_value(body).unwrap();
        let Some(Action::Apply(Selection::Stage(reference), UpdateSource::Console)) =
            request.action()
        else {
            panic!("valid console request must target the stage");
        };
        assert!(match_stage(Some(stage()), &reference).is_ok());
        assert_eq!(match_stage(None, &reference), Err("stale_stage"));
    }

    #[test]
    fn only_one_operation_can_hold_admission() {
        let root = tempfile::tempdir().unwrap();
        let updater = Arc::new(controller_in(root.path()));
        let discovery = updater.reserve(Admission::Discovery).unwrap();
        for kind in [
            Admission::NativeConfirmation,
            Admission::Cli,
            Admission::Download,
            Admission::Skip,
            Admission::Clear,
        ] {
            assert!(matches!(updater.reserve(kind), Err("update_busy")));
        }
        drop(discovery);
        assert!(updater.reserve(Admission::NativeConfirmation).is_ok());
    }

    fn cli_command(operation: CliOperation) -> CliCommand {
        CliCommand {
            operation,
            no_auto_upgrade: false,
            dry_run: false,
            continue_unfinished_turns: true,
            resume_crashed: false,
            session_ids: None,
            candidate: None,
            local_exe: None,
            target_exe: None,
            sha256: None,
        }
    }

    #[test]
    fn cli_restart_auto_apply_opt_out_and_stale_candidate() {
        let mut command = cli_command(CliOperation::Restart);
        let stage = stage();
        assert!(matches!(
            command.selection(true, Some(stage.clone())),
            Ok(Some(Selection::Stage(_)))
        ));
        assert!(matches!(
            command.selection(false, Some(stage.clone())),
            Ok(None)
        ));
        command.no_auto_upgrade = true;
        assert!(matches!(
            command.selection(true, Some(stage.clone())),
            Ok(None)
        ));
        command.candidate = Some(StageRef {
            stage_id: stage.id.clone(),
            version: "9.0.0".into(),
        });
        assert!(matches!(
            command.selection(true, Some(stage)),
            Err("stale_stage")
        ));
        command.operation = CliOperation::ReplaceExe;
        command.local_exe = Some("selected.exe".into());
        assert!(matches!(
            command.selection(true, Some(self::stage())),
            Ok(Some(Selection::Local { .. }))
        ));
        command.local_exe = None;
        assert!(matches!(
            command.selection(true, Some(self::stage())),
            Err("stale_stage")
        ));
    }

    #[test]
    fn cli_dry_run_prepares_and_cleans_files_and_writes_secret_free_receipt() {
        let root = tempfile::tempdir().unwrap();
        let updater = controller_in(root.path());
        let exe = root.path().join("known-good.exe");
        let replacement = root.path().join("new.exe");
        fs::write(&exe, b"OLD").unwrap();
        fs::write(&replacement, b"NEW").unwrap();
        let old_sha = update_helper::sha256_hex(b"OLD");
        let new_sha = update_helper::sha256_hex(b"NEW");
        let candidate = VerifiedCandidate {
            path: replacement.clone(),
            target: exe.clone(),
            old_sha,
            build: BuildInfo {
                portable: true,
                version: "2.0.0".into(),
                exe_sha256: new_sha.clone(),
                payload_id: "payload-test".into(),
                update_plan_versions: vec![2],
                update_boot_protocol: 1,
            },
            bytes: 3,
            stage_id: None,
        };
        let mut command = cli_command(CliOperation::ReplaceExe);
        command.dry_run = true;
        command.local_exe = Some(replacement);
        let mut receipt = CliReceipt::new("request_123".into(), &command);
        let attempt =
            Prepared::new(&updater.store, candidate, 4444, None, UpdateSource::Cli).unwrap();
        let dir = attempt.dir.clone();
        let staged = attempt.journal.plan.staged_exe.clone().unwrap();
        receipt.replacement(&attempt);
        receipt.status("dry_run_ok", None);
        receipt.write(&updater.store).unwrap();
        let persisted = fs::read_to_string(cli_path(&updater.store, "request_123")).unwrap();
        let raw: serde_json::Value = serde_json::from_str(&persisted).unwrap();
        assert_eq!(raw.as_object().unwrap().len(), 20);
        assert_eq!(raw["operation"], "replace-exe");
        assert_eq!(raw["phase"], "dry_run_ok");
        assert_eq!(raw["new_exe_sha256"], new_sha);
        assert_eq!(raw["ok"], true);
        assert!(raw["restart_id"].is_null());
        assert!(!persisted.to_ascii_lowercase().contains("token"));
        drop(attempt);
        assert!(!staged.exists() && !dir.exists());
        assert_eq!(fs::read(exe).unwrap().as_slice(), b"OLD");
        assert!(updater.store.load_state().unwrap().active_attempt.is_none());
    }

    #[test]
    fn cli_explicit_missing_exe_is_a_preflight_error() {
        let root = tempfile::tempdir().unwrap();
        let updater = controller_in(root.path());
        let mut command = cli_command(CliOperation::ReplaceExe);
        command.local_exe = Some(root.path().join("missing.exe"));
        let selection = command.selection(true, None).unwrap().unwrap();
        let Err(code) = updater.verify_candidate(&selection, None) else {
            panic!("missing source accepted")
        };
        let mut receipt = CliReceipt::new("request_456".into(), &command);
        receipt.status("rejected", Some(&code));
        receipt.write(&updater.store).unwrap();
        assert!(!receipt.ok && receipt.error_code.is_some());
        assert!(updater.store.load_state().unwrap().active_attempt.is_none());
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
        let probe = |port| cold_endpoint_with_peer_probe(&root, port, || Ok(false));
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
