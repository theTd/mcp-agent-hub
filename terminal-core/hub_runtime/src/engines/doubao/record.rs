//! Native Doubao records: which conversation is ours, and what the current turn
//! really said. Reads `agent_mode/**` and `logs/native` only. The login folder
//! next to them is never opened.
use super::screen::squash;
use conpty_session::job::{JobObject, JobPolicy};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::{
    collections::{BTreeMap, HashMap, HashSet, VecDeque},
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

/// Persisted byte position and copy-truncation anchor of one tailed file.
#[derive(Clone, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct Mark {
    pub at: u64,
    #[serde(default)]
    pub anchor: Vec<u8>,
}

/// Complete rows appended to one file. `None` once if the file was replaced or
/// truncated: reading then starts over.
#[derive(Default)]
struct Tail {
    at: u64,
    partial: Vec<u8>,
    /// The bytes right before `at`, to notice a copy-truncate that regrew.
    anchor: Vec<u8>,
    /// Offset and trailing anchor at the end of the last complete `\n`-terminated row.
    row_at: u64,
    row_anchor: Vec<u8>,
}
impl Tail {
    fn end(path: &Path) -> Self {
        let mut tail = Self::default();
        if let Ok(mut file) = File::open(path) {
            if let Ok(meta) = file.metadata() {
                tail.at = meta.len();
                tail.row_at = tail.at;
                let from = tail.at.saturating_sub(64);
                if file.seek(SeekFrom::Start(from)).is_ok()
                    && (&mut file)
                        .take(tail.at - from)
                        .read_to_end(&mut tail.anchor)
                        .is_ok()
                {
                    tail.row_anchor = tail.anchor.clone();
                } else {
                    return Self::default();
                }
            }
        }
        tail
    }
    fn from_mark(mark: &Mark) -> Self {
        Self {
            at: mark.at,
            partial: Vec::new(),
            anchor: mark.anchor.clone(),
            row_at: mark.at,
            row_anchor: mark.anchor.clone(),
        }
    }
    fn mark(&self) -> Mark {
        Mark {
            at: self.row_at,
            anchor: self.row_anchor.clone(),
        }
    }
    fn rows(&mut self, path: &Path) -> io::Result<Option<Vec<Vec<u8>>>> {
        self.read_lines(path, false)
    }
    /// Like `rows`, but preserves blank lines (for multi-paragraph `assignment.md` bodies).
    fn lines(&mut self, path: &Path) -> io::Result<Option<Vec<Vec<u8>>>> {
        self.read_lines(path, true)
    }
    fn read_lines(&mut self, path: &Path, keep_empty: bool) -> io::Result<Option<Vec<Vec<u8>>>> {
        if self.at > 0 && self.anchor.is_empty() {
            *self = Self::default();
            return Ok(None);
        }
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
        if !done.is_empty() {
            self.row_at += done.len() as u64;
            if done.len() >= 64 {
                self.row_anchor = done[done.len() - 64..].to_vec();
            } else {
                self.row_anchor.extend_from_slice(&done);
                let keep = self.row_anchor.len().saturating_sub(64);
                self.row_anchor.drain(..keep);
            }
        }
        if self.partial.len() > MAX_ROW {
            return Err(invalid("oversized record row"));
        }
        if done.is_empty() {
            return Ok(Some(Vec::new()));
        }
        let body = done.strip_suffix(b"\n").unwrap_or(&done);
        let out = if keep_empty {
            body.split(|b| *b == b'\n').map(<[u8]>::to_vec).collect()
        } else {
            body.split(|b| *b == b'\n')
                .filter(|r| !r.trim_ascii().is_empty())
                .map(<[u8]>::to_vec)
                .collect()
        };
        Ok(Some(out))
    }
}

#[derive(Clone, Debug, PartialEq)]
pub struct Call {
    /// An id may be reused, even in a different agent's trajectory.
    pub(super) serial: usize,
    pub id: String,
    pub tool: String,
    pub command: String,
    /// Structured question prompts extracted from ask-user tool arguments.
    pub questions: Vec<String>,
}

/// One completed tool call result with full trajectory and call attribution.
#[derive(Clone, Debug, PartialEq)]
pub struct ToolResult {
    pub seq: usize,
    pub from: PathBuf,
    pub serial: usize,
    pub id: String,
    pub tool: String,
    pub command: String,
    pub questions: Vec<String>,
    pub content: String,
}

#[derive(Default)]
struct AssignSection {
    /// Number of verified `## [<ISO-8601>] 需求` headings parsed in this file.
    count: usize,
    /// Accumulated body of the current section (empty before the first heading).
    buf: String,
    /// Whether at least one line has been appended to `buf` in this section.
    has_line: bool,
    /// Whether the current section has already matched our active turn's prompt.
    matched: bool,
    /// Interjection text tentatively correlated with this section; if subsequent
    /// lines in the same section contradict it, correlation is immediately invalidated.
    matched_interjection: Option<String>,
}

/// Provisional hold while an `assignment.md` timestamped heading is being correlated
/// with a staged Hub interjection. While active, `armed` is `false` (nothing is
/// exposed externally), `calls` stays intact so unresolved tools never vanish, and
/// incoming trajectory assistant/tool events keep `answer` and buffered `rows` up to date.
struct Provisional {
    answer: Option<String>,
    armed_by_assignment: bool,
    partial_heading: bool,
    rows: Vec<Value>,
}

pub struct Record {
    pub(super) interjections: crate::engines::Interjections,
    assignment_interjections: VecDeque<String>,
    pub(super) evidence: crate::insights::Evidence,
    root: PathBuf,
    pub since: SystemTime,
    marker: String,
    logs: HashMap<PathBuf, Tail>,
    pub conversation: Option<String>,
    files: BTreeMap<PathBuf, Tail>,
    assignments: BTreeMap<PathBuf, Tail>,
    sections: BTreeMap<PathBuf, AssignSection>,
    /// Trajectories that already held bytes before this turn began (Turn 2+ / resume).
    prior_turns: HashSet<PathBuf>,
    /// The trajectory file of the verified main agent. Preserved across turns.
    main: Option<PathBuf>,
    probe: String,
    armed: bool,
    armed_by_assignment: bool,
    our_assignment_seen: bool,
    provisional: Option<Provisional>,
    answer: Option<String>,
    calls: BTreeMap<(PathBuf, String), Call>,
    issued: usize,
    finished: usize,
    results: VecDeque<ToolResult>,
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
fn extract_questions(args: &Value) -> Vec<String> {
    let mut out = Vec::new();
    if let Some(list) = args["questions"].as_array() {
        for item in list {
            if let Some(q) = ["display_message", "question", "prompt", "title", "header"]
                .iter()
                .find_map(|k| item[*k].as_str())
                .map(str::trim)
                .filter(|s| !s.is_empty())
            {
                out.push(q.to_owned());
            }
        }
    }
    if out.is_empty() {
        if let Some(q) = ["display_message", "question", "prompt"]
            .iter()
            .find_map(|k| args[*k].as_str())
            .map(str::trim)
            .filter(|s| !s.is_empty())
        {
            out.push(q.to_owned());
        }
    }
    out
}

fn is_iso8601_ts(s: &str) -> bool {
    let b = s.as_bytes();
    if b.len() < 20 {
        return false;
    }
    let digit = |i: usize| b.get(i).is_some_and(u8::is_ascii_digit);
    if !(digit(0)
        && digit(1)
        && digit(2)
        && digit(3)
        && b[4] == b'-'
        && digit(5)
        && digit(6)
        && b[7] == b'-'
        && digit(8)
        && digit(9)
        && b[10] == b'T'
        && digit(11)
        && digit(12)
        && b[13] == b':'
        && digit(14)
        && digit(15)
        && b[16] == b':'
        && digit(17)
        && digit(18))
    {
        return false;
    }
    let mut i = 19;
    if b.get(i) == Some(&b'.') {
        i += 1;
        let start = i;
        while b.get(i).is_some_and(u8::is_ascii_digit) {
            i += 1;
        }
        if i == start || i - start > 9 {
            return false;
        }
    }
    match b.get(i) {
        Some(&b'Z') => i + 1 == b.len(),
        Some(&b'+' | &b'-') => {
            i + 6 == b.len()
                && digit(i + 1)
                && digit(i + 2)
                && b[i + 3] == b':'
                && digit(i + 4)
                && digit(i + 5)
        }
        _ => false,
    }
}

fn is_assignment_heading(line: &str) -> bool {
    let Some(rest) = line.strip_prefix("## [") else {
        return false;
    };
    let Some((ts, tail)) = rest.split_once("] ") else {
        return false;
    };
    is_iso8601_ts(ts) && tail.trim() == "需求"
}

fn is_assignment_heading_prefix(partial: &str) -> bool {
    let s = partial.trim_end_matches('\r');
    if s.is_empty() {
        return false;
    }
    if s.len() <= 4 {
        return "## [".starts_with(s);
    }
    let Some(rest) = s.strip_prefix("## [") else {
        return false;
    };
    if let Some((ts, after_bracket)) = rest.split_once(']') {
        return is_iso8601_ts(ts) && " 需求".starts_with(after_bracket);
    }
    let b = rest.as_bytes();
    for (idx, &ch) in b.iter().enumerate() {
        let ok = match idx {
            0..=3 | 5..=6 | 8..=9 | 11..=12 | 14..=15 | 17..=18 => ch.is_ascii_digit(),
            4 | 7 => ch == b'-',
            10 => ch == b'T',
            13 | 16 => ch == b':',
            _ => break,
        };
        if !ok {
            return false;
        }
    }
    if b.len() <= 19 {
        return true;
    }
    let mut i = 19;
    if b.get(i) == Some(&b'.') {
        i += 1;
        let start = i;
        while b.get(i).is_some_and(u8::is_ascii_digit) {
            i += 1;
        }
        if i - start > 9 {
            return false;
        }
        if i == b.len() {
            return true;
        }
        if i == start {
            return false;
        }
    }
    match b.get(i) {
        Some(&b'Z') => i + 1 == b.len(),
        Some(&b'+' | &b'-') => {
            let tz = &b[i + 1..];
            if tz.len() > 5 {
                return false;
            }
            tz.iter().enumerate().all(|(k, &ch)| match k {
                0 | 1 | 3 | 4 => ch.is_ascii_digit(),
                2 => ch == b':',
                _ => false,
            })
        }
        _ => false,
    }
}

/// Only the main agent's `assignment.md` (`- Role: main` AND `- Assigned by: user`)
/// may bind or arm the main turn.
fn is_main_assignment(path: &Path) -> bool {
    let header = head(path, 4096);
    let mut role_main = false;
    let mut role_other = false;
    let mut assigned_by_user = false;
    let mut assigned_by_other = false;
    for raw in header.lines() {
        let line = raw.trim_end_matches('\r');
        if is_assignment_heading(line) {
            break;
        }
        let trimmed = line.trim();
        if let Some(val) = trimmed.strip_prefix("- Role:") {
            if val.trim().eq_ignore_ascii_case("main") {
                role_main = true;
            } else {
                role_other = true;
            }
        } else if let Some(val) = trimmed.strip_prefix("- Assigned by:") {
            if val.trim().eq_ignore_ascii_case("user") {
                assigned_by_user = true;
            } else {
                assigned_by_other = true;
            }
        }
    }
    role_main && !role_other && assigned_by_user && !assigned_by_other
}

/// True when a trajectory has a sibling structured `assignment.md` header declaring
/// role/assigner metadata that does NOT qualify as the verified main agent.
fn is_disallowed_main_trajectory(traj: &Path) -> bool {
    let assign = traj.with_file_name("assignment.md");
    if !assign.is_file() {
        return false;
    }
    let header = head(&assign, 4096);
    let mut has_role_or_assigner = false;
    for raw in header.lines() {
        let line = raw.trim_end_matches('\r');
        if is_assignment_heading(line) {
            break;
        }
        let trimmed = line.trim();
        if trimmed.starts_with("- Role:") || trimmed.starts_with("- Assigned by:") {
            has_role_or_assigner = true;
            break;
        }
    }
    has_role_or_assigner && !is_main_assignment(&assign)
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
    let questions = extract_questions(&args);
    Some(Call {
        serial,
        id: id.into(),
        tool: function["name"].as_str().unwrap_or("tool").into(),
        command,
        questions,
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
            interjections: Default::default(),
            assignment_interjections: VecDeque::new(),
            evidence: Default::default(),
            root,
            since: SystemTime::now(),
            marker: marker(session),
            logs,
            conversation: resumed.map(str::to_owned),
            files: BTreeMap::new(),
            assignments: BTreeMap::new(),
            sections: BTreeMap::new(),
            prior_turns: HashSet::new(),
            main: None,
            probe: String::new(),
            armed: false,
            armed_by_assignment: false,
            our_assignment_seen: false,
            provisional: None,
            answer: None,
            calls: BTreeMap::new(),
            results: VecDeque::new(),
            issued: 0,
            finished: 0,
            degraded: BTreeMap::new(),
        };
        for path in record.trajectories() {
            let tail = Tail::end(&path);
            if tail.at > 0 {
                record.prior_turns.insert(path.clone());
            }
            record.files.insert(path, tail);
        }
        for path in record.assignment_files() {
            let tail = Tail::end(&path);
            if tail.at > 0 {
                record
                    .prior_turns
                    .insert(path.with_file_name("trajectory.jsonl"));
            }
            record.assignments.insert(path, tail);
        }
        record
    }

    /// Reopen the files of a process that is gone, at the offsets and anchors
    /// where its last turn began. A file that is not listed appeared during that turn.
    pub fn reopen(
        root: PathBuf,
        session: &str,
        conversation: Option<&str>,
        marks: &BTreeMap<PathBuf, Mark>,
        main: Option<&Path>,
    ) -> Self {
        let mut record = Self::new(root, session, None);
        // The conversation may be older than this process. The marker decides.
        record.since = SystemTime::UNIX_EPOCH;
        record.conversation = conversation.map(str::to_owned);
        record.main = main.map(Path::to_path_buf);
        record.files.clear();
        record.assignments.clear();
        record.prior_turns.clear();
        for (path, mark) in marks {
            let tail = Tail::from_mark(mark);
            if path.file_name().is_some_and(|n| n == "assignment.md") {
                if mark.at > 0 {
                    record
                        .prior_turns
                        .insert(path.with_file_name("trajectory.jsonl"));
                }
                record.assignments.insert(path.clone(), tail);
            } else {
                if mark.at > 0 {
                    record.prior_turns.insert(path.clone());
                }
                record.files.insert(path.clone(), tail);
            }
        }
        record
    }
    /// Where the next unread complete row of every known file starts, with copy-truncate anchors.
    pub fn marks(&self) -> BTreeMap<PathBuf, Mark> {
        self.files
            .iter()
            .chain(self.assignments.iter())
            .map(|(path, tail)| (path.clone(), tail.mark()))
            .collect()
    }
    pub fn main_trajectory(&self) -> Option<&Path> {
        self.main.as_deref()
    }

    /// Start reading for the prompt `text`. Only rows after that prompt count.
    /// Verified main-agent identity is preserved across turns so a sub-agent
    /// cannot hijack `main` on a follow-up.
    pub fn begin(&mut self, text: &str) {
        self.interjections = Default::default();
        self.assignment_interjections.clear();
        self.probe = squash(text);
        self.evidence = Default::default();
        for (path, tail) in &self.files {
            if tail.at > 0 {
                self.prior_turns.insert(path.clone());
            }
        }
        for (path, tail) in &self.assignments {
            if tail.at > 0 {
                self.prior_turns
                    .insert(path.with_file_name("trajectory.jsonl"));
            }
        }
        if let Some(main) = &self.main {
            if self.files.get(main).is_some_and(|t| t.at > 0)
                || self
                    .assignments
                    .get(&main.with_file_name("assignment.md"))
                    .is_some_and(|t| t.at > 0)
            {
                self.prior_turns.insert(main.clone());
            }
        }
        self.armed = false;
        self.armed_by_assignment = false;
        self.our_assignment_seen = false;
        self.provisional = None;
        self.answer = None;
        self.calls.clear();
        for section in self.sections.values_mut() {
            section.buf.clear();
            section.has_line = false;
            section.matched = false;
            section.matched_interjection = None;
        }
    }

    /// Restore the prompt probe and answer saved before an unstarted feedback prompt was aborted.
    pub fn restore(&mut self, text: &str, armed: bool, answer: Option<String>) {
        self.interjections = Default::default();
        self.assignment_interjections.clear();
        self.probe = squash(text);
        self.armed = armed;
        self.provisional = None;
        self.answer = answer;
    }

    /// Stage one mid-turn interjection paired 1-to-1 across `trajectory.jsonl` and `assignment.md`.
    pub fn stage_interjection(&mut self, text: &str) -> io::Result<Vec<u8>> {
        if self.assignment_interjections.len() >= 16 {
            return Err(io::ErrorKind::WouldBlock.into());
        }
        let bytes = self.interjections.stage(text)?;
        self.assignment_interjections
            .push_back(crate::engines::records::message(text));
        Ok(bytes)
    }

    pub fn rollback_interjection(&mut self, input: &Value) -> bool {
        if self.interjections.rollback(input) {
            self.assignment_interjections.pop_back();
            return true;
        }
        false
    }

    pub fn has_pending_interjection(&self) -> bool {
        !self.interjections.is_empty()
    }

    /// Whether `said` holds the whole prompt.
    pub fn asked(&self, said: &str) -> bool {
        !self.probe.is_empty() && squash(said).contains(&self.probe)
    }
    pub fn armed(&self) -> bool {
        self.armed
    }
    /// The final text of the turn that our prompt started. Never expose an answer while
    /// `assignment.md` has acknowledged a newer interjection ahead of `trajectory.jsonl`.
    pub fn answer(&self) -> Option<&str> {
        self.answer
            .as_deref()
            .filter(|_| self.armed && self.assignment_interjections.len() >= self.interjections.len())
    }
    pub fn open_calls(&self) -> impl Iterator<Item = &Call> {
        self.calls.values()
    }
    /// Open calls eligible to bind a main-agent approval/question card, with trajectory path.
    /// Once `main` is established, only `main`'s calls qualify; before `main` is known,
    /// known sub-agent trajectories are excluded.
    pub fn subject_open_calls(&self) -> impl Iterator<Item = (&Path, &Call)> {
        self.calls
            .iter()
            .filter(move |((from, _), _)| match &self.main {
                Some(main) => from == main,
                None => !is_disallowed_main_trajectory(from),
            })
            .map(|((from, _), call)| (from.as_path(), call))
    }
    /// Only the call still open at submission can supply this result.
    pub fn result(&self, serial: usize) -> Option<&str> {
        self.results
            .iter()
            .rev()
            .find(|r| r.serial == serial)
            .map(|r| r.content.as_str())
    }
    /// Result for a specific bound call serial, verifying both its recorded trajectory
    /// and (when known) verified main-agent identity.
    pub fn result_for(&self, from: Option<&Path>, serial: usize) -> Option<&ToolResult> {
        self.results.iter().rev().find(|r| {
            r.serial == serial
                && from.is_none_or(|p| r.from.as_path() == p)
                && self
                    .main
                    .as_deref()
                    .is_none_or(|main| r.from.as_path() == main)
        })
    }
    /// Monotonic cursor of tool results already recorded.
    pub fn result_cursor(&self) -> usize {
        self.finished
    }
    /// Tool results recorded strictly after `since`, with trajectory and call identity preserved.
    pub fn results_since(&self, since: usize) -> impl Iterator<Item = &ToolResult> {
        self.results.iter().filter(move |r| r.seq > since)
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
    fn assignment_files(&self) -> Vec<PathBuf> {
        let Some(id) = &self.conversation else {
            return Vec::new();
        };
        self.sessions()
            .flat_map(|s| Self::agents(&s.join(id)).collect::<Vec<_>>())
            .map(|system| system.join("assignment.md"))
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
        // Read assignment.md first so a fresh Turn 1 (with no prior rows in
        // trajectory.jsonl) can arm before its assistant/tool rows are read.
        // For Turn 2+ / resumed conversations (where trajectory.jsonl already
        // has prior turns), assignment.md never arms prematurely — only an
        // in-stream `role:"user"` row in trajectory.jsonl arms the new turn so
        // delayed previous-turn assistant rows can never leak into this turn.
        let mut fresh_arm_candidates: Vec<(PathBuf, PathBuf)> = Vec::new();
        for path in self.assignment_files() {
            let tail = self.assignments.entry(path.clone()).or_default();
            let traj = path.with_file_name("trajectory.jsonl");
            let (rows, partial) = match tail.lines(&path) {
                Ok(Some(rows)) => (rows, String::from_utf8_lossy(&tail.partial).into_owned()),
                Ok(None) => {
                    self.sections.remove(&path);
                    if self.main.as_ref() == Some(&traj) {
                        self.invalidate_main_correlation(&traj);
                    }
                    continue;
                }
                Err(e) if e.kind() == io::ErrorKind::NotFound => continue,
                Err(e) => return Err(e),
            };
            if !is_main_assignment(&path) {
                continue;
            }
            for row in rows {
                let line = String::from_utf8_lossy(&row);
                self.apply_assignment_line(
                    &path,
                    &traj,
                    line.trim_end_matches('\r'),
                    &mut fresh_arm_candidates,
                );
            }
            if !partial.is_empty() && is_assignment_heading_prefix(&partial) {
                let in_open_body = self.provisional.as_ref().is_some_and(|p| !p.partial_heading);
                let unambiguous_heading = partial.trim_end_matches('\r').starts_with("## [");
                if !(in_open_body && !unambiguous_heading) {
                    // Finalize any completed section body before reacting to the next heading.
                    self.finalize_assignment_section(&path, &traj, "", &mut fresh_arm_candidates);
                    if self.main.as_deref() == Some(&traj)
                        && (self.armed_by_assignment
                            || self.our_assignment_seen
                            || self.provisional.is_some())
                    {
                        self.enter_provisional_heading(&traj, true);
                    }
                }
            } else {
                self.finalize_assignment_section(&path, &traj, &partial, &mut fresh_arm_candidates);
            }
        }
        // Arm a fresh Turn 1 from assignment.md only when main identity is unambiguous.
        if !fresh_arm_candidates.is_empty() {
            fresh_arm_candidates.sort();
            fresh_arm_candidates.dedup();
            let chosen = match &self.main {
                Some(main) => fresh_arm_candidates
                    .into_iter()
                    .find(|(_, traj)| traj == main),
                None if fresh_arm_candidates.len() == 1 => fresh_arm_candidates.into_iter().next(),
                None => None,
            };
            if let Some((path, traj)) = chosen {
                if let Some(sec) = self.sections.get_mut(&path) {
                    sec.matched = true;
                }
                self.main = Some(traj.clone());
                self.armed = true;
                self.armed_by_assignment = true;
                self.our_assignment_seen = true;
                self.answer = None;
                self.evidence.clear();
                self.calls.retain(|(from, _), _| from != &traj);
            }
        }
        // Parse newly appended trajectory rows. When `self.main` is still unbound, collect
        // all eligible trajectories whose `role:"user"` matches our prompt first so ambiguous
        // multi-trajectory matches fail closed instead of letting an arbitrary first path win.
        let mut parsed_trajs: Vec<(PathBuf, Vec<Value>)> = Vec::new();
        let mut user_main_candidates: Vec<PathBuf> = Vec::new();
        for path in self.trajectories() {
            let tail = self.files.entry(path.clone()).or_default();
            let rows = match tail.rows(&path) {
                Ok(Some(rows)) => rows,
                Ok(None) => {
                    if self.main.as_ref() == Some(&path) {
                        self.invalidate_main_correlation(&path);
                    } else {
                        self.calls.retain(|(from, _), _| *from != path);
                    }
                    continue;
                }
                Err(e) if e.kind() == io::ErrorKind::NotFound => continue,
                Err(e) => return Err(e),
            };
            let vals: Vec<Value> = rows
                .into_iter()
                .filter_map(|row| serde_json::from_slice::<Value>(&row).ok())
                .collect();
            if self.main.is_none()
                && !is_disallowed_main_trajectory(&path)
                && vals.iter().any(|row| {
                    row["role"].as_str() == Some("user") && self.asked(&text(&row["content"]))
                })
            {
                user_main_candidates.push(path.clone());
            }
            parsed_trajs.push((path, vals));
        }
        let allow_user_bind = self.main.is_some() || user_main_candidates.len() == 1;
        for (path, vals) in parsed_trajs {
            for row in &vals {
                self.apply(&path, row, allow_user_bind);
            }
        }
        Ok(())
    }
    /// Read the known files to their end.
    pub fn catch_up(&mut self) -> io::Result<()> {
        let total = |r: &Self| {
            r.files.values().map(|t| t.at).sum::<u64>()
                + r.assignments.values().map(|t| t.at).sum::<u64>()
        };
        let mut at = None;
        while at != Some(total(self)) {
            at = Some(total(self));
            self.refresh(0)?;
        }
        Ok(())
    }
    fn invalidate_main_correlation(&mut self, traj: &Path) {
        self.disarm_main(traj);
        self.assignment_interjections.clear();
        self.interjections = Default::default();
        self.evidence.clear();
    }
    fn disarm_main(&mut self, traj: &Path) {
        self.armed = false;
        self.armed_by_assignment = false;
        self.our_assignment_seen = false;
        self.provisional = None;
        self.answer = None;
        self.calls.retain(|(from, _), _| from != traj);
    }
    /// A timestamped `## [...] 需求` heading appeared in `assignment.md`. If a staged
    /// interjection expects an assignment section, hold the turn provisionally while
    /// keeping `calls` intact; otherwise hard-disarm immediately.
    fn enter_provisional_heading(&mut self, traj: &Path, partial: bool) {
        if let Some(p) = &mut self.provisional {
            if p.partial_heading {
                p.partial_heading = partial;
                return;
            }
            // A second heading before the first provisional body matched -> ownership lost.
            self.invalidate_main_correlation(traj);
            return;
        }
        if self.armed && !self.assignment_interjections.is_empty() {
            self.provisional = Some(Provisional {
                answer: self.answer.take(),
                armed_by_assignment: self.armed_by_assignment,
                partial_heading: partial,
                rows: Vec::new(),
            });
            self.armed = false;
        } else {
            self.invalidate_main_correlation(traj);
        }
    }
    fn apply_assignment_line(
        &mut self,
        path: &Path,
        traj: &Path,
        line: &str,
        fresh_arm_candidates: &mut Vec<(PathBuf, PathBuf)>,
    ) {
        if is_assignment_heading(line) {
            // Evaluate the previous section as a whole before starting the new heading.
            self.finalize_assignment_section(path, traj, "", fresh_arm_candidates);
            let sec = self.sections.entry(path.into()).or_default();
            sec.count += 1;
            sec.buf.clear();
            sec.has_line = false;
            sec.matched = false;
            sec.matched_interjection = None;
            if self.main.as_deref() == Some(traj)
                && (self.armed_by_assignment
                    || self.our_assignment_seen
                    || self.provisional.is_some())
            {
                self.enter_provisional_heading(traj, false);
            }
            return;
        }
        let sec = self.sections.entry(path.into()).or_default();
        if sec.count == 0 {
            // Header metadata before the first timestamped section never arms a turn.
            return;
        }
        if sec.has_line {
            sec.buf.push('\n');
        }
        sec.buf.push_str(line);
        sec.has_line = true;
    }
    /// Evaluate a section after all currently flushed lines have been accumulated.
    /// Also re-validates any tentatively correlated interjection section so trailing
    /// lines in a foreign body immediately invalidate ownership (B5).
    fn finalize_assignment_section(
        &mut self,
        path: &Path,
        traj: &Path,
        extra: &str,
        fresh_arm_candidates: &mut Vec<(PathBuf, PathBuf)>,
    ) {
        let Some(sec) = self.sections.get(path) else {
            return;
        };
        if sec.count == 0 {
            return;
        }
        let full_text = if extra.is_empty() {
            sec.buf.clone()
        } else {
            let mut full = sec.buf.clone();
            if sec.has_line {
                full.push('\n');
            }
            full.push_str(extra);
            full
        };
        if let Some(expected) = sec.matched_interjection.clone() {
            if !crate::engines::records::same(&full_text, &expected) {
                if let Some(s) = self.sections.get_mut(path) {
                    s.matched_interjection = None;
                    s.matched = false;
                }
                if self.main.as_deref() == Some(traj) {
                    self.invalidate_main_correlation(traj);
                }
            }
            return;
        }
        if sec.matched {
            return;
        }
        if self.main.as_deref() == Some(traj)
            && self.provisional.as_ref().is_some_and(|p| !p.partial_heading)
            && self
                .assignment_interjections
                .front()
                .is_some_and(|expected| crate::engines::records::same(&full_text, expected))
        {
            let expected = self.assignment_interjections.pop_front().unwrap();
            let p = self.provisional.take().unwrap();
            for row in &p.rows {
                self.evidence.observe("doubao", row);
            }
            self.armed = true;
            self.armed_by_assignment = p.armed_by_assignment;
            self.our_assignment_seen = true;
            // Restore the provisional answer ONLY if `trajectory.jsonl` has already caught up
            // to this interjection (its user row cleared any pre-interjection Turn 1 answer).
            self.answer = if self.assignment_interjections.len() >= self.interjections.len() {
                p.answer
            } else {
                None
            };
            if let Some(sec) = self.sections.get_mut(path) {
                sec.matched = true;
                sec.matched_interjection = Some(expected);
            }
            return;
        }
        let matched_now = self.asked(&full_text);
        if !matched_now {
            return;
        }
        let allowed = self.main.is_none() || self.main.as_deref() == Some(traj);
        if !allowed {
            return;
        }
        if self.main.as_deref() == Some(traj) {
            self.our_assignment_seen = true;
        }
        // Only the very first section of a fresh trajectory (no prior turns) may
        // arm without an in-stream `role:"user"` boundary in trajectory.jsonl.
        if sec.count == 1 && !self.prior_turns.contains(traj) {
            fresh_arm_candidates.push((path.into(), traj.into()));
        } else if let Some(sec) = self.sections.get_mut(path) {
            sec.matched = true;
        }
    }
    fn session(&self) -> &str {
        self.marker["[Hub Session: session_id=".len()..].trim_end_matches(']')
    }

    fn apply(&mut self, path: &Path, row: &Value, allow_user_bind: bool) {
        let main = self.main.as_deref() == Some(path);
        if main && self.armed && row["role"] != "user" {
            self.evidence.observe("doubao", row);
        } else if main && row["role"] != "user" {
            if let Some(p) = &mut self.provisional {
                p.rows.push(row.clone());
            }
        }
        let said = text(&row["content"]);
        match row["role"].as_str() {
            Some("user") if said.is_empty() => {}
            Some("user") => {
                if main
                    && (self.armed || self.provisional.is_some())
                    && self.interjections.accept(&said)
                {
                    self.answer = None;
                    if let Some(p) = &mut self.provisional {
                        p.answer = None;
                        p.rows.push(row.clone());
                    } else {
                        self.evidence.observe("doubao", row);
                    }
                    return;
                }
                let can_bind =
                    self.main.is_none() && allow_user_bind && !is_disallowed_main_trajectory(path);
                let ours = (can_bind || main) && self.asked(&said);
                if ours {
                    self.main = Some(path.into());
                    self.evidence.clear();
                } else if main && (self.armed || self.provisional.is_some()) {
                    self.evidence.observe_direct_user("doubao", row);
                }
                if ours || main {
                    // After somebody else's prompt the answers are theirs.
                    self.armed = ours;
                    self.armed_by_assignment = false;
                    if !ours {
                        self.our_assignment_seen = false;
                    }
                    self.provisional = None;
                    self.assignment_interjections.clear();
                    self.interjections = Default::default();
                    self.answer = None;
                    self.calls.retain(|(from, _), _| from != path);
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
                let next_answer = (calls.is_empty() && !said.is_empty()).then_some(said);
                if main && self.armed {
                    self.answer = next_answer;
                } else if main {
                    if let Some(p) = &mut self.provisional {
                        p.answer = next_answer;
                    }
                }
                if calls.is_empty() {
                    self.calls.retain(|(from, _), _| from != path);
                }
                for call in calls {
                    self.calls.insert((path.into(), call.id.clone()), call);
                }
            }
            Some("tool") => {
                let id = row["tool_call_id"].as_str().or(row["id"].as_str());
                if let Some(call) =
                    id.and_then(|id| self.calls.remove(&(path.to_path_buf(), id.to_owned())))
                {
                    if self.results.len() == KEPT {
                        self.results.pop_front();
                    }
                    self.finished += 1;
                    let content = said.chars().take(2000).collect();
                    self.results.push_back(ToolResult {
                        seq: self.finished,
                        from: path.into(),
                        serial: call.serial,
                        id: call.id,
                        tool: call.tool,
                        command: call.command,
                        questions: call.questions,
                        content,
                    });
                }
                if main {
                    self.answer = None;
                    if let Some(p) = &mut self.provisional {
                        p.answer = None;
                    }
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
            let mut record = Record::reopen(dir.0.clone(), "s", Some("c"), &marks, None);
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
    fn assignment_md_arms_turn_and_follow_up_without_user_rows() {
        let dir = Scratch::new();
        let sys = system(&dir.0, "c241", "m_0cwr1");
        let assign = sys.join("assignment.md");
        let traj = sys.join("trajectory.jsonl");

        // Doubao 2.41+ writes Turn 1 prompt to main assignment.md (`- Role: main`) and
        // assistant/tool rows to trajectory.jsonl without a Turn 1 role="user" row.
        let mut record = Record::new(dir.0.clone(), "s241", None);
        let p1 = format!("{} first task", marker("s241"));
        record.begin(&p1);
        fs::write(
            &assign,
            format!(
                "# Assignment\n- Agent ID: m_0cwr1\n- Role: main\n- Assigned by: user\n\n## [2026-12-28T16:31:21Z] 需求\n{p1}\n"
            ),
        )
        .unwrap();
        append(&traj, &[say("clean answer 1")]);
        record.refresh(0).unwrap();
        assert!(record.armed());
        assert_eq!(record.answer(), Some("clean answer 1"));

        // Follow-up turn (Turn 2+) appends both assignment.md and in-stream role="user" in
        // trajectory.jsonl. Delayed Turn 1 assistant output arriving together with Turn 2's
        // assignment.md must NEVER become Turn 2's answer.
        let marks = record.marks();
        let main_path = record.main_trajectory().map(Path::to_path_buf);
        let p2 = "[Hub Turn: turn_id=t2] second task";
        record.begin(p2);
        let mut f = File::options().append(true).open(&assign).unwrap();
        writeln!(f, "\n## [2026-12-28T16:32:00Z] 需求\n{p2}").unwrap();
        append(&traj, &[say("late previous answer")]);
        record.refresh(0).unwrap();
        assert!(!record.armed());
        assert_eq!(record.answer(), None);

        // Once the in-stream user row arrives, Turn 2 arms and captures its real answer.
        append(&traj, &[user(p2), say("clean answer 2")]);
        record.refresh(0).unwrap();
        assert!(record.armed());
        assert_eq!(record.answer(), Some("clean answer 2"));

        // Reopen from pre-turn marks + main identity recovers Turn 2 cleanly without leaking Turn 1.
        let mut reopened = Record::reopen(
            dir.0.clone(),
            "s241",
            Some("c241"),
            &marks,
            main_path.as_deref(),
        );
        reopened.begin(p2);
        reopened.refresh(0).unwrap();
        assert!(reopened.armed());
        assert_eq!(reopened.answer(), Some("clean answer 2"));

        // A later section from another prompt disarms our turn.
        writeln!(f, "\n## [2026-12-28T16:33:00Z] 需求\nforeign prompt").unwrap();
        append(&traj, &[say("foreign answer")]);
        record.refresh(0).unwrap();
        assert!(!record.armed());
        assert_eq!(record.answer(), None);
    }

    #[test]
    fn assignment_boundaries_child_agents_split_headers_and_equal_length_truncate() {
        // 1. Child assignment arriving FIRST (even with a matching role="user" row in its
        //    trajectory, or a `- Role: main` file missing `- Assigned by: user`) cannot hijack main.
        let dir = Scratch::new();
        let p1 = format!("{} verbatim task", marker("s_b3"));
        let child_sys = system(&dir.0, "cb3", "a_child_first");
        let missing_assigner = system(&dir.0, "cb3", "a_missing_assigner");
        let main_sys = system(&dir.0, "cb3", "m_main_later");
        let mut record = Record::new(dir.0.clone(), "s_b3", Some("cb3"));
        record.begin(&p1);
        fs::write(
            child_sys.join("assignment.md"),
            format!(
                "# Assignment\n- Agent ID: a_child_first\n- Role: subagent\n- Assigned by: m_main_later\n\n## [2026-12-28T16:40:00Z] 需求\n{p1}\n"
            ),
        )
        .unwrap();
        append(
            &child_sys.join("trajectory.jsonl"),
            &[user(&p1), say("child answer")],
        );
        fs::write(
            missing_assigner.join("assignment.md"),
            format!(
                "# Assignment\n- Agent ID: a_missing_assigner\n- Role: main\n\n## [2026-12-28T16:40:00Z] 需求\n{p1}\n"
            ),
        )
        .unwrap();
        append(
            &missing_assigner.join("trajectory.jsonl"),
            &[user(&p1), say("unverified answer")],
        );
        record.refresh(0).unwrap();
        assert!(!record.armed());
        assert_eq!(record.answer(), None);
        assert_eq!(record.main_trajectory(), None);

        // Same Call.id reused simultaneously in main and subagent trajectories never collides.
        let dir_id = Scratch::new();
        let main_t = system(&dir_id.0, "cid", "m_main").join("trajectory.jsonl");
        let sub_t = system(&dir_id.0, "cid", "s_sub").join("trajectory.jsonl");
        let mut rec_id = Record::new(dir_id.0.clone(), "sid", Some("cid"));
        rec_id.begin("[t1] id check");
        append(&main_t, &[user("[t1] id check"), run("dup", "echo main")]);
        append(&sub_t, &[run("dup", "echo sub")]);
        rec_id.refresh(0).unwrap();
        let main_open: Vec<_> = rec_id.subject_open_calls().collect();
        assert_eq!(main_open.len(), 1);
        assert_eq!(main_open[0].0, main_t.as_path());
        assert_eq!(main_open[0].1.command, "echo main");
        let main_serial = main_open[0].1.serial;
        append(
            &sub_t,
            &[json!({"role":"tool","tool_call_id":"dup","content":"sub done"})],
        );
        rec_id.refresh(0).unwrap();
        assert_eq!(rec_id.result_for(Some(&main_t), main_serial), None);
        append(
            &main_t,
            &[json!({"role":"tool","tool_call_id":"dup","content":"main done"})],
        );
        rec_id.refresh(0).unwrap();
        assert_eq!(
            rec_id
                .result_for(Some(&main_t), main_serial)
                .map(|r| r.content.as_str()),
            Some("main done")
        );

        // Once the verified main assignment arrives, main binds and arms cleanly.
        fs::write(
            main_sys.join("assignment.md"),
            format!(
                "# Assignment\n- Agent ID: m_main_later\n- Role: main\n- Assigned by: user\n\n## [2026-12-28T16:40:01Z] 需求\n{p1}\n## [Note] literal markdown heading\nstill part of prompt\n"
            ),
        )
        .unwrap();
        append(&main_sys.join("trajectory.jsonl"), &[say("main answer")]);
        record.refresh(0).unwrap();
        assert!(record.armed());
        assert_eq!(record.answer(), Some("main answer"));
        assert_eq!(
            record.main_trajectory(),
            Some(main_sys.join("trajectory.jsonl").as_path())
        );

        // 2. Literal Markdown `## [Note]` inside the prompt did not split or disarm the section,
        //    whereas a split timestamped header WITHOUT trailing newline immediately disarms!
        let mut f = File::options()
            .append(true)
            .open(main_sys.join("assignment.md"))
            .unwrap();
        write!(f, "## [2026-12-28T16:41:00Z]").unwrap();
        record.refresh(0).unwrap();
        assert!(!record.armed());
        assert_eq!(record.answer(), None);

        // 3. Equal-length copy-truncate before reopening is caught by persisted anchors.
        let dir2 = Scratch::new();
        let sys2 = system(&dir2.0, "ctrunc", "m_trunc");
        let traj2 = sys2.join("trajectory.jsonl");
        let old_row = format!("{}\n{}\n", user("[t1] alpha"), say("previous answer one"));
        fs::write(&traj2, &old_row).unwrap();
        let mut live = Record::new(dir2.0.clone(), "strunc", Some("ctrunc"));
        live.begin("[t1] alpha");
        // Capture pre-Turn-2 marks including anchor.
        let marks = live.marks();
        assert!(!marks[&traj2].anchor.is_empty());

        // Replace file with DIFFERENT content of the EXACT SAME BYTE LENGTH + a trailing
        // assistant row (without Turn 2's user row). Without anchor verification, reopen
        // would skip to `old_row.len()` and misattribute `"spoof"` as Turn 2's answer.
        let fake_prefix = " ".repeat(old_row.len());
        let spoof = format!("{fake_prefix}{}\n", say("spoofed answer"));
        assert!(spoof.len() > old_row.len());
        fs::write(&traj2, &spoof).unwrap();
        let mut reopened = Record::reopen(
            dir2.0.clone(),
            "strunc",
            Some("ctrunc"),
            &marks,
            Some(&traj2),
        );
        reopened.begin("[t2] beta");
        reopened.catch_up().unwrap();
        assert!(!reopened.armed());
        assert_eq!(reopened.answer(), None);

        // Equal-length replacement containing our real Turn 2 at offset 0 is also detected & recovered.
        let turn2_body = format!("{}\n{}\n", user("[t2] beta"), say("real2"));
        let padded_len = old_row.len().max(turn2_body.len());
        let mut real_replacement = turn2_body;
        while real_replacement.len() < padded_len {
            real_replacement.push('\n');
        }
        let marks_same = BTreeMap::from([(
            traj2.clone(),
            Mark {
                at: real_replacement.len() as u64,
                anchor: marks[&traj2].anchor.clone(),
            },
        )]);
        fs::write(&traj2, &real_replacement).unwrap();
        let mut reopened2 = Record::reopen(
            dir2.0.clone(),
            "strunc",
            Some("ctrunc"),
            &marks_same,
            Some(&traj2),
        );
        reopened2.begin("[t2] beta");
        reopened2.catch_up().unwrap();
        assert!(reopened2.armed());
        assert_eq!(reopened2.answer(), Some("real2"));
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

    #[test]
    fn staged_interjection_correlation_handles_all_flush_orders_and_invalidations() {
        let fresh = |cid: &str, sid: &str| {
            let dir = Scratch::new();
            let sys = system(&dir.0, cid, "m_steer");
            let assign = sys.join("assignment.md");
            let traj = sys.join("trajectory.jsonl");
            let p1 = format!("[Hub Session: session_id={sid}] sleep 15");
            let mut record = Record::new(dir.0.clone(), sid, Some(cid));
            record.begin(&p1);
            fs::write(
                &assign,
                format!(
                    "# Assignment\n- Agent ID: m_steer\n- Role: main\n- Assigned by: user\n\n## [2026-12-30T15:50:08Z] 需求\n{p1}\n"
                ),
            )
            .unwrap();
            record.refresh(0).unwrap();
            assert!(record.armed());
            (dir, assign, traj, record)
        };

        // 1. Heading-first, then foreign heading MUST immediately disarm (Defect #3a).
        {
            let (_dir, assign, traj, mut rec) = fresh("c1", "s1");
            let note = "中途补充：\n请在最终回复末尾附上标记 DOUBAO_STEER_88！\n不要遗漏。";
            rec.stage_interjection(note).unwrap();
            append(&traj, &[say("old turn1 answer")]);
            rec.refresh(0).unwrap();
            assert_eq!(rec.answer(), Some("old turn1 answer"));
            let mut f = File::options().append(true).open(&assign).unwrap();
            writeln!(f, "## [2026-12-30T15:50:32Z] 需求\n{note}").unwrap();
            rec.refresh(0).unwrap();
            // Assignment matched ahead of trajectory: armed again, but old Turn 1 answer AND
            // any delayed pre-interjection assistant row X MUST NOT be exposed (B1)!
            assert!(rec.armed());
            assert_eq!(rec.answer(), None);
            append(&traj, &[say("late X before user")]);
            rec.refresh(0).unwrap();
            assert_eq!(rec.answer(), None);
            append(&traj, &[user(note), say("steered A")]);
            rec.refresh(0).unwrap();
            assert!(rec.armed() && rec.answer() == Some("steered A"));
            // Foreign heading with assistant row MUST immediately disarm.
            let mut f = File::options().append(true).open(&assign).unwrap();
            writeln!(f, "## [2026-12-30T15:51:00Z] 需求\nforeign prompt").unwrap();
            append(&traj, &[say("foreign answer")]);
            rec.refresh(0).unwrap();
            assert!(!rec.armed());
            assert_eq!(rec.answer(), None);
        }

        // 2. Two consecutive steers A then B with interleaved trajectory/assignment flushes (Defect #3b).
        {
            let (_dir, assign, traj, mut rec) = fresh("c2", "s2");
            rec.stage_interjection("note A").unwrap();
            rec.stage_interjection("note B").unwrap();
            append(&traj, &[user("note A")]);
            rec.refresh(0).unwrap();
            assert!(rec.armed());
            let mut f = File::options().append(true).open(&assign).unwrap();
            writeln!(f, "## [2026-12-30T15:50:32Z] 需求\nnote A").unwrap();
            rec.refresh(0).unwrap();
            assert!(rec.armed());
            append(&traj, &[user("note B"), say("final B")]);
            rec.refresh(0).unwrap();
            assert!(rec.armed() && rec.answer() == Some("final B"));
            let mut f = File::options().append(true).open(&assign).unwrap();
            writeln!(f, "## [2026-12-30T15:50:40Z] 需求\nnote B").unwrap();
            rec.refresh(0).unwrap();
            assert!(rec.armed());
            assert_eq!(rec.answer(), Some("final B"));
        }

        // 3. Split partial heading + assistant answer arriving during provisional hold (Defect #4).
        {
            let (_dir, assign, traj, mut rec) = fresh("c3", "s3");
            rec.stage_interjection("note split").unwrap();
            append(&traj, &[user("note split"), say("old X")]);
            rec.refresh(0).unwrap();
            assert_eq!(rec.answer(), Some("old X"));
            let mut f = File::options().append(true).open(&assign).unwrap();
            write!(f, "## [2026-12-30T15:50:32Z]").unwrap();
            rec.refresh(0).unwrap();
            assert!(!rec.armed() && rec.answer().is_none());
            // New assistant answer Y arrives while split heading is still open.
            append(&traj, &[say("new Y")]);
            rec.refresh(0).unwrap();
            assert!(!rec.armed() && rec.answer().is_none());
            // Complete heading + matching body -> MUST restore Y and commit provisional feed evidence (B4).
            let mut f = File::options().append(true).open(&assign).unwrap();
            writeln!(f, " 需求\nnote split").unwrap();
            rec.refresh(0).unwrap();
            assert!(rec.armed());
            assert_eq!(rec.answer(), Some("new Y"));
            let feed = rec.evidence.take_feed();
            assert!(
                feed.iter().any(|e| e["kind"] == "assistant" && e["payload"]["text"] == "new Y"),
                "expected provisional assistant Y in feed: {feed:?}"
            );
        }

        // 4. Trajectory or assignment file replacement (`Ok(None)`) invalidates provisional answer,
        //    even if the rewritten assignment has valid metadata + matching section (Defect #2).
        for replace_traj in [true, false] {
            let (_dir, assign, traj, mut rec) = fresh("c4", "s4");
            rec.stage_interjection("note trunc").unwrap();
            append(&traj, &[user("note trunc"), say("ephemeral X")]);
            rec.refresh(0).unwrap();
            assert_eq!(rec.answer(), Some("ephemeral X"));
            let mut f = File::options().append(true).open(&assign).unwrap();
            writeln!(f, "## [2026-12-30T15:50:32Z] 需求").unwrap();
            rec.refresh(0).unwrap();
            assert!(!rec.armed());
            if replace_traj {
                fs::write(&traj, "").unwrap();
                rec.refresh(0).unwrap();
                let mut f = File::options().append(true).open(&assign).unwrap();
                writeln!(f, "note trunc").unwrap();
            } else {
                fs::write(
                    &assign,
                    "# Assignment\n- Agent ID: m_steer\n- Role: main\n- Assigned by: user\n\n## [2026-12-30T15:50:32Z] 需求\nnote trunc\n",
                )
                .unwrap();
            }
            rec.refresh(0).unwrap();
            assert!(!rec.armed());
            assert_eq!(rec.answer(), None);
        }

        // 6. Ambiguous `#` markdown fragment & extended foreign body (B5).
        {
            // B5a: `# Summary` split right after `#` must NOT destroy provisional correlation.
            let (_dir, assign, traj, mut rec) = fresh("c6a", "s6a");
            rec.stage_interjection("# Summary").unwrap();
            append(&traj, &[user("# Summary"), say("md answer")]);
            rec.refresh(0).unwrap();
            let mut f = File::options().append(true).open(&assign).unwrap();
            write!(f, "## [2026-12-30T15:50:32Z] 需求\n#").unwrap();
            rec.refresh(0).unwrap();
            assert!(!rec.armed());
            let mut f = File::options().append(true).open(&assign).unwrap();
            writeln!(f, " Summary").unwrap();
            rec.refresh(0).unwrap();
            assert!(rec.armed());
            assert_eq!(rec.answer(), Some("md answer"));

            // B5b: foreign body `note A\nadditional instructions` in one refresh AND across two refreshes.
            for split_body in [false, true] {
                let (_dir, assign, traj, mut rec) = fresh("c6b", "s6b");
                rec.stage_interjection("note A").unwrap();
                append(&traj, &[user("note A"), say("ans")]);
                rec.refresh(0).unwrap();
                let mut f = File::options().append(true).open(&assign).unwrap();
                if split_body {
                    writeln!(f, "## [2026-12-30T15:50:32Z] 需求\nnote A").unwrap();
                    rec.refresh(0).unwrap();
                    let mut f2 = File::options().append(true).open(&assign).unwrap();
                    writeln!(f2, "additional instructions").unwrap();
                } else {
                    writeln!(f, "## [2026-12-30T15:50:32Z] 需求\nnote A\nadditional instructions").unwrap();
                }
                rec.refresh(0).unwrap();
                assert!(!rec.armed(), "split_body={split_body}");
                assert_eq!(rec.answer(), None, "split_body={split_body}");
            }
        }

        // 5. Multi-paragraph bodies with blank lines & CRLF match exact body and reject collapsed text (Defect #5).
        {
            let (_dir, assign, traj, mut rec) = fresh("c5", "s5");
            let para = "first paragraph\n\nsecond paragraph";
            rec.stage_interjection(para).unwrap();
            append(&traj, &[user(para), say("para answer")]);
            rec.refresh(0).unwrap();
            let mut f = File::options().append(true).open(&assign).unwrap();
            write!(f, "## [2026-12-30T15:50:32Z] 需求\r\nfirst paragraph\r\n\r\nsecond paragraph\r\n").unwrap();
            rec.refresh(0).unwrap();
            assert!(rec.armed());
            assert_eq!(rec.answer(), Some("para answer"));

            let (_dir2, assign2, traj2, mut rec2) = fresh("c5b", "s5b");
            rec2.stage_interjection(para).unwrap();
            append(&traj2, &[user(para), say("para answer")]);
            rec2.refresh(0).unwrap();
            let mut f2 = File::options().append(true).open(&assign2).unwrap();
            writeln!(f2, "## [2026-12-30T15:50:32Z] 需求\nfirst paragraph\nsecond paragraph").unwrap();
            rec2.refresh(0).unwrap();
            assert!(!rec2.armed());
            assert_eq!(rec2.answer(), None);
        }
    }
}

#[cfg(test)]
#[path = "../../insights/checks/doubao.rs"]
mod insights_native;
