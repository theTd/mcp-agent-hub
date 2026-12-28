//! The hub process this app owns, with no UI: launch `hub.exe serve` in a kill-on-close job, wait
//! until it answers with our token, stop it by closing its stdin. hub_supervisor drives these for
//! the app; the ignored tests below drive the same code headless against a real hub.

use std::ffi::OsString;
use std::fs::File;
use std::io::{BufRead, BufReader, Read, Write};
use std::path::Path;
#[cfg(feature = "portable")]
use std::path::PathBuf;
use std::process::{Child, ChildStdin, Command, ExitStatus, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::mpsc::{sync_channel, SyncSender};
use std::sync::{Arc, OnceLock};
use std::time::{Duration, Instant};

use serde_json::Value;

use crate::hub_api::{HubApi, HubInfo, RestartError};
use crate::hub_config::HubConfig;
use crate::hub_log;
use crate::hub_profile::{self, Token};
#[cfg(feature = "portable")]
use crate::hub_wire::{Report, State};
use crate::hub_wire::{Request, MAX_LINE};
use crate::windows_process::{self, HubJob, ProcessRef};

pub const READY_POLL: Duration = Duration::from_millis(250);
pub const READY_TIMEOUT: Duration = Duration::from_secs(60);
pub const GRACEFUL_STOP_WAIT: Duration = Duration::from_secs(10);
/// A planned restart lets the hub settle its receipt and close its terminals first.
pub const GRACEFUL_RESTART_WAIT: Duration = Duration::from_secs(15);
pub const PORT_RELEASE_WAIT: Duration = Duration::from_secs(10);
/// `serve --supervised` exits with this code to ask its supervisor for a fresh process.
pub const RESTART_EXIT_CODE: i32 = 75;
const PROBE_TIMEOUT: Duration = Duration::from_millis(1500);
const RESTART_CONFIRM_WAIT: Duration = Duration::from_secs(3);
const TERMINATE_WAIT: Duration = Duration::from_secs(5);
/// Lines waiting for a hub that is slow to read its stdin.
const INPUT_QUEUE: usize = 32;

/// A log sink usable across awaits.
pub type LogFn<'a> = &'a (dyn Fn(&str) + Sync);

pub fn exit_text(status: ExitStatus) -> String {
    match status.code() {
        Some(c) if c < 0 => format!("{c} / 0x{:08X}", c as u32),
        Some(c) => c.to_string(),
        None => "?".to_string(),
    }
}

/// "PID 123（name.exe）" for whoever listens on `port`, or `None` when nobody does.
pub fn port_occupier(port: u16) -> Option<String> {
    let pid = windows_process::listening_pid(port)?;
    let name = windows_process::process_name(pid).map(|name| format!("（{name}）"));
    Some(format!("PID {pid}{}", name.unwrap_or_default()))
}

pub async fn wait_port_free(port: u16, timeout: Duration) -> bool {
    let deadline = Instant::now() + timeout;
    loop {
        if windows_process::listening_pid(port).is_none() {
            return true;
        }
        if Instant::now() >= deadline {
            return false;
        }
        tokio::time::sleep(Duration::from_millis(200)).await;
    }
}

pub enum ReadyError {
    Cancelled,
    Failed(String),
}

/// What the hub said on its first stdout line, once it has said it.
pub type Announcement = Arc<OnceLock<Result<(), String>>>;

/// Ready means: the hub announced exactly the endpoint it was given, and this very process answers
/// there and accepts our token. `exited` reports an early exit; `cancel` lets a quit or restart interrupt the wait.
pub async fn wait_ready(
    api: &HubApi,
    announced: &Announcement,
    cancel: &AtomicBool,
    mut exited: impl FnMut() -> Option<String>,
) -> Result<HubInfo, ReadyError> {
    let deadline = Instant::now() + READY_TIMEOUT;
    loop {
        if cancel.load(Ordering::SeqCst) {
            return Err(ReadyError::Cancelled);
        }
        if let Some(code) = exited() {
            return Err(ReadyError::Failed(format!(
                "Hub 进程启动后退出了（退出码 {code}）。"
            )));
        }
        match announced.get() {
            Some(Err(error)) => return Err(ReadyError::Failed(error.clone())),
            Some(Ok(())) => {
                if let Ok(info) = api.health(PROBE_TIMEOUT).await {
                    return Ok(info);
                }
            }
            None => {}
        }
        if Instant::now() >= deadline {
            return Err(ReadyError::Failed(format!(
                "Hub 在 {} 秒内没有就绪。",
                READY_TIMEOUT.as_secs()
            )));
        }
        tokio::time::sleep(READY_POLL).await;
    }
}

/// The hub decides nothing about its address: any other answer than the endpoint we chose is wrong.
fn check_first_line(line: &[u8], port: u16) -> Result<(), String> {
    let announced: Option<Value> = serde_json::from_slice(line).ok();
    match announced {
        Some(value)
            if value["v"] == 1 && value["base_url"] == format!("http://127.0.0.1:{port}") =>
        {
            Ok(())
        }
        _ => Err("Hub 启动时没有报告预期的本机地址。".into()),
    }
}

/// Read the announcement, then keep draining stdout for the life of the process: requests for the
/// desktop go to `on_request`, everything else into hub.log.
fn follow_stdout(
    stdout: impl Read + Send + 'static,
    mut log: File,
    port: u16,
    on_request: impl Fn(Request) + Send + 'static,
) -> Result<Announcement, String> {
    let announced = Announcement::default();
    let slot = announced.clone();
    std::thread::Builder::new()
        .name("hub-stdout".into())
        .spawn(move || {
            let mut stdout = BufReader::new(stdout);
            let mut line = Vec::new();
            let mut starts_line = true;
            loop {
                line.clear();
                let read = stdout
                    .by_ref()
                    .take(MAX_LINE as u64)
                    .read_until(b'\n', &mut line);
                if !read.is_ok_and(|n| n > 0) {
                    return;
                }
                let whole = starts_line && line.ends_with(b"\n");
                starts_line = line.ends_with(b"\n");
                // The rest of an over-long line is output, whatever it looks like.
                if whole && slot.get().is_some() {
                    if let Some(request) = Request::read(&line) {
                        on_request(request);
                        continue;
                    }
                }
                if slot.get().is_none() {
                    let _ = slot.set(check_first_line(&line, port));
                }
                let _ = log.write_all(&line);
            }
        })
        .map_err(|e| format!("无法读取 Hub 输出：{e}"))?;
    Ok(announced)
}

/// The hub's stdin. A thread owns the pipe, so a hub that stops reading blocks nothing else; the
/// pipe closes once every sender is gone.
fn feed_stdin(mut stdin: ChildStdin) -> Result<Arc<SyncSender<String>>, String> {
    let (send, receive) = sync_channel::<String>(INPUT_QUEUE);
    std::thread::Builder::new()
        .name("hub-stdin".into())
        .spawn(move || {
            for line in receive {
                if stdin.write_all(line.as_bytes()).is_err() {
                    return;
                }
            }
        })
        .map_err(|e| format!("无法写入 Hub 输入：{e}"))?;
    Ok(Arc::new(send))
}

/// A request from the hub, and the run of the hub that sent it.
#[cfg(feature = "portable")]
#[derive(Debug)]
pub struct HubRequest {
    pub run_id: String,
    pub request: Request,
}

/// What a portable start hands over to the hub it launches.
#[cfg(feature = "portable")]
pub struct Claim {
    /// The only claim on this data directory. It is held until the hub is gone.
    pub data_lock: File,
    pub requests: tokio::sync::mpsc::Sender<HubRequest>,
}

/// Which stop to ask for, and what the user agreed to.
#[derive(Debug, Clone, Copy)]
pub struct RestartRequest<'a> {
    /// Names the durable receipt that the next hub process settles.
    pub id: &'a str,
    /// The live session count the user confirmed, when there was a confirmation.
    pub expected_live_session_count: Option<usize>,
}

impl<'a> RestartRequest<'a> {
    pub fn new(id: &'a str) -> Self {
        Self {
            id,
            expected_live_session_count: None,
        }
    }
}

/// How a stop went.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct StopReport {
    /// The hub confirmed this very restart, by its answer or by the receipt.
    pub accepted: bool,
    /// The code the hub exited with by itself. `None` when its job had to end it.
    pub exit: Option<i32>,
    pub port_released: bool,
}

impl StopReport {
    /// The hub took this restart and carried it out. A code 75 alone may answer another command.
    pub fn restarting(&self) -> bool {
        self.accepted && self.exit == Some(RESTART_EXIT_CODE) && self.port_released
    }
}

impl std::fmt::Display for StopReport {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        let exit = self
            .exit
            .map_or("terminated by the job".into(), |code| code.to_string());
        write!(
            f,
            "accepted={}, exit={exit}, port released={}",
            self.accepted, self.port_released
        )
    }
}

/// The hub process this app started, in its own kill-on-close job.
pub struct OwnedHub {
    child: Child,
    /// Pins the PID that every request is checked against.
    process: ProcessRef,
    job: HubJob,
    /// Closing it is the graceful stop signal, and it closes by itself when this app dies.
    input: Option<Arc<SyncSender<String>>>,
    announced: Announcement,
    token: Token,
    /// What the console page presents instead of `token`. The hub does not know it, and the next
    /// hub gets another one.
    capability: Token,
    port: u16,
    /// Names this run of the hub, so a late result never lands on the next one.
    #[cfg(feature = "portable")]
    pub run_id: String,
    #[cfg(feature = "portable")]
    _data_lock: File,
    #[cfg(feature = "portable")]
    launch_path: PathBuf,
    #[cfg(feature = "portable")]
    record: Option<crate::hub_config::LaunchRecord>,
}

/// Settings of the Python edition or of a surrounding agent session must not reach the hub or the
/// engines it starts, and neither may a `HUB_TOKEN` from the environment.
fn scrub_environment(cmd: &mut Command) {
    for (name, _) in std::env::vars_os() {
        let upper = name.to_string_lossy().to_ascii_uppercase();
        if ["HUB_", "AGENT_HUB_", "PYTHON", "PIP_", "VIRTUAL_ENV"]
            .iter()
            .any(|prefix| upper.starts_with(prefix))
        {
            cmd.env_remove(name);
        }
    }
}

fn serve_args(cfg: &HubConfig) -> Vec<OsString> {
    vec![
        "serve".into(),
        "--listen".into(),
        format!("127.0.0.1:{}", cfg.port).into(),
        "--profile".into(),
        cfg.profile.clone().into(),
        "--data-dir".into(),
        cfg.data_dir.clone().into(),
        "--assets".into(),
        cfg.assets.clone().into(),
        "--supervised".into(),
        "--shutdown-on-stdin-close".into(),
        // Only the portable app can replace itself, so only it takes requests from the hub.
        #[cfg(feature = "portable")]
        "--desktop".into(),
    ]
}

impl OwnedHub {
    /// `hub.exe serve` with no console window, its stdin held by this app, and its output appended
    /// to `<log_dir>\hub.log` (rotated first when past 10 MB).
    pub fn launch(
        cfg: &HubConfig,
        log_dir: &Path,
        #[cfg(feature = "portable")] claim: Claim,
        log: LogFn,
    ) -> Result<Self, String> {
        let token = hub_profile::ensure(cfg)?;
        let log_path = hub_log::hub_log_path(log_dir);
        std::fs::create_dir_all(log_dir)
            .map_err(|e| format!("无法创建日志目录 {}：{e}", log_dir.display()))?;
        if let Ok(true) = hub_log::rotate_if_needed(&log_path, hub_log::ROTATE_LIMIT_BYTES) {
            log("hub.log passed 10 MB: kept as hub.log.1");
        }
        let mut out = hub_log::open_append(&log_path)
            .map_err(|e| format!("无法打开 {}：{e}", log_path.display()))?;
        hub_log::write_launch_banner(&mut out, cfg.port);
        let err = out.try_clone().map_err(|e| e.to_string())?;
        let job = HubJob::new_kill_on_close().map_err(|e| format!("无法创建 Job Object：{e}"))?;
        let mut cmd = Command::new(&cfg.hub_exe);
        scrub_environment(&mut cmd);
        cmd.args(serve_args(cfg))
            .current_dir(&cfg.data_dir)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(err);
        #[cfg(feature = "portable")]
        let run_id = crate::update_store::new_update_id()?;
        let capability = Token::random()?;
        let mut child = windows_process::spawn_in_job(&mut cmd, &job)
            .map_err(|e| format!("无法启动 {}：{e}", cfg.hub_exe.display()))?;
        // From here on every early return drops the job, which ends the process.
        let process =
            ProcessRef::of_child(&child).map_err(|e| format!("无法持有 Hub 进程：{e}"))?;
        let input = feed_stdin(child.stdin.take().ok_or("无法写入 Hub 输入")?)?;
        let stdout = child.stdout.take().ok_or("无法读取 Hub 输出")?;
        #[cfg(feature = "portable")]
        let on_request = {
            let (requests, run_id) = (claim.requests, run_id.clone());
            // Weak: this thread outlives the graceful stop, which needs the input closed.
            let input = Arc::downgrade(&input);
            move |request: Request| {
                let id = request.id.clone();
                let run_id = run_id.clone();
                if requests.try_send(HubRequest { run_id, request }).is_err() {
                    let mut busy = Report::new(&id, State::Refused);
                    busy.code = Some("update_busy".into());
                    if let Some(input) = input.upgrade() {
                        let _ = input.try_send(busy.line());
                    }
                }
            }
        };
        #[cfg(not(feature = "portable"))]
        let on_request = |_| {};
        let announced = follow_stdout(stdout, out, cfg.port, on_request)?;
        #[cfg(feature = "portable")]
        let launch_path = cfg
            .data_dir
            .parent()
            .ok_or("便携版数据目录无效")?
            .join("launch.json");
        #[cfg(feature = "portable")]
        let record = crate::hub_config::LaunchRecord::prepared(cfg)
            .with_owner(child.id(), std::process::id())
            .and_then(|record| {
                crate::hub_config::write_launch_record(&launch_path, &record).map(|()| record)
            })
            .map_err(|error| format!("无法记录 Hub 所有权：{error}"))?;
        log(&format!(
            "hub launched: pid {} = {} (port {})",
            child.id(),
            cfg.hub_exe.display(),
            cfg.port
        ));
        Ok(OwnedHub {
            child,
            process,
            job,
            input: Some(input),
            announced,
            token,
            capability,
            port: cfg.port,
            #[cfg(feature = "portable")]
            run_id,
            #[cfg(feature = "portable")]
            _data_lock: claim.data_lock,
            #[cfg(feature = "portable")]
            launch_path,
            #[cfg(feature = "portable")]
            record: Some(record),
        })
    }

    pub fn api(&self) -> HubApi {
        HubApi::new(self.port, &self.token, self.process.clone())
    }

    pub fn capability(&self) -> &Token {
        &self.capability
    }

    /// Whether this very process listens on the hub's address.
    pub fn is_listening(&self) -> bool {
        windows_process::listens_on_loopback(self.process.pid(), self.port)
    }

    /// Tell the hub about one of its requests. `false` when it cannot take the line now.
    #[cfg(feature = "portable")]
    pub fn report(&self, report: &Report) -> bool {
        self.input
            .as_ref()
            .is_some_and(|input| input.try_send(report.line()).is_ok())
    }

    pub fn announcement(&self) -> Announcement {
        self.announced.clone()
    }

    /// The exact process instance, so a plan can name it and a later check can tell it from a
    /// reused PID.
    pub fn hub_identity(&self) -> Option<windows_process::ProcessIdentity> {
        windows_process::process_identity(self.child.id())
    }

    pub fn exit_status(&mut self) -> Option<ExitStatus> {
        self.child.try_wait().ok().flatten()
    }

    /// Kill everything in the job now (no graceful stop). The data directory and the launch record
    /// stay claimed until the hub is gone, or the next start could take a dying hub for a stranger.
    pub fn terminate(mut self) {
        self.job.terminate();
        let deadline = Instant::now() + TERMINATE_WAIT;
        while self.exit_status().is_none() && Instant::now() < deadline {
            std::thread::sleep(Duration::from_millis(10));
        }
        self.forget();
    }

    /// Drop our own launch record. One that names another process is not ours to remove.
    fn forget(&mut self) {
        #[cfg(feature = "portable")]
        if self.exit_status().is_some() {
            let current = crate::hub_config::recover_launch_record(&self.launch_path);
            if self.record.is_some() && current == Ok(self.record.take()) {
                let _ = std::fs::remove_file(&self.launch_path);
            }
        }
    }

    /// Close the hub's stdin, give it 10 s to exit, then terminate the job (whatever is left,
    /// including agents that outlived the hub) and wait for the port.
    pub async fn stop_gracefully(mut self, log: LogFn<'_>) -> StopReport {
        log(&format!("stopping hub pid {}", self.child.id()));
        drop(self.input.take());
        self.finish_stop(false, GRACEFUL_STOP_WAIT, log).await
    }

    /// Ask the hub to restart, and end its job only once that was confirmed or the hub is gone. A
    /// transport error may mean that it accepted and disconnected before answering, so the durable
    /// receipt decides. Any other outcome hands the still-running hub back.
    pub async fn stop_for_graceful_restart(
        mut self,
        request: &RestartRequest<'_>,
        log: LogFn<'_>,
    ) -> Result<StopReport, (Self, RestartError)> {
        log(&format!(
            "stopping hub pid {} (planned restart)",
            self.child.id()
        ));
        let api = self.api();
        if let Some(expected) = request.expected_live_session_count {
            match api.summary(None).await {
                Ok(summary) if summary.counts.live == expected => {}
                Ok(_) => return Err((self, RestartError::SessionCountChanged)),
                Err(error) => {
                    let reason = format!("无法读取会话摘要：{error}");
                    return Err((self, RestartError::Refused(reason)));
                }
            }
        }
        let accepted = match api.restart(request.id).await {
            Ok(()) => true,
            Err(RestartError::Unconfirmed) => {
                match self.restart_took_effect(&api, request.id).await {
                    Some(accepted) => accepted,
                    None => return Err((self, RestartError::Unconfirmed)),
                }
            }
            Err(error) => return Err((self, error)),
        };
        log(if accepted {
            "graceful restart accepted"
        } else {
            "the hub exited without confirming this restart"
        });
        Ok(self.finish_stop(accepted, GRACEFUL_RESTART_WAIT, log).await)
    }

    /// After a lost answer: whether the hub confirmed this restart, or `None` while it runs on
    /// without saying so. `Some(false)`: it is gone, whatever its exit code was meant for.
    async fn restart_took_effect(&mut self, api: &HubApi, id: &str) -> Option<bool> {
        let deadline = Instant::now() + RESTART_CONFIRM_WAIT;
        loop {
            if (api.receipt(id).await).is_ok_and(|receipt| receipt["state"] == "restarting") {
                return Some(true);
            }
            if self.exit_status().is_some() {
                return Some(false);
            }
            if Instant::now() >= deadline {
                return None;
            }
            tokio::time::sleep(Duration::from_millis(200)).await;
        }
    }

    /// The shared tail of a planned stop: wait for the process to exit by itself, then terminate
    /// whatever is left in the job and wait for the port to be released.
    async fn finish_stop(mut self, accepted: bool, wait: Duration, log: LogFn<'_>) -> StopReport {
        let deadline = Instant::now() + wait;
        let mut status = self.exit_status();
        while status.is_none() && Instant::now() < deadline {
            tokio::time::sleep(Duration::from_millis(100)).await;
            status = self.exit_status();
        }
        match status {
            Some(status) => log(&format!("hub exited ({})", exit_text(status))),
            None => log(&format!(
                "hub still running after {} s: terminating the job",
                wait.as_secs()
            )),
        }
        self.job.terminate();
        for _ in 0..50 {
            if self.exit_status().is_some() {
                break;
            }
            tokio::time::sleep(Duration::from_millis(100)).await;
        }
        let port_released = wait_port_free(self.port, PORT_RELEASE_WAIT).await;
        // The data lock is held up to here, so no other start sees this record half gone.
        self.forget();
        let report = StopReport {
            accepted,
            exit: status.and_then(|status| status.code()),
            port_released,
        };
        log(&format!("hub stopped: {report}"));
        report
    }
}

#[cfg(test)]
#[path = "owned_hub_tests.rs"]
pub(crate) mod tests;
