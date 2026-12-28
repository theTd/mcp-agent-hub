//! One-shot approval channel between Claude's native hook process and its Hub.
//! No secret is written anywhere: each side is identified by what the kernel
//! reports about the other end of the pipe (PID, creation time, parent).
use conpty_session::job_tree;
use serde_json::{json, Value};
use std::{
    fs::{File, OpenOptions},
    io::{self, BufRead, BufReader, Read, Write},
    os::windows::{
        fs::OpenOptionsExt,
        io::{AsHandle, AsRawHandle, FromRawHandle},
    },
    path::{Path, PathBuf},
    sync::{
        atomic::{AtomicBool, AtomicU8, AtomicUsize, Ordering},
        mpsc, Arc, Mutex,
    },
    thread,
    time::{Duration, Instant, SystemTime, UNIX_EPOCH},
};
use windows::{
    core::HSTRING,
    Win32::{Foundation::HANDLE, Storage::FileSystem::*, System::Pipes::*},
};

const WAITING: u8 = 0;
const SENT: u8 = 1;
const READ: u8 = 2;
const GONE: u8 = 3;
/// A request the Hub will hold in memory and show. Larger ones can be denied only.
const SHOWN: usize = 128 * 1024;
const LINE: u64 = 2 * 1024 * 1024;
const MAX_HOOKS: usize = 64;

fn handle(pipe: &File) -> HANDLE {
    HANDLE(pipe.as_raw_handle())
}
fn create(name: &str, first: bool) -> io::Result<File> {
    let mut mode = PIPE_ACCESS_DUPLEX;
    if first {
        // Someone who already owns the name must not receive our hooks.
        mode |= FILE_FLAG_FIRST_PIPE_INSTANCE;
    }
    // SAFETY: the name outlives the call. The default DACL lets nobody but
    // this user, administrators and the system open the pipe for writing.
    let pipe = unsafe {
        CreateNamedPipeW(
            &HSTRING::from(name),
            mode,
            PIPE_TYPE_BYTE | PIPE_WAIT | PIPE_REJECT_REMOTE_CLIENTS,
            PIPE_UNLIMITED_INSTANCES,
            65536,
            65536,
            0,
            None,
        )
    };
    if pipe.is_invalid() {
        return Err(io::Error::last_os_error());
    }
    // SAFETY: the new handle has no other owner.
    Ok(unsafe { File::from_raw_handle(pipe.0) })
}
fn line(pipe: &mut impl BufRead) -> io::Result<Value> {
    let mut row = Vec::new();
    pipe.take(LINE).read_until(b'\n', &mut row)?;
    if row.last() != Some(&b'\n') {
        return Err(io::ErrorKind::UnexpectedEof.into());
    }
    Ok(serde_json::from_slice(&row)?)
}

type Reply = (Value, mpsc::Sender<bool>);
/// One native hook process that waits for a decision.
pub struct Ask {
    pub payload: Value,
    pub pid: u32,
    created: u64,
    state: Arc<AtomicU8>,
    answer: mpsc::Sender<Reply>,
}
impl Ask {
    /// Only the engine itself starts its hooks. A command run by the agent is
    /// a child of the agent's shell, never of `root`.
    pub fn started_by(&self, root: u32) -> bool {
        root != 0
            && job_tree::children_of(root).contains(&self.pid)
            && job_tree::process_creation_time(self.pid) == Some(self.created)
            && job_tree::process_creation_time(root).is_some_and(|at| at <= self.created)
    }
    pub fn waiting(&self) -> bool {
        self.state.load(Ordering::Acquire) == WAITING
    }
    /// Claude has read the decision from the hook.
    pub fn read(&self) -> bool {
        self.state.load(Ordering::Acquire) == READ
    }
    pub fn gone(&self) -> bool {
        self.state.load(Ordering::Acquire) == GONE
    }
    /// An error proves that the hook did not get the decision.
    pub fn answer(&self, decision: Value) -> io::Result<()> {
        if !self.waiting() {
            return Err(io::ErrorKind::BrokenPipe.into());
        }
        let (tx, written) = mpsc::channel();
        self.answer
            .send((decision, tx))
            .map_err(|_| io::ErrorKind::BrokenPipe)?;
        match written.recv_timeout(Duration::from_millis(500)) {
            Ok(false) => Err(io::ErrorKind::BrokenPipe.into()),
            // Unknown is not a refusal: only native evidence may settle it.
            Ok(true) | Err(_) => Ok(()),
        }
    }
}

pub struct Bridge {
    name: String,
    stop: Arc<AtomicBool>,
    inbox: Mutex<mpsc::Receiver<Ask>>,
    thread: Option<thread::JoinHandle<()>>,
}
impl Bridge {
    /// `log` lies below `runs/<instance>`: each row wakes the runtime.
    /// `hook` is the program that Claude is told to start.
    pub fn open(log: PathBuf, hook: &Path) -> io::Result<Self> {
        let name = format!(r"\\.\pipe\hub-claude-{}", uuid::Uuid::new_v4().simple());
        let first = create(&name, true)?;
        let stop = Arc::<AtomicBool>::default();
        let (tx, inbox) = mpsc::channel();
        let (path, halt) = (name.clone(), stop.clone());
        let hook = hook.file_name().ok_or(io::ErrorKind::InvalidInput)?;
        let hub = Arc::new(Hub {
            log: Mutex::new(log),
            hook: hook.to_string_lossy().into_owned(),
            tx: Mutex::new(tx),
            stop: halt,
        });
        let thread = thread::Builder::new()
            .name("hub-claude-hooks".into())
            .spawn(move || listen(&path, first, &hub))?;
        Ok(Self {
            name,
            stop,
            inbox: Mutex::new(inbox),
            thread: Some(thread),
        })
    }
    /// The arguments with which Claude starts the hook that waits.
    pub fn hook_args(&self) -> io::Result<Vec<String>> {
        let pid = std::process::id();
        let created = job_tree::process_creation_time(pid).ok_or(io::ErrorKind::NotFound)?;
        Ok(vec![
            "claude-hook".into(),
            "ask".into(),
            self.name.clone(),
            pid.to_string(),
            created.to_string(),
        ])
    }
    pub fn next(&self) -> Option<Ask> {
        self.inbox.lock().ok()?.try_recv().ok()
    }
}
impl Drop for Bridge {
    fn drop(&mut self) {
        self.stop.store(true, Ordering::Release);
        // The listener blocks until somebody connects.
        if OpenOptions::new()
            .read(true)
            .write(true)
            .open(&self.name)
            .is_ok()
        {
            if let Some(t) = self.thread.take() {
                let _ = t.join();
            }
        }
    }
}

/// What the threads of one bridge share.
struct Hub {
    log: Mutex<PathBuf>,
    hook: String,
    tx: Mutex<mpsc::Sender<Ask>>,
    stop: Arc<AtomicBool>,
}
impl Hub {
    fn stopped(&self) -> bool {
        self.stop.load(Ordering::Acquire)
    }
    fn record(&self, mut row: Value) {
        let at = SystemTime::now().duration_since(UNIX_EPOCH);
        row["at_ms"] = json!(at.map_or(0, |d| d.as_millis() as u64));
        if let Ok(path) = self.log.lock() {
            if let Ok(mut file) = OpenOptions::new().create(true).append(true).open(&*path) {
                let _ = file.write_all(format!("{row}\n").as_bytes());
            }
        }
    }
}

fn listen(name: &str, mut pipe: File, hub: &Arc<Hub>) {
    let active = Arc::<AtomicUsize>::default();
    loop {
        // SAFETY: a synchronous wait on our own pipe instance. A client that
        // was faster is reported as an error, but is connected all the same.
        let _ = unsafe { ConnectNamedPipe(handle(&pipe), None) };
        if hub.stopped() {
            return;
        }
        let next = loop {
            match create(name, false) {
                Ok(next) => break next,
                Err(_) if hub.stopped() => return,
                Err(_) => thread::sleep(Duration::from_millis(100)),
            }
        };
        let client = std::mem::replace(&mut pipe, next);
        if active.fetch_add(1, Ordering::AcqRel) >= MAX_HOOKS {
            active.fetch_sub(1, Ordering::AcqRel);
            continue;
        }
        let (hub, count) = (hub.clone(), active.clone());
        let started = thread::Builder::new()
            .name("hub-claude-hook".into())
            .spawn(move || {
                let _ = serve(client, &hub);
                count.fetch_sub(1, Ordering::AcqRel);
            });
        if started.is_err() {
            active.fetch_sub(1, Ordering::AcqRel);
        }
    }
}

fn serve(pipe: File, hub: &Hub) -> io::Result<()> {
    let mut pid = 0;
    // SAFETY: the pipe is connected and the PID outlives the call.
    unsafe { GetNamedPipeClientProcessId(handle(&pipe), &mut pid) }?;
    let created = job_tree::process_creation_time(pid).ok_or(io::ErrorKind::NotFound)?;
    if !job_tree::process_name(pid).is_some_and(|name| name.eq_ignore_ascii_case(&hub.hook)) {
        hub.record(json!({"event":"rejected","hook_pid":pid}));
        return Err(io::ErrorKind::PermissionDenied.into());
    }
    let mut reader = BufReader::new(pipe.try_clone()?);
    let mut writer = pipe;
    let payload = line(&mut reader)?;
    let tool = payload["tool_name"].clone();
    let state = Arc::new(AtomicU8::new(WAITING));
    let (answer, answers) = mpsc::channel::<Reply>();
    let ask = Ask {
        payload,
        pid,
        created,
        state: state.clone(),
        answer,
    };
    let taken = hub.tx.lock().is_ok_and(|tx| tx.send(ask).is_ok());
    if !taken {
        return Ok(());
    }
    let note = |event: &str| hub.record(json!({"event":event,"hook_pid":pid,"tool":tool}));
    note("asked");
    let (decision, written) = loop {
        match answers.recv_timeout(Duration::from_millis(200)) {
            Ok(answer) => break answer,
            Err(mpsc::RecvTimeoutError::Disconnected) => return Ok(()),
            Err(mpsc::RecvTimeoutError::Timeout) => {
                // A human answered in the terminal, or the session ended.
                // SAFETY: an empty peek on our connected pipe.
                let open = unsafe { PeekNamedPipe(handle(&writer), None, 0, None, None, None) };
                if open.is_err() || hub.stopped() {
                    state.store(GONE, Ordering::Release);
                    note("withdrawn");
                    return Ok(());
                }
            }
        }
    };
    if writer
        .write_all(format!("{decision}\n").as_bytes())
        .is_err()
    {
        state.store(GONE, Ordering::Release);
        let _ = written.send(false);
        note("withdrawn");
        return Ok(());
    }
    state.store(SENT, Ordering::Release);
    let _ = written.send(true);
    note("sent");
    if line(&mut reader)?["read"] == true {
        state.store(READ, Ordering::Release);
        note("read");
    }
    Ok(())
}

/// `hub claude-hook …`, started by Claude alone. Silence leaves the decision
/// with the native prompt, so no failure in here can approve anything.
pub fn hook(args: &[String]) -> Result<(), String> {
    let args = args
        .strip_prefix(&["claude-hook".to_owned()])
        .unwrap_or(args);
    let mut raw = Vec::new();
    io::stdin()
        .read_to_end(&mut raw)
        .map_err(|e| format!("hook input: {:?}", e.kind()))?;
    let payload: Value = serde_json::from_slice(&raw).map_err(|_| "hook input is not JSON")?;
    match args {
        [mode] if mode == "pre" => {
            pre(&payload);
            Ok(())
        }
        [mode, pipe, pid, created] if mode == "ask" => {
            let pid = pid.parse().map_err(|_| "hook usage")?;
            let created = created.parse().map_err(|_| "hook usage")?;
            ask(payload, pipe, pid, created).map_err(|e| format!("hub approval: {:?}", e.kind()))
        }
        _ => Err("usage: hub claude-hook pre | ask PIPE PID CREATED".into()),
    }
}

fn pre(payload: &Value) {
    use super::policy::{evaluate, Verdict};
    let tool = payload["tool_name"].as_str();
    if payload["hook_event_name"] != "PreToolUse" || !matches!(tool, Some("Bash" | "PowerShell")) {
        return;
    }
    let command = payload["tool_input"]["command"].as_str();
    let (decision, reason) = match evaluate(command.unwrap_or_default(), tool == Some("PowerShell"))
    {
        Verdict::Ask => ("ask", "High-risk destructive command requires approval"),
        Verdict::Allow => ("allow", "Read-only command allowed by hub policy"),
        Verdict::Native => return,
    };
    println!(
        "{}",
        json!({"hookSpecificOutput":{"hookEventName":"PreToolUse",
            "permissionDecision":decision,"permissionDecisionReason":reason}})
    );
}

/// What the Hub needs of the native payload. Text beyond the limit is cut and
/// marked, never shown as if it were complete.
fn summary(payload: &Value) -> Value {
    let mut out = json!({"incomplete":false});
    for key in [
        "session_id",
        "agent_id",
        "agent_type",
        "cwd",
        "tool_name",
        "tool_input",
        "tool_use_id",
        "prompt_id",
        "command_truncated",
    ] {
        out[key] = payload[key].clone();
    }
    let input = out["tool_input"].to_string();
    if input.len() > SHOWN {
        let cut = input.chars().take(SHOWN / 4).collect::<String>();
        out["tool_input"] = json!({"truncated":cut});
        out["incomplete"] = json!(true);
    }
    out
}

fn ask(payload: Value, name: &str, pid: u32, created: u64) -> io::Result<()> {
    if payload["hook_event_name"] != "PermissionRequest" || !name.starts_with(r"\\.\pipe\") {
        return Err(io::ErrorKind::InvalidInput.into());
    }
    let limit = Instant::now() + Duration::from_secs(5);
    let mut pipe = loop {
        let opened = OpenOptions::new()
            .read(true)
            .write(true)
            .security_qos_flags(SECURITY_IDENTIFICATION.0)
            .open(name);
        match opened {
            // All instances are taken for the moment between two hooks.
            Err(e) if e.raw_os_error() == Some(231) && Instant::now() < limit => {
                thread::sleep(Duration::from_millis(20))
            }
            other => break other?,
        }
    };
    let mut server = 0;
    // SAFETY: the pipe is connected and the PID outlives the call.
    unsafe { GetNamedPipeServerProcessId(handle(&pipe), &mut server) }?;
    if server != pid || job_tree::process_creation_time(pid) != Some(created) {
        return Err(io::ErrorKind::PermissionDenied.into());
    }
    pipe.write_all(format!("{}\n", summary(&payload)).as_bytes())?;
    let mut reader = BufReader::new(pipe.try_clone()?);
    let answer = line(&mut reader)?;
    let mut decision = json!({"behavior":answer["behavior"]});
    match answer["behavior"].as_str() {
        Some("allow") => {
            if let Some(answers) = answer["answers"].as_object() {
                let mut input = payload["tool_input"].clone();
                input["answers"] = json!(answers);
                decision["updatedInput"] = input;
            }
        }
        Some("deny") => decision["message"] = answer["message"].clone(),
        _ => return Err(io::ErrorKind::InvalidData.into()),
    }
    let output =
        json!({"hookSpecificOutput":{"hookEventName":"PermissionRequest","decision":decision}});
    let mut out = File::from(io::stdout().as_handle().try_clone_to_owned()?);
    out.write_all(output.to_string().as_bytes())?;
    // On a pipe this returns once the reader has taken every byte.
    out.sync_all()?;
    pipe.write_all(b"{\"read\":true}\n")
}

#[cfg(test)]
pub mod tests {
    use super::*;

    /// A request without a process behind it, and what its hook would do.
    pub struct Fake {
        state: Arc<AtomicU8>,
        answers: mpsc::Receiver<Reply>,
    }
    impl Fake {
        pub fn ask(payload: Value) -> (Ask, Self) {
            let (answer, answers) = mpsc::channel();
            let state = Arc::<AtomicU8>::default();
            let ask = Ask {
                payload,
                pid: 1,
                created: 1,
                state: state.clone(),
                answer,
            };
            (ask, Self { state, answers })
        }
        /// Take the decision, as the hook and Claude would.
        pub fn read(self) -> thread::JoinHandle<Value> {
            thread::spawn(move || {
                let (decision, written) = self.answers.recv().unwrap();
                self.state.store(READ, Ordering::Release);
                written.send(true).unwrap();
                decision
            })
        }
        pub fn withdraw(&self) {
            self.state.store(GONE, Ordering::Release);
        }
    }
    fn client(name: &str) -> File {
        OpenOptions::new()
            .read(true)
            .write(true)
            .open(name)
            .unwrap()
    }
    fn soon<T>(mut f: impl FnMut() -> Option<T>) -> T {
        let end = Instant::now() + Duration::from_secs(5);
        loop {
            if let Some(v) = f() {
                return v;
            }
            assert!(Instant::now() < end, "timed out");
            thread::sleep(Duration::from_millis(5));
        }
    }

    #[test]
    fn one_answer_reaches_one_hook_and_a_dead_hook_takes_none() {
        let log = std::env::temp_dir().join(format!("{}.jsonl", uuid::Uuid::new_v4()));
        let bridge = Bridge::open(log.clone(), &std::env::current_exe().unwrap()).unwrap();
        let mut a = client(&bridge.name);
        a.write_all(b"{\"tool_name\":\"Bash\"}\n").unwrap();
        let first = soon(|| bridge.next());
        let mut b = client(&bridge.name);
        b.write_all(b"{\"tool_name\":\"Edit\"}\n").unwrap();
        let second = soon(|| bridge.next());
        assert!(first.waiting() && second.payload["tool_name"] == "Edit");
        // This test process is not a child of itself.
        assert!(!first.started_by(std::process::id()) && !first.started_by(0));
        first.answer(json!({"behavior":"deny"})).unwrap();
        assert!(first.answer(json!({"behavior":"allow"})).is_err());
        let mut reader = BufReader::new(a.try_clone().unwrap());
        assert_eq!(line(&mut reader).unwrap()["behavior"], "deny");
        assert!(!first.read());
        a.write_all(b"{\"read\":true}\n").unwrap();
        soon(|| first.read().then_some(()));
        drop(b);
        soon(|| second.gone().then_some(()));
        assert!(second.answer(json!({"behavior":"allow"})).is_err());
        // Closing releases a hook that still waits, without a decision.
        let mut c = client(&bridge.name);
        c.write_all(b"{}\n").unwrap();
        let third = soon(|| bridge.next());
        drop(bridge);
        soon(|| third.gone().then_some(()));
        assert!(line(&mut BufReader::new(c)).is_err());
        let rows = std::fs::read_to_string(&log).unwrap();
        assert!(rows.contains("\"withdrawn\"") && rows.contains("\"read\""));
        std::fs::remove_file(log).unwrap();
    }
    #[test]
    fn oversized_input_is_marked_incomplete() {
        let small = summary(&json!({"tool_input":{"command":"ls"},"transcript_path":"x",
            "tool_use_id":"A","prompt_id":"P","command_truncated":true}));
        assert_eq!(small["incomplete"], false);
        assert_eq!(
            (
                &small["tool_use_id"],
                &small["prompt_id"],
                &small["command_truncated"]
            ),
            (&json!("A"), &json!("P"), &json!(true))
        );
        assert!(small.get("transcript_path").is_none());
        let big = summary(&json!({"tool_input":{"command":"雪".repeat(SHOWN)}}));
        assert_eq!(big["incomplete"], true);
        assert!((big.to_string().len() as u64) < LINE);
    }
    #[test]
    fn a_hook_refuses_a_foreign_server() {
        let log = std::env::temp_dir().join(format!("{}.jsonl", uuid::Uuid::new_v4()));
        let bridge = Bridge::open(log.clone(), &std::env::current_exe().unwrap()).unwrap();
        let args = bridge.hook_args().unwrap();
        let payload = json!({"hook_event_name":"PermissionRequest"});
        let (pid, created) = (args[3].parse().unwrap(), args[4].parse::<u64>().unwrap());
        for (p, c) in [(pid, created + 1), (pid + 4, created)] {
            let refused = ask(payload.clone(), &bridge.name, p, c).unwrap_err();
            assert_eq!(refused.kind(), io::ErrorKind::PermissionDenied);
        }
        assert!(bridge.next().is_none());
        drop(bridge);
        let _ = std::fs::remove_file(log);
    }
}
