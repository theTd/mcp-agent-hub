//! OMP adapter. This module owns neither approval decisions nor database state.
use crate::{
    contract::{digest, Binding},
    engines::{environment, strings, Adapter, Features},
};
use conpty_session::{job_tree, JobPolicy, SessionFlags, SpawnRequest};
use serde_json::{json, Value};
use std::{
    collections::{HashMap, HashSet, VecDeque},
    env, fs,
    io::{self, Read, Seek, SeekFrom},
    path::{Path, PathBuf},
    time::{Duration, Instant},
};

pub const FEATURES: Features = Features {
    follow_up: true,
    resume: true,
    interrupt: true,
    interactive: false,
    reserved: &[
        "--add-dir",
        "--config",
        "--extension",
        "--model",
        "-c",
        "-e",
        "-m",
        "-r",
    ],
};
pub fn create() -> Box<dyn Adapter> {
    Box::new(Omp::default())
}

/// The isolated acceptance run: no network, no discovery, one tool.
pub const FIXTURE: [&str; 13] = [
    "--offline",
    "--no-title",
    "--no-judge",
    "--no-spotlight",
    "--no-lsp",
    "--no-skills",
    "--no-rules",
    "--no-context-files",
    "--no-extensions",
    "--no-prewalk",
    "--no-pty",
    "--tools=bash",
    "--thinking=off",
];
/// OMP ignores approval keys for the first 500 ms of a box.
const FOCUS: Duration = Duration::from_millis(650);
/// The composer must hold the pasted text this long before Enter submits it.
const SETTLED: Duration = Duration::from_millis(200);
const TYPING: Duration = Duration::from_secs(20);

fn invalid() -> io::Error {
    io::ErrorKind::InvalidData.into()
}
fn text<'a>(v: &'a Value, name: &str) -> io::Result<&'a str> {
    v[name].as_str().ok_or_else(invalid)
}

#[derive(Default)]
struct Tail {
    offset: u64,
    partial: Vec<u8>,
}
impl Tail {
    // A split UTF-8 row is invisible until its newline is committed.
    fn read(&mut self, path: &Path) -> io::Result<Vec<Value>> {
        let mut file = match fs::File::open(path) {
            Err(e) if e.kind() == io::ErrorKind::NotFound && self.offset == 0 => return Ok(vec![]),
            Err(e) if e.kind() == io::ErrorKind::NotFound => {
                return Err(io::ErrorKind::InvalidData.into())
            }
            other => other?,
        };
        if file.metadata()?.len() < self.offset {
            return Err(io::ErrorKind::InvalidData.into());
        }
        file.seek(SeekFrom::Start(self.offset))?;
        const LIMIT: u64 = 64 * 1024 * 1024;
        let before = self.partial.len();
        let read = file
            .take(LIMIT + 1)
            .read_to_end(&mut self.partial)
            .inspect_err(|_| self.partial.truncate(before))?;
        if self.partial.len() as u64 > LIMIT {
            return Err(io::ErrorKind::InvalidData.into());
        }
        self.offset += read as u64;
        let Some(end) = self.partial.iter().rposition(|&c| c == b'\n') else {
            return Ok(vec![]);
        };
        let rows = self.partial[..=end]
            .split(|&c| c == b'\n')
            .filter(|line| !line.iter().all(u8::is_ascii_whitespace))
            .map(serde_json::from_slice)
            .collect::<serde_json::Result<_>>()
            .map_err(|_| io::ErrorKind::InvalidData)?;
        self.partial.drain(..=end);
        Ok(rows)
    }
}

/// A follow-up on its way through the composer.
#[derive(PartialEq)]
enum Stage {
    Empty,
    Pasted,
    Entered,
}
struct Typing {
    text: String,
    since: Instant,
    shown: Option<Instant>,
    stage: Stage,
}
impl Typing {
    fn paste(&self) -> String {
        format!("\x1b[200~{}\x1b[201~", self.text.replace('\n', "\r"))
    }
    fn refused(&mut self, input: &str) -> io::Result<()> {
        self.stage = match self.stage {
            Stage::Entered if input == "\r" => Stage::Pasted,
            Stage::Pasted if input == self.paste() => Stage::Empty,
            _ => return Err(io::ErrorKind::InvalidInput.into()),
        };
        self.shown = None;
        Ok(())
    }
}

fn lines(text: &str) -> String {
    text.replace("\r\n", "\n").replace('\r', "\n")
}

#[derive(Clone, Copy)]
enum Proposal {
    Typing,
    Interrupt,
    Answer(&'static str),
}

#[derive(Default)]
pub struct Omp {
    idle: bool,
    interjections: crate::engines::Interjections,
    evidence: crate::insights::Evidence,
    binding: Binding,
    root: PathBuf,
    sessions: PathBuf,
    transcript: Option<PathBuf>,
    native: Tail,
    events: Tail,
    native_id: Option<String>,
    logger: Option<u64>,
    root_pid: u32,
    // Recovery uses only the identity recorded while this instance was live.
    recovered_logger: Option<u64>,
    pending: VecDeque<Value>,
    /// Complete calls of the current turn: the tool and its arguments.
    calls: HashMap<String, (String, Value)>,
    resolved: HashMap<String, bool>,
    results: HashSet<String>,
    outcome: Option<Result<String, &'static str>>,
    /// What the model's provider said about a failure.
    failure: Value,
    focus: Option<(String, Instant)>,
    /// The call last offered as a request, and the digest it had.
    asked: Option<(String, String)>,
    /// Reason for the same call only. Never type it into a permission box.
    denial: Option<(String, String)>,
    typing: Option<Typing>,
    /// Digest of the exact user row required at the start of the turn.
    expected: Option<String>,
    conflict: bool,
    interrupted: bool,
    proposed: Option<Proposal>,
    /// An interrupt that came before the message was submitted. Esc would only
    /// reach the composer, and the turn would run after all.
    early: bool,
    invalid: bool,
}
impl Omp {
    pub(crate) fn bind(&mut self, runs: &Path, b: &Binding, native_instance: Option<&str>) {
        self.binding = b.clone();
        self.root = runs.join(&b.session_instance);
        self.sessions = native_instance
            .map_or(self.root.clone(), |first| runs.join(first))
            .join("sessions");
    }
    fn locate(&mut self) -> io::Result<()> {
        if self.transcript.is_some() {
            return Ok(());
        }
        for entry in fs::read_dir(&self.sessions)? {
            let entry = entry?;
            if entry.file_type()?.is_file()
                && entry.path().extension().is_some_and(|s| s == "jsonl")
            {
                if self.transcript.is_some() {
                    return Err(invalid());
                }
                self.transcript = Some(entry.path());
            }
        }
        Ok(())
    }
    /// Continue after the rows of earlier turns, in the one conversation that was named.
    fn skip_to(&mut self, native: &str, offset: Option<u64>) -> io::Result<()> {
        self.locate()?;
        let path = self.transcript.as_ref().ok_or(io::ErrorKind::NotFound)?;
        // The header may follow a row that OMP keeps for the title.
        let mut header = Value::Null;
        for line in io::BufRead::lines(io::BufReader::new(fs::File::open(path)?)).take(2) {
            header = serde_json::from_str(&line?).map_err(|_| invalid())?;
            if header["type"] == "session" {
                break;
            }
        }
        let end = fs::metadata(path)?.len();
        let offset = offset.unwrap_or(end);
        if header["type"] != "session" || header["id"] != native || offset > end {
            return Err(invalid());
        }
        let mut last = [0];
        let mut file = fs::File::open(path)?;
        file.seek(SeekFrom::Start(offset.checked_sub(1).ok_or_else(invalid)?))?;
        file.read_exact(&mut last)?;
        if last != [b'\n'] {
            return Err(invalid());
        }
        self.native.offset = offset;
        self.native_id = Some(native.into());
        Ok(())
    }
    /// Recovery may only match user rows after the positional task or Enter.
    /// In particular a draft cannot authorize a late copy of an identical row.
    fn checkpoint(&self, armed: bool) -> io::Result<()> {
        fs::write(
            self.root.join("turn.json"),
            json!({"turn_id":self.binding.turn_id,"native":self.native.offset,"events":self.events.offset,
                "expected":self.expected.as_ref().filter(|_| armed)})
            .to_string(),
        )
    }
    fn begin(&mut self, b: &Binding, input: &str) {
        self.evidence = Default::default();
        self.interjections = Default::default();
        self.binding = b.clone();
        self.calls.clear();
        self.resolved.clear();
        self.results.clear();
        self.outcome = None;
        self.failure = Value::Null;
        self.asked = None;
        self.denial = None;
        self.focus = None;
        self.interrupted = false;
        self.proposed = None;
        self.early = false;
        self.expected = Some(digest(&lines(input)));
    }
    fn owns_logger(&self, pid: u64) -> bool {
        let Ok(child) = u32::try_from(pid) else {
            return false;
        };
        if self.root_pid == 0 || child == 0 {
            return false;
        }
        if let Some(proven) = self.recovered_logger {
            return proven == pid;
        }
        // The Windows OMP launcher hosts the approval extension in a direct
        // omp.exe child. Do not accept a shell or an arbitrary descendant.
        child == self.root_pid
            || (job_tree::children_of(self.root_pid).contains(&child)
                && job_tree::process_name(child).is_some_and(|n| n.eq_ignore_ascii_case("omp.exe"))
                && matches!((job_tree::process_creation_time(self.root_pid),job_tree::process_creation_time(child)),(Some(parent),Some(child)) if parent<=child))
    }
    fn refresh(&mut self) -> io::Result<()> {
        // A bad row cannot become valid just because a subsequent read starts
        // at a later offset. Never continue past a broken evidence chain.
        if self.invalid {
            return Err(invalid());
        }
        let result = self.read_logs();
        if let Err(e) = &result {
            self.invalid = e.kind() == io::ErrorKind::InvalidData;
        }
        result
    }
    fn read_logs(&mut self) -> io::Result<()> {
        self.locate()?;
        if let Some(path) = &self.transcript {
            for row in self.native.read(path)? {
                self.record(row)?;
            }
        }
        for row in self.events.read(&self.root.join("approval.jsonl"))? {
            let pid = row["pid"].as_u64().ok_or_else(invalid)?;
            if row["event"] == "extension_loaded" && self.logger.is_none() {
                if !self.owns_logger(pid) {
                    return Err(invalid());
                }
                self.logger = Some(pid);
                continue;
            }
            if Some(pid) != self.logger || !row["tool_name"].is_string() {
                return Err(invalid());
            }
            self.pending.push_back(row);
        }
        let Some(native) = &self.native_id else {
            return Ok(());
        };
        while let Some(row) = self.pending.front() {
            let call = text(row, "call_id")?.to_string();
            if row["omp_session_id"] != *native
                || row["event"] != "tool_approval_requested"
                || row["approval_mode"] != "write"
                || self.resolved.contains_key(&call)
            {
                return Err(invalid());
            }
            // The extension can be ahead of the transcript. Wait for the
            // matching call before accepting its resolution, also on recovery.
            let Some((name, _)) = self.calls.get(&call) else {
                break;
            };
            if row["tool_name"] != *name {
                return Err(invalid());
            }
            let Some(i) = self.pending.iter().position(|r| {
                r["event"] == "tool_approval_resolved"
                    && r["call_id"] == call
                    && r["omp_session_id"] == *native
            }) else {
                break;
            };
            let resolved = self.pending.remove(i).unwrap();
            if resolved["tool_name"] != *name {
                return Err(invalid());
            }
            self.resolved
                .insert(call, resolved["approved"].as_bool().ok_or_else(invalid)?);
            self.pending.pop_front();
            self.focus = None;
        }
        Ok(())
    }
    fn record(&mut self, row: Value) -> io::Result<()> {
        if row["type"] == "session" {
            if self.native_id.is_some() {
                return Err(invalid());
            }
            self.native_id = Some(text(&row, "id")?.into());
        }
        if row["type"] == "compaction"
            && self.native_id.is_some()
            && self.expected.is_none()
            && !self.conflict
        {
            self.evidence.observe("omp", &row);
        }
        if row["type"] != "message" {
            return Ok(());
        }
        if self.native_id.is_none() {
            return Err(invalid());
        }
        let msg = &row["message"];
        match msg["role"].as_str() {
            Some("user") => {
                let input = match msg["content"].as_array().map(Vec::as_slice) {
                    Some([part]) if part["type"] == "text" => part["text"].as_str(),
                    _ => msg["content"].as_str(),
                };
                if self.expected.is_none()
                    && !self.conflict
                    && input.is_some_and(|text| self.interjections.accept(text))
                {
                    self.evidence.observe("omp", &row);
                    return Ok(());
                }
                if self
                    .typing
                    .as_ref()
                    .is_some_and(|t| t.stage != Stage::Entered)
                    || self.expected.is_none()
                    || input.map(|s| digest(&lines(s))) != self.expected
                {
                    if self.expected.is_none() && !self.conflict {
                        self.evidence.observe_direct_user("omp", &row);
                    }
                    self.conflict = true;
                    return Ok(());
                }
                self.expected = None;
                self.typing = None;
            }
            // Late rows of the previous turn prove nothing about this one.
            _ if self.expected.is_some() || self.conflict => {}
            Some("toolResult") => {
                if let Some(call) = msg["toolCallId"].as_str() {
                    if self
                        .calls
                        .get(call)
                        .is_some_and(|(tool, _)| msg["toolName"] == *tool)
                    {
                        self.results.insert(call.into());
                    }
                }
            }
            Some("assistant") => {
                let mut said = Vec::new();
                let mut tool = false;
                for part in msg["content"].as_array().into_iter().flatten() {
                    match part["type"].as_str() {
                        Some("toolCall" | "tool_use") => {
                            tool = true;
                            self.outcome = None;
                            let call = text(part, "id")?;
                            let known = (text(part, "name")?.into(), part["arguments"].clone());
                            if call.is_empty() || self.calls.insert(call.into(), known).is_some() {
                                return Err(invalid());
                            }
                        }
                        Some("text") => said.extend(part["text"].as_str()),
                        _ => {}
                    }
                }
                if !tool {
                    match msg["stopReason"].as_str() {
                        Some("stop" | "end_turn" | "stop_sequence")
                            if !said.join("").trim().is_empty() =>
                        {
                            self.outcome = Some(Ok(said.join("\n")))
                        }
                        Some("error" | "aborted") => {
                            self.outcome = Some(Err(if self.interrupted {
                                "interrupted"
                            } else {
                                "engine_error"
                            }));
                            self.failure = json!({"message":msg["errorMessage"]});
                        }
                        _ => {}
                    }
                }
            }
            _ => {}
        }
        if self.expected.is_none() && !self.conflict {
            self.evidence.observe("omp", &row);
        }
        Ok(())
    }
    fn finished(&self) -> bool {
        self.logger.is_some()
            && self.native_id.is_some()
            && self.outcome.is_some()
            && self.expected.is_none()
            && !self.conflict
            && self.native.partial.is_empty()
            && self.events.partial.is_empty()
            && self.pending.is_empty()
            // An aborted turn leaves calls without a result.
            && (self.interrupted
                || self
                    .calls
                    .keys()
                    .chain(self.resolved.keys())
                    .all(|k| self.results.contains(k)))
    }
    // A native request and complete assistant tool call must agree with
    // the visible box. Neither echoed user text nor a screen alone can ask.
    fn prompt(&mut self, screen: &str) -> Option<Value> {
        let Some(req) = self.match_box(screen) else {
            self.focus = None;
            return None;
        };
        let key = req["option_digest"].as_str().unwrap();
        if self.focus.as_ref().is_none_or(|(known, _)| known != key) {
            self.focus = Some((key.into(), Instant::now()));
        }
        Some(req)
    }
    fn guard(&self) -> Duration {
        self.focus
            .as_ref()
            .map_or(Duration::ZERO, |(_, at)| FOCUS.saturating_sub(at.elapsed()))
    }
    fn remember_denial(&mut self, request: &Value) {
        self.denial = None;
        let claim = &request["claim"];
        if claim["decision"] == "deny" {
            if let (Some(call), Some(reason)) = (
                request["call_id"].as_str(),
                claim["deny_reason"]
                    .as_str()
                    .filter(|s| !s.trim().is_empty()),
            ) {
                self.denial = Some((call.into(), reason.into()));
            }
        }
    }
    /// The next step of a follow-up, once the composer shows a stable text.
    fn typed(&mut self, screen: &str) -> Option<Value> {
        self.proposed = None;
        let typing = self.typing.as_mut()?;
        if typing.since.elapsed() > TYPING {
            return Some(
                json!({"draft":true,"error":if typing.stage == Stage::Entered {"follow_up_unconfirmed"} else {"follow_up_not_accepted"}}),
            );
        }
        // A partial native row may already be a different turn or a modal.
        let wanted = match typing.stage {
            Stage::Empty => "",
            Stage::Pasted => &typing.text,
            Stage::Entered => return None,
        };
        if !self.pending.is_empty()
            || !self.events.partial.is_empty()
            || !self.native.partial.is_empty()
            || composer(screen).as_deref() != Some(wanted)
        {
            typing.shown = None;
            return None;
        }
        if typing.shown.get_or_insert_with(Instant::now).elapsed() < SETTLED {
            return None;
        }
        typing.shown = None;
        if typing.stage == Stage::Empty {
            typing.stage = Stage::Pasted;
            self.proposed = Some(Proposal::Typing);
            Some(json!({"input":typing.paste()}))
        } else {
            typing.stage = Stage::Entered;
            if self.checkpoint(true).is_err() {
                return Some(json!({"draft":true,"error":"follow_up_not_accepted"}));
            }
            self.proposed = Some(Proposal::Typing);
            Some(json!({"input":"\r"}))
        }
    }
    /// What the call will do, complete from the transcript.
    fn command(&self, call: &str) -> String {
        match self.calls.get(call) {
            Some((tool, args)) if tool == "bash" => {
                args["command"].as_str().unwrap_or_default().into()
            }
            Some((_, args)) => args.to_string(),
            None => String::new(),
        }
    }
    fn match_box(&self, screen: &str) -> Option<Value> {
        let row = self.pending.front()?;
        let native_session = self.native_id.clone()?;
        let native_pid = self.logger?;
        let call = row["call_id"].as_str()?;
        let (tool, args) = self.calls.get(call)?;
        let title = format!("Allow tool: {tool}");
        let rows = screen.lines().map(str::trim).collect::<Vec<_>>();
        let start = rows
            .iter()
            .rposition(|line| line.contains("Allow tool: "))?;
        let header = rows[start];
        if row["tool_name"].as_str().is_some_and(|name| name != tool)
            || !header.starts_with(['╭', '┌'])
            || !header.ends_with(['╮', '┐'])
            || header.trim_matches(['╭', '┌', '╮', '┐', '─', ' ']) != title
        {
            return None;
        }
        let bash = tool == "bash";
        let mut parts = Vec::new();
        let mut reason = None;
        let mut options = Vec::new();
        let mut focus = None;
        let mut closed = false;
        for line in &rows[start + 1..] {
            if line.starts_with(['├', '╰', '└']) && line.ends_with(['┤', '╯', '┘']) {
                closed = true;
                break;
            }
            let inner = line.strip_prefix('│')?.strip_suffix('│')?.trim();
            let label = inner.trim_start_matches(['❯', '>', '›']).trim();
            if label == "Approve"
                || label.starts_with("Approve ")
                || label.starts_with("Deny")
                || label.starts_with("Always Approve")
            {
                if label != inner && focus.replace(options.len()).is_some() {
                    return None;
                }
                options.push(label);
            } else if inner.starts_with("Reason:")
                && parts.is_empty()
                && options.is_empty()
                && reason.is_none()
            {
                reason = Some(inner);
            } else if let Some(arg) = inner.strip_prefix("Command:").filter(|_| bash) {
                if !parts.is_empty() || !options.is_empty() {
                    return None;
                }
                parts.push(arg.trim());
            } else if !inner.is_empty() {
                if !options.is_empty() || bash && parts.is_empty() {
                    return None;
                }
                parts.push(inner);
            }
        }
        let focus = focus?;
        if !closed
            || bash && parts.is_empty()
            || !options.contains(&"Approve")
            || !options.iter().any(|s| s.starts_with("Deny"))
        {
            return None;
        }
        let command = self.command(call);
        let incomplete = if bash {
            hides(&command, &parts)?
        } else {
            !shows(args, &parts)
        };
        let option_digest = digest(&json!([
            self.binding,
            native_session,
            native_pid,
            call,
            command,
            reason,
            parts,
            options,
            focus
        ]));
        Some(
            json!({"call_id":call,"native_session":native_session,"native_pid":native_pid,
            "command":command,"tool":tool,"option_digest":option_digest,"incomplete_command":incomplete,
            "options":if incomplete {json!(["deny"])} else {json!(["approve","deny"])},
            "details":{"reason":row["reason"],"arguments":args}}),
        )
    }
}

/// Whether the box omits a part of the command. `None` if it shows another one.
/// Accept wrapping only at actual visual line boundaries. Never normalize
/// quoted whitespace inside a command or approve an ellipsis.
fn hides(cmd: &str, parts: &[&str]) -> Option<bool> {
    let words = |text: &str| text.split_whitespace().collect::<Vec<_>>().join(" ");
    let multiline = cmd.chars().any(char::is_control);
    let whole = if multiline {
        words(cmd)
    } else {
        cmd.trim().into()
    };
    let mut rest = whole.as_str();
    let mut incomplete = rest.is_empty() || multiline;
    for part in parts {
        let part = if multiline {
            words(part)
        } else {
            part.to_string()
        };
        let shown = part.strip_suffix('…').unwrap_or(&part);
        incomplete |= shown != part;
        if !cmd.trim().is_empty() {
            rest = rest.trim_start().strip_prefix(shown)?;
        }
    }
    if !rest.is_empty() && !incomplete {
        return None;
    }
    Some(incomplete)
}
/// Whether every argument of another tool is visible in full.
fn shows(args: &Value, parts: &[&str]) -> bool {
    let bare = |text: &str| text.split_whitespace().collect::<String>();
    let body = bare(&parts.join(""));
    fn all(v: &Value, seen: &dyn Fn(&str) -> bool) -> bool {
        match v {
            Value::Object(fields) => fields.values().all(|v| all(v, seen)),
            Value::Array(items) => items.iter().all(|v| all(v, seen)),
            Value::String(text) => seen(text),
            other => seen(&other.to_string()),
        }
    }
    let seen = |text: &str| !text.contains(char::is_control) && body.contains(&bare(text));
    args.as_object().is_some_and(|fields| !fields.is_empty())
        && !body.contains('…')
        && all(args, &seen)
}

/// The input line: a `❯` row framed by rules, which a menu cursor has not, or
/// the open `╰─` row under the status line. A box closes the same row with `╯`.
fn composer(screen: &str) -> Option<String> {
    let rows = screen
        .trim_end_matches(['\n', '\r'])
        .lines()
        .collect::<Vec<_>>();
    // The composer can remain visible below an approval dialog.
    if rows
        .iter()
        .any(|line| line.trim_start().starts_with(['╭', '┌']) && line.contains("Allow tool:"))
    {
        return None;
    }
    let rule = |row: &str| row.chars().count() >= 20 && row.chars().all(|c| c == '─');
    // OMP v19.8+ may embed a generated turn title inside the composer's top horizontal rule
    // (e.g. `───...─── ⏱ SLEEP: ... ─`). Restrict titled matching to the upper border only;
    // the lower border stays a plain `─` rule so a partial frame above a draft can never
    // mistake the titled upper border for the lower border.
    let top_rule = |row: &str| {
        let trimmed = row.trim_end();
        rule(trimmed)
            || (trimmed.chars().count() >= 20
                && trimmed.starts_with("───")
                && trimmed.ends_with(" ─")
                && !trimmed.contains(['╭', '╮', '╰', '╯', '┌', '┐', '└', '┘', '│'])
                && trimmed.chars().filter(|&c| c == '─').count() >= 10)
    };
    let (body, prefix, indent) = if let Some(i) = rows
        .iter()
        .rposition(|s| s.starts_with("╰─") && !s.ends_with('╯'))
    {
        let status = rows.get(i.checked_sub(1)?)?.trim_start();
        if !status.starts_with("π ") || !status.contains("▶─") {
            return None;
        }
        (&rows[i..], "╰─", "   ")
    } else {
        let bottom = rows.iter().rposition(|row| rule(row))?;
        let top = rows[..bottom].iter().rposition(|row| top_rule(row))?;
        let footer = &rows[bottom + 1..];
        let titled = !rule(rows[top].trim_end());
        if !(1..=2).contains(&footer.len())
            || footer.iter().any(|line| line.trim_start().starts_with('❯'))
            || (titled && !footer[0].trim_start().starts_with("π "))
        {
            return None;
        }
        (&rows[top + 1..bottom], "❯", "  ")
    };
    let first = body.first()?.strip_prefix(prefix)?;
    let mut input = if first.is_empty() {
        String::new()
    } else {
        first.strip_prefix(' ')?.to_owned()
    };
    for row in &body[1..] {
        input.push('\n');
        if !row.is_empty() {
            input.push_str(row.strip_prefix(indent)?);
        }
    }
    (!input.contains(['…', '╯']) && !input.contains("📄 #") && !input.contains("📄#"))
        .then_some(input)
}

// One per-instance overlay, including on resume. Numeric values only.
fn overlay(spawn: &Value) -> io::Result<String> {
    let mut config = if spawn["approval_mode"] == "bypass" {
        String::new()
    } else {
        include_str!("../../../engine_policies/omp-approval.yml").to_owned()
    };
    // Composer predictions and spelling suffixes are independent. Both look
    // like draft text on a plain screen. Keep the exact paste unchanged.
    config.push_str("\ncomposer:\n  predictions: false\n");
    config.push_str("spelling:\n  autocomplete: \"off\"\n  autocorrect: false\n");
    let spec = &spawn["compaction_threshold"];
    if !spec.is_null() {
        if spec.as_object().is_none_or(|fields| fields.len() != 2) {
            return Err(invalid());
        }
        let n = spec["value"].as_u64().ok_or_else(invalid)?;
        let (percent, tokens) = match spec["unit"].as_str() {
            Some("percent") if (1..=99).contains(&n) => (n as i64, -1),
            Some("tokens") if (1000..=u32::MAX as u64).contains(&n) => (-1, n as i64),
            _ => return Err(invalid()),
        };
        config.push_str(&format!("compaction:\n  enabled: true\n  thresholdPercent: {percent}\n  thresholdTokens: {tokens}\n  modelThresholdsEnabled: false\n"));
    }
    Ok(config)
}

impl Adapter for Omp {
    fn launch(
        &mut self,
        profile: &Value,
        spawn: &Value,
        runs: &Path,
        b: &Binding,
    ) -> io::Result<SpawnRequest> {
        self.bind(runs, b, spawn["native_instance"].as_str());
        fs::create_dir(&self.root)?;
        let resumed = spawn["native_session"].as_str();
        if let Some(native) = resumed {
            self.skip_to(native, None)?;
        } else {
            fs::create_dir(&self.sessions)?;
        }
        let policy = self.root.join("omp-approval.yml");
        let extension = self.root.join("omp_approval_event_log.ts");
        let mut argv = vec![text(profile, "executable")?.to_owned()];
        let level = spawn["thinking_level"].as_str();
        argv.extend(
            strings(&profile["args"])
                .filter(|arg| level.is_none() || !arg.starts_with("--thinking"))
                .map(String::from),
        );
        argv.extend(level.map(|level| format!("--thinking={level}")));
        argv.extend(
            spawn["model"]
                .as_str()
                .map(|model| format!("--model={model}")),
        );
        if let Some(roots) = spawn.get("extra_roots") {
            let roots = roots
                .as_array()
                .filter(|r| r.len() <= 8)
                .ok_or_else(invalid)?;
            for root in roots {
                let root = root
                    .as_str()
                    .filter(|s| Path::new(s).is_absolute())
                    .ok_or_else(invalid)?;
                argv.push(format!("--add-dir={root}"));
            }
        }
        fs::write(&policy, overlay(spawn)?)?;
        argv.push(
            if spawn["approval_mode"] == "bypass" {
                "--auto-approve"
            } else {
                "--approval-mode=write"
            }
            .into(),
        );
        argv.push(format!("--config={}", policy.display()));
        // Its first row also proves which process writes the evidence.
        fs::write(
            &extension,
            include_bytes!("../../../engine_policies/omp_approval_event_log.ts"),
        )?;
        argv.push(format!("--extension={}", extension.display()));
        argv.push(format!("--session-dir={}", self.sessions.display()));
        if resumed.is_some() {
            let file = self.transcript.as_ref().ok_or(io::ErrorKind::NotFound)?;
            argv.push(format!("--resume={}", file.display()));
        }
        let note = if spawn["leaf_worker"] == true {
            "You are a leaf worker. Do this task yourself. Do not delegate.\n"
        } else {
            ""
        };
        let input = format!(
            "[Hub Session: session_id={}]\n{note}{}",
            b.session_id,
            text(spawn, "task")?
        );
        self.begin(b, &input);
        self.checkpoint(true)?;
        self.idle = spawn["task"] == "";
        if !self.idle {
            argv.push(input);
        }
        let cwd = Path::new(text(spawn, "cwd")?);
        let mut vars = environment(profile, &self.root)?;
        let home = PathBuf::from(&vars["HOME"]);
        for (name, path) in [
            ("PI_CODING_AGENT_DIR", home.join(".omp/agent")),
            ("BUN_INSTALL_CACHE_DIR", home.join("cache")),
            ("OMP_DAEMON_DIR", self.root.join("daemon")),
            ("HUB_OMP_APPROVAL_LOG", self.root.join("approval.jsonl")),
            (
                "GIT_CEILING_DIRECTORIES",
                cwd.parent().unwrap_or(cwd).into(),
            ),
        ] {
            vars.insert(name.into(), path.display().to_string());
        }
        if let Some(dir) = env::var_os("ProgramFiles") {
            let git = Path::new(&dir).join("Git");
            vars.insert("GIT_INSTALL_ROOT".into(), git.display().to_string());
        }
        for (name, value) in [
            ("GIT_CONFIG_NOSYSTEM", "1"),
            ("DO_NOT_TRACK", "1"),
            ("PI_BASH_NO_LOGIN", "1"),
            ("PI_NO_INTENT", "1"),
            ("OMP_SKIP_SETUP", "1"),
            ("PI_NO_DESKTOP_NOTIFY", "1"),
            ("OMP_DAEMON_IDLE_GRACE_MS", "300"),
            ("OMP_DAEMON_RESUME_LEASE_GRACE_MS", "500"),
        ] {
            vars.insert(name.into(), value.into());
        }
        if let Some(url) = profile["loopback_proxy"].as_str() {
            for name in [
                "PI_PROXY",
                "OLLAMA_BASE_URL",
                "LM_STUDIO_BASE_URL",
                "LLAMA_CPP_BASE_URL",
            ] {
                vars.insert(name.into(), url.into());
            }
        }
        Ok(SpawnRequest {
            session_id: b.session_instance.clone(),
            argv,
            cwd: Some(cwd.display().to_string()),
            env: vars,
            cols: 160,
            rows: 48,
            // Its background worker belongs to this session alone, and must end with it.
            flags: SessionFlags {
                job_policy: JobPolicy::KillTree,
                ..Default::default()
            },
            seed_history: None,
            ws_prefix: None,
        })
    }

    fn observe(&mut self, b: &Binding, pid: u32, screen: &str) -> io::Result<Value> {
        if *b != self.binding {
            return Ok(json!({}));
        }
        self.proposed = None;
        if pid != 0 {
            self.root_pid = pid;
        } else if self.logger.or(self.recovered_logger).is_none() {
            // Once the terminal has exited, a fresh OS lookup could see a
            // reused PID. Only a logger already verified can supply results.
            return Ok(json!({}));
        }
        self.refresh()?;
        let mut v = json!({"session_instance":b.session_instance,"turn_id":b.turn_id});
        if let Some(logger) = self.logger {
            v["logger_pid"] = json!(logger);
            v["native_session"] = json!(self.native_id);
        }
        if self.conflict {
            v["draft"] = json!(true);
            v["error"] = json!("unexpected_user_message");
            return Ok(v);
        }
        if self.expected.is_some() {
            if let Some(Value::Object(step)) = (pid != 0).then(|| self.typed(screen)).flatten() {
                v.as_object_mut().unwrap().extend(step);
            }
            return Ok(v);
        }
        if let Some((call, approved)) = self
            .asked
            .as_ref()
            .and_then(|(call, _)| Some((call, self.resolved.get(call)?)))
        {
            v["resolved"] =
                json!({"call_id":call,"approved":approved,"command":self.command(call)});
            if let Some((_, reason)) = self
                .denial
                .as_ref()
                .filter(|(id, _)| !approved && id == call)
            {
                v["resolved"]["feedback_text"] =
                    json!(format!("Tool request denied. Reason: {reason}"));
            }
        }
        if self.finished() {
            match self.outcome.as_ref().unwrap() {
                Ok(answer) => v["final_response"] = json!(answer),
                Err(code) => {
                    v["error"] = json!(code);
                    v["trace"] = self.failure.clone();
                }
            }
        } else if pid != 0 && !self.pending.is_empty() {
            let card = self.prompt(screen);
            let offered = |card: &Value| {
                self.guard().is_zero()
                    || self
                        .asked
                        .as_ref()
                        .is_some_and(|(_, digest)| card["option_digest"] == *digest)
            };
            v["request"] = card.filter(offered).unwrap_or_default();
            if let Some(call) = v["request"]["call_id"].as_str() {
                let digest = text(&v["request"], "option_digest")?;
                self.asked = Some((call.into(), digest.into()));
            }
        } else if self.early && pid != 0 && self.events.partial.is_empty() {
            self.early = false;
            self.proposed = Some(Proposal::Interrupt);
            v["input"] = json!("\x1b");
        }
        if self.logger.is_some() {
            self.evidence.attach(&mut v);
        }
        Ok(v)
    }

    fn respond(
        &mut self,
        b: &Binding,
        request: &Value,
        decision: &str,
        screen: &str,
    ) -> io::Result<Vec<u8>> {
        if *b != self.binding {
            return Err(io::ErrorKind::WouldBlock.into());
        }
        self.refresh()?;
        // The box is checked again immediately before the actual input.
        let open = self.prompt(screen).is_some_and(|card| {
            card["option_digest"] == request["option_digest"]
                && card["call_id"] == request["call_id"]
                && card["command"] == request["command"]
                && (decision == "deny"
                    || card["incomplete_command"] == false && request["incomplete_command"] != true)
        });
        if !open
            || self.conflict
            || self.expected.is_some()
            || !self.guard().is_zero()
            || !self.events.partial.is_empty()
            || !self.native.partial.is_empty()
        {
            return Err(io::ErrorKind::WouldBlock.into());
        }
        let key = match decision {
            "approve" => "\x11",
            "deny" => {
                self.remember_denial(request);
                "\x1b"
            }
            _ => return Err(io::ErrorKind::InvalidInput.into()),
        };
        self.proposed = Some(Proposal::Answer(key));
        Ok(key.into())
    }

    fn steer(&mut self, b: &Binding, _: &str, text: &str, shown: &str) -> io::Result<Vec<u8>> {
        self.refresh()?;
        if b == &self.binding
            && !self.conflict
            && self.expected.is_none()
            && self.outcome.is_none()
            && self.typing.is_none()
            && self.pending.is_empty()
            && self.events.partial.is_empty()
            && composer(shown).as_deref() == Some("")
        {
            self.interjections.stage(text)
        } else {
            Err(io::ErrorKind::WouldBlock.into())
        }
    }
    fn follow_up(&mut self, b: &Binding, text: &str) -> io::Result<Vec<u8>> {
        self.refresh()?;
        if b.session_instance != self.binding.session_instance
            || b.session_id != self.binding.session_id
            || b.task_id != self.binding.task_id
            || b.turn_id == self.binding.turn_id
            || (!self.idle && !self.finished())
        {
            return Err(io::ErrorKind::WouldBlock.into());
        }
        crate::contract::text(text).map_err(|_| io::ErrorKind::InvalidInput)?;
        self.idle = false;
        self.begin(b, text);
        self.typing = Some(Typing {
            text: lines(text),
            since: Instant::now(),
            shown: None,
            stage: Stage::Empty,
        });
        Ok(vec![])
    }

    fn extra(&mut self, b: &Binding, command: &Value) -> io::Result<Value> {
        // Only after the writer has proved a proposal was never queued. A
        // fresh observation must still re-establish focus and the whole draft.
        if *b == self.binding && command["action"] == "input_refused" {
            if self.interjections.rollback(&command["input"]) {
                return Ok(json!({}));
            }
            let input = text(command, "input")?;
            match self.proposed {
                Some(Proposal::Interrupt) if input == "\x1b" => self.early = true,
                Some(Proposal::Answer(key)) if input == key => self.denial = None,
                Some(Proposal::Typing) => {
                    self.typing
                        .as_mut()
                        .ok_or(io::ErrorKind::InvalidInput)?
                        .refused(input)?;
                    if input == "\r" {
                        self.checkpoint(false)?;
                    }
                }
                _ => return Err(io::ErrorKind::InvalidInput.into()),
            }
            self.proposed = None;
            return Ok(json!({}));
        }
        self.refresh()?;
        // Esc on an open box would deny it instead.
        if *b != self.binding || command["action"] != "interrupt" || !self.pending.is_empty() {
            return Err(io::ErrorKind::InvalidInput.into());
        }
        self.interrupted = true;
        self.early = self.expected.is_some();
        self.proposed = (!self.early).then_some(Proposal::Interrupt);
        Ok(if self.early {
            json!({})
        } else {
            json!({"input":"\x1b"})
        })
    }

    fn recover(&mut self, runs: &Path, b: &Binding, saved: &Value) -> io::Result<()> {
        self.bind(runs, b, saved["native_instance"].as_str());
        let root = saved["pid"].as_u64().unwrap_or_default();
        self.root_pid = u32::try_from(root).map_err(|_| invalid())?;
        let card = &saved["request"];
        // A pre-upgrade card can also attest the logger. Without a witness
        // even the old launcher's PID is not proof of who wrote the log.
        self.recovered_logger = saved["logger_pid"].as_u64().or_else(|| {
            card["native_pid"]
                .as_u64()
                .filter(|_| card["root_pid"] == root && card["session_id"] == b.session_id)
        });
        if self.recovered_logger.is_none() {
            return Err(io::ErrorKind::NotFound.into());
        }
        if let Some(call) = card["call_id"].as_str() {
            self.asked = Some((call.into(), text(card, "option_digest")?.into()));
            self.remember_denial(card);
        }
        let turn: Value = serde_json::from_slice(&fs::read(self.root.join("turn.json"))?)
            .map_err(|_| invalid())?;
        if turn["turn_id"] != b.turn_id || turn["expected"].is_null() {
            return Err(io::ErrorKind::NotFound.into());
        }
        let offset = turn["native"].as_u64().ok_or_else(invalid)?;
        if offset != 0 {
            self.skip_to(text(saved, "native_session")?, Some(offset))?;
        }
        self.expected = Some(text(&turn, "expected")?.into());
        self.events.offset = turn["events"].as_u64().ok_or_else(invalid)?;
        if self.events.offset > 0 {
            self.logger = self.recovered_logger;
        }
        Ok(())
    }

    /// A box that gains focus and a text that settles in the composer need a
    /// clock. So do the logs: Windows may report a row only when OMP closes the file.
    fn poll(&self) -> Option<Duration> {
        let guard = Some(self.guard()).filter(|left| !left.is_zero());
        let soon = self.typing.as_ref().map(|_| SETTLED / 2).or(guard);
        Some(soon.unwrap_or(Duration::from_secs(1)))
    }
    fn watches_screen(&self) -> bool {
        !self.pending.is_empty() || self.typing.is_some()
    }
    fn take_feed(&mut self) -> Vec<Value> {
        if self.logger.is_some() {
            self.evidence.take_feed()
        } else {
            Vec::new()
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn asking(command: &str) -> Omp {
        let mut omp = Omp {
            binding: Binding::new("omp"),
            root_pid: 42,
            native_id: Some("native".into()),
            logger: Some(42),
            ..Default::default()
        };
        omp.calls
            .insert("C".into(), ("bash".into(), json!({"command":command})));
        omp.pending
            .push_back(json!({"call_id":"C","pid":42,"tool_name":"bash",
            "event":"tool_approval_requested","approval_mode":"write","omp_session_id":"native"}));
        omp
    }
    const CARD: &str =
        "╭─ Allow tool: bash ─╮\n│ Command: echo HUB_OK │\n│ ❯ Approve │\n│ Deny │\n╰─╯";

    struct Temp(PathBuf);
    impl Temp {
        fn new() -> Self {
            let path = env::temp_dir().join(crate::contract::id("omp-"));
            fs::create_dir(&path).unwrap();
            Self(path)
        }
        fn ready(&self) -> (Omp, Binding) {
            let mut omp = asking("echo HUB_OK");
            omp.sessions = self.0.clone();
            omp.root = self.0.clone();
            omp.pending.clear();
            omp.calls.clear();
            omp.outcome = Some(Ok("done".into()));
            let mut next = omp.binding.clone();
            next.turn_id = crate::contract::id("turn-");
            (omp, next)
        }
    }
    impl Drop for Temp {
        fn drop(&mut self) {
            fs::remove_dir_all(&self.0).unwrap();
        }
    }

    fn framed(input: &str) -> String {
        let rule = "─".repeat(40);
        format!("old\n{rule}\n❯ {input}\n{rule}\n status")
    }

    #[test]
    fn r1_steer_keeps_native_completion_and_evidence() {
        let dir = Temp::new();
        let (mut omp, _) = dir.ready();
        omp.outcome = None;
        let b = omp.binding.clone();
        crate::engines::steer_note(&mut omp, &b, &framed(""));
        fs::write(dir.0.join("native.jsonl"),r#"{"type":"message","message":{"role":"user","content":[{"type":"text","text":"mid-turn note"}]}}
{"type":"message","message":{"role":"assistant","stopReason":"stop","content":[{"type":"text","text":"after note"}]}}
"#).unwrap();
        let result = omp.observe(&b, 42, &framed("")).unwrap();
        crate::engines::assert_steered(&mut omp, &result);
    }

    #[test]
    fn no_paste_over_a_draft_or_focus_change() {
        let dir = Temp::new();
        let (mut omp, b) = dir.ready();
        assert!(omp.follow_up(&b, "next").unwrap().is_empty());
        for screen in [
            framed("old"),
            framed("📄 #1"),
            format!("{CARD}\n{}", framed("")),
            " ⠋ 0s > model ▶───\n╰─".into(),
        ] {
            assert!(omp.observe(&b, 42, &screen).unwrap()["input"].is_null());
            assert!(omp.typing.as_ref().unwrap().shown.is_none());
        }
        omp.typing.as_mut().unwrap().since -= TYPING;
        assert_eq!(omp.observe(&b, 42, &framed("old")).unwrap()["draft"], true);
    }

    #[test]
    fn old_user_cannot_confirm_new_input_or_finish_the_turn() {
        let dir = Temp::new();
        let (mut omp, b) = dir.ready();
        omp.follow_up(&b, "next").unwrap();
        fs::write(dir.0.join("native.jsonl"), r#"{"type":"message","message":{"role":"user","content":[{"type":"text","text":"next"}]}}
{"type":"message","message":{"role":"assistant","stopReason":"stop","content":[{"type":"text","text":"wrong"}]}}
"#).unwrap();
        let seen = omp.observe(&b, 42, &framed("")).unwrap();
        assert!(
            seen["final_response"].is_null() && seen["input"].is_null() && omp.expected.is_some()
        );
        assert_eq!(seen["draft"], true);
    }

    #[test]
    fn recovery_checks_the_whole_user_message_and_never_types() {
        let dir = Temp::new();
        let b = Binding::new("omp");
        let saved = json!({"pid":42,"logger_pid":42,"native_session":"N"});
        let mut live = Omp::default();
        live.bind(&dir.0, &b, None);
        fs::create_dir_all(&live.sessions).unwrap();
        let path = live.sessions.join("native.jsonl");
        let header = json!({"type":"session","id":"N"});
        fs::write(&path, format!("{header}\n")).unwrap();
        live.skip_to("N", None).unwrap();
        live.begin(&b, "next");
        live.checkpoint(false).unwrap();
        assert!(Omp::default().recover(&dir.0, &b, &saved).is_err());
        live.checkpoint(true).unwrap();
        fs::write(
            live.root.join("approval.jsonl"),
            "{\"event\":\"extension_loaded\",\"pid\":42}\n",
        )
        .unwrap();
        for input in ["next old", "next"] {
            let user = json!({"type":"message","message":{"role":"user","content":[{"type":"text","text":input}]}});
            let end = json!({"type":"message","message":{"role":"assistant","stopReason":"stop","content":[{"type":"text","text":"done"}]}});
            fs::write(&path, format!("{header}\n{user}\n{end}\n")).unwrap();
            let mut replay = Omp::default();
            replay.recover(&dir.0, &b, &saved).unwrap();
            let seen = replay.observe(&b, 0, &framed("next")).unwrap();
            assert_eq!(seen["final_response"] == "done", input == "next");
            assert!(seen["input"].is_null());
        }
    }

    #[test]
    fn feedback_needs_the_same_calls_native_denial() {
        let dir = Temp::new();
        let mut omp = asking("echo HUB_OK");
        omp.sessions = dir.0.clone();
        omp.root = dir.0.clone();
        let b = omp.binding.clone();
        omp.prompt(CARD).unwrap();
        omp.focus.as_mut().unwrap().1 -= FOCUS;
        let mut req = omp.observe(&b, 42, CARD).unwrap()["request"].clone();
        req["claim"] = json!({"decision":"deny","deny_reason":"改用只读命令"});
        assert_eq!(omp.respond(&b, &req, "deny", CARD).unwrap(), b"\x1b");
        omp.extra(&b, &json!({"action":"input_refused","input":"\x1b"}))
            .unwrap();
        assert!(omp.denial.is_none() && !omp.early);
        assert_eq!(omp.respond(&b, &req, "deny", CARD).unwrap(), b"\x1b");
        assert!(omp.observe(&b, 42, CARD).unwrap()["resolved"].is_null());
        let event = json!({"event":"tool_approval_resolved","call_id":"C","omp_session_id":"native",
            "pid":42,"tool_name":"bash","approved":false});
        fs::write(dir.0.join("approval.jsonl"), format!("{event}\n")).unwrap();
        let seen = omp.observe(&b, 42, "").unwrap();
        assert_eq!(seen["resolved"]["approved"], false);
        assert!(seen["resolved"]["feedback_text"]
            .as_str()
            .unwrap()
            .contains("改用只读命令"));
        assert!(seen["input"].is_null());
    }

    #[test]
    fn truncated_card_cannot_be_approved_even_at_the_adapter_boundary() {
        let dir = Temp::new();
        let mut omp = asking("echo HUB_OK");
        omp.sessions = dir.0.clone();
        omp.root = dir.0.clone();
        let b = omp.binding.clone();
        let short = CARD.replace("HUB_OK", "HUB_…");
        let req = omp.prompt(&short).unwrap();
        omp.focus.as_mut().unwrap().1 -= FOCUS;
        assert!(omp.respond(&b, &req, "approve", &short).is_err());
        assert_eq!(omp.respond(&b, &req, "deny", &short).unwrap(), b"\x1b");
    }

    #[test]
    fn roots_and_compaction_keep_approval_policy() {
        let dir = Temp::new();
        let profile = json!({"executable":"omp.exe", "home":dir.0});
        for (unit, n) in [("percent", 70), ("tokens", 200000)] {
            let b = Binding::new("omp");
            let spawn = json!({"cwd":dir.0,"task":"task","extra_roots":[dir.0],
                "compaction_threshold":{"unit":unit,"value":n}});
            let req = Omp::default().launch(&profile, &spawn, &dir.0, &b).unwrap();
            assert!(req.argv.contains(&format!("--add-dir={}", dir.0.display())));
            assert!(req.argv.contains(&"--approval-mode=write".into()));
            let file = req
                .argv
                .iter()
                .find_map(|a| a.strip_prefix("--config="))
                .unwrap();
            let cfg = fs::read_to_string(file).unwrap();
            assert!(cfg.starts_with(include_str!("../../../engine_policies/omp-approval.yml")));
            assert!(cfg.contains(&format!(
                "thresholdPercent: {}",
                if unit == "percent" { n } else { -1 }
            )));
            assert!(cfg.contains(&format!(
                "thresholdTokens: {}",
                if unit == "tokens" { n } else { -1 }
            )));
            assert!(cfg.contains("modelThresholdsEnabled: false"));
        }
        for spec in [
            json!({"unit":"percent","value":100}),
            json!({"unit":"tokens","value":999}),
            json!({"unit":"tokens","value":2000,"percent":70}),
            json!({"unit":"other","value":1}),
        ] {
            assert!(overlay(&json!({"compaction_threshold":spec})).is_err());
        }
        let bypass = overlay(
            &json!({"approval_mode":"bypass","compaction_threshold":{"unit":"percent","value":80}}),
        )
        .unwrap();
        assert!(!bypass.contains("approval:") && bypass.contains("thresholdPercent: 80"));
    }

    #[test]
    fn truncated_real_box_and_incomplete_tool_cannot_report_success() {
        let screen =
            include_str!("../../../tools/fixtures/terminal/live-omp-approval-box/screen_final.txt");
        let first = screen
            .lines()
            .find_map(|l| l.strip_prefix("│ Command: "))
            .unwrap()
            .split_once('…')
            .unwrap()
            .0;
        let mut omp = asking(&format!("{first}nue"));
        let req = omp.prompt(screen).unwrap();
        assert_eq!(req["incomplete_command"], true);
        assert_eq!(req["options"], json!(["deny"]));
        let mut omp = asking("echo a\necho b");
        let multiline = screen.replace(&format!("{first}…"), "echo a echo b");
        assert_eq!(omp.prompt(&multiline).unwrap()["incomplete_command"], true);
        omp.pending.clear();
        omp.results.insert("C".into());
        omp.outcome = Some(Ok("previous".into()));
        assert!(omp.finished());
        omp.record(
            json!({"type":"message","message":{"role":"assistant","content":[
            {"type":"toolCall","id":"new","name":"bash","arguments":{}}]}}),
        )
        .unwrap();
        assert!(omp.outcome.is_none());
        omp.outcome = Some(Ok("new".into()));
        assert!(!omp.finished());
    }

    #[test]
    fn screen_is_neither_a_request_nor_a_result() {
        let mut omp = asking("echo HUB_OK");
        let known = std::mem::take(&mut omp.calls);
        assert!(omp.prompt(CARD).is_none());
        omp.calls = known;
        omp.native_id = None;
        assert!(omp.prompt(CARD).is_none());
        omp.native_id = Some("native".into());
        for broken in [
            CARD.replace("❯", " "),
            CARD.replace('╭', ""),
            CARD.replace("╰─╯", ""),
            CARD.replace("HUB_OK", "other"),
            CARD.replace("Approve", "Always Approve"),
            CARD.replace("bash", "eval"),
        ] {
            assert!(omp.prompt(&broken).is_none(), "{broken}");
        }
        let short = omp.prompt(&CARD.replace("HUB_OK", "HUB_…")).unwrap();
        assert_eq!(short["options"], json!(["deny"]));
        let wrapped = CARD.replace("echo HUB_OK", "echo │\n│ HUB_OK");
        assert_eq!(omp.prompt(&wrapped).unwrap()["incomplete_command"], false);
        assert!(omp.owns_logger(42));
        assert!(!omp.owns_logger(u64::MAX));
        let req = omp.prompt(CARD).unwrap();
        for changed in [
            CARD.replace(
                "│ Command:",
                "│ Reason: Prompt required by bash pattern: echo HUB_OK │\n│ Command:",
            ),
            CARD.replace("❯ Approve", "Approve")
                .replace("Deny", "❯ Deny"),
        ] {
            let other = omp.prompt(&changed).unwrap();
            assert_ne!(req["option_digest"], other["option_digest"]);
        }
        assert!(!omp.guard().is_zero());
        assert!(!omp.finished());
    }

    #[test]
    fn other_tools_are_approvable_only_when_the_box_shows_every_argument() {
        let mut omp = asking("");
        let args = json!({"language":"js","code":"1 + 1"});
        omp.calls.insert("C".into(), ("eval".into(), args.clone()));
        omp.pending[0]["tool_name"] = json!("eval");
        let card = CARD
            .replace("bash", "eval")
            .replace("Command: echo HUB_OK", "Language: js · Code: 1 + 1");
        let req = omp.prompt(&card).unwrap();
        assert_eq!(req["options"], json!(["approve", "deny"]));
        assert_eq!(req["command"], args.to_string());
        for hidden in [card.replace("1 + 1", "1 +…"), card.replace("js", "py")] {
            let req = omp.prompt(&hidden).unwrap();
            assert_eq!(req["options"], json!(["deny"]));
        }
    }

    #[test]
    fn spelling_completion_cannot_change_the_follow_up() {
        // The CLI displays a dim suffix with the cursor before it. Plain
        // screen text cannot distinguish that from a real longer draft.
        for mode in ["ask", "bypass"] {
            let cfg = overlay(&json!({"approval_mode":mode})).unwrap();
            assert!(cfg.contains("spelling:\n  autocomplete: \"off\"\n  autocorrect: false\n"));
        }
        let dir = Temp::new();
        let (mut omp, b) = dir.ready();
        assert!(omp.follow_up(&b, "SLOW").unwrap().is_empty());
        let band = |s: &str| format!(" π > model ▶───\n╰─ {s}");
        let observe = |omp: &mut Omp, s: &str| {
            if let Some(at) = &mut omp.typing.as_mut().unwrap().shown {
                *at -= SETTLED;
            }
            omp.typed(&band(s))
        };
        for s in ["SLOWLY", "SLOWLY", "SLOW", "SLOW", ""] {
            assert_eq!(observe(&mut omp, s), None);
        }
        assert_eq!(
            observe(&mut omp, ""),
            Some(json!({"input":"\x1b[200~SLOW\x1b[201~"}))
        );
        for s in ["SLOW", "SLOWLY", "SLOWLY", "SLOW"] {
            assert_eq!(observe(&mut omp, s), None);
        }
        assert_eq!(observe(&mut omp, "SLOW"), Some(json!({"input":"\r"})));
        assert_eq!(observe(&mut omp, "SLOW"), None);
    }

    #[test]
    fn enter_waits_for_a_settled_composer_and_is_pressed_once() {
        assert_eq!(composer(&framed("")).as_deref(), Some(""));
        assert_eq!(composer(&framed("a\n  b")).as_deref(), Some("a\nb"));
        assert_eq!(composer("❯ Approve\n Deny"), None);
        assert_eq!(composer(&format!("{CARD}\n")), None);
        let open = "╭──╮\n│ a │\n╰──╯\n π > model ▶───\n╰─ a\n\n    b\n\n";
        assert_eq!(composer(open).as_deref(), Some("a\n\n b"));
        // Real OMP v19.8.16 titled top border captured from live terminal QA.
        let titled_empty = format!(
            "{}\n Update Available\n{}\n\n{} ⏱ SLEEP: Verify shell sleep then summarize ─\n❯\n{}\n π · DeepSeek Flash · repo · main\nTPS — tok/s · TTFT 2.2s",
            "─".repeat(60),
            "─".repeat(60),
            "─".repeat(40),
            "─".repeat(60),
        );
        assert_eq!(composer(&titled_empty).as_deref(), Some(""));
        let titled_draft = titled_empty.replace("\n❯\n", "\n❯ hello\n  world\n");
        assert_eq!(composer(&titled_draft).as_deref(), Some("hello\nworld"));
        assert_eq!(composer(&format!("{CARD}\n{titled_empty}")), None);
        // Partial frame where a titled upper border sits above an unsent draft:
        // must never treat the titled line as the lower border or accept steer().
        let partial_draft = format!(
            "{}\n❯\n{} ⏱ SLEEP: title ─\n❯ unsent draft",
            "─".repeat(40),
            "─".repeat(24),
        );
        assert_eq!(composer(&partial_draft), None);
        let generic_dashed = format!(
            "{}\n❯\n{} some output ─\nstatus",
            "─".repeat(40),
            "─".repeat(24),
        );
        assert_eq!(composer(&generic_dashed), None);
        // Generic titled line ABOVE cursor with non-OMP footer (e.g. a modal/menu):
        // must NOT match the titled composer branch or allow steer().
        let generic_above = format!(
            "{} some output ─\n❯\n{}\nEsc to close",
            "─".repeat(24),
            "─".repeat(40),
        );
        assert_eq!(composer(&generic_above), None);
        let footer_cursor = format!(
            "{}\n❯\n{}\n❯ unsent draft",
            "─".repeat(40),
            "─".repeat(40),
        );
        assert_eq!(composer(&footer_cursor), None);
        let dir_s = Temp::new();
        let (mut omp_s, _) = dir_s.ready();
        omp_s.outcome = None;
        let bs = omp_s.binding.clone();
        assert_eq!(
            omp_s.steer(&bs, "s", "note", &partial_draft).unwrap_err().kind(),
            io::ErrorKind::WouldBlock
        );
        assert_eq!(
            omp_s.steer(&bs, "s", "note", &generic_above).unwrap_err().kind(),
            io::ErrorKind::WouldBlock
        );
        assert_eq!(
            omp_s.steer(&bs, "s", "note", &footer_cursor).unwrap_err().kind(),
            io::ErrorKind::WouldBlock
        );
        let dir = Temp::new();
        let (mut omp, b) = dir.ready();
        let msg = "same start 12345678901234567890 middle 12345678901234567890 end";
        assert!(omp.follow_up(&b, msg).unwrap().is_empty());
        let settled = |omp: &mut Omp, screen: &str| {
            assert!(omp.typed(screen).is_none());
            if let Some(at) = &mut omp.typing.as_mut().unwrap().shown {
                *at -= SETTLED;
            }
            omp.typed(screen)
        };
        let paste = settled(&mut omp, &framed("")).unwrap();
        assert_eq!(paste["input"], format!("\x1b[200~{msg}\x1b[201~"));
        assert!(settled(&mut omp, &framed("")).is_none());
        for wrong in [
            "📄 #1",
            "📄#2",
            "a suggestion",
            &msg.replace("middle", "wrong"),
            &msg.replace(" middle ", "middle"),
            &msg[..28],
            &msg[20..],
            &format!("old {msg}"),
        ] {
            assert!(settled(&mut omp, &framed(wrong)).is_none(), "{wrong}");
        }
        let screen = framed(msg);
        assert_eq!(settled(&mut omp, &screen), Some(json!({"input":"\r"})));
        // Only a proven zero-write can re-arm Enter, and only after a fresh check.
        let refused = json!({"action":"input_refused","input":"\r"});
        assert!(omp.extra(&Binding::new("omp"), &refused).is_err());
        assert!(omp
            .extra(&b, &json!({"action":"input_refused","input":"wrong"}))
            .is_err());
        omp.extra(&b, &refused).unwrap();
        assert!(omp.extra(&b, &refused).is_err());
        assert!(settled(&mut omp, &format!("{CARD}\n{screen}")).is_none());
        assert_eq!(settled(&mut omp, &screen), Some(json!({"input":"\r"})));
        assert!(settled(&mut omp, &screen).is_none());
        omp.typing.as_mut().unwrap().since -= TYPING;
        assert_eq!(
            omp.typed(&screen),
            Some(json!({"error":"follow_up_unconfirmed","draft":true}))
        );
        let row = |role: &str, text: &str| {
            json!({"type":"message","message":{"role":role,"stopReason":"stop",
                "content":[{"type":"text","text":text}]}})
        };
        omp.record(row("assistant", "stale")).unwrap();
        assert!(omp.outcome.is_none());
        omp.record(row("user", msg)).unwrap();
        omp.record(row("assistant", "x")).unwrap();
        assert_eq!(omp.outcome, Some(Ok("x".into())));
        assert!(omp.typing.is_none());
    }

    #[test]
    fn an_early_interrupt_waits_for_the_message() {
        let dir = Temp::new();
        let (mut omp, b) = dir.ready();
        omp.begin(&b, "turn");
        let stop = json!({"action":"interrupt"});
        assert_eq!(omp.extra(&b, &stop).unwrap(), json!({}));
        assert!(omp.observe(&b, 42, "").unwrap()["input"].is_null());
        omp.record(json!({"type":"message","message":{"role":"user","content":"turn"}}))
            .unwrap();
        assert_eq!(omp.observe(&b, 42, "").unwrap()["input"], "\x1b");
        assert!(omp.observe(&b, 42, "").unwrap()["input"].is_null());
        let stale = json!({"action":"input_refused","input":"\x1b"});
        assert!(omp.extra(&b, &stale).is_err());
        assert_eq!(omp.extra(&b, &stop).unwrap(), json!({"input":"\x1b"}));
    }
}

#[cfg(test)]
#[path = "insights/checks/omp.rs"]
mod insights_native;
