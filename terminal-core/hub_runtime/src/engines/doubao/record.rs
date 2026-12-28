//! Native Doubao records: which conversation is ours, and what the current turn
//! really said. Reads `agent_mode/**` and `logs/native` only. The login folder
//! next to them is never opened.
use super::screen::squash;
use conpty_session::job::{JobObject, JobPolicy};
use serde_json::Value;
use std::{
    collections::{BTreeMap, HashMap, VecDeque},
    fs::{self, File},
    io::{self, Read, Seek, SeekFrom},
    os::windows::{io::AsRawHandle, process::CommandExt},
    path::{Path, PathBuf},
    process::{Command, Stdio},
    sync::mpsc,
    thread,
    time::{Duration, SystemTime},
};
use windows::Win32::Foundation::HANDLE;

pub const NO_WINDOW: u32 = 0x0800_0000;
const CHUNK: u64 = 1024 * 1024;
const MAX_ROW: usize = 8 * 1024 * 1024;
const SLACK: Duration = Duration::from_secs(5);
/// How many results of tools are kept.
const KEPT: usize = 64;

pub fn marker(session: &str) -> String {
    format!("[Hub Session: session_id={session}]")
}
pub fn conversation(id: &str) -> bool {
    // It becomes a folder name and an argument.
    crate::contract::key(id)
        && !id.contains(':')
        && id.starts_with(|c: char| c.is_ascii_alphanumeric())
}
fn entries(dir: &Path) -> impl Iterator<Item = fs::DirEntry> {
    fs::read_dir(dir).into_iter().flatten().flatten()
}
fn head(path: &Path, limit: u64) -> String {
    let mut raw = Vec::new();
    let _ = File::open(path).and_then(|f| f.take(limit).read_to_end(&mut raw));
    String::from_utf8_lossy(&raw).into_owned()
}
fn invalid(why: &str) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, why.to_owned())
}

/// Complete rows appended to one file. `None` once if the file was replaced or
/// truncated: reading then starts over.
#[derive(Default)]
struct Tail {
    at: u64,
    partial: Vec<u8>,
    /// The bytes right before `at`, to notice a copy-truncate that regrew.
    anchor: Vec<u8>,
}
impl Tail {
    fn end(path: &Path) -> Self {
        let mut tail = Self {
            at: fs::metadata(path).map_or(0, |m| m.len()),
            ..Self::default()
        };
        let from = tail.at.saturating_sub(64);
        let _ = File::open(path).and_then(|mut f| {
            f.seek(SeekFrom::Start(from))?;
            f.take(tail.at - from).read_to_end(&mut tail.anchor)
        });
        tail
    }
    fn rows(&mut self, path: &Path) -> io::Result<Option<Vec<Vec<u8>>>> {
        let mut file = File::open(path)?;
        let size = file.metadata()?.len();
        let from = self.at - (self.anchor.len() as u64).min(self.at);
        let mut seen = Vec::new();
        if size >= self.at {
            file.seek(SeekFrom::Start(from))?;
            (&mut file).take(self.at - from).read_to_end(&mut seen)?;
        }
        if size < self.at || seen != self.anchor {
            *self = Self::default();
            return Ok(None);
        }
        let mut chunk = Vec::new();
        file.take(CHUNK).read_to_end(&mut chunk)?;
        self.at += chunk.len() as u64;
        seen.extend(&chunk);
        self.anchor = seen.split_off(seen.len().saturating_sub(64));
        self.partial.extend(chunk);
        let end = self.partial.iter().rposition(|b| *b == b'\n');
        let rest = self.partial.split_off(end.map_or(0, |i| i + 1));
        let done = std::mem::replace(&mut self.partial, rest);
        if self.partial.len() > MAX_ROW {
            return Err(invalid("oversized record row"));
        }
        Ok(Some(
            done.split(|b| *b == b'\n')
                .filter(|r| !r.trim_ascii().is_empty())
                .map(<[u8]>::to_vec)
                .collect(),
        ))
    }
}

#[derive(Clone, Debug, PartialEq)]
pub struct Call {
    /// An id may be reused, even in a different agent's trajectory.
    pub(super) serial: usize,
    pub id: String,
    pub tool: String,
    pub command: String,
}

pub struct Record {
    pub(super) evidence: crate::insights::Evidence,
    root: PathBuf,
    pub since: SystemTime,
    marker: String,
    logs: HashMap<PathBuf, Tail>,
    pub conversation: Option<String>,
    files: BTreeMap<PathBuf, Tail>,
    /// The file that recorded our own prompt. Sub-agents write others.
    main: Option<PathBuf>,
    probe: String,
    armed: bool,
    answer: Option<String>,
    calls: BTreeMap<String, (PathBuf, Call)>,
    issued: usize,
    results: VecDeque<(usize, String)>,
    /// Processes whose dispatch channel is down, and its last stage. The shared
    /// service writes into this log, and so do the user's other terminals.
    pub degraded: BTreeMap<u32, String>,
}

fn text(content: &Value) -> String {
    match content {
        Value::String(s) => s.trim().into(),
        Value::Array(parts) => parts
            .iter()
            .filter_map(|p| p.as_str().or_else(|| p["text"].as_str()))
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .collect::<Vec<_>>()
            .join("\n"),
        _ => String::new(),
    }
}
fn call(raw: &Value, serial: usize) -> Option<Call> {
    let function = raw.get("function").filter(|f| f.is_object()).unwrap_or(raw);
    let id = raw["id"]
        .as_str()
        .or_else(|| raw["tool_call_id"].as_str())?;
    let args = match &function["arguments"] {
        Value::String(s) => serde_json::from_str(s).unwrap_or(Value::String(s.clone())),
        other => other.clone(),
    };
    let command = ["command", "cmd", "CommandLine", "script"]
        .iter()
        .find_map(|k| args[*k].as_str())
        .map(|s| s.trim().to_owned())
        .unwrap_or_else(|| args.as_str().map_or(args.to_string(), str::to_owned));
    Some(Call {
        serial,
        id: id.into(),
        tool: function["name"].as_str().unwrap_or("tool").into(),
        command,
    })
}

impl Record {
    /// Everything already on disk belongs to somebody else, or to an earlier
    /// turn of a resumed conversation. Call right before the process starts.
    pub fn new(root: PathBuf, session: &str, resumed: Option<&str>) -> Self {
        let logs = entries(&root.join("logs/native"))
            .map(|e| (e.path(), Tail::end(&e.path())))
            .collect();
        let mut record = Self {
            evidence: Default::default(),
            root,
            since: SystemTime::now(),
            marker: marker(session),
            logs,
            conversation: resumed.map(str::to_owned),
            files: BTreeMap::new(),
            main: None,
            probe: String::new(),
            armed: false,
            answer: None,
            calls: BTreeMap::new(),
            results: VecDeque::new(),
            issued: 0,
            degraded: BTreeMap::new(),
        };
        for path in record.trajectories() {
            record.files.insert(path.clone(), Tail::end(&path));
        }
        record
    }

    /// Reopen the files of a process that is gone, at the offsets where its
    /// last turn began. A file that is not listed appeared during that turn.
    pub fn reopen(
        root: PathBuf,
        session: &str,
        conversation: Option<&str>,
        marks: &BTreeMap<PathBuf, u64>,
    ) -> Self {
        let mut record = Self::new(root, session, None);
        // The conversation may be older than this process. The marker decides.
        record.since = SystemTime::UNIX_EPOCH;
        record.conversation = conversation.map(str::to_owned);
        record.files = marks
            .iter()
            .map(|(path, at)| {
                let tail = Tail {
                    at: *at,
                    ..Tail::default()
                };
                (path.clone(), tail)
            })
            .collect();
        record
    }
    /// Where the next unread row of every known file starts.
    pub fn marks(&self) -> BTreeMap<PathBuf, u64> {
        self.files
            .iter()
            .map(|(path, tail)| (path.clone(), tail.at - tail.partial.len() as u64))
            .collect()
    }

    /// Start reading for the prompt `text`. Only rows after that prompt count.
    /// It names its session or its turn, so no other prompt contains it, and a
    /// rewritten file cannot pass an older turn off as this one.
    pub fn begin(&mut self, text: &str) {
        self.probe = squash(text);
        self.evidence = Default::default();
        self.main = None;
        self.armed = false;
        self.answer = None;
        self.calls.clear();
    }

    /// Restore the prompt probe and answer saved before an unstarted feedback prompt was aborted.
    pub fn restore(&mut self, text: &str, armed: bool, answer: Option<String>) {
        self.probe = squash(text);
        self.armed = armed;
        self.answer = answer;
    }

    /// Whether `said` holds the whole prompt.
    pub fn asked(&self, said: &str) -> bool {
        !self.probe.is_empty() && squash(said).contains(&self.probe)
    }
    pub fn armed(&self) -> bool {
        self.armed
    }
    /// The final text of the turn that our prompt started.
    pub fn answer(&self) -> Option<&str> {
        self.answer.as_deref().filter(|_| self.armed)
    }
    pub fn open_calls(&self) -> impl Iterator<Item = &Call> {
        self.calls.values().map(|(_, call)| call)
    }
    /// Only the call still open at submission can supply this result.
    pub fn result(&self, serial: usize) -> Option<&str> {
        self.results
            .iter()
            .rev()
            .find(|(n, _)| *n == serial)
            .map(|(_, said)| said.as_str())
    }

    fn sessions(&self) -> impl Iterator<Item = PathBuf> {
        entries(&self.root.join("agent_mode")).map(|u| u.path().join("workspace/.sessions"))
    }
    fn agents(dir: &Path) -> impl Iterator<Item = PathBuf> {
        entries(&dir.join("agents")).map(|a| a.path().join("system"))
    }
    fn trajectories(&self) -> Vec<PathBuf> {
        let Some(id) = &self.conversation else {
            return Vec::new();
        };
        self.sessions()
            .flat_map(|s| Self::agents(&s.join(id)).collect::<Vec<_>>())
            .map(|system| system.join("trajectory.jsonl"))
            .filter(|p| p.is_file())
            .collect()
    }
    /// The first prompt of this conversation names our session.
    fn marked(dir: &Path, marker: &str) -> bool {
        Self::agents(dir).any(|system| {
            let assignment = head(&system.join("assignment.md"), 64 * 1024);
            if !assignment.is_empty() {
                return assignment.contains(marker);
            }
            // 2.38.4 may leave the assignment empty.
            head(&system.join("trajectory.jsonl"), 64 * 1024)
                .lines()
                .take(8)
                .any(|row| row.contains(marker))
        })
    }
    pub fn owns(root: &Path, session: &str, id: &str) -> bool {
        let marker = marker(session);
        entries(&root.join("agent_mode"))
            .map(|u| u.path().join("workspace/.sessions").join(id))
            .any(|dir| dir.is_dir() && Self::marked(&dir, &marker))
    }

    /// The client's own log names the conversation it talks to.
    fn read_logs(&mut self, pid: u32) -> io::Result<Option<String>> {
        let (mut sse, mut rpc) = (None, None);
        let prefix = format!("[{pid}:");
        for entry in entries(&self.root.join("logs/native")) {
            let path = entry.path();
            let name = entry.file_name();
            let name = name.to_string_lossy();
            if !name.starts_with("doubao-") || !name.ends_with(".log") {
                continue;
            }
            let tail = self.logs.entry(path.clone()).or_default();
            let rows = match tail.rows(&path) {
                Ok(rows) => rows.unwrap_or_default(),
                // One endless row must not blind us to the rest of the log.
                Err(e) if e.kind() == io::ErrorKind::InvalidData => {
                    *tail = Tail::end(&path);
                    continue;
                }
                Err(_) => continue,
            };
            for row in rows {
                let row = String::from_utf8_lossy(&row);
                let Some(event) = row
                    .split_once("[cli-chat]")
                    .and_then(|(_, body)| serde_json::from_str::<Value>(body.trim()).ok())
                else {
                    continue;
                };
                let kind = event["eventName"].as_str().unwrap_or_default();
                let meta = &event["meta"];
                let source = row.trim_start_matches('[').split(':').next();
                let source = source.and_then(|n| n.parse::<u32>().ok());
                if let ("cli_dispatch_lifecycle", Some(source)) = (kind, source) {
                    let field = |name: &str| {
                        let all = [&event, meta, &event["data"]].map(|v| &v[name]);
                        all.into_iter().find(|v| !v.is_null()).cloned()
                    };
                    let stage = field("stage").unwrap_or_default();
                    let stage = stage.as_str().unwrap_or_default();
                    if stage == "ready" {
                        self.degraded.remove(&source);
                    } else if matches!(stage, "stopped" | "failed" | "cleanup_failed")
                        || field("enabled") == Some(false.into())
                    {
                        self.degraded.insert(source, stage.into());
                    }
                }
                if pid == 0 || !row.starts_with(&prefix) {
                    continue;
                }
                if !matches!(meta["scope"].as_str(), Some("session" | "agent")) {
                    continue;
                }
                let id = [
                    &meta["root_conversation_id"],
                    &meta["conversation_id"],
                    &event["conversation_id"],
                ]
                .into_iter()
                .filter_map(Value::as_str)
                .find(|id| conversation(id))
                .map(str::to_owned);
                match kind {
                    "SSE_FULL_MSG_NOTIFY" | "SSE_STREAM_MSG_NOTIFY" => sse = sse.or(id),
                    "im_request_started" | "im_request_finished" => rpc = rpc.or(id),
                    _ => {}
                }
            }
        }
        // The answer stream names the conversation being answered. The other
        // calls may concern the list view.
        Ok(sse.or(rpc))
    }

    /// A fresh conversation whose prompt carries our marker.
    fn find_marked(&self) -> Option<String> {
        let floor = self.since - SLACK;
        self.sessions()
            .flat_map(|s| entries(&s).collect::<Vec<_>>())
            .filter_map(|e| Some((e.metadata().ok()?.modified().ok()?, e)))
            .filter(|(at, _)| *at >= floor)
            .filter(|(_, e)| Self::marked(&e.path(), &self.marker))
            .max_by_key(|(at, _)| *at)
            .and_then(|(_, e)| e.file_name().into_string().ok())
            .filter(|id| conversation(id))
    }

    /// Read what is new. `pid` 0 reads only the files.
    pub fn refresh(&mut self, pid: u32) -> io::Result<()> {
        let logged = self.read_logs(pid)?;
        match (&self.conversation, logged) {
            (None, logged) => self.conversation = self.find_marked().or(logged),
            // `/new` or a failed resume. Never report another conversation's
            // answer under this session.
            (Some(known), Some(other))
                if *known != other
                    && !self.armed
                    && !Self::owns(&self.root, self.session(), &other) =>
            {
                return Err(invalid("the CLI switched to another conversation"));
            }
            _ => {}
        }
        for path in self.trajectories() {
            let tail = self.files.entry(path.clone()).or_default();
            let rows = match tail.rows(&path) {
                Ok(Some(rows)) => rows,
                Ok(None) => {
                    self.calls.retain(|_, (from, _)| *from != path);
                    if self.main.as_ref() == Some(&path) {
                        (self.armed, self.answer) = (false, None);
                        self.evidence.clear();
                    }
                    continue;
                }
                Err(e) if e.kind() == io::ErrorKind::NotFound => continue,
                Err(e) => return Err(e),
            };
            for row in rows {
                if let Ok(row) = serde_json::from_slice::<Value>(&row) {
                    self.apply(&path, &row);
                }
            }
        }
        Ok(())
    }
    /// Read the known files to their end.
    pub fn catch_up(&mut self) -> io::Result<()> {
        let mut at = None;
        while at != Some(self.files.values().map(|t| t.at).sum::<u64>()) {
            at = Some(self.files.values().map(|t| t.at).sum());
            self.refresh(0)?;
        }
        Ok(())
    }
    fn session(&self) -> &str {
        self.marker["[Hub Session: session_id=".len()..].trim_end_matches(']')
    }

    fn apply(&mut self, path: &Path, row: &Value) {
        let main = self.main.as_deref() == Some(path);
        if main && self.armed {
            self.evidence.observe("doubao", row);
        }
        let said = text(&row["content"]);
        match row["role"].as_str() {
            Some("user") if said.is_empty() => {}
            Some("user") => {
                let ours = (self.main.is_none() || main) && self.asked(&said);
                if ours {
                    self.main = Some(path.into());
                    self.evidence.clear();
                }
                if ours || main {
                    // After somebody else's prompt the answers are theirs.
                    self.armed = ours;
                    self.answer = None;
                    self.calls.retain(|_, (from, _)| from != path);
                }
            }
            Some("assistant") => {
                let calls = row["tool_calls"].as_array();
                let calls: Vec<Call> = calls
                    .into_iter()
                    .flatten()
                    .filter_map(|raw| {
                        self.issued += 1;
                        call(raw, self.issued)
                    })
                    .collect();
                if main {
                    self.answer = (calls.is_empty() && !said.is_empty()).then_some(said);
                }
                if calls.is_empty() {
                    self.calls.retain(|_, (from, _)| from != path);
                }
                for call in calls {
                    self.calls.insert(call.id.clone(), (path.into(), call));
                }
            }
            Some("tool") => {
                let id = row["tool_call_id"].as_str().or(row["id"].as_str());
                let id = id.filter(|id| self.calls.get(*id).is_some_and(|(from, _)| from == path));
                if let Some((_, call)) = id.and_then(|id| self.calls.remove(id)) {
                    if self.results.len() == KEPT {
                        self.results.pop_front();
                    }
                    let said = said.chars().take(2000).collect();
                    self.results.push_back((call.serial, said));
                }
                if main {
                    self.answer = None;
                }
            }
            _ => {}
        }
    }
}

pub type Rows = Vec<(String, String)>;

/// `doubao --export <id>` in the background. Ends with this value.
pub struct Export {
    rx: mpsc::Receiver<Option<Rows>>,
    _job: Option<JobObject>,
}
impl Export {
    pub fn start(
        exe: &str,
        env: &HashMap<String, String>,
        cwd: &Path,
        id: &str,
    ) -> io::Result<Self> {
        let mut child = Command::new(exe)
            .args(["--export", id])
            .env_clear()
            .envs(env)
            .current_dir(cwd)
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .creation_flags(NO_WINDOW)
            .spawn()?;
        // The client alone: it may start the service that all sessions share.
        let job = JobObject::new_kill_on_close_with(JobPolicy::ClientOnly)
            .and_then(|job| job.assign(HANDLE(child.as_raw_handle())).map(|()| job));
        let (tx, rx) = mpsc::channel();
        thread::Builder::new()
            .name("doubao-export".into())
            .spawn(move || {
                let mut out = child.stdout.take().unwrap();
                let (done, raw) = mpsc::channel();
                thread::spawn(move || {
                    let mut raw = Vec::new();
                    let _ = (&mut out).take(32 * CHUNK).read_to_end(&mut raw);
                    let _ = done.send(raw);
                });
                let raw = raw.recv_timeout(Duration::from_secs(15));
                if raw.is_err() {
                    let _ = child.kill();
                }
                let ok = child.wait().is_ok_and(|s| s.success());
                let _ = tx.send(raw.ok().filter(|_| ok).and_then(|raw| rows(&raw)));
            })?;
        Ok(Self { rx, _job: job.ok() })
    }
    /// `None` while it runs. A failed export is `Some(None)`.
    pub fn poll(&self) -> Option<Option<Rows>> {
        match self.rx.try_recv() {
            Ok(rows) => Some(rows),
            Err(mpsc::TryRecvError::Empty) => None,
            Err(mpsc::TryRecvError::Disconnected) => Some(None),
        }
    }
}
fn rows(raw: &[u8]) -> Option<Rows> {
    let raw = String::from_utf8_lossy(raw);
    let body = raw.get(raw.find('[')?..=raw.rfind(']')?)?;
    let list: Vec<Value> = serde_json::from_str(body).ok()?;
    let field = |v: &Value, k: &str| v[k].as_str().unwrap_or_default().to_owned();
    Some(
        list.iter()
            .map(|v| (field(v, "query"), field(v, "response")))
            .collect(),
    )
}

#[cfg(test)]
pub mod tests {
    use super::*;
    use serde_json::json;
    use std::io::Write;

    /// A private folder below the configured TEMP.
    pub struct Scratch(pub PathBuf);
    impl Scratch {
        pub fn new() -> Self {
            let dir = std::env::temp_dir().join(crate::contract::id("doubao-test-"));
            fs::create_dir_all(&dir).unwrap();
            Self(dir)
        }
    }
    impl Drop for Scratch {
        fn drop(&mut self) {
            let _ = fs::remove_dir_all(&self.0);
        }
    }
    pub fn system(root: &Path, id: &str, agent: &str) -> PathBuf {
        let dir = root
            .join("agent_mode/u1/workspace/.sessions")
            .join(id)
            .join("agents")
            .join(agent)
            .join("system");
        fs::create_dir_all(&dir).unwrap();
        dir
    }
    pub fn append(path: &Path, rows: &[Value]) {
        fs::create_dir_all(path.parent().unwrap()).unwrap();
        let mut file = File::options()
            .append(true)
            .create(true)
            .open(path)
            .unwrap();
        for row in rows {
            writeln!(file, "{row}").unwrap();
        }
    }
    pub fn log(root: &Path, pid: u32, event: Value) {
        let path = root.join("logs/native/doubao-20260101.log");
        fs::create_dir_all(path.parent().unwrap()).unwrap();
        let mut file = File::options()
            .append(true)
            .create(true)
            .open(path)
            .unwrap();
        writeln!(
            file,
            "[{pid}:7:0101/101010.123:INFO:x.cc:83] [JS worker=1] [info] [cli-chat] {event}"
        )
        .unwrap();
    }
    fn chat(id: &str, name: &str) -> Value {
        json!({"eventName":name,"meta":{"scope":"session","conversation_id":id}})
    }
    fn user(text: &str) -> Value {
        json!({"role":"user","content":text})
    }
    fn say(text: &str) -> Value {
        json!({"role":"assistant","content":text})
    }
    fn run(id: &str, command: &str) -> Value {
        let args = json!({"command":command}).to_string();
        json!({"role":"assistant","content":"","tool_calls":[
            {"id":id,"function":{"name":"PowerShell","arguments":args}}]})
    }

    #[test]
    fn only_our_marker_or_our_process_binds_a_conversation() {
        let dir = Scratch::new();
        let root = &dir.0;
        // Old rows of a recycled PID are behind the starting line.
        log(root, 42, chat("old", "SSE_FULL_MSG_NOTIFY"));
        let mut record = Record::new(root.clone(), "s-1", None);
        fs::write(
            system(root, "theirs", "a").join("assignment.md"),
            marker("s-10"),
        )
        .unwrap();
        log(root, 41, chat("neighbour", "SSE_FULL_MSG_NOTIFY"));
        record.refresh(42).unwrap();
        assert_eq!(record.conversation, None);

        log(root, 42, chat("list", "im_request_started"));
        log(root, 42, chat("ours", "SSE_FULL_MSG_NOTIFY"));
        record.refresh(42).unwrap();
        assert_eq!(record.conversation.as_deref(), Some("ours"));

        let mut record = Record::new(root.clone(), "s-1", None);
        fs::write(
            system(root, "marked", "a").join("assignment.md"),
            marker("s-1"),
        )
        .unwrap();
        record.refresh(42).unwrap();
        assert_eq!(record.conversation.as_deref(), Some("marked"));
        assert!(Record::owns(root, "s-1", "marked") && !Record::owns(root, "s-1", "theirs"));
        log(root, 42, chat("theirs", "SSE_FULL_MSG_NOTIFY"));
        let e = record.refresh(42).unwrap_err();
        assert_eq!(e.kind(), io::ErrorKind::InvalidData);
    }

    #[test]
    fn an_answer_counts_only_after_our_own_prompt() {
        let dir = Scratch::new();
        let main = system(&dir.0, "c", "a").join("trajectory.jsonl");
        append(&main, &[user("go on"), say("previous answer")]);
        let mut record = Record::new(dir.0.clone(), "s", Some("c"));
        let ours = format!("[Hub Turn: turn_id=t1] go on{}", " and on".repeat(40));
        record.begin(&ours);
        record.refresh(0).unwrap();
        // A row that lands late still belongs to the earlier turn.
        append(&main, &[say("late previous answer")]);
        record.refresh(0).unwrap();
        assert_eq!(record.answer(), None);

        // Neither the same words of another turn nor only the start of ours.
        let cut: String = ours.chars().take(200).collect();
        append(&main, &[user("go on"), say("x"), user(&cut), say("y")]);
        record.refresh(0).unwrap();
        assert_eq!(record.answer(), None);

        let wrapped = format!("<q>{}</q>", ours.replace(' ', "\n "));
        append(&main, &[user(&wrapped), run("t1", "dir")]);
        // A sub-agent records into a file of its own.
        let sub = system(&dir.0, "c", "b").join("trajectory.jsonl");
        append(
            &sub,
            &[user("helper"), say("helper answer"), run("t2", "del x")],
        );
        record.refresh(0).unwrap();
        assert_eq!(record.answer(), None);
        assert_eq!(record.open_calls().count(), 2);
        let serial = |id: &str| record.open_calls().find(|c| c.id == id).unwrap().serial;
        let (first, other) = (serial("t1"), serial("t2"));

        append(
            &main,
            &[json!({"role":"tool","tool_call_id":"t1","content":"x"})],
        );
        record.refresh(0).unwrap();
        let open: Vec<_> = record.open_calls().map(|c| c.command.clone()).collect();
        assert_eq!((record.answer(), open), (None, vec!["del x".to_owned()]));
        // Half a row is not a row.
        let done = say("final").to_string();
        let mut file = File::options().append(true).open(&main).unwrap();
        write!(file, "{}", &done[..9]).unwrap();
        record.refresh(0).unwrap();
        assert_eq!(record.answer(), None);
        writeln!(file, "{}", &done[9..]).unwrap();
        record.refresh(0).unwrap();
        assert_eq!(record.answer(), Some("final"));
        assert_eq!(record.result(first), Some("x"));
        assert_eq!(record.result(other), None);

        // Somebody else goes on in the same conversation.
        append(&main, &[user("other"), say("other answer")]);
        record.refresh(0).unwrap();
        assert_eq!(record.answer(), None);
    }

    #[test]
    fn a_rewritten_record_never_replays_an_old_answer() {
        let dir = Scratch::new();
        let main = system(&dir.0, "c", "a").join("trajectory.jsonl");
        let turn = |n: u32| format!("[Hub Turn: turn_id=t{n}] go on");
        append(&main, &[user(&turn(1)), say("a long previous answer")]);
        let mut record = Record::new(dir.0.clone(), "s", Some("c"));
        record.begin(&turn(2));
        fs::write(&main, format!("{}\n{}\n", user(&turn(1)), say("old"))).unwrap();
        record.refresh(0).unwrap();
        record.refresh(0).unwrap();
        assert_eq!(record.answer(), None);

        // The turn itself survives a rewrite.
        let first = turn(2);
        record.begin(&first);
        fs::write(&main, format!("{}\n{}\n", user(&first), say("ok"))).unwrap();
        record.refresh(0).unwrap();
        record.refresh(0).unwrap();
        assert_eq!(record.answer(), Some("ok"));
    }

    #[test]
    fn a_reopened_record_starts_where_the_turn_began() {
        let dir = Scratch::new();
        let main = system(&dir.0, "c", "a").join("trajectory.jsonl");
        append(&main, &[user("[t1] go on"), say("previous")]);
        let marks = Record::new(dir.0.clone(), "s", Some("c")).marks();
        let reopen = || {
            let mut record = Record::reopen(dir.0.clone(), "s", Some("c"), &marks);
            record.begin("[t2] go on");
            record.refresh(0).unwrap();
            record.answer().map(str::to_owned)
        };
        assert_eq!(reopen(), None);
        append(&main, &[user("[t2] go on"), say("this one")]);
        assert_eq!(reopen().as_deref(), Some("this one"));
    }

    #[test]
    fn dispatch_trouble_is_a_state_not_a_failure() {
        let dir = Scratch::new();
        let mut record = Record::new(dir.0.clone(), "s", None);
        let event = |stage: &str| json!({"eventName":"cli_dispatch_lifecycle","stage":stage});
        log(&dir.0, 9, event("failed"));
        log(
            &dir.0,
            1,
            json!({"eventName":"cli_dispatch_lifecycle","data":{"enabled":false}}),
        );
        record.refresh(1).unwrap();
        let both = [(1, String::new()), (9, "failed".to_owned())];
        assert_eq!(record.degraded, both.into());
        // One process that is well again says nothing about another one.
        log(&dir.0, 1, event("ready"));
        record.refresh(1).unwrap();
        assert_eq!(record.degraded.keys().collect::<Vec<_>>(), [&9]);
        log(&dir.0, 9, event("ready"));
        record.refresh(1).unwrap();
        assert!(record.degraded.is_empty());
    }

    #[test]
    fn export_rows_are_found_inside_other_output() {
        let raw = "note\n[{\"query\":\"q\",\"response\":\"r [1]\"}]\n";
        assert_eq!(
            rows(raw.as_bytes()).unwrap(),
            [("q".into(), "r [1]".into())]
        );
        assert!(rows(b"not logged in").is_none());
    }
}

#[cfg(test)]
#[path = "../../insights/checks/doubao.rs"]
mod insights_native;
