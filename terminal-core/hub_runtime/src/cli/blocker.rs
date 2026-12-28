//! External conditions that end a wait: a path, or a command that returns 0.
use super::*;
use conpty_session::{job::JobObject, JobPolicy};
use std::{
    os::windows::{io::AsRawHandle, process::CommandExt},
    path::{Path, PathBuf},
    process::{Child, Command, Stdio},
    thread,
};
use tokio::{sync::oneshot, time::Instant};
use windows::Win32::{Foundation::HANDLE, System::Threading::CREATE_NO_WINDOW};

const PROBE_LIMIT: Duration = Duration::from_secs(30);

#[derive(Debug, PartialEq)]
pub(super) enum Blocker {
    Absent(PathBuf),
    Exists(PathBuf),
    Command(String),
}

impl Blocker {
    pub fn parse(args: &mut Args) -> Vec<Self> {
        let mut found: Vec<_> = args
            .all("--watch-absent")
            .into_iter()
            .map(|p| Self::Absent(p.into()))
            .collect();
        let exists = args.all("--watch-exists").into_iter();
        found.extend(exists.map(|p| Self::Exists(p.into())));
        let commands = args.all("--watch-cmd").into_iter();
        found.extend(commands.map(|c| Self::Command(c.into())));
        found
    }

    pub async fn cleared(self, every: Duration) -> Value {
        loop {
            if let Some(body) = self.check().await {
                return body;
            }
            tokio::time::sleep(every).await;
        }
    }

    async fn check(&self) -> Option<Value> {
        // An unreadable path proves neither presence nor absence.
        let (kind, path) = match self {
            Self::Absent(path) if matches!(path.try_exists(), Ok(false)) => ("path_absent", path),
            Self::Exists(path) if matches!(path.try_exists(), Ok(true)) => ("path_exists", path),
            Self::Command(cmd) => {
                let stdout = probe(cmd, PROBE_LIMIT).await?;
                return Some(json!({"v":1,"state":"blocker_cleared","kind":"cmd_zero",
                    "cmd":cmd,"stdout":stdout}));
            }
            _ => return None,
        };
        Some(json!({"v":1,"state":"blocker_cleared","kind":kind,"path":path}))
    }
}

/// Stops the shell and everything it started, also when the wait is cancelled.
struct Probe {
    child: Child,
    job: JobObject,
}
impl Drop for Probe {
    fn drop(&mut self) {
        let _ = self.job.terminate(1);
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

/// The start of stdout if the command returned 0 in time.
async fn probe(cmd: &str, limit: Duration) -> Option<String> {
    let system = env::var_os("SystemRoot")?;
    let job = JobObject::new_kill_on_close_with(JobPolicy::KillTree).ok()?;
    // cmd scans the whole command line: "/cmd.exe" would read as /C md.exe.
    let child = Command::new(Path::new(&system).join(r"System32\cmd.exe"))
        .raw_arg(format!("/D /S /C \"{cmd}\""))
        .env_remove("HUB_TOKEN")
        .env_remove("HUB_BRIDGE_TOKEN")
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .creation_flags(CREATE_NO_WINDOW.0)
        .spawn()
        .ok()?;
    let mut probe = Probe { child, job };
    probe.job.assign(HANDLE(probe.child.as_raw_handle())).ok()?;
    let mut pipe = probe.child.stdout.take()?;
    let (send, receive) = oneshot::channel();
    thread::spawn(move || {
        let mut head = Vec::new();
        let _ = pipe.by_ref().take(4096).read_to_end(&mut head);
        let _ = io::copy(&mut pipe, &mut io::sink());
        let _ = send.send(head);
    });
    let end = Instant::now() + limit;
    let status = loop {
        if let Some(status) = probe.child.try_wait().ok()? {
            break status;
        }
        if Instant::now() >= end {
            return None;
        }
        tokio::time::sleep(Duration::from_millis(50)).await;
    };
    // Ending leftovers also closes their copies of the pipe.
    drop(probe);
    let head = tokio::time::timeout(Duration::from_secs(1), receive).await;
    let head = head.ok().and_then(Result::ok).unwrap_or_default();
    let text = String::from_utf8_lossy(&head);
    status
        .success()
        .then(|| text.trim().chars().take(500).collect())
}
