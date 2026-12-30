//! Claude Code adapter. The turn is read from Claude's own transcript, an
//! approval travels through its PermissionRequest hook, and nothing here
//! decides, stores or repeats one.
mod bridge;
mod launch;
mod policy;
mod transcript;

pub use bridge::hook;

use super::{Adapter, Features};
use crate::contract::{digest, Binding};
use bridge::{Ask, Bridge};
use conpty_session::SpawnRequest;
use launch::{refuse, text};
use serde_json::{json, Value};
use std::{
    collections::{HashMap, VecDeque},
    env, fs, io,
    path::{Path, PathBuf},
    time::{Duration, Instant},
};
use transcript::{dense, Record};

pub const FEATURES: Features = Features {
    follow_up: true,
    resume: true,
    interrupt: true,
    interactive: false,
    reserved: launch::RESERVED,
};
/// A hook can be faster than the record of its call, and of an equal one.
const SETTLED: Duration = Duration::from_millis(250);
/// After this a request is shown even if no call on record explains it.
const UNMATCHED: Duration = Duration::from_secs(3);
/// How long an answer without evidence may keep the next request waiting.
const PATIENCE: Duration = Duration::from_secs(2);
/// How long the composer may take to show a message, and Claude to record it.
const TYPING: Duration = Duration::from_secs(20);
/// How long a start dialog has to stay.
const DIALOG: Duration = Duration::from_secs(1);
/// How long an interrupt may take before another one is typed.
const ESC: Duration = Duration::from_secs(3);

pub fn create() -> Box<dyn Adapter> {
    Box::new(Claude::default())
}

/// The program that Claude starts as its hook: this Hub.
fn program() -> io::Result<PathBuf> {
    #[cfg(test)]
    if let Some(hub) = env::var_os("HUB_CLAUDE_HOOK") {
        return Ok(hub.into());
    }
    env::current_exe()
}

#[derive(Default)]
struct Claude {
    live: Option<Live>,
}

/// One native permission request, from its hook to its native outcome.
struct Card {
    /// Absent after a restart, when only the outcome can still be read.
    ask: Option<Ask>,
    since: Instant,
    agent: Option<String>,
    /// The name of a request that no single native call can be proven to be.
    own: String,
    /// The calls on record that it can be. Equal ones cannot be told apart.
    calls: Vec<String>,
    value: Value,
    sent: Option<(bool, Instant)>,
    reason: bool,
}
impl Card {
    fn new(ask: Ask) -> Self {
        Self {
            agent: ask.payload["agent_id"].as_str().map(str::to_owned),
            ask: Some(ask),
            since: Instant::now(),
            own: crate::contract::id("claude-perm-"),
            calls: vec![],
            value: Value::Null,
            sent: None,
            reason: false,
        }
    }
    fn gone(&self) -> bool {
        self.ask.as_ref().is_none_or(Ask::gone)
    }
    fn is(&self, call: &str) -> bool {
        self.value["call_id"] == call
    }
    /// Whether both ask for the same, so that only their hooks differ.
    fn equals(&self, other: &Self) -> bool {
        let subject = |card: &Self| {
            let p = &card.ask.as_ref()?.payload;
            Some(["agent_id", "tool_name", "tool_input"].map(|key| p[key].clone()))
        };
        self.own != other.own && subject(self) == subject(other)
    }
}

/// A follow-up on its way through the composer.
struct Typing {
    pending_paste: Option<String>,
    since: Instant,
    shown: Option<(String, Instant)>,
    entered: bool,
}

struct Live {
    binding: Binding,
    root: PathBuf,
    projects: PathBuf,
    cwd: String,
    native: String,
    pid: u32,
    transcript: Option<PathBuf>,
    main: Record,
    agents: HashMap<String, (PathBuf, Record)>,
    bridge: Option<Bridge>,
    /// Hooks whose call has not been found in the transcript yet.
    early: Vec<Card>,
    cards: VecDeque<Card>,
    resolved: Option<Value>,
    trace: Option<Value>,
    typing: Option<Typing>,
    proposed: Option<String>,
    refused: bool,
    esc: Option<Instant>,
    cleared: bool,
    /// Whether the first prompt is on record, so that no dialog precedes it.
    started: bool,
    dialog: Option<(&'static str, Instant)>,
    /// A review: one turn, and void unless Claude's record proves that the
    /// model was offered no tool and tried none.
    review: bool,
}

/// The conversation file, below whichever project directory Claude chose.
fn find(projects: &Path, native: &str) -> io::Result<Option<PathBuf>> {
    let entries = match fs::read_dir(projects) {
        Err(e) if e.kind() == io::ErrorKind::NotFound => return Ok(None),
        other => other?,
    };
    let mut found = None;
    for entry in entries {
        let file = entry?.path().join(format!("{native}.jsonl"));
        if file.is_file() && found.replace(file).is_some() {
            return Err(io::ErrorKind::InvalidData.into());
        }
    }
    Ok(found)
}
/// The transcript of a subagent. One that a workflow started lies deeper.
fn agent_file(dir: &Path, name: &str, depth: usize) -> Option<PathBuf> {
    let file = dir.join(name);
    if file.is_file() {
        return Some(file);
    }
    let below = fs::read_dir(dir).ok().filter(|_| depth > 0)?;
    below
        .flatten()
        .filter(|entry| entry.file_type().is_ok_and(|kind| kind.is_dir()))
        .find_map(|entry| agent_file(&entry.path(), name, depth - 1))
}
fn plain(id: &str) -> bool {
    !id.is_empty()
        && id
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b"_-".contains(&b))
}

/// What the reader must see to decide. A shell call that carries more than
/// its command is shown whole.
fn shown(tool: &str, input: &Value) -> String {
    let known = ["command", "description", "timeout", "run_in_background"];
    match input["command"].as_str() {
        Some(command)
            if matches!(tool, "Bash" | "PowerShell")
                && input
                    .as_object()
                    .is_some_and(|o| o.keys().all(|k| known.contains(&k.as_str()))) =>
        {
            command.into()
        }
        _ => input.to_string(),
    }
}
/// Whether the hook told everything that a person has to see.
fn whole(p: &Value) -> bool {
    let text = |v: &Value| v.as_str().is_some_and(|s| !s.trim().is_empty());
    let shell = matches!(p["tool_name"].as_str(), Some("Bash" | "PowerShell"));
    p["incomplete"] == false
        && matches!(p["command_truncated"], Value::Null | Value::Bool(false))
        && text(&p["tool_name"])
        && p["tool_input"].is_object()
        && (!shell || text(&p["tool_input"]["command"]))
        && p["cwd"]
            .as_str()
            .is_some_and(|dir| Path::new(dir).is_absolute())
        && (p["tool_use_id"].is_null() || text(&p["tool_use_id"]))
}
/// Whether a hook shows the input of this call. Claude resolves the path of a
/// file tool before it asks, but records what the model wrote.
fn same_input(call: &Value, p: &Value) -> bool {
    let (Some(call), Some(hook)) = (call.as_object(), p["tool_input"].as_object()) else {
        return false;
    };
    let cwd = Path::new(p["cwd"].as_str().unwrap_or_default());
    let full = |path: &Value| {
        let path = std::path::absolute(cwd.join(path.as_str()?)).ok()?;
        Some(path.to_string_lossy().to_lowercase())
    };
    call.len() == hook.len()
        && call.iter().all(|(key, value)| {
            let path = matches!(key.as_str(), "file_path" | "notebook_path" | "path");
            hook.get(key).is_some_and(|other| {
                other == value || path && full(value).is_some_and(|a| full(other) == Some(a))
            })
        })
}
/// The text in Claude's composer, between the last two rules of the screen.
fn composer(screen: &str) -> Option<String> {
    let rows = screen.lines().map(str::trim).collect::<Vec<_>>();
    let mut rules = (0..rows.len()).rev().filter(|&at| rule(rows[at]));
    let (end, start) = (rules.next()?, rules.next()?);
    let text = rows[start + 1..end].join(" ");
    let text = text.strip_prefix('>').or(text.strip_prefix('❯'))?;
    Some(dense(text))
}
fn rule(row: &str) -> bool {
    row.len() > 60 && row.chars().all(|c| c == '─')
}
/// A dialog that comes before the turn and that no hook can answer.
fn blocked(screen: &str) -> Option<&'static str> {
    screen.lines().find_map(|row| {
        let row = row.trim_start_matches(|c: char| " ❯>.".contains(c) || c.is_ascii_digit());
        let starts = |list: &[&str]| list.iter().any(|text| row.starts_with(text));
        if starts(&["Yes, I trust", "Yes, add it"]) {
            Some("workspace_untrusted")
        } else if starts(&[
            "Select login method",
            "Choose the text style",
            "Allow external CLAUDE.md file imports?",
        ]) {
            Some("engine_setup_required")
        } else {
            None
        }
    })
}

impl Live {
    fn new(b: &Binding, runs: &Path, projects: PathBuf, cwd: &str, native: &str) -> Self {
        Self {
            binding: b.clone(),
            root: runs.join(&b.session_instance),
            projects,
            cwd: cwd.into(),
            native: native.into(),
            pid: 0,
            transcript: None,
            main: Record::new(native, false),
            agents: HashMap::new(),
            bridge: None,
            early: Vec::new(),
            cards: VecDeque::new(),
            resolved: None,
            trace: None,
            typing: None,
            proposed: None,
            refused: false,
            esc: None,
            cleared: false,
            started: false,
            dialog: None,
            review: false,
        }
    }
    /// Which conversation this is, and where and with what the current turn
    /// starts, for a Hub that has to read it again or to continue it.
    fn save(&self) -> io::Result<()> {
        let state = json!({"v":2,"native_session":self.native,"projects":self.projects,
            "cwd":self.cwd,"transcript":self.transcript,"turn_id":self.binding.turn_id,
            "offset":self.main.offset(),"input":self.main.words,"toolless":self.review});
        let temp = self.root.join("claude.json.tmp");
        fs::write(&temp, state.to_string())?;
        fs::rename(temp, self.root.join("claude.json"))
    }

    fn refresh(&mut self) -> io::Result<()> {
        if self.transcript.is_none() {
            self.transcript = find(&self.projects, &self.native)?;
            if self.transcript.is_some() {
                self.save().inspect_err(|_| self.transcript = None)?;
            }
        }
        let Some(path) = self.transcript.clone() else {
            return Ok(());
        };
        self.main.read(&path)?;
        while let Some(ask) = self.bridge.as_ref().and_then(Bridge::next) {
            let agent = &ask.payload["agent_id"];
            if !ask.started_by(self.pid)
                || ask.payload["session_id"] != self.native
                || !(agent.is_null() || agent.as_str().is_some_and(plain))
            {
                self.trace = Some(json!({"rejected_hook":ask.pid}));
                continue;
            }
            self.early.push(Card::new(ask));
        }
        let waiting = self.early.iter().chain(&self.cards);
        let agents = waiting
            .filter_map(|card| card.agent.clone())
            .collect::<Vec<_>>();
        let below = path.with_extension("").join("subagents");
        for agent in agents {
            if !self.agents.contains_key(&agent) {
                let name = format!("agent-{agent}.jsonl");
                let Some(file) = agent_file(&below, &name, 2) else {
                    continue;
                };
                let record = Record::new(&self.native, true);
                self.agents.insert(agent.clone(), (file, record));
            }
            let (file, record) = self.agents.get_mut(&agent).expect("just added");
            record.read(file)?;
        }
        self.settle();
        self.early.retain(|card| !card.gone());
        for card in std::mem::take(&mut self.early) {
            let age = card.since.elapsed();
            let known = !self.matches(&card).is_empty() && age >= SETTLED;
            if known || age >= UNMATCHED {
                self.cards.push_back(card);
            } else {
                self.early.push(card);
            }
        }
        // An equal request that came later makes an open one ambiguous.
        for at in 0..self.cards.len() {
            let card = &self.cards[at];
            if card.ask.is_none() {
                continue;
            }
            let (calls, value) = match card.sent {
                None => self.describe(card),
                Some(_) if card.calls.is_empty() => (self.matches(card), card.value.clone()),
                Some(_) => continue,
            };
            (self.cards[at].calls, self.cards[at].value) = (calls, value);
        }
        Ok(())
    }
    fn stopping(&self) -> bool {
        self.esc.is_some() && self.main.outcome().is_none()
    }
    fn record(&self, agent: Option<&str>) -> Option<&Record> {
        agent.map_or(Some(&self.main), |agent| Some(&self.agents.get(agent)?.1))
    }
    /// The undecided calls on record that this hook can speak of: with the same
    /// tool, input and agent, in this turn, and with its name if it gives one.
    fn matches(&self, card: &Card) -> Vec<String> {
        let p = card.ask.as_ref().map(|ask| &ask.payload);
        let (Some(p), Some(record)) = (p, self.record(card.agent.as_deref())) else {
            return vec![];
        };
        if !self.main.knows(&p["prompt_id"]) {
            return vec![];
        }
        let taken = |id: &str| self.cards.iter().any(|c| c.sent.is_some() && c.is(id));
        let open = record.calls.iter().filter(|call| {
            call.ruled.is_none()
                && p["tool_name"] == call.tool
                && (p["tool_use_id"].is_null() || p["tool_use_id"] == call.id)
                && same_input(&call.input, p)
                && !taken(&call.id)
        });
        open.map(|call| call.id.clone()).collect()
    }
    /// The card as the owner sees it. The decision always goes to the hook that
    /// asked. Only one that is proven to be a certain call takes its name, and
    /// any other is left to a person.
    fn describe(&self, card: &Card) -> (Vec<String>, Value) {
        let ask = card.ask.as_ref().expect("an open card has its hook");
        let p = &ask.payload;
        let calls = self.matches(card);
        let mut others = self.early.iter().chain(&self.cards);
        let twin = others.any(|other| other.sent.is_none() && other.equals(card));
        let tool = p["tool_name"].as_str().unwrap_or_default();
        let incomplete = !whole(p) || !self.main.knows(&p["prompt_id"]);
        let sure = calls.len() == 1 && !twin && !incomplete;
        let id = if sure { &calls[0] } else { &card.own };
        let options = match tool {
            _ if incomplete => json!(["deny"]),
            // The approval of a question is its answer.
            "AskUserQuestion" => json!(["answer", "deny"]),
            _ => json!(["approve", "deny"]),
        };
        let key = json!([
            self.binding,
            self.native,
            self.pid,
            ask.pid,
            id,
            tool,
            p["tool_input"]
        ]);
        let value = json!({
            "call_id":id,"native_session":self.native,"native_pid":self.pid,"root_pid":self.pid,
            "command":shown(tool, &p["tool_input"]),"tool":tool,"options":options,
            "option_digest":digest(&key),"incomplete_command":incomplete,"principle_required":false,
            "details":{"arguments":p["tool_input"],"cwd":p["cwd"],"native_agent":p["agent_id"],"question":tool=="AskUserQuestion",
                "native_calls":calls,"force_manual":!sure},
        });
        (calls, value)
    }

    /// Move the first card on, if native evidence allows it.
    fn settle(&mut self) {
        // Those behind the first card were never published.
        let mut at = 1;
        while at < self.cards.len() {
            if self.cards[at].gone() || self.verdict(&self.cards[at]).is_some() {
                self.cards.remove(at);
            } else {
                at += 1;
            }
        }
        let Some(card) = self.cards.front() else {
            return;
        };
        let verdict = self.verdict(card);
        // Claude goes on asking while the approved call of a subagent runs, and
        // names that one only when it ends.
        let over = match card.sent {
            Some((_, at)) => self.cards.len() > 1 && at.elapsed() >= PATIENCE,
            None => card.ask.as_ref().is_some_and(Ask::gone),
        };
        if verdict.is_some() || over {
            self.resolved = verdict.map(|approved| {
                let mut fact = json!({"call_id":card.value["call_id"],
                "approved":approved,"command":card.value["command"]});
                if !approved && card.reason {
                    // Reading a hook proves receipt of its message, never the verdict.
                    let read = card.ask.as_ref().is_some_and(Ask::read);
                    fact["feedback"] = json!(if read { "delivered" } else { "unconfirmed" });
                }
                fact
            });
            self.cards.pop_front();
        }
    }
    /// What the native record proves about a card. That Claude has read the
    /// answer proves nothing.
    fn verdict(&self, card: &Card) -> Option<bool> {
        let calls = &self.record(card.agent.as_deref())?.calls;
        let calls = calls.iter().filter(|call| card.calls.contains(&call.id));
        let calls = calls.collect::<Vec<_>>();
        let first = calls.first()?.ruled;
        if card.is(&calls[0].id) {
            return first;
        }
        // One of several equal calls: our answer is the only one that a hook
        // gave meanwhile. Otherwise all of them have to end alike.
        let (wanted, _) = card.sent?;
        let ours = calls.iter().any(|call| call.hooked == Some(wanted));
        let alike = calls.len() == card.calls.len() && calls.iter().all(|c| c.ruled == first);
        ours.then_some(wanted).or(first.filter(|_| alike))
    }

    /// Esc before the model said anything takes the prompt back into the
    /// composer and leaves no row. There it would precede the next message.
    fn taken_back(&mut self, screen: &str) -> Option<(&'static str, &'static str)> {
        if self.esc.is_none() || self.main.replied() {
            return None;
        }
        let text = composer(screen)?;
        let ours = self.ours(&text);
        if ours && !self.cleared {
            self.cleared = true;
            return Some(("input", "\x03"));
        }
        if ours || !self.cleared {
            return None;
        }
        self.main.cancel();
        Some(("error", "interrupted"))
    }
    /// Whether the composer holds what this turn typed, and nothing else. It
    /// shows a long text as a mark, or only its start or end.
    fn ours(&self, text: &str) -> bool {
        let words = &self.main.words;
        let mark = text.strip_prefix("[Pastedtext#");
        let mark = mark.and_then(|rest| rest.strip_suffix(']'));
        text == words
            || text.len() >= 24 && (words.starts_with(text) || words.ends_with(text))
            || mark.is_some_and(|rest| !rest.contains(['[', ']']))
    }
    /// The next step of a follow-up: Enter, once the composer holds our message
    /// alone. Behind a request that opened meanwhile, Enter would answer it.
    fn typed(&mut self, screen: &str) -> Option<Value> {
        let shown = composer(screen).filter(|text| self.ours(text));
        let asked = !self.cards.is_empty() || !self.early.is_empty();
        let typing = self.typing.as_mut()?;
        if asked {
            typing.since = Instant::now();
            typing.shown = None;
        } else if typing.since.elapsed() > TYPING {
            let code = ["follow_up_not_accepted", "follow_up_unconfirmed"];
            return Some(json!({"error":code[usize::from(typing.entered)]}));
        } else if typing.pending_paste.is_some() {
            if blocked(screen).is_none() && composer(screen).as_deref() == Some("") {
                typing.since = Instant::now();
                return Some(json!({"input":typing.pending_paste.take()}));
            }
        } else if !typing.entered {
            match (&typing.shown, shown) {
                (Some((old, at)), Some(new)) if *old == new => {
                    if at.elapsed() >= SETTLED {
                        typing.entered = true;
                        return Some(json!({"input":"\r"}));
                    }
                }
                (_, new) => typing.shown = new.map(|text| (text, Instant::now())),
            }
        }
        None
    }

    fn observe(&mut self, pid: u32, screen: &str) -> io::Result<Value> {
        self.proposed = None;
        let mut v = json!({"session_instance":self.binding.session_instance,
            "turn_id":self.binding.turn_id});
        if self.refused {
            v["error"] = json!(if self.typing.is_some() {
                "follow_up_failed"
            } else {
                "input_refused"
            });
            v["draft"] = json!(true);
            return Ok(v);
        }
        if pid != 0 {
            self.pid = pid;
        }
        self.refresh()?;
        if self.main.prompted() {
            self.typing = None;
            self.started = true;
        }
        if self.transcript.is_some() {
            v["native_session"] = json!(self.native);
        }
        if let Some(resolved) = &self.resolved {
            v["resolved"] = resolved.clone();
        }
        if let Some(trace) = self.trace.take() {
            v["trace"] = trace;
        }
        let outcome = self.main.outcome();
        let bare = self.main.toolless.unwrap_or(outcome.is_none());
        match outcome {
            _ if self.review && !self.main.calls.is_empty() => {
                v["error"] = json!("review_used_a_tool");
            }
            None | Some(Ok(_)) if self.review && !bare => {
                v["error"] = json!("review_not_isolated");
            }
            Some(Ok(answer)) => v["final_response"] = json!(answer),
            Some(Err((code, detail))) => {
                v["error"] = json!(code);
                if !detail.is_null() {
                    v["trace"] = detail;
                }
            }
            None if pid != 0 => {
                let card = self.cards.front().map(|card| card.value.clone());
                if card.is_some() && self.cards[0].sent.is_none() {
                    self.resolved = None;
                }
                v["request"] = card.unwrap_or_default();
                if self.cards.is_empty() && self.early.is_empty() {
                    if let Some((key, value)) = self.taken_back(screen) {
                        v[key] = json!(value);
                    }
                }
                for (key, value) in self
                    .typed(screen)
                    .iter()
                    .flat_map(Value::as_object)
                    .flatten()
                {
                    v[key] = value.clone();
                }
                let shown = blocked(screen).filter(|_| !self.started);
                self.dialog = match (shown, self.dialog) {
                    (Some(code), Some(old)) if old.0 == code => Some(old),
                    (shown, _) => shown.map(|code| (code, Instant::now())),
                };
                // Words of the task can look like one until the turn starts.
                if let Some((code, _)) = self.dialog.filter(|d| d.1.elapsed() >= DIALOG) {
                    v["error"] = json!(code);
                }
            }
            None => {}
        }
        // Nothing may be typed behind a message that was not seen to be taken.
        if !v["error"].is_null() {
            v.as_object_mut().unwrap().remove("input");
            if self.typing.is_some() {
                v["draft"] = json!(true);
            }
        } else {
            self.proposed = v["input"].as_str().map(String::from);
        }
        self.main.evidence.attach(&mut v);
        Ok(v)
    }

    fn respond(&mut self, request: &Value, decision: &str) -> io::Result<()> {
        self.refresh()?;
        let stale = || io::Error::from(io::ErrorKind::WouldBlock);
        let card = self.cards.front().ok_or_else(stale)?;
        let ask = card.ask.as_ref().ok_or_else(stale)?;
        if card.value["option_digest"] != request["option_digest"]
            || card.value["call_id"] != request["call_id"]
            || card.sent.is_some()
            || !ask.waiting()
        {
            return Err(stale());
        }
        let options = card.value["options"].as_array();
        if !options.is_some_and(|o| o.iter().any(|known| known == decision)) {
            return Err(refuse("decision"));
        }
        let answer = match decision {
            "approve" => json!({"behavior":"allow"}),
            "answer" => {
                let words = text(&request["claim"], "text")?;
                json!({"behavior":"allow","answers":answers(&ask.payload["tool_input"], words)})
            }
            _ => {
                let reason = request["claim"]["deny_reason"].as_str();
                json!({"behavior":"deny","message":reason.unwrap_or("Denied by the Hub owner.")})
            }
        };
        ask.answer(answer)?;
        self.cards[0].reason = decision == "deny" && request["claim"]["deny_reason"].is_string();
        self.cards[0].sent = Some((decision != "deny", Instant::now()));
        Ok(())
    }

    fn follow_up(&mut self, b: &Binding, words: &str) -> io::Result<Vec<u8>> {
        self.refresh()?;
        if b.session_instance != self.binding.session_instance
            || b.session_id != self.binding.session_id
            || b.task_id != self.binding.task_id
            || b.turn_id == self.binding.turn_id
            || self.refused
            || self.review
        {
            return Err(refuse("binding"));
        }
        // A delivered answer without a trace of its own ends with its turn.
        let open = self.cards.iter().any(|card| card.sent.is_none());
        if open
            || !self.early.is_empty()
            || (self.main.outcome().is_none() && !self.main.words.is_empty())
        {
            return Err(io::ErrorKind::WouldBlock.into());
        }
        // A pasted message without Enter. `!` would run a shell command without
        // asking, and `/` a Claude command.
        let booting = !self.started && !self.main.prompted();
        let words = if booting {
            format!(
                "[Hub Session: session_id={}]\n{}",
                b.session_id,
                typed(words)
            )
        } else {
            typed(words)
        };
        self.cards.clear();
        self.main.next_turn(dense(&words));
        self.agents.clear();
        self.binding = b.clone();
        self.resolved = None;
        self.esc = None;
        self.cleared = false;
        let paste = format!("\x1b[200~{words}\x1b[201~");
        self.typing = Some(Typing {
            pending_paste: booting.then(|| paste.clone()),
            since: Instant::now(),
            shown: None,
            entered: false,
        });
        self.save()?;
        if booting {
            return Ok(vec![]);
        }
        self.proposed = Some(paste.clone());
        Ok(paste.into_bytes())
    }
}

/// One free text answers every question of the card, unless it is an object
/// that names them.
fn answers(input: &Value, words: &str) -> Value {
    let named = serde_json::from_str::<Value>(words)
        .ok()
        .filter(Value::is_object);
    let questions = input["questions"].as_array().into_iter().flatten();
    questions
        .filter_map(|q| q["question"].as_str())
        .map(|q| {
            let own = named.as_ref().and_then(|n| n[q].as_str());
            (q.to_owned(), json!(own.unwrap_or(words)))
        })
        .collect::<serde_json::Map<_, _>>()
        .into()
}
/// The text of a message. An escape in it could end the paste early.
fn typed(words: &str) -> String {
    let words = words.replace("\r\n", "\n").replace('\r', "\n");
    let words = words
        .chars()
        .filter(|c| !c.is_control() || matches!(c, '\n' | '\t'))
        .collect::<String>();
    if words.chars().next().is_some_and(char::is_alphanumeric) {
        words
    } else {
        format!("Message from the Hub owner:\n{words}")
    }
}

impl Adapter for Claude {
    fn launch(
        &mut self,
        profile: &Value,
        spawn: &Value,
        runs: &Path,
        b: &Binding,
    ) -> io::Result<SpawnRequest> {
        let root = runs.join(&b.session_instance);
        fs::create_dir(&root)?;
        let review = launch::toolless(spawn)?;
        let own;
        let (profile, spawn) = if review {
            own = launch::reviewer(profile, spawn, runs)?;
            (&own.0, &own.1)
        } else {
            (profile, spawn)
        };
        let vars = launch::variables(profile, spawn, &root)?;
        let home = launch::Home::of(&vars);
        if review && launch::managed(&vars, &home) {
            return Err(refuse("managed settings may run programs in a review"));
        }
        let resumed = spawn["native_session"].as_str();
        let native = match resumed {
            Some(id) => uuid::Uuid::parse_str(id).map_err(|_| refuse("native_session"))?,
            None => uuid::Uuid::new_v4(),
        }
        .to_string();
        let cwd = spawn["cwd"]
            .as_str()
            .map_or_else(|| text(profile, "cwd"), Ok)?;
        // A link may lead elsewhere since the caller named the directory.
        if !launch::inside(profile, cwd.as_ref()) {
            return Err(refuse("cwd"));
        }
        let mut live = Live::new(b, runs, home.projects(), cwd, &native);
        live.review = review;
        if resumed.is_some() {
            let file = find(&live.projects, &native)?.ok_or(io::ErrorKind::NotFound)?;
            // It has to be the one that the first instance has seen, and to
            // belong to this directory. An imported one had no instance here.
            if let Some(first) = spawn["native_instance"].as_str() {
                if !crate::contract::key(first) {
                    return Err(refuse("native_instance"));
                }
                let raw = fs::read(runs.join(first).join("claude.json"))?;
                let state = serde_json::from_slice::<Value>(&raw)?;
                if state["native_session"] != native || state["transcript"] != json!(file) {
                    return Err(refuse("native_session"));
                }
            }
            let began = transcript::began_in(&file)?.and_then(|dir| launch::spelled(dir.as_ref()));
            if began.is_none() || began != launch::spelled(cwd.as_ref()) {
                return Err(refuse("native_session belongs to another directory"));
            }
            live.main.resume_at(&file, fs::metadata(&file)?.len())?;
            live.transcript = Some(file);
        }
        let hook = program()?;
        let waits = if review || launch::mode(profile, spawn) == "bypass" {
            vec![]
        } else {
            let bridge = Bridge::open(root.join("hooks.jsonl"), &hook)?;
            let args = bridge.hook_args()?;
            live.bridge = Some(bridge);
            args
        };
        // Edits below these need no approval, as below the directory itself.
        let extra = launch::extra_roots(profile, spawn, &vars, runs)?;
        let note = if spawn["leaf_worker"] == true {
            "You are a leaf worker. Do this task yourself. Do not delegate.\n"
        } else {
            ""
        };
        let task = format!(
            "[Hub Session: session_id={}]\n{note}{}",
            b.session_id,
            text(spawn, "task")?
        );
        let task = if spawn["task"] == "" {
            String::new()
        } else {
            task
        };
        live.main.words = dense(&task);
        let argv = launch::argv(&launch::Plan {
            profile,
            spawn,
            session: &native,
            resumed: resumed.is_some(),
            root: &root,
            extra: &extra,
            hook: &hook,
            waits: &waits,
            task,
        })?;
        // Without it Claude shows its trust dialog, which `blocked` reports.
        if !launch::may_trust(profile, &vars, |name| env::var(name).ok()) {
            live.trace = Some(json!({"trust_not_recorded":"switched off"}));
        } else if let Err(e) = [Path::new(cwd)]
            .into_iter()
            .chain(extra.iter().map(PathBuf::as_path))
            .map(|dir| match launch::spelled(dir) {
                // Ours, and just seen to be empty.
                Some(key) if review => Ok(key),
                _ => launch::trust_key(dir, &vars, runs),
            })
            .collect::<io::Result<Vec<_>>>()
            .and_then(|keys| launch::trust(&home, &keys))
        {
            live.trace = Some(json!({"trust_not_recorded":format!("{:?}", e.kind())}));
        }
        live.save()?;
        self.live = Some(live);
        Ok(SpawnRequest {
            session_id: b.session_instance.clone(),
            argv,
            cwd: Some(cwd.into()),
            env: vars,
            cols: 160,
            rows: 48,
            flags: Default::default(),
            seed_history: None,
            ws_prefix: None,
        })
    }

    fn observe(&mut self, b: &Binding, pid: u32, screen: &str) -> io::Result<Value> {
        match self.live.as_mut().filter(|live| live.binding == *b) {
            Some(live) => live.observe(pid, screen),
            None => Ok(json!({})),
        }
    }

    fn respond(
        &mut self,
        b: &Binding,
        request: &Value,
        decision: &str,
        _screen: &str,
    ) -> io::Result<Vec<u8>> {
        let live = self.live.as_mut().filter(|live| live.binding == *b);
        live.ok_or(io::ErrorKind::WouldBlock)?
            .respond(request, decision)
            .map(|()| vec![])
    }

    fn steer(&mut self, b: &Binding, _: &str, text: &str, shown: &str) -> io::Result<Vec<u8>> {
        let live = self.live.as_mut().ok_or(io::ErrorKind::NotConnected)?;
        live.refresh()?;
        if live.binding == *b
            && live.started
            && !live.review
            && live.cards.is_empty()
            && live.early.is_empty()
            && live.typing.is_none()
            && live.main.outcome().is_none()
            && composer(shown).as_deref() == Some("")
        {
            live.main.interjections.stage(&typed(text))
        } else {
            Err(io::ErrorKind::WouldBlock.into())
        }
    }
    fn follow_up(&mut self, b: &Binding, words: &str) -> io::Result<Vec<u8>> {
        let live = self.live.as_mut().ok_or(io::ErrorKind::NotConnected)?;
        live.follow_up(b, words)
    }

    fn extra(&mut self, b: &Binding, command: &Value) -> io::Result<Value> {
        let live = self.live.as_mut().filter(|live| live.binding == *b);
        let live = live.ok_or(io::ErrorKind::WouldBlock)?;
        if command["action"] == "input_refused" {
            if live.main.interjections.rollback(&command["input"]) {
                return Ok(json!({}));
            }
            let input = text(command, "input")?;
            if live.proposed.as_deref() != Some(input) {
                return Err(refuse("input"));
            }
            live.proposed = None;
            if input == "\x1b" {
                live.esc = None;
            } else {
                live.refused = true;
            }
            return Ok(json!({}));
        }
        // Esc on an open prompt would deny it, and on an idle composer it
        // opens the rewind menu.
        if command["action"] != "interrupt" || !live.cards.is_empty() || !live.early.is_empty() {
            return Err(refuse("action"));
        }
        // A second Esc would clear the composer or open the rewind menu.
        if live.main.outcome().is_some() || live.esc.is_some_and(|at| at.elapsed() < ESC) {
            return Ok(json!({}));
        }
        if !live.main.prompted() {
            return Err(io::ErrorKind::WouldBlock.into());
        }
        live.esc = Some(Instant::now());
        live.proposed = Some("\x1b".into());
        Ok(json!({"input":"\x1b"}))
    }

    fn recover(&mut self, runs: &Path, b: &Binding, saved: &Value) -> io::Result<()> {
        let raw = fs::read(runs.join(&b.session_instance).join("claude.json"))?;
        let state: Value = serde_json::from_slice(&raw)?;
        let native = text(&state, "native_session")?;
        let known = &saved["native_session"];
        if state["v"] != 2 || state["turn_id"] != b.turn_id || !(known.is_null() || known == native)
        {
            return Err(io::ErrorKind::NotFound.into());
        }
        let projects = text(&state, "projects")?.into();
        let mut live = Live::new(b, runs, projects, text(&state, "cwd")?, native);
        live.main.words = text(&state, "input")?.into();
        live.review = state["toolless"] == true;
        live.transcript = find(&live.projects, native)?;
        if let Some(file) = &live.transcript {
            // Before the first look nobody knew the file.
            if !state["transcript"].is_null() && state["transcript"] != json!(file) {
                return Err(io::ErrorKind::NotFound.into());
            }
            let offset = state["offset"].as_u64().ok_or(io::ErrorKind::InvalidData)?;
            live.main.resume_at(file, offset)?;
        }
        let card = &saved["request"];
        if let Some(call) = card["call_id"].as_str() {
            let agent = card["details"]["native_agent"].as_str();
            live.cards.push_back(Card {
                ask: None,
                since: Instant::now(),
                agent: agent.filter(|id| plain(id)).map(str::to_owned),
                own: call.into(),
                calls: super::strings(&card["details"]["native_calls"])
                    .map(str::to_owned)
                    .collect(),
                value: card.clone(),
                reason: card["claim"]["decision"] == "deny"
                    && card["claim"]["deny_reason"].is_string(),
                sent: card["claim"]["decision"]
                    .as_str()
                    .map(|d| (d != "deny", Instant::now())),
            });
        }
        self.live = Some(live);
        Ok(())
    }

    /// The transcript lies outside the runs directory, so it has no edge.
    fn poll(&self) -> Option<Duration> {
        let live = self.live.as_ref()?;
        let busy = live.stopping()
            || live.typing.is_some()
            || !live.early.is_empty()
            || live.cards.iter().any(|card| card.sent.is_some());
        Some(Duration::from_millis(if busy { 200 } else { 500 }))
    }
    /// Only for a start dialog, an interrupt or a message in the composer.
    fn watches_screen(&self) -> bool {
        let live = self.live.as_ref();
        live.is_some_and(|live| !live.started || live.stopping() || live.typing.is_some())
    }
    fn take_feed(&mut self) -> Vec<Value> {
        self.live
            .as_mut()
            .map_or_else(Vec::new, |live| live.main.evidence.take_feed())
    }
    fn close(&mut self) {
        if let Some(live) = self.live.take() {
            // Its headers may hold a token. Claude has read it long ago.
            let _ = fs::remove_file(live.root.join("mcp.json"));
        }
    }
}

#[cfg(test)]
mod tests;
