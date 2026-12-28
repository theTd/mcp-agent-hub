//! What the hub's owner asks for on the command line: `hub restart` and its options arrive as lines
//! of this app's own hub (see `hub_wire`). Every command ID is carried out once. Its latest report
//! is kept on disk, because both the hub and this app may be replaced before it is final.

use std::collections::HashSet;

use serde_json::{json, Value};

use super::*;
use crate::hub_api::BUSY;
use crate::hub_wire::{self, Op, Payload, Report, Request, State};
use crate::owned_hub::HubRequest;

/// All of them fit into the queue towards the hub at once.
const KEEP: usize = 24;
const MAX_BYTES: usize = 1024 * 1024;
/// More would not fit on one line of the pipe.
const MAX_LOST: usize = 200;

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct Entry {
    payload: Payload,
    report: Report,
    /// The upgrade whose journal says how this ends.
    attempt_id: Option<String>,
}

pub(super) struct Requests {
    path: PathBuf,
    /// Oldest first. When they cannot be read, nothing new is carried out.
    entries: Result<Vec<Entry>, String>,
    /// The ones this process is working on.
    active: HashSet<String>,
    /// The final reports that one run of the hub already got.
    told: (String, HashSet<String>),
}

impl Requests {
    pub fn load(store: &UpdateStore) -> Self {
        let path = store.updates_dir().join("requests.json");
        Self {
            entries: store::read_json(&path, MAX_BYTES).map(Option::unwrap_or_default),
            path,
            active: HashSet::new(),
            told: Default::default(),
        }
    }

    /// Write a request down before anything happens for it. `Err` is its answer when nothing will.
    fn accept(&mut self, request: &Request) -> Result<(), Report> {
        let refuse = |code: &str, why: &str| Err(refused(&request.id, code, why));
        let mut entries = match &self.entries {
            Ok(entries) => entries.clone(),
            Err(error) => {
                let why = format!("无法读取 {}：{error}", self.path.display());
                return refuse("update_state_unavailable", &why);
            }
        };
        if let Some(known) = entries.iter().find(|entry| entry.report.id == request.id) {
            return if known.payload == request.payload {
                Err(known.report.clone())
            } else {
                refuse("key_reuse", "这个命令号已用于另一项操作")
            };
        }
        if entries.len() >= KEEP {
            let Some(oldest) = entries.iter().position(|e| e.report.state.is_final()) else {
                return refuse("update_busy", "未完成的请求太多");
            };
            entries.remove(oldest);
        }
        entries.push(Entry {
            payload: request.payload.clone(),
            report: Report::new(&request.id, State::Accepted),
            attempt_id: None,
        });
        if let Err(error) = self.save(entries) {
            return refuse("update_state_unavailable", &error);
        }
        self.active.insert(request.id.clone());
        Ok(())
    }

    fn save(&mut self, entries: Vec<Entry>) -> Result<(), String> {
        store::write_json(&self.path, &entries)?;
        self.entries = Ok(entries);
        Ok(())
    }

    fn record(&mut self, report: &Report, attempt: Option<&str>) -> Result<(), String> {
        let mut entries = self.entries.clone()?;
        let entry = entries
            .iter_mut()
            .find(|entry| entry.report.id == report.id)
            .ok_or("unknown request")?;
        entry.report = report.clone();
        if attempt.is_some() {
            entry.attempt_id = attempt.map(str::to_owned);
        }
        if report.state.is_final() {
            self.active.remove(&report.id);
        }
        self.save(entries)
    }

    /// Left unfinished by an earlier process.
    fn inherited(&self) -> Vec<Entry> {
        let open = |entry: &&Entry| {
            !entry.report.state.is_final() && !self.active.contains(&entry.report.id)
        };
        let entries = self.entries.iter().flatten();
        entries.filter(open).cloned().collect()
    }

    /// Give the hub of this run every final report it does not have yet. A hub that was restarted
    /// has marked the open ones as unconfirmed, and one it never heard of changes nothing.
    fn tell(&mut self, run_id: &str, send: impl Fn(&Report) -> bool) {
        if self.told.0 != run_id {
            self.told = (run_id.into(), HashSet::new());
        }
        for entry in self.entries.iter().flatten() {
            let report = &entry.report;
            if report.state.is_final() && !self.told.1.contains(&report.id) && send(report) {
                self.told.1.insert(report.id.clone());
            }
        }
    }
}

fn refused(id: &str, code: &str, why: &str) -> Report {
    told(id, State::Refused, code, why)
}

fn told(id: &str, state: State, code: &str, message: &str) -> Report {
    Report {
        code: Some(code.into()),
        message: Some(message.into()),
        ..Report::new(id, state)
    }
}

/// What an operation that did not go through means for the command. Only a hub that keeps running
/// untouched makes it a refusal.
fn failure(id: &str, error: &OperationError) -> Report {
    let (state, code, why) = match error {
        OperationError::Rejected("stale_stage" | "no_staged_update") => {
            (State::Refused, "no_staged_update", "没有可用的已下载更新")
        }
        OperationError::Rejected("stale_bridge") => {
            (State::Refused, "hub_changed", "Hub 已重新启动，请重新提交")
        }
        OperationError::Rejected(code) => (State::Refused, "update_busy", *code),
        OperationError::Failed("restart_refused", why) if why.contains(BUSY) => {
            (State::Refused, "busy", why.as_str())
        }
        OperationError::Failed("restart_unconfirmed", why) => {
            (State::Unconfirmed, "restart_unconfirmed", why.as_str())
        }
        OperationError::Failed("hub_restart_incomplete", why) => {
            (State::Failed, "restart_failed", why.as_str())
        }
        OperationError::Failed(code @ "helper_launch_failed", why) => {
            (State::Failed, *code, why.as_str())
        }
        OperationError::Failed(code, why) => {
            let code = match why.as_str() {
                known @ ("update_sha256_mismatch"
                | "same_update_exe"
                | "failed_update_version"
                | "not_a_hub_exe") => known,
                probe if probe.starts_with("build_info_") => "not_a_hub_exe",
                _ => code,
            };
            (State::Refused, code, explain(why))
        }
    };
    told(id, state, code, why)
}

fn sessions(settled: Option<&Settled>) -> Value {
    let Some(Settled { kept, lost }) = settled else {
        return Value::Null;
    };
    let mut sessions = json!({"kept": kept, "lost": lost[..lost.len().min(MAX_LOST)]});
    if lost.len() > MAX_LOST {
        sessions["lost_total"] = json!(lost.len());
    }
    sessions
}

fn restarted(id: &str, settled: &Settled) -> Report {
    let sessions = sessions(Some(settled));
    let result = json!({"from_version": CURRENT, "to_version": CURRENT, "sessions": sessions});
    Report {
        result: Some(result),
        ..Report::new(id, State::Restarted)
    }
}

/// How a restart of the same version ended. `running`: some hub answers now.
fn restart_report(
    id: &str,
    outcome: Result<Option<Settled>, RestartError>,
    running: bool,
) -> Report {
    match outcome {
        Ok(Some(settled)) => restarted(id, &settled),
        Ok(None) if running => told(
            id,
            State::Unconfirmed,
            "restart_unconfirmed",
            "Hub 已重新启动，但没有确认这次重启已完成",
        ),
        Ok(None) => told(
            id,
            State::Failed,
            "restart_failed",
            "Hub 已停止，新的 Hub 没有启动成功",
        ),
        Err(error) => {
            let error = ApplyError::Restart(error);
            failure(id, &OperationError::Failed(error.code(), error.message()))
        }
    }
}

fn describe(found: &Inspected) -> Value {
    let (source, digest_checked) = match found.origin {
        Origin::Staged(_) => ("staged", true),
        Origin::Local { digest_checked } => ("local", digest_checked),
    };
    json!({
        "source": source,
        "path": found.exe.path(),
        "sha256": found.exe.sha256(),
        "bytes": found.bytes,
        "file_version": found.file_version,
        "digest_checked": digest_checked,
    })
}

impl UpdateController {
    fn requests(&self) -> std::sync::MutexGuard<'_, Requests> {
        self.requests.lock().unwrap_or_else(|e| e.into_inner())
    }

    pub(super) async fn serve(self: Arc<Self>, app: AppHandle, shell: Arc<HubShell>) {
        let Some(mut inbox) = shell.take_requests() else {
            return;
        };
        let mut tick = tokio::time::interval(Duration::from_secs(1));
        loop {
            tokio::select! {
                request = inbox.recv() => match request {
                    Some(request) => self.receive(&app, &shell, request),
                    None => return,
                },
                _ = tick.tick() => {
                    let Some(hub) = shell.update_hub() else { continue };
                    self.settle_inherited(&hub.api).await;
                    self.requests().tell(&hub.bridge_id, |report| shell.report(report));
                }
            }
        }
    }

    fn receive(self: &Arc<Self>, app: &AppHandle, shell: &Arc<HubShell>, incoming: HubRequest) {
        let HubRequest { run_id, request } = incoming;
        if let Err(answer) = self.requests().accept(&request) {
            shell.report(&answer);
            return;
        }
        shell.log(&format!("request {}: {:?}", request.id, request.payload.op));
        let (updater, app, shell) = (self.clone(), app.clone(), shell.clone());
        tauri::async_runtime::spawn(async move {
            let done = updater.carry_out(&app, &shell, &run_id, &request).await;
            let report = match done {
                Ok(Some(report)) => report,
                // The helper replaces this process now, and the next one reports.
                Ok(None) => return app.exit(0),
                Err(error) => failure(&request.id, &error),
            };
            shell.log(&format!(
                "request {}: {:?} {}",
                request.id,
                report.state,
                report.code.as_deref().unwrap_or_default()
            ));
            let mut requests = updater.requests();
            if let Err(error) = requests.record(&report, None) {
                shell.log(&format!("save request {}: {error}", request.id));
                shell.report(&report);
            }
            if let Some(hub) = shell.update_hub() {
                requests.tell(&hub.bridge_id, |report| shell.report(report));
            }
        });
    }

    /// `Ok(None)`: handed over to the update helper.
    async fn carry_out(
        self: &Arc<Self>,
        app: &AppHandle,
        shell: &Arc<HubShell>,
        run_id: &str,
        request: &Request,
    ) -> Result<Option<Report>, OperationError> {
        let id = request.id.as_str();
        let hub = shell
            .update_hub()
            .filter(|hub| hub.bridge_id == run_id)
            .ok_or("stale_bridge")?;
        if request.payload.op == Op::Preview {
            return self.preview(&hub.api, request).await.map(Some);
        }
        let _flight = self.reserve(Admission::NativeConfirmation)?;
        require_idle(&self.store.load_state().map_err(|_| "update_busy")?)?;
        let note = |state: State, attempt: Option<&str>| {
            let report = Report::new(id, state);
            self.requests()
                .record(&report, attempt)
                .map_err(|error| OperationError::Failed("update_state_unavailable", error))?;
            shell.report(&report);
            Ok(())
        };
        let Some((selection, consent)) = self.choose(&request.payload)? else {
            let _ops = shell.ops.lock().await;
            require_bridge(shell, run_id)?;
            note(State::Working, None)?;
            let restart_id = hub_wire::restart_id(id);
            let restart = RestartRequest::new(&restart_id);
            let outcome = shell.restart_hub_locked(app, &restart).await;
            let running = shell.update_hub().is_some();
            return Ok(Some(restart_report(id, outcome, running)));
        };
        let steps = |step: Step<'_>| match step {
            Step::Confirming => note(State::Confirming, None),
            Step::Applying(attempt) => note(State::Working, Some(attempt)),
        };
        let source = UpdateSource::Cli;
        let done = self
            .upgrade(app, shell, &hub, selection, source, consent, steps)
            .await?;
        Ok(match done {
            OperationOutcome::Handoff => None,
            _ => Some(Report::new(id, State::Cancelled)),
        })
    }

    /// The replacement a request amounts to, and whether the user has to agree to it here. `None`
    /// for a restart of the same version.
    fn choose(&self, payload: &Payload) -> Result<Option<(Selection, bool)>, OperationError> {
        if let Some(exe) = &payload.exe {
            let (path, sha256) = (exe.into(), payload.sha256.clone());
            return Ok(Some((Selection::Local { path, sha256 }, true)));
        }
        let automatic = cold_enabled(&Boot::Normal, &self.config);
        if !payload.staged && !(payload.auto_upgrade && automatic) {
            return Ok(None);
        }
        let state = self.store.load_state().map_err(|_| "update_busy")?;
        match self.stage(&state) {
            Some(stage) => Ok(Some((Selection::Stage((&stage).into()), !automatic))),
            None if payload.staged => Err("no_staged_update".into()),
            None => Ok(None),
        }
    }

    async fn preview(
        self: &Arc<Self>,
        api: &HubApi,
        request: &Request,
    ) -> Result<Report, OperationError> {
        let live = api.summary(None).await.ok();
        let mut result = json!({
            "would": "restart",
            "needs_confirmation": false,
            "from_version": CURRENT,
            "live_sessions": live.map(|summary| summary.counts.live),
        });
        if let Some((selection, consent)) = self.choose(&request.payload)? {
            let updater = self.clone();
            let found = blocking(move || updater.inspect(&selection)).await?;
            result["would"] = json!("replace");
            result["needs_confirmation"] = json!(consent);
            result["candidate"] = describe(&found);
        }
        Ok(Report {
            result: Some(result),
            ..Report::new(&request.id, State::Previewed)
        })
    }

    async fn settle_inherited(&self, api: &HubApi) {
        let inherited = self.requests().inherited();
        for entry in inherited {
            if let Some(report) = self.outcome(api, &entry).await {
                let _ = self.requests().record(&report, None);
            }
        }
    }

    /// How a request of an earlier process ended, or `None` while the helper still works on it.
    async fn outcome(&self, api: &HubApi, entry: &Entry) -> Option<Report> {
        let id = entry.report.id.as_str();
        let Some(attempt) = &entry.attempt_id else {
            if entry.report.state != State::Working {
                let why = "桌面应用在执行之前退出，没有做任何改动";
                return Some(refused(id, "hub_changed", why));
            }
            return Some(match settled(api, &hub_wire::restart_id(id)).await {
                Some(settled) => restarted(id, &settled),
                None => restart_report(id, Ok(None), true),
            });
        };
        let Ok(Some(journal)) = self.store.read_journal(attempt) else {
            let why = format!("找不到升级记录 {attempt}");
            return Some(told(id, State::Unconfirmed, "restart_unconfirmed", &why));
        };
        let (state, code) = match journal.phase {
            AttemptPhase::Committed => (State::Replaced, None),
            AttemptPhase::RolledBack => (State::RolledBack, None),
            AttemptPhase::Failed => (State::Failed, Some("replace_failed")),
            AttemptPhase::RecoveryRequired => (State::Failed, Some("update_recovery_required")),
            _ => return None,
        };
        let plan = &journal.plan;
        let settled = if plan.hub_pid == 0 {
            None
        } else {
            settled(api, attempt).await
        };
        Some(Report {
            id: id.into(),
            state,
            code: code.map(str::to_owned),
            message: journal.error,
            result: Some(json!({
                "from_version": plan.from_version,
                "to_version": plan.to_version,
                "sha256": plan.new_exe_sha256,
                "attempt_id": attempt,
                "sessions": sessions(settled.as_ref()),
            })),
        })
    }
}

#[cfg(test)]
#[path = "requests_tests.rs"]
pub(crate) mod tests;
