//! Antigravity CLI adapter. `transcript_full.jsonl` carries turns, tool calls
//! and results, and the conversation database tells which call waits for an
//! answer. The screen only proves which of them has the keyboard, and explains
//! a turn that the engine ended without any record.
mod screen;
mod tasks;
#[cfg(test)]
mod tests;

use super::records::{
    bypass, clean, cut, fail, list, message, now_ms, paste, same, setting, since, Card, Held,
    Launch, Mark, Report, Tail, Typist,
};
use crate::contract::Binding;
use conpty_session::{job_tree, SpawnRequest};
use rusqlite::{Connection, ErrorCode, OpenFlags};
use serde_json::{json, Map, Value};
use std::{
    collections::{BTreeMap, HashMap, HashSet},
    fs,
    io::{self, BufRead, ErrorKind::*, Read},
    path::{Path, PathBuf},
    time::{Duration, Instant},
};

pub const FEATURES: super::Features = super::Features {
    follow_up: true,
    resume: true,
    interrupt: true,
    interactive: false,
    reserved: &[
        "--",
        "-c",
        "-i",
        "-p",
        "-r",
        "--add-dir",
        "--agent",
        "--continue",
        "--conversation",
        "--dangerously-skip-permissions",
        "--effort",
        "--hub",
        "--hub-port",
        "--input-format",
        "--mode",
        "--model",
        "--new-project",
        "--no-server",
        "--output-format",
        "--print",
        "--project",
        "--prompt",
        "--prompt-interactive",
        "--remote-agent",
        "--remote-control",
        "--resume",
        "--server",
        "--settings",
    ],
};
pub fn create() -> Box<dyn super::Adapter> {
    Box::new(Agy::default())
}

const ASK: &str = "ask_question";
const HELP: &str = "invoke_subagent";
const TELL: &str = "send_message";
pub(super) const HIDDEN: &str = "the subagent's request does not fit into the terminal: enlarge it to answer, or stop the session";
/// Step states in the conversation database.
const RUNNING: i64 = 2;
const DONE: i64 = 3;
const CANCELED: i64 = 6;
const FAILED: i64 = 7;
const WAITING: i64 = 9;
/// A denied call also counts as running for a moment, before it fails.
const GRACE: Duration = Duration::from_secs(1);

/// A step of our own conversation, or of the one of a helper.
#[derive(Clone, Default, PartialEq, Eq, Hash)]
struct Step {
    helper: String,
    at: i64,
}
impl Step {
    fn call(&self) -> String {
        match self.helper.as_str() {
            "" => format!("step-{}", self.at),
            id => format!("{id}/step-{}", self.at),
        }
    }
    fn parse(call: &str) -> Option<Self> {
        let (helper, at) = call.rsplit_once('/').unwrap_or(("", call));
        Some(Self {
            helper: helper.into(),
            at: at.strip_prefix("step-")?.parse().ok()?,
        })
    }
}
/// The published request.
struct Asked {
    step: Step,
    call: String,
    identity: String,
    reason: Option<Reason>,
    denied_live: bool,
}
enum Reason {
    Continue(Value),
    Skipped(String),
    Cancelled,
    Unknown,
}
struct Call {
    step: Step,
    name: String,
    args: Value,
}

impl Call {
    fn identity(&self) -> String {
        crate::contract::digest(&(&self.step.helper, &self.name, &self.args))
    }
}

#[derive(Default)]
struct Agy {
    instance: String,
    root: PathBuf,
    program: String,
    mark: Mark,
    started: u64,
    pid: u32,
    resumed: bool,
    /// Conversations that turned out to be someone else's.
    foreign: HashSet<String>,
    tail: Option<Tail>,
    seen: Option<i64>,
    /// The engine recorded this turn's prompt.
    bound: bool,
    interjections: super::Interjections,
    evidence: crate::insights::Evidence,
    account_tokens: Vec<(i64, u64)>,
    observing: bool,
    /// Each has a conversation, and shows its requests on a page of its own.
    helpers: BTreeMap<String, Tail>,
    /// Some text of a helper could pass for a request on such a page.
    posed: bool,
    /// We opened the page of a helper.
    visiting: bool,
    /// When the last key for such a page was sent.
    turned: Option<Instant>,
    input_id: u64,
    /// Tool calls of the last planner step, without those that have a result.
    calls: Vec<Call>,
    settled: HashSet<Step>,
    /// Those without a proven answer, and since when they seem to run.
    waiting: HashMap<Step, Option<Instant>>,
    /// The step that got our approval last.
    allowed: Option<Step>,
    /// Which call a published identifier stands for, if not its own.
    swapped: HashMap<Step, Step>,
    asked: Option<Asked>,
    resolved: Option<bool>,
    tasks: tasks::Tasks,
    answer: Option<String>,
    /// Reasons by step, told to the engine once it confirmed the denial.
    reasons: HashMap<Step, String>,
    feedback: Vec<String>,
    /// Only a matching USER_INPUT proves that the main agent got the reason.
    explaining: Vec<Value>,
    submitted: bool,
    parts_offered: usize,
    proposed: Option<(String, Option<Step>)>,
    refused: bool,
    /// A denial also stops the other calls of its step, even approved ones.
    stopped: bool,
    replying: Option<(String, Typist)>,
    /// A record that ends the turn unless the engine goes on.
    fault: Option<String>,
    faulted: Held,
    /// The conversation database cannot be read.
    unread: Held,
    idle: Held,
    stuck: Held,
    end: Option<Result<String, String>>,
    told_native: bool,
    told_end: bool,
    typist: Typist,
    report: Report,
}

/// Session settings for non-bypass runs: use Antigravity's `auto` mode (edits
/// and safe commands auto-approved, risky actions prompt) while clamping a
/// user's `toolPermission: "always-proceed"` so it cannot silently bypass
/// approvals when the Hub profile forbids bypass.
fn session_settings(store: &Path) -> io::Result<Value> {
    let own = match fs::read(store.join("settings.json")) {
        Err(e) if e.kind() == NotFound => vec![],
        other => other?,
    };
    let own = own.strip_prefix(b"\xef\xbb\xbf").unwrap_or(&own);
    let own: Value = if own.iter().all(u8::is_ascii_whitespace) {
        Value::Null
    } else {
        serde_json::from_slice(own).map_err(|_| {
            fail(
                InvalidData,
                "cannot read the rules in Antigravity's settings.json",
            )
        })?
    };
    let mut out = json!({"agentMode": "auto"});
    if own["toolPermission"] == "always-proceed" {
        out["toolPermission"] = json!("request-review");
    }
    Ok(out)
}
fn logs(store: &Path, id: &str) -> PathBuf {
    store
        .join("brain")
        .join(id)
        .join(".system_generated/logs/transcript_full.jsonl")
}
/// The message inside a `USER_INPUT` row. Context blocks may surround it.
fn prompt(row: &Value) -> Option<&str> {
    let content = row["content"].as_str()?;
    let inner = content
        .split_once("<USER_REQUEST>")
        .and_then(|(_, rest)| rest.rsplit_once("</USER_REQUEST>"));
    (row["type"] == "USER_INPUT").then(|| inner.map_or(content, |(text, _)| text))
}
/// Escape, pressed and released, in the form that `typed` describes. After the
/// first such sequence the console holds a bare one back as the start of another.
const ESCAPE: &str = "\u{1b}[27;1;27;1;0;1_\u{1b}[27;1;27;0;0;1_";
/// Alt+J opens the page with the next request of a helper, and Escape leaves it.
fn turn(open: bool) -> String {
    let (key, c, alt) = if open { (74, 106, 2) } else { (27, 27, 0) };
    format!("\u{1b}[{key};1;{c};1;{alt};1_\u{1b}[{key};1;{c};0;{alt};1_")
}
/// Keys for a program that reads key events. For characters without a key, such
/// as quotes, dashes and emoji, the console of Windows makes up events that this
/// one ignores. As `CSI Vk;Sc;Uc;Kd;Cs;Rc _` it passes on every UTF-16 unit.
fn typed(keys: &str) -> String {
    let mut all = String::with_capacity(keys.len());
    for c in keys.chars() {
        if matches!(c, '\0'..='\u{7f}' | '\u{4e00}'..='\u{9fff}' | '\u{ac00}'..='\u{d7a3}') {
            all.push(c);
            continue;
        }
        for unit in c.encode_utf16(&mut [0; 2]) {
            all += &format!("\u{1b}[0;0;{unit};1;0;1_");
        }
    }
    all
}
/// AGY reads at most 2048 UTF-16 units at a time. Leave room for paste
/// delimiters and prefer a boundary inside a line. Never trim each part.
fn parts(text: &str) -> Vec<&str> {
    let mut parts = vec![];
    let (mut from, mut size) = (0, 0);
    for (at, c) in text.char_indices() {
        if size >= 1900
            || size >= 1500 && !text[..at].ends_with(char::is_whitespace) && !c.is_whitespace()
        {
            parts.push(&text[from..at]);
            (from, size) = (at, 0);
        }
        size += c.len_utf16();
    }
    parts.push(&text[from..]);
    parts
}
/// Whether a conversation begins with `text`. `None` while it has no message.
fn begins(path: &Path, text: &str) -> io::Result<Option<bool>> {
    let file = match fs::File::open(path) {
        Err(e) if e.kind() == NotFound => return Ok(None),
        other => other?,
    };
    for line in io::BufReader::new(file.take(1024 * 1024)).lines() {
        let Ok(row) = serde_json::from_str::<Value>(&line.unwrap_or_default()) else {
            return Ok(None);
        };
        if let Some(first) = prompt(&row) {
            return Ok(Some(same(first, text)));
        }
    }
    Ok(None)
}

impl Agy {
    fn check(&self, b: &Binding) -> io::Result<()> {
        if self.instance != b.session_instance
            || self.mark.turn != b.turn_id
            || !self.mark.session.is_empty() && self.mark.session != b.session_id
        {
            return Err(fail(InvalidInput, "another turn is active"));
        }
        Ok(())
    }

    /// Find the conversation that began with our prompt, which names the session.
    fn attach(&mut self) -> io::Result<()> {
        let brain = match fs::read_dir(self.mark.store.join("brain")) {
            Err(e) if e.kind() == NotFound => return Ok(()),
            other => other?,
        };
        for entry in brain.flatten() {
            let Ok(id) = entry.file_name().into_string() else {
                continue;
            };
            if self.foreign.contains(&id)
                || self.mark.native.as_ref() == Some(&id)
                || !entry
                    .metadata()
                    .is_ok_and(|m| m.is_dir() && since(&m, self.started))
            {
                continue;
            }
            let path = logs(&self.mark.store, &id);
            match begins(&path, &self.mark.text)? {
                None => {}
                Some(false) => {
                    self.foreign.insert(id);
                }
                Some(true) if self.resumed => {
                    // It answers an unknown conversation with an empty new one.
                    self.end = Some(Err(
                        "resume_failed: Antigravity opened a new conversation instead".into(),
                    ));
                }
                Some(true) => {
                    self.tail = Some(Tail::new(path));
                    self.mark.native = Some(id);
                    return self.mark.save(&self.root);
                }
            }
        }
        Ok(())
    }

    fn read(&mut self) -> io::Result<()> {
        let Some(tail) = &mut self.tail else {
            return Ok(());
        };
        let (replaced, rows) = tail.read()?;
        if replaced {
            if self.mark.after.is_none() {
                return Err(fail(
                    InvalidData,
                    "Antigravity rewrote a record that was not read",
                ));
            }
            self.mark.offset = 0;
            self.mark.jobs = self.tasks.snapshot();
            self.mark.agents = self.helpers.keys().map(|id| (id.clone(), 0)).collect();
            self.mark.save(&self.root)?;
            self.bound = false;
            self.observing = false;
            self.evidence.clear();
            self.account_tokens.clear();
            self.calls.retain(|c| !c.step.helper.is_empty());
            // A compacted prefix is not evidence that a job exited.
            self.answer = None;
            self.fault = None;
            self.waiting.retain(|step, _| !step.helper.is_empty());
        }
        for row in &rows {
            self.row(row)?;
        }
        let mut news = vec![];
        for (id, tail) in &mut self.helpers {
            let (replaced, rows) = tail.read()?;
            news.push((id.clone(), replaced, rows));
        }
        for (id, replaced, rows) in news {
            if replaced {
                self.calls.retain(|c| c.step.helper != id);
            }
            for row in &rows {
                self.posed |= row["type"] != "GENERIC" && screen::poses(&row.to_string());
                self.step(&id, row)?;
            }
        }
        Ok(())
    }

    fn row(&mut self, row: &Value) -> io::Result<()> {
        let step = row["step_index"].as_i64().ok_or(InvalidData)?;
        self.seen = self.seen.max(Some(step));
        let content = row["content"].as_str().unwrap_or_default();
        let status = row["status"].as_str().unwrap_or_default();
        if let Some(text) = prompt(row) {
            if self.observing
                && self.end.is_none()
                && self.replying.is_none()
                && self.mark.after.is_none_or(|after| step > after)
                && self.interjections.accept(text)
            {
                self.evidence.observe("agy", row);
                self.answer = None;
                self.fault = None;
                return Ok(());
            }
            let continuation = self.submitted
                && self
                    .replying
                    .as_ref()
                    .is_some_and(|(expected, _)| same(text, expected));
            if self.replying.is_some() {
                for fact in &mut self.explaining {
                    fact["state"] = json!(if continuation {
                        "delivered"
                    } else {
                        "unconfirmed"
                    });
                }
            }
            self.observing = self.mark.after.is_none_or(|after| step > after)
                && (continuation || !self.bound && same(text, &self.mark.text));
            self.bound |= self.observing;
            if self.observing && !continuation {
                self.evidence.clear();
            }
            if self.bound && !self.observing {
                if self.mark.after.is_none_or(|after| step > after) {
                    self.evidence.observe_direct_user("agy", row);
                }
                self.end = Some(Err("unexpected_user_input".into()));
            }
            // Helpers go on meanwhile.
            self.calls.retain(|c| !c.step.helper.is_empty());
            self.waiting.retain(|step, _| {
                !step.helper.is_empty() || self.asked.as_ref().is_some_and(|a| a.step == *step)
            });
            self.replying = None;
            self.submitted = false;
            self.parts_offered = 0;
            self.stopped = false;
        }
        if !self.bound || self.end.is_some() {
            return Ok(());
        }
        if row["type"] != "SYSTEM_MESSAGE" {
            self.answer = None;
            self.fault = None;
        }
        self.step("", row)?;
        match row["type"].as_str().unwrap_or_default() {
            "PLANNER_RESPONSE" => {
                if self.observing && status == "DONE" {
                    if let Some(step) = crate::config::accounts::usage::agy_tokens(row) {
                        self.account_tokens.push(step);
                    }
                }
                let calls = list(&row["tool_calls"]).next().is_some();
                match status {
                    "CANCELED" => self.end = Some(Err("interrupted".into())),
                    "DONE" if !calls && !content.trim().is_empty() => {
                        self.answer = Some(content.into())
                    }
                    _ => {}
                }
            }
            "ERROR_MESSAGE" => {
                let why = row["error"].as_str().unwrap_or(content).trim();
                self.fault = Some(format!("engine_error: {why}"));
                self.idle.for_ms(false, 0);
                self.stuck.for_ms(false, 0);
            }
            _ => {}
        }
        Ok(())
    }

    /// The tool calls and results in a row of our conversation or of a helper's.
    fn step(&mut self, helper: &str, row: &Value) -> io::Result<()> {
        let at = row["step_index"].as_i64().ok_or(InvalidData)?;
        if helper.is_empty() && self.observing {
            self.evidence.observe("agy", row);
        }
        let content = row["content"].as_str().unwrap_or_default();
        let status = row["status"].as_str().unwrap_or_default();
        let step = |at| Step {
            helper: helper.into(),
            at,
        };
        match row["type"].as_str().unwrap_or_default() {
            "PLANNER_RESPONSE" => {
                self.calls.retain(|c| c.step.helper != helper);
                let calls = list(&row["tool_calls"]).zip(at + 1..);
                self.calls.extend(calls.map(|(call, at)| Call {
                    step: step(at),
                    name: call["name"].as_str().unwrap_or("unknown").into(),
                    args: call["args"].clone(),
                }));
                let calls = &self.calls;
                self.waiting
                    .retain(|step, _| calls.iter().any(|c| c.step == *step));
            }
            "GENERIC" => {
                let step = step(at);
                let call = self.calls.iter().find(|c| c.step == step);
                let name = call.map(|c| c.name.as_str()).unwrap_or_default();
                let told = call.and_then(|c| c.args["Recipient"].as_str());
                let help = match name {
                    HELP => tasks::helper(content),
                    // It works again.
                    TELL => told
                        .filter(|id| self.helpers.contains_key(*id))
                        .map(String::from),
                    _ => None,
                };
                let named = name == HELP && call.is_some_and(|c| screen::names(&c.args));
                let daemon = call
                    .is_some_and(|c| c.args["IsDaemon"] == true || c.args["IsDaemon"] == "true");
                let skipped = call.is_some_and(|c| c.name == ASK) && !answered(content);
                self.stopped |= status == "CANCELED";
                let denied = row["error"].as_str().is_some_and(denied);
                let ran = status != "CANCELED" || self.ran(&step);
                self.posed |= named;
                if let Some(id) = help {
                    let path = logs(&self.mark.store, &id);
                    self.tasks.add(&id);
                    self.helpers.entry(id).or_insert_with(|| Tail::new(path));
                }
                self.settle(&step, ran && !denied && !skipped);
                if helper.is_empty() {
                    self.tasks.result(content, daemon);
                }
                self.calls.retain(|c| c.step != step);
            }
            "SYSTEM_MESSAGE" => {
                // A confirmed task result prompts the planner to speak again.
                if self.tasks.notice(content) {
                    self.answer = None;
                }
            }
            _ => {}
        }
        Ok(())
    }

    /// Whether a canceled call had begun with our approval.
    fn ran(&self, step: &Step) -> bool {
        self.allowed.as_ref() == Some(step) && self.waiting.get(step).is_some_and(Option::is_some)
    }

    /// The engine took an answer for this step.
    fn settle(&mut self, step: &Step, approved: bool) {
        let waited = self.waiting.remove(step).is_some();
        if !self.settled.insert(step.clone()) && !waited {
            return;
        }
        let Some(asked) = &self.asked else {
            return;
        };
        let matches = |step: &Step| {
            self.calls
                .iter()
                .any(|c| c.step == *step && c.identity() == asked.identity)
        };
        if !matches(step) {
            return;
        }
        if asked.step != *step {
            // Two calls with one command look alike on the screen. If the other
            // one took the answer, the identifiers change places.
            if !self.waiting.contains_key(&asked.step) || !matches(&asked.step) {
                return;
            }
            self.swapped.insert(asked.step.clone(), step.clone());
        }
        if self.resolved.is_none() {
            if !approved {
                if let Some(reason) = self.reasons.remove(&asked.step) {
                    self.feedback.push(reason);
                    // It stops then, and nobody tells the one that waits for it.
                    self.tasks.remove(&step.helper);
                } else if asked.denied_live && self.pid != 0 {
                    // Deferred feedback was cancelled on ownership change before
                    // confirmation, but the denied live helper still stopped.
                    self.tasks.remove(&step.helper);
                }
            }
            self.resolved = Some(approved);
        }
    }

    /// Compare the open calls with the conversation database. It is ahead of the
    /// transcript, which keeps the order of the calls.
    fn poll_steps(&mut self) -> io::Result<()> {
        let native = self.mark.native.as_deref().unwrap_or_default();
        let mut spans: HashMap<&str, (i64, i64)> = HashMap::new();
        for Call { step, .. } in &self.calls {
            let span = spans.entry(&step.helper).or_insert((step.at, step.at));
            *span = (span.0.min(step.at), span.1.max(step.at));
        }
        let mut rows = Ok(vec![]);
        for (helper, (first, last)) in spans {
            let id = if helper.is_empty() { native } else { helper };
            let path = self.mark.store.join(format!("conversations/{id}.db"));
            rows = rows.and_then(|mut rows: Vec<_>| {
                let step = |at| Step {
                    helper: helper.into(),
                    at,
                };
                let found = steps(&path, first, last)?.into_iter();
                rows.extend(found.map(|(at, status, why)| (step(at), status, why)));
                Ok(rows)
            });
        }
        let stuck = self.unread.for_ms(rows.is_err(), 10_000);
        let rows =
            rows.map_err(|e: rusqlite::Error| match e.sqlite_error_code() {
                // Held or not yet written by the engine.
                Some(
                    ErrorCode::DatabaseBusy | ErrorCode::DatabaseLocked | ErrorCode::CannotOpen,
                ) if !stuck => io::Error::from(WouldBlock),
                _ => fail(
                    InvalidData,
                    "cannot read the state of the Antigravity conversation",
                ),
            })?;
        for (step, status, why) in &rows {
            match *status {
                WAITING => {
                    self.settled.remove(step);
                    self.waiting.insert(step.clone(), None);
                }
                _ if !self.waiting.contains_key(step) => {}
                // Only the result tells an answered question from a skipped one.
                _ if self.calls.iter().any(|c| c.step == *step && c.name == ASK) => {}
                RUNNING => {
                    let since = self.waiting.entry(step.clone()).or_default();
                    if since.get_or_insert_with(Instant::now).elapsed() >= GRACE {
                        self.settle(step, true);
                    }
                }
                DONE => self.settle(step, true),
                CANCELED => self.settle(step, self.ran(step)),
                FAILED => self.settle(step, !denied(why)),
                _ => {}
            }
        }
        Ok(())
    }

    /// The waiting call whose box has the keyboard, and the keys it accepts.
    fn current(&self, shown: &str) -> Option<(Step, Card, screen::Box)> {
        if !self.bound {
            return None;
        }
        let shown = screen::read(shown)?;
        // A box on a helper's page belongs to that helper, if its name is visible.
        let here = |c: &&Call| match shown.helper.as_deref() {
            Some("") => !c.step.helper.is_empty(),
            id => c.step.helper == id.unwrap_or_default(),
        };
        let open = || {
            self.calls
                .iter()
                .filter(here)
                .filter(|c| self.waiting.get(&c.step) == Some(&None))
                .filter(|c| (c.name == ASK) == shown.question)
        };
        let command = |c: &Call| screen::command(&c.name, &c.args);
        let fits: Vec<&Call> = open().filter(|c| shown.fits(&c.name, &c.args)).collect();
        let (call, proven) = match fits.first() {
            Some(first) => {
                // The box can be there before its call is known to wait. A page
                // could name another helper than the one it belongs to.
                let kin = |c: &&Call| c.step.helper.is_empty() == shown.helper.is_none();
                let mut open = self
                    .calls
                    .iter()
                    .filter(kin)
                    .filter(|c| !self.settled.contains(&c.step));
                let differs = |c: &Call| {
                    if c.step == first.step {
                        return false;
                    }
                    let different = c.step.helper != first.step.helper
                        || c.name != first.name
                        || c.args != first.args;
                    let other = c.args.to_string();
                    screen::mimics(&other) || different && here(&c) && shown.fits(&c.name, &c.args)
                };
                let named = shown.helper.as_deref() != Some("") && !self.posed;
                (
                    *first,
                    (named || shown.helper.is_none()) && !open.any(differs),
                )
            }
            None => (open().next()?, false),
        };
        let mut details = Map::new();
        for (name, key) in [
            ("cwd", "Cwd"),
            ("path", "Path"),
            ("bypass_sandbox", "BypassSandbox"),
            ("daemon", "IsDaemon"),
            ("questions", "questions"),
        ] {
            if !call.args[key].is_null() {
                details.insert(name.into(), call.args[key].clone());
            }
        }
        if !call.step.helper.is_empty() {
            details.insert("native_agent".into(), json!(call.step.helper));
        }
        if shown.question {
            details.insert("question".into(), json!(true));
        }
        details.insert("native_step".into(), json!(call.step.call()));
        details.insert("native_identity".into(), json!(call.identity()));
        let name = self.swapped.get(&call.step).unwrap_or(&call.step);
        let card = Card {
            call: name.call(),
            tool: call.name.clone(),
            command: command(call),
            proven: proven && (shown.question || shown.approve().is_some()),
            details: details.into(),
            labels: shown.question.then(|| {
                screen::labels(&call.args)
                    .into_iter()
                    .filter(|s| s != "approve_session")
                    .collect()
            }),
            shown: shown.shown(),
        };
        Some((call.step.clone(), card, shown))
    }

    /// End a turn on evidence other than its answer.
    fn settle_turn(&mut self, live: bool, shown: &str) {
        if self
            .replying
            .as_ref()
            .is_some_and(|(_, typist)| typist.late())
        {
            self.end = Some(Err("feedback_unconfirmed".into()));
            return;
        }
        let telling = !self.feedback.is_empty() || self.replying.is_some();
        let busy = !self.tasks.is_empty() || telling;
        let more = !self.tasks.is_empty()
            || !self.waiting.is_empty()
            || live && (telling || self.visiting);
        if let (Some(text), false) = (&self.answer, more) {
            self.end = Some(Ok(text.clone()));
            return;
        }
        // The engine retries after some errors, so wait for a later row.
        if let (Some(why), true) = (
            &self.fault,
            self.faulted.for_ms(self.fault.is_some(), 60_000) || !live,
        ) {
            self.end = Some(Err(why.clone()));
            return;
        }
        // A pending native error still awaiting the retry window must not be
        // replaced by a screen-only diagnostic. Reset screen timers so stale
        // durations never fire immediately after recovery.
        if self.fault.is_some() {
            self.idle.for_ms(false, 0);
            self.stuck.for_ms(false, 0);
            return;
        }
        if !live {
            return;
        }
        let idle = screen::composer(shown).is_some_and(|text| text.is_empty());
        let quiet = self.idle.for_ms(self.bound && idle && !busy, 5000);
        let late = !self.bound && self.typist.late();
        let stuck = screen::blocked(shown, self.bound);
        let stuck_long = self.stuck.for_ms(stuck.is_some(), 2000);
        if quiet {
            // A refused request or an interrupt leaves no row behind.
            self.end = Some(Err(screen::reason(shown)));
        } else if let (Some(why), true) = (stuck, stuck_long) {
            self.end = Some(Err(why.into()));
        } else if late {
            self.end = Some(Err("follow_up_unconfirmed".into()));
        }
    }

    fn input(&mut self, shown: &str) -> Option<String> {
        let composer = screen::composer(shown);
        let ready = composer.as_deref() == Some("");
        if let Some(keys) = self.visit(shown) {
            return Some(keys);
        }
        if screen::read(shown).is_some() || self.visiting || !self.waiting.is_empty() {
            return None;
        }
        if !self.bound {
            return self
                .typist
                .offer(&parts(&self.mark.text), ready, composer.as_deref());
        }
        // A denial stops the engine. Resume even when no reason was supplied.
        if self.replying.is_none() && !self.feedback.is_empty() {
            let mut text = std::mem::take(&mut self.feedback).join("\n");
            if self.stopped {
                text +=
                    "\nThis also cancelled other calls of that step. Repeat those still needed.";
            }
            self.replying = Some((text, Typist::default()));
        }
        let (text, typist) = self.replying.as_mut()?;
        let keys = typist.offer(&parts(text), ready, composer.as_deref())?;
        self.submitted |= keys.ends_with('\r') && keys != "\r";
        Some(keys)
    }

    /// Keys that open the page where a helper waits for an answer, or leave it.
    fn visit(&mut self, shown: &str) -> Option<String> {
        let waits =
            |(step, since): (&Step, &Option<Instant>)| !step.helper.is_empty() && since.is_none();
        let wanted = self.waiting.iter().any(waits);
        let settling = |at: Instant| at.elapsed() < Duration::from_millis(1500);
        if self.turned.is_some_and(settling) || screen::read(shown).is_some() {
            return None;
        }
        // A person may read that page as well.
        self.visiting &= screen::visiting(shown);
        if !wanted && !self.visiting {
            return None;
        }
        self.visiting = true;
        self.turned = Some(Instant::now());
        Some(turn(wanted))
    }
}

/// `A1: Beta`, but not the result of Escape.
fn answered(content: &str) -> bool {
    content
        .lines()
        .any(|l| l.starts_with("A1: ") && l != "A1: User Skipped")
}
fn denied(why: &str) -> bool {
    why.contains("user denied permission")
}
fn steps(path: &Path, first: i64, last: i64) -> rusqlite::Result<Vec<(i64, i64, String)>> {
    let flags = OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX;
    let db = Connection::open_with_flags(path, flags)?;
    db.busy_timeout(Duration::from_millis(50))?;
    let mut query =
        db.prepare("SELECT idx,status,error_details FROM steps WHERE idx BETWEEN ?1 AND ?2")?;
    let rows = query.query_map([first, last], |row| {
        let why: Option<Vec<u8>> = row.get(2)?;
        let why = String::from_utf8_lossy(&why.unwrap_or_default()).into_owned();
        Ok((row.get(0)?, row.get(1)?, why))
    })?;
    rows.collect()
}

impl super::Adapter for Agy {
    fn launch(
        &mut self,
        profile: &Value,
        spawn: &Value,
        runs: &Path,
        binding: &Binding,
    ) -> io::Result<SpawnRequest> {
        if super::strings(&profile["args"]).any(crate::config::accounts::agy_reserved) {
            return Err(fail(InvalidInput, "reserved Antigravity argument"));
        }
        let _guard = crate::config::accounts::agy_launch(profile)?;
        let bypass = bypass(spawn, profile)?;
        let mut launch = Launch::new(profile, spawn, runs, binding)?;
        launch.mark.store = launch.home.join(".gemini/antigravity-cli");
        launch.mark.after = Some(-1);
        for name in [
            "AGY_CLI_DISABLE_AUTO_UPDATE",
            "ANTIGRAVITY_DISABLE_TELEMETRY",
        ] {
            launch.env.insert(name.into(), "1".into());
        }
        // Its commands run in `powershell`, which it looks up by name.
        let windows = launch.env.get("SystemRoot").cloned().unwrap_or_default();
        let path = launch.env.entry("PATH".into()).or_default();
        path.push_str(&format!(";{windows}\\System32\\WindowsPowerShell\\v1.0"));
        // These settings hold for this process and are not saved.
        let mut settings = if bypass {
            launch.push(&["--dangerously-skip-permissions"]);
            json!({})
        } else {
            // `--mode auto` falls back to default before sign-in ends;
            // `--settings` applies agentMode after sign-in, before turn one,
            // and clamps `always-proceed` when bypass is off.
            session_settings(&launch.mark.store)?
        };
        settings["trustedWorkspaces"] = json!([launch.cwd]);
        // It would take the place of the composer.
        settings["showFeedbackSurvey"] = json!(false);
        launch.push(&["--no-server", "--settings", &settings.to_string()]);
        let level = setting(spawn, profile, "thinking_level");
        if let Some(model) = setting(spawn, profile, "model") {
            let (base, suffix) = model
                .rsplit_once('-')
                .filter(|(_, s)| matches!(*s, "low" | "medium" | "high" | "xhigh"))
                .map_or((model, None), |(base, s)| (base, Some(s)));
            let level = spawn["thinking_level"].as_str().or(suffix).or(level);
            match level {
                Some(value @ ("low" | "medium" | "high" | "xhigh")) => {
                    launch.push(&["--model", &format!("{base}-{value}")])
                }
                Some(_) => return Err(InvalidInput.into()),
                None => launch.push(&["--model", base]),
            }
        } else if let Some(level @ ("low" | "medium" | "high" | "xhigh")) = level {
            launch.push(&["--effort", level]);
        } else if level.is_some() {
            return Err(InvalidInput.into());
        }
        launch.push(&super::strings(&profile["args"]).collect::<Vec<_>>());
        let mut next = Self {
            instance: binding.session_instance.clone(),
            root: launch.root.clone(),
            program: launch.argv[0]
                .rsplit(['/', '\\'])
                .next()
                .unwrap_or_default()
                .into(),
            started: now_ms(),
            ..Self::default()
        };
        if let Some(id) = launch.resume(spawn, runs)? {
            let path = logs(&launch.mark.store, &id);
            if !path.is_file() {
                return Err(fail(
                    NotFound,
                    "Antigravity no longer has this conversation",
                ));
            }
            let tail = Tail::resume(path, |row| {
                let at = row["step_index"].as_i64().ok_or(InvalidData)?;
                launch.mark.after = launch.mark.after.max(Some(at));
                Ok(())
            })?;
            launch.mark.offset = tail.offset();
            launch.push(&[&format!("--conversation={id}")]);
            next.tail = Some(tail);
            next.resumed = true;
        }
        // A command line holds 32K characters, more of them for quotes and
        // backslashes. The composer takes longer texts.
        let text = launch.mark.text.clone();
        if !text.is_empty()
            && text.encode_utf16().count() + text.matches(['"', '\\']).count() < 28 * 1024
        {
            launch.push(&["-i", &text]);
            next.typist = Typist::started();
        }
        launch.mark.save(&launch.root)?;
        next.mark = launch.mark.clone();
        *self = next;
        Ok(launch.finish(binding))
    }

    fn observe(&mut self, binding: &Binding, pid: u32, screen: &str) -> io::Result<Value> {
        self.check(binding)?;
        self.proposed = None;
        if self.refused {
            let mut out = Map::new();
            out.insert(
                "error".into(),
                json!(if self.parts_offered > 1 {
                    "follow_up_unconfirmed"
                } else if self.bound {
                    "input_refused"
                } else {
                    "follow_up_failed"
                }),
            );
            out.insert("draft".into(), json!(true));
            let state = if self.submitted || self.parts_offered > 1 {
                "unconfirmed"
            } else {
                "failed"
            };
            let mut batch = Vec::new();
            for mut fact in std::mem::take(&mut self.explaining) {
                if fact["state"].is_null() {
                    fact["state"] = json!(state);
                }
                batch.push(fact);
            }
            match batch.len() {
                0 => {}
                1 => {
                    out.insert("feedback".into(), batch.remove(0));
                }
                _ => {
                    out.insert("feedback".into(), Value::Array(batch));
                }
            }
            return Ok(Report::seal(binding, out));
        }
        if pid == 0 {
            self.pid = 0;
        } else if pid != self.pid {
            // The CLI is one process. Anything else in its place is not our engine.
            if job_tree::process_name(pid).is_some_and(|n| !n.eq_ignore_ascii_case(&self.program)) {
                return Err(fail(InvalidData, "another program runs in this terminal"));
            }
            self.pid = pid;
        }
        if pid != 0 && !self.bound && self.end.is_none() && (self.tail.is_none() || self.resumed) {
            self.attach()?;
        }
        self.read()?;
        if self.end.is_none() && (pid != 0 || self.asked.is_some() && self.resolved.is_none()) {
            if pid == 0 {
                if let Some(asked) = &self.asked {
                    self.waiting.entry(asked.step.clone()).or_default();
                }
            }
            self.poll_steps()?;
        }
        let mut out = Map::new();
        if !self.told_native && (self.bound || pid == 0) {
            if let Some(native) = &self.mark.native {
                out.insert("native_session".into(), json!(native));
                self.told_native = true;
            }
        }
        if let Some(approved) = self.resolved.take() {
            let Some(asked) = self.asked.take() else {
                return Err(InvalidData.into());
            };
            self.report = Report::default();
            let mut fact = json!({"call_id":asked.call,"approved":approved});
            match asked.reason.filter(|_| !approved) {
                Some(Reason::Continue(origin))
                    if !self.feedback.is_empty() && self.end.is_none() =>
                {
                    self.explaining.push(origin);
                    fact["feedback"] = json!("unconfirmed");
                }
                Some(Reason::Skipped(text)) => {
                    fact["feedback_text"] = json!(format!("Question skipped. Reason: {text}"))
                }
                Some(Reason::Continue(_) | Reason::Cancelled) => fact["feedback"] = json!("failed"),
                Some(Reason::Unknown) => fact["feedback"] = json!("unconfirmed"),
                None => {}
            }
            out.insert("resolved".into(), fact);
        }
        if self.end.is_none() && (pid == 0 || !out.contains_key("resolved")) {
            self.settle_turn(pid != 0, screen);
            if pid != 0 && self.end.is_none() {
                let native = self.mark.native.clone().unwrap_or_default();
                let card = self.current(screen).map(|(step, card, _)| (step, card));
                let request = card
                    .as_ref()
                    .map(|(_, card)| card.request(binding, &native, pid, pid));
                // The next card waits for the result of this one.
                let proven = self.waiting.values().all(Option::is_none);
                let new = proven && self.report.card(&mut out, request);
                if let (true, Some((step, card))) = (new, card) {
                    let prev = self.asked.take().filter(|a| a.step == step);
                    let (reason, denied_live) = match prev {
                        Some(a) => (a.reason, a.denied_live),
                        None => (None, false),
                    };
                    self.asked = Some(Asked {
                        reason,
                        denied_live,
                        step,
                        call: card.call,
                        identity: card.details["native_identity"]
                            .as_str()
                            .unwrap_or_default()
                            .into(),
                    });
                }
                // The last paste already includes Enter. Never guess that it was lost.
                if let Some(text) = self.input(screen).map(|keys| typed(&keys)) {
                    if !self.visiting {
                        self.parts_offered += 1;
                    }
                    self.proposed = Some((text.clone(), None));
                    self.input_id += 1;
                    out.insert("input_id".into(), json!(self.input_id));
                    out.insert("input".into(), json!(text));
                }
            }
        }
        self.evidence
            .append(&binding.session_instance, &binding.turn_id, &mut out);
        if !self.told_end {
            if let Some(end) = &self.end {
                let (name, text) = match end {
                    Ok(text) => ("final_response", text.as_str()),
                    Err(text) => ("error", cut(text)),
                };
                out.insert(name.into(), json!(text));
                if name == "error"
                    && matches!(text, "feedback_unconfirmed" | "follow_up_unconfirmed")
                {
                    out.insert("draft".into(), json!(true));
                }
                self.told_end = true;
            }
        }
        // Explanations are later updates to already resolved refusals.
        if self.end.is_some() {
            let state = if self.submitted || self.parts_offered > 1 {
                "unconfirmed"
            } else {
                "failed"
            };
            for fact in &mut self.explaining {
                if fact["state"].is_null() {
                    fact["state"] = json!(state);
                }
            }
        }
        let mut ready = Vec::new();
        let mut remaining = Vec::with_capacity(self.explaining.len());
        for fact in std::mem::take(&mut self.explaining) {
            if fact["state"].is_string() {
                ready.push(fact);
            } else {
                remaining.push(fact);
            }
        }
        self.explaining = remaining;
        match ready.len() {
            0 => {}
            1 => {
                out.insert("feedback".into(), ready.remove(0));
            }
            _ => {
                out.insert("feedback".into(), Value::Array(ready));
            }
        }
        if self.mark.native.is_some() && !self.account_tokens.is_empty() {
            out.insert(
                "account_tokens".into(),
                json!(std::mem::take(&mut self.account_tokens)),
            );
        }
        Ok(Report::seal(binding, out))
    }

    fn respond(
        &mut self,
        binding: &Binding,
        request: &Value,
        decision: &str,
        screen: &str,
    ) -> io::Result<Vec<u8>> {
        self.check(binding)?;
        self.read()?;
        self.poll_steps()?;
        let native = self.mark.native.clone().unwrap_or_default();
        let stale = || fail(NotFound, "the request is no longer open on the screen");
        let (step, card, shown) = self.current(screen).ok_or_else(stale)?;
        let now = card.request(binding, &native, self.pid, self.pid);
        if self.end.is_some()
            || self.resolved.is_some()
            || self.refused
            || !self.asked.as_ref().is_some_and(|asked| asked.step == step)
            || now["command"] != request["command"]
            || now["tool"] != request["tool"]
            || now["call_id"] != request["call_id"]
            || now["option_digest"] != request["option_digest"]
        {
            return Err(stale());
        }
        if !super::strings(&now["options"]).any(|o| o == decision) {
            return Err(fail(InvalidInput, "the request does not offer this"));
        }
        let claim = &request["claim"];
        let reason = claim["deny_reason"]
            .as_str()
            .map(clean)
            .filter(|why| decision == "deny" && !why.is_empty());
        let keys = match (decision, shown.question) {
            ("deny", question) => {
                let key = match shown.deny() {
                    Some(key) if !question => key.to_string(),
                    None if shown.helper.is_some() => {
                        return Err(super::Refusal::HelperHidden.error())
                    }
                    _ => ESCAPE.into(),
                };
                if !question {
                    let why = reason
                        .as_ref()
                        .map_or_else(String::new, |why| format!(": {why}"));
                    let tool = &card.tool;
                    let text = match step.helper.as_str() {
                        "" => format!("The request to use {tool} (step {}) was denied{why}.", step.at),
                        id => format!("The subagent {id} stopped, because its request to use {tool} was denied{why}."),
                    };
                    self.reasons
                        .insert(step.clone(), text + " Go on without it.");
                }
                key
            }
            ("approve", false) => {
                self.allowed = Some(step.clone());
                shown.approve().ok_or_else(stale)?.to_string()
            }
            ("answer", true) => {
                let text = claim["text"].as_str().map(clean).unwrap_or_default();
                match shown.key(&text).filter(|k| Some(*k) != shown.write_in()) {
                    Some(key) => key.to_string(),
                    None if text.is_empty() => return Err(InvalidInput.into()),
                    None => format!("{}{}\r", shown.write_in().ok_or_else(stale)?, paste(&text)),
                }
            }
            (label, _) => shown.key(label).ok_or_else(stale)?.to_string(),
        };
        if let Some(asked) = self.asked.as_mut().filter(|a| a.step == step) {
            if decision == "deny" && !shown.question {
                asked.denied_live = true;
            }
            asked.reason = reason.map(|why| {
                    if shown.question {
                        Reason::Skipped(why)
                    } else {
                        Reason::Continue(json!({"actor":claim["actor"],"command_id":claim["command_id"],"call_id":card.call}))
                    }
                });
        }
        self.turned = Some(Instant::now());
        let keys = typed(&keys);
        self.proposed = Some((keys.clone(), Some(step)));
        Ok(keys.into_bytes())
    }

    fn steer(&mut self, b: &Binding, _: &str, text: &str, shown: &str) -> io::Result<Vec<u8>> {
        self.check(b)?;
        if self.end.is_none()
            && self.bound
            && self.waiting.is_empty()
            && !self.visiting
            && self.replying.is_none()
            && screen::read(shown).is_none()
            && screen::composer(shown).as_deref() == Some("")
        {
            self.interjections
                .stage_encoded(text, |s| typed(&format!("{}\r", paste(s))))
        } else {
            Err(ResourceBusy.into())
        }
    }
    fn follow_up(&mut self, binding: &Binding, text: &str) -> io::Result<Vec<u8>> {
        if self.instance != binding.session_instance
            || self.mark.session != binding.session_id
            || self.mark.turn == binding.turn_id
        {
            return Err(InvalidInput.into());
        }
        if self.mark.text.is_empty() {
            self.mark.start_idle_turn(&self.root, binding, text)?;
            return Ok(vec![]);
        }
        if self.end.is_none() || self.tail.is_none() {
            return Err(fail(ResourceBusy, "Antigravity is still in another turn"));
        }
        self.read()?;
        let mark = Mark {
            turn: binding.turn_id.clone(),
            text: message(text),
            offset: self.tail.as_ref().map_or(0, Tail::offset),
            after: self.seen.max(self.mark.after),
            agents: self.helpers.keys().map(|id| (id.clone(), 0)).collect(),
            jobs: self.tasks.snapshot(),
            ..self.mark.clone()
        };
        mark.save(&self.root)?;
        let calls = std::mem::take(&mut self.calls).into_iter();
        // Everything else describes the previous turn.
        *self = Self {
            instance: std::mem::take(&mut self.instance),
            root: std::mem::take(&mut self.root),
            program: std::mem::take(&mut self.program),
            mark,
            started: self.started,
            pid: self.pid,
            tail: self.tail.take(),
            seen: self.seen,
            // One that is still at work can ask in this turn as well.
            helpers: std::mem::take(&mut self.helpers),
            posed: self.posed,
            tasks: std::mem::take(&mut self.tasks),
            visiting: self.visiting,
            calls: calls.filter(|c| !c.step.helper.is_empty()).collect(),
            told_native: self.told_native,
            ..Self::default()
        };
        Ok(vec![])
    }

    fn extra(&mut self, binding: &Binding, command: &Value) -> io::Result<Value> {
        self.check(binding)?;
        match command["action"].as_str() {
            Some("input_refused") => {
                if binding.session_id != self.mark.session {
                    return Err(InvalidInput.into());
                }
                if self.interjections.rollback(&command["input"]) {
                    return Ok(json!({}));
                }
                let (_, answer) = self
                    .proposed
                    .take_if(|(keys, _)| command["input"] == *keys)
                    .ok_or(InvalidInput)?;
                if let Some(step) = answer {
                    self.reasons.remove(&step);
                    self.allowed.take_if(|s| *s == step);
                    if let Some(asked) = self.asked.as_mut() {
                        asked.reason = None;
                        asked.denied_live = false;
                    }
                } else {
                    self.refused = true;
                    if !self.visiting {
                        self.submitted = false;
                    }
                }
                Ok(json!({}))
            }
            Some("cancel_feedback") => {
                self.feedback.clear();
                self.reasons.clear();
                if let Some(asked) = &mut self.asked {
                    if asked.reason.is_some() {
                        asked.reason = Some(Reason::Cancelled);
                    }
                }
                if self.replying.as_ref().is_some_and(|(_, t)| t.untyped()) {
                    self.replying = None;
                }
                if self.replying.is_none() {
                    for fact in &mut self.explaining {
                        if fact["state"].is_null() {
                            fact["state"] = json!("failed");
                        }
                    }
                }
                Ok(json!({}))
            }
            Some("interrupt") if !self.bound || self.end.is_some() => {
                Err(fail(InvalidInput, "Antigravity is not in a turn"))
            }
            Some("interrupt") if self.answer.is_some() => Err(fail(
                Unsupported,
                "only background tasks of the turn still run",
            )),
            // Escape would only leave that page.
            Some("interrupt") if self.visiting => {
                Err(fail(Unsupported, "a request of a subagent is open"))
            }
            Some("interrupt") => {
                let screen = command["screen"]
                    .as_str()
                    .filter(|s| !s.trim().is_empty())
                    .ok_or(Unsupported)?;
                self.read()?;
                self.poll_steps()?;
                if self.end.is_some()
                    || self.answer.is_some()
                    || !self.waiting.is_empty()
                    || self.asked.is_some()
                    || screen::visiting(screen)
                    || screen::read(screen).is_some()
                    || screen.contains("↑/↓ Navigate")
                {
                    return Err(Unsupported.into());
                }
                Ok(json!({"input":ESCAPE}))
            }
            _ => Err(Unsupported.into()),
        }
    }

    fn recover(&mut self, runs: &Path, binding: &Binding, saved: &Value) -> io::Result<()> {
        let root = runs.join(&binding.session_instance);
        let mark = Mark::recover(&root, binding)?;
        let native = mark.native.clone().ok_or(NotFound)?;
        let tail = mark.tail(logs(&mark.store, &native))?;
        let request = &saved["request"];
        let details = &request["details"];
        let asked = details["native_step"]
            .as_str()
            .and_then(Step::parse)
            .and_then(|step| {
                Some(Asked {
                    step,
                    call: request["call_id"].as_str()?.into(),
                    identity: details["native_identity"].as_str()?.into(),
                    reason: request["claim"]["deny_reason"]
                        .is_string()
                        .then_some(Reason::Unknown),
                    denied_live: false,
                })
            });
        let mut next = Self {
            instance: binding.session_instance.clone(),
            root,
            mark,
            tail: Some(tail),
            asked,
            ..Self::default()
        };
        for id in next.mark.agents.keys() {
            if !tasks::valid_helper(id) {
                return Err(InvalidData.into());
            }
            next.helpers
                .insert(id.clone(), Tail::new(logs(&next.mark.store, id)));
        }
        for job in &next.mark.jobs {
            next.tasks.add(job);
        }
        if let Some(asked) = &next.asked {
            next.waiting.insert(asked.step.clone(), None);
            if request["claim"]["decision"] == "approve" {
                next.allowed = Some(asked.step.clone());
            }
        }
        *self = next;
        Ok(())
    }

    fn poll(&self) -> Option<Duration> {
        let soon = !self.bound || self.asked.is_some() || !self.calls.is_empty();
        Some(Duration::from_millis(if soon { 250 } else { 1000 }))
    }

    fn take_feed(&mut self) -> Vec<Value> {
        self.evidence.take_feed()
    }
}

#[cfg(test)]
#[path = "../../insights/checks/agy.rs"]
mod insights_native;
