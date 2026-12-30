//! Kimi Code adapter. `wire.jsonl` carries turns, approvals, questions and
//! results. The session lock ties a conversation to our process. The screen
//! only proves which open request has the keyboard.
mod panel;
#[cfg(test)]
mod tests;

use super::records::{
    bypass, clean, cut, draws, fail, list, message, now_ms, paste, same, setting, since, Card,
    Held, Launch, Mark, Report, Tail, Typist,
};
use crate::contract::Binding;
use conpty_session::{job_tree, SpawnRequest};
use serde_json::{json, Map, Value};
use std::{
    collections::BTreeMap,
    fs,
    io::{self, ErrorKind::*},
    path::{Path, PathBuf},
    time::Duration,
};

pub const FEATURES: super::Features = super::Features {
    follow_up: true,
    resume: true,
    interrupt: true,
    interactive: false,
    reserved: &[
        "--",
        "-S",
        "-V",
        "-c",
        "-h",
        "-m",
        "-p",
        "-y",
        "--add-dir",
        "--agent",
        "--agent-file",
        "--auto",
        "--continue",
        "--file",
        "--help",
        "--model",
        "--output-format",
        "--plan",
        "--prompt",
        "--session",
        "--stdin",
        "--version",
        "--yolo",
    ],
};
pub fn create() -> Box<dyn super::Adapter> {
    Box::new(Kimi::default())
}

/// Nobody could review what the engine does.
const LOOSE: &str = "not_asking: Kimi is not in the mode that asks for approval";

/// An approval or question that the engine recorded and has not closed.
struct Open {
    id: String,
    agent: String,
    question: bool,
    request: Value,
}

#[derive(Default)]
struct Kimi {
    interjections: super::Interjections,
    evidence: crate::insights::Evidence,
    observing: Option<i64>,
    instance: String,
    root: PathBuf,
    mark: Mark,
    started: u64,
    /// The terminal's process, and the one that holds the conversation's lock.
    pid: u32,
    owner: u32,
    /// A new process shows its banner before it takes input.
    greeted: bool,
    /// Kimi has to ask for approval, and its list of modes proved that it does.
    asking: bool,
    asks: bool,
    mode: Typist,
    queried: bool,
    changing: bool,
    expected: Option<String>,
    /// A helper may number its own turns independently of main.
    helper_turns: BTreeMap<String, i64>,
    /// The conversation's record says otherwise.
    loose: bool,
    dir: Option<PathBuf>,
    /// One record for the main agent and each subagent.
    wires: BTreeMap<String, Tail>,
    seen: Option<i64>,
    /// Main recorded the expected user prompt for this Hub turn.
    bound: bool,
    /// Only background tasks are left of the turn.
    resting: bool,
    open: Vec<Open>,
    /// The published request, and its native outcome.
    asked: Option<String>,
    asked_by: Option<String>,
    asked_identity: Option<String>,
    closed: Option<Value>,
    /// The hook-free approval UI can include a reason, or only reject.
    denial: Option<Denial>,
    /// Most recent write and whether it answered a card.
    proposed: Option<(String, bool)>,
    refused: bool,
    step: String,
    answer: String,
    /// Turn 0's answer held briefly when a mid-turn interjection was staged so
    /// Kimi's immediate follow-up `turn.prompt` can continue the same Hub turn.
    pending_answer: Option<String>,
    steer_wait: Held,
    end: Option<Result<String, String>>,
    told_native: bool,
    told_end: bool,
    typist: Typist,
    picked: bool,
    report: Report,
}

enum Denial {
    Inline(String),
    FollowUp(String),
    Unknown,
}

impl Kimi {
    fn check(&self, b: &Binding) -> io::Result<()> {
        if self.instance != b.session_instance
            || self.mark.turn != b.turn_id
            || !self.mark.session.is_empty() && self.mark.session != b.session_id
        {
            return Err(fail(InvalidInput, "another turn is active"));
        }
        Ok(())
    }

    fn find(&self, id: &str) -> Option<PathBuf> {
        let sessions = self.mark.store.join("sessions");
        fs::read_dir(&sessions)
            .ok()?
            .flatten()
            .map(|project| project.path().join(id))
            .chain([sessions.join(id)])
            .find(|dir| dir.is_dir())
    }

    /// Find the conversation by the lock that our process holds.
    fn attach(&mut self, pid: u32) -> io::Result<()> {
        let entries = match fs::read_dir(self.mark.store.join("locks/sessions")) {
            Err(e) if e.kind() == NotFound => return Ok(()),
            other => other?,
        };
        let mut tree = vec![];
        for entry in entries.flatten() {
            let path = entry.path();
            if path.extension().is_none_or(|e| e != "lock")
                || !entry.metadata().is_ok_and(|m| since(&m, self.started))
            {
                continue;
            }
            let (Some(id), Some(owner)) = (path.file_stem().and_then(|s| s.to_str()), owner(&path))
            else {
                continue;
            };
            if self.mark.native.as_deref().is_some_and(|n| n != id) {
                continue;
            }
            if tree.is_empty() {
                tree = job_tree::tree_of(pid);
            }
            if !tree.contains(&owner.0) {
                continue;
            }
            if self.dir.is_none() {
                self.dir = self.find(id);
            }
            if self.dir.is_some() {
                self.owner = owner.0;
                self.mark.native = Some(id.into());
                return self.mark.save(&self.root);
            }
        }
        Ok(())
    }

    fn read(&mut self) -> io::Result<()> {
        let Some(dir) = &self.dir else {
            return Ok(());
        };
        for entry in fs::read_dir(dir.join("agents"))
            .into_iter()
            .flatten()
            .flatten()
        {
            if let Some(agent) = entry.file_name().to_str() {
                self.wires
                    .entry(agent.into())
                    .or_insert_with(|| Tail::new(entry.path().join("wire.jsonl")));
            }
        }
        let mut wires = std::mem::take(&mut self.wires);
        // Main establishes the turn even if a helper sorts before it.
        let mut read = |agent: &str, tail: &mut Tail| {
            let (replaced, rows) = tail.read()?;
            if replaced {
                self.restart(agent)?;
            }
            rows.iter().try_for_each(|row| self.row(agent, row))
        };
        let mut result = Ok(());
        if let Some(main) = wires.get_mut("main") {
            result = read("main", main);
        }
        if result.is_ok() {
            result = wires
                .iter_mut()
                .filter(|(name, _)| *name != "main")
                .try_for_each(|(name, tail)| read(name, tail));
        }
        self.wires = wires;
        result
    }

    /// The record was rewritten. Rebuild this turn from its first row.
    fn restart(&mut self, agent: &str) -> io::Result<()> {
        self.open.retain(|o| o.agent != agent);
        if agent != "main" && self.mark.agents.contains_key(agent) {
            return Err(fail(
                InvalidData,
                "Kimi replaced a helper record across turns",
            ));
        }
        if agent == "main" {
            if self.mark.after.is_none() {
                return Err(fail(InvalidData, "Kimi rewrote a record that was not read"));
            }
            self.mark.offset = 0;
            self.mark.save(&self.root)?;
            self.bound = false;
            self.resting = false;
            self.observing = None;
            self.evidence.clear();
            self.answer.clear();
            self.step.clear();
            self.pending_answer = None;
            self.steer_wait = Held::default();
            if !self.told_end {
                self.end = None;
            }
        }
        Ok(())
    }

    fn row(&mut self, agent: &str, row: &Value) -> io::Result<()> {
        let main = agent == "main";
        let turn = &row["turnId"];
        let ours = main && turn.is_i64() && self.observing == turn.as_i64() && !self.resting;
        if ours && row["type"] != "context.append_loop_event" {
            self.evidence.observe("kimi", row);
        }
        match row["type"].as_str().unwrap_or_default() {
            "permission.set_mode" => {
                if main {
                    self.loose = row["mode"] != "manual";
                }
                if self.asking && self.bound && row["mode"] != "manual" {
                    self.pending_answer = None;
                    self.steer_wait = Held::default();
                    self.end = Some(Err(LOOSE.into()));
                }
            }
            "turn.prompt" if !main && self.bound => {
                self.helper_turns
                    .insert(agent.into(), turn.as_i64().ok_or(InvalidData)?);
            }
            "turn.ended" if !main => {
                if self.helper_turns.get(agent).copied() == turn.as_i64() {
                    self.helper_turns.insert(agent.into(), -1);
                }
            }
            "turn.prompt" if main => {
                let id = turn.as_i64().ok_or(InvalidData)?;
                self.seen = self.seen.max(Some(id));
                if self.mark.after.is_some_and(|n| id <= n)
                    || self.observing.is_some_and(|n| id <= n)
                {
                    return Ok(());
                }
                let text: String = list(&row["input"])
                    .filter_map(|part| part["text"].as_str())
                    .collect();
                match row["origin"]["kind"].as_str() {
                    Some("user") if !self.bound && same(&text, &self.mark.text) => {
                        self.bound = true;
                        self.resting = false;
                        self.observing = Some(id);
                        self.evidence.clear();
                        self.answer.clear();
                        self.step.clear();
                    }
                    Some("user")
                        if self.bound && self.end.is_none() && self.interjections.accept(&text) =>
                    {
                        self.pending_answer = None;
                        self.steer_wait = Held::default();
                        self.observing = Some(id);
                        self.resting = false;
                        self.answer.clear();
                        self.step.clear();
                        self.evidence.reset_rolling();
                        self.evidence.observe("kimi", row);
                    }
                    Some("user") if self.bound && !matches!(self.end, Some(Err(_))) => {
                        self.evidence.observe_direct_user("kimi", row);
                        self.observing = None;
                        self.pending_answer = None;
                        self.steer_wait = Held::default();
                        self.end = Some(Err("unexpected_user_input".into()));
                    }
                    // A callback may continue only a suspended turn.
                    Some("task") if self.resting && self.end.is_none() => {
                        self.observing = Some(id);
                        self.evidence.reset_rolling();
                        self.resting = false;
                        self.step.clear();
                    }
                    _ => {}
                }
            }
            "context.append_loop_event" if main => {
                let event = &row["event"];
                let id = event["turnId"].as_str().and_then(|id| id.parse().ok());
                if id.is_none() || id != self.observing || self.resting {
                    return Ok(());
                }
                self.evidence.observe("kimi", row);
                match event["type"].as_str() {
                    Some("step.begin") => self.step.clear(),
                    Some("content.part") if event["part"]["type"] == "text" => self
                        .step
                        .push_str(event["part"]["text"].as_str().unwrap_or_default()),
                    _ => {}
                }
            }
            "interaction.request" => {
                let id = row["id"]
                    .as_str()
                    .filter(|s| !s.is_empty())
                    .ok_or(InvalidData)?;
                let kind = row["kind"].as_str().unwrap_or_default();
                let inner = row["request"]["turnId"].as_i64();
                let active = if main {
                    inner == self.observing && !self.resting
                } else if let Some(&id) = self.helper_turns.get(agent) {
                    id >= 0 && inner == Some(id)
                } else {
                    false
                };
                // On recovery main may have reached its final row already.
                // Reconstruct only the exact persisted claim in a helper log.
                let recovering = self.pid == 0
                    && !main
                    && self.asked.as_deref() == Some(id)
                    && self.asked_by.as_deref() == Some(agent)
                    && self
                        .asked_identity
                        .as_ref()
                        .is_some_and(|d| *d == crate::contract::digest(&row["request"]));
                if matches!(kind, "approval" | "question")
                    && active
                    && inner.is_some()
                    && self.bound
                    && (self.end.is_none() || recovering)
                {
                    if self.open.iter().any(|o| o.id == id) {
                        return Err(InvalidData.into());
                    }
                    self.open.push(Open {
                        id: id.into(),
                        agent: agent.into(),
                        question: kind == "question",
                        request: row["request"].clone(),
                    });
                }
            }
            "interaction.resolved" => {
                let Some(index) = self
                    .open
                    .iter()
                    .position(|o| o.agent == agent && row["id"] == o.id)
                else {
                    return Ok(());
                };
                let open = self.open.remove(index);
                if self.asked.is_some()
                    && row["id"].as_str() == self.asked.as_deref()
                    && self.asked_by.as_deref().unwrap_or("main") == agent
                    && self.closed.is_none()
                    && self
                        .asked_identity
                        .as_ref()
                        .is_none_or(|d| *d == crate::contract::digest(&open.request))
                {
                    let reply = &row["response"];
                    let approved = match reply["decision"].as_str() {
                        Some("approved") if !open.question => true,
                        Some("rejected") => false,
                        None if reply["cancelled"] == true => false,
                        None if open.question && reply["answers"].is_object() => {
                            let question = panel::command(&open.request);
                            let received = reply["answers"][&question].as_str();
                            if reply["answers"].as_object().unwrap().len() != 1
                                || received.is_none()
                                || received != self.expected.as_deref()
                            {
                                return Ok(());
                            }
                            true
                        }
                        _ => return Ok(()),
                    };
                    let mut fact = json!({"call_id":row["id"],"approved":approved});
                    if let Some(denial) = self.denial.take().filter(|_| !approved) {
                        match denial {
                            Denial::Inline(why)
                                if reply["decision"] == "rejected" && reply["feedback"] == why =>
                            {
                                fact["feedback"] = json!("delivered")
                            }
                            Denial::FollowUp(text)
                                if reply["decision"] == "rejected"
                                    || open.question && reply["cancelled"] == true =>
                            {
                                fact["feedback_text"] = json!(text)
                            }
                            _ => fact["feedback"] = json!("unconfirmed"),
                        }
                    }
                    self.closed = Some(fact);
                }
            }
            "turn.ended" if ours && self.end.is_none() => {
                if row["reason"] != "completed"
                    || !matches!(row["continuation"].as_str(), Some("background" | "turn"))
                {
                    self.observing = None;
                }
                if !self.step.trim().is_empty() {
                    self.answer = std::mem::take(&mut self.step);
                }
                let error = &row["error"];
                self.end = match row["reason"].as_str() {
                    // Its background tasks will start another native turn.
                    Some("completed")
                        if matches!(row["continuation"].as_str(), Some("background" | "turn")) =>
                    {
                        self.resting = true;
                        None
                    }
                    Some("completed") if self.answer.is_empty() => {
                        Some(Err("Kimi ended the turn without an answer".into()))
                    }
                    Some("completed") if !self.interjections.is_empty() => {
                        // Kimi queues mid-turn keyboard input and starts the steered turn
                        // milliseconds after the current turn emits `turn.ended`. Do NOT set
                        // `self.resting = true` here: `resting` is strictly for native
                        // background continuations (`origin.kind == "task"`).
                        self.pending_answer = Some(self.answer.clone());
                        None
                    }
                    Some("completed") => Some(Ok(self.answer.clone())),
                    Some("cancelled") => {
                        self.pending_answer = None;
                        self.steer_wait = Held::default();
                        Some(Err("interrupted".into()))
                    }
                    reason => {
                        self.pending_answer = None;
                        self.steer_wait = Held::default();
                        Some(Err(format!(
                            "{}: {}",
                            error["code"].as_str().or(reason).unwrap_or("engine_error"),
                            error["message"].as_str().unwrap_or("Kimi gave no reason")
                        )))
                    }
                };
            }
            _ => {}
        }
        Ok(())
    }

    /// The open request whose panel has the keyboard, and the keys it accepts.
    fn current(&self, screen: &str) -> Option<(Card, panel::Panel)> {
        if !self.bound || self.end.is_some() || self.asking && self.loose {
            return None;
        }
        let panel = panel::read(screen)?;
        let fits: Vec<&Open> = self
            .open
            .iter()
            .filter(|o| o.question == panel.question && panel.fits(&o.request))
            .collect();
        let kin = || self.open.iter().filter(|o| o.question == panel.question);
        // Kimi shows open requests in order. A panel that does not agree with a
        // record, or agrees with different ones, can only be denied.
        let (open, proven) = match fits.first() {
            Some(first) => {
                let alike = |o: &&Open| o.agent == first.agent && o.request == first.request;
                let forged = |o: &Open| {
                    let text = o.request.to_string();
                    let display = &o.request["display"];
                    draws(&text)
                        || text.contains("more line") && text.contains("hidden")
                        || ["command", "description"].iter().any(|&key| {
                            display[key].as_str().is_some_and(|s| {
                                s.lines().any(|line| line.trim_start().starts_with("$ "))
                            })
                        })
                        || panel::truncated(&o.request)
                };
                (
                    *first,
                    fits.iter().all(alike)
                        && panel.agrees(&first.request)
                        && !self.open.iter().any(forged),
                )
            }
            None => (kin().next()?, false),
        };
        let request = &open.request;
        let mut details = Map::new();
        if open.question {
            details.insert("question".into(), json!(true));
        }
        for (name, value) in [
            ("cwd", &request["display"]["cwd"]),
            ("path", &request["display"]["path"]),
            ("description", &request["display"]["description"]),
            ("bypass_sandbox", &request["display"]["bypass_sandbox"]),
            ("questions", &request["questions"]),
        ] {
            if !value.is_null() {
                details.insert(name.into(), value.clone());
            }
        }
        details.insert(
            "native_identity".into(),
            json!(crate::contract::digest(request)),
        );
        if open.agent != "main" {
            details.insert("native_agent".into(), json!(open.agent));
        }
        let card = Card {
            call: open.id.clone(),
            tool: match open.question {
                true => "AskUserQuestion".into(),
                false => request["toolName"].as_str().unwrap_or("unknown").into(),
            },
            command: panel::command(request),
            proven: proven && (open.question || panel.approve().is_some()),
            details: details.into(),
            labels: open.question.then(|| {
                panel::labels(request)
                    .into_iter()
                    .filter(|s| s != "approve_session")
                    .collect()
            }),
            shown: panel.shown(),
        };
        Some((card, panel))
    }

    /// Why the process cannot take or finish this turn, as far as only the screen tells.
    fn blocked(&self, screen: &str) -> Option<&'static str> {
        let no_model = screen.contains("LLM not set")
            || screen
                .lines()
                .any(|row| row.contains("Model:") && row.contains("not set, run /login"));
        if no_model {
            return Some("Kimi has no model: sign in or configure one");
        }
        let asked = screen.lines().any(|r| r.trim() == "Trust this project?");
        if asked && panel::composer(screen).is_none() {
            return Some("Kimi does not trust this project, which has a .kimi-code/local.toml that may allow anything. Open Kimi there once to decide");
        }
        if self.asking && !self.asks && self.mode.late() {
            return Some(LOOSE);
        }
        self.typist.late().then_some("follow_up_unconfirmed")
    }

    fn input(&mut self, screen: &str) -> Option<String> {
        if !self.open.is_empty() || panel::read(screen).is_some() {
            return None;
        }
        if !self.picked {
            // Drawn instead of accepting the message after a long idle time.
            if let Some(keys) = panel::keep_history(screen) {
                self.picked = true;
                return Some(keys);
            }
        }
        let composer = panel::composer(screen);
        let resumed = self.mark.native.is_some();
        self.greeted |= composer.is_some()
            && if resumed {
                self.owner != 0
            } else {
                screen.contains("Welcome to Kimi Code!")
            };
        let ready = self.greeted && composer.as_deref() == Some("");
        if self.asking && !self.asks {
            // Kimi has no option for this mode, and its configuration or an
            // earlier start of the conversation may have chosen another one.
            // This choice holds for the conversation and is not configured.
            if !self.queried {
                let keys = self
                    .mode
                    .offer(&["/permission"], ready, composer.as_deref())?;
                self.queried = true;
                return Some(keys);
            }
            if self.changing {
                self.asks = ready && panel::asks(screen) && !self.loose;
                return None;
            }
            if composer.is_some() {
                return None;
            }
            let up = panel::modes(screen)?;
            self.changing = true;
            if up == 0 {
                self.asks = !self.loose;
                return Some("\u{1b}".into());
            }
            return Some(format!("{}\r", "\u{1b}[A".repeat(up)));
        }
        if self.asking && self.loose {
            self.end = Some(Err(LOOSE.into()));
            return None;
        }
        self.typist
            .offer(&[&self.mark.text], ready, composer.as_deref())
    }
}

/// Whether the project has local settings. Kimi applies their rules once it
/// trusts the project, which is then for its user to say.
fn ruled(cwd: &Path) -> bool {
    let root = cwd
        .ancestors()
        .find(|dir| dir.join(".git").exists())
        .unwrap_or(cwd);
    cwd.ancestors()
        .take_while(|dir| dir.starts_with(root))
        .any(|dir| fs::exists(dir.join(".kimi-code/local.toml")).unwrap_or(true))
}

/// The process that a session lock names, and since when in Unix milliseconds.
fn owner(lock: &Path) -> Option<(u32, u64)> {
    let lock: Value = serde_json::from_slice(&fs::read(lock).ok()?).ok()?;
    let pid = lock["pid"].as_u64()?.try_into().ok()?;
    Some((pid, lock["startedAt"].as_u64().unwrap_or(u64::MAX)))
}
/// Whether that process still runs. Its id may belong to a later one.
fn alive((pid, at): (u32, u64)) -> bool {
    const UNIX_MS: u64 = 11_644_473_600_000;
    job_tree::process_creation_time(pid)
        .is_some_and(|ticks| (ticks / 10_000).saturating_sub(UNIX_MS) <= at)
}

impl super::Adapter for Kimi {
    fn launch(
        &mut self,
        profile: &Value,
        spawn: &Value,
        runs: &Path,
        binding: &Binding,
    ) -> io::Result<SpawnRequest> {
        if super::strings(&profile["args"]).any(|arg| crate::config::reserved_arg("kimi", arg)) {
            return Err(fail(InvalidInput, "reserved Kimi argument"));
        }
        let asking = !bypass(spawn, profile)?;
        let mut launch = Launch::new(profile, spawn, runs, binding)?;
        let store = match launch.env.get("KIMI_CODE_HOME") {
            Some(home) => PathBuf::from(home),
            None => launch.home.join(".kimi-code"),
        };
        for (name, value) in [
            ("KIMI_CODE_HOME", store.to_str().ok_or(InvalidInput)?),
            ("KIMI_CODE_NO_AUTO_UPDATE", "1"),
            ("KIMI_DISABLE_CRON", "1"),
            ("KIMI_DISABLE_TELEMETRY", "1"),
        ] {
            launch.env.insert(name.into(), value.into());
        }
        if let Some(level) = setting(spawn, profile, "thinking_level") {
            launch
                .env
                .insert("KIMI_MODEL_THINKING_EFFORT".into(), level.into());
        }
        launch
            .env
            .retain(|name, _| !name.eq_ignore_ascii_case("KIMI_CODE_TRUST_WORKSPACE"));
        if !asking || !ruled(Path::new(&launch.cwd)) {
            launch
                .env
                .insert("KIMI_CODE_TRUST_WORKSPACE".into(), "1".into());
        }
        if !asking {
            launch.push(&["--auto"]);
        }
        if let Some(model) = setting(spawn, profile, "model") {
            launch.push(&["-m", model]);
        }
        launch.push(&super::strings(&profile["args"]).collect::<Vec<_>>());
        launch.mark.store = store;
        launch.mark.after = Some(-1);
        let mut next = Self {
            instance: binding.session_instance.clone(),
            root: launch.root.clone(),
            started: now_ms(),
            asking,
            ..Self::default()
        };
        if let Some(id) = launch.resume(spawn, runs)? {
            let lock = launch.mark.store.join(format!("locks/sessions/{id}.lock"));
            if owner(&lock).is_some_and(alive) {
                return Err(fail(
                    ResourceBusy,
                    "this conversation is open in another process",
                ));
            }
            next.mark.store = launch.mark.store.clone();
            let dir = next
                .find(&id)
                .ok_or(fail(NotFound, "Kimi no longer has this conversation"))?;
            for agent in fs::read_dir(dir.join("agents"))? {
                let agent = agent?;
                let name = agent.file_name().into_string().map_err(|_| InvalidData)?;
                let path = agent.path().join("wire.jsonl");
                let tail = if name == "main" {
                    Tail::resume(path, |row| {
                        if row["type"] == "permission.set_mode" {
                            next.loose = row["mode"] != "manual";
                        }
                        if row["type"] == "turn.prompt" {
                            launch.mark.after = launch
                                .mark
                                .after
                                .max(Some(row["turnId"].as_i64().ok_or(InvalidData)?));
                        }
                        Ok(())
                    })?
                } else {
                    let tail = Tail::at(path, None)?;
                    launch.mark.agents.insert(name.clone(), tail.offset());
                    tail
                };
                next.wires.insert(name, tail);
            }
            launch.mark.offset = next.wires.get("main").ok_or(NotFound)?.offset();
            launch.push(&["-S", &id]);
            next.dir = Some(dir);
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
            return Ok(
                json!({"session_instance":binding.session_instance,"turn_id":binding.turn_id,
                "error":"follow_up_failed","draft":true}),
            );
        }
        self.pid = pid;
        if pid != 0 && self.owner == 0 {
            self.attach(pid)?;
        }
        self.read()?;
        if self.end.is_none() && self.pending_answer.is_some() {
            let expired = pid == 0 || self.steer_wait.for_ms(true, 3000);
            if expired {
                self.end = Some(Ok(self.pending_answer.take().unwrap()));
            }
        }
        let mut out = Map::new();
        if self.asking && !self.told_native && self.owner != 0 && pid != 0 {
            out.insert("trace".into(),json!({"kind":"native_permissions","message":"Kimi Always Ask still honours explicit allow rules in user and trusted project settings."}));
        }
        if !self.told_native && (self.owner != 0 || pid == 0) {
            if let Some(native) = &self.mark.native {
                out.insert("native_session".into(), json!(native));
                self.told_native = true;
            }
        }
        if let Some(fact) = self.closed.take() {
            self.asked = None;
            self.report = Report::default();
            out.insert("resolved".into(), fact);
        } else if pid != 0 && self.end.is_none() {
            if self.asking && self.loose && self.bound {
                self.end = Some(Err(LOOSE.into()));
            }
            let native = self.mark.native.clone().unwrap_or_default();
            let card = self.current(screen).map(|(card, _)| card);
            let request = card
                .as_ref()
                .map(|card| card.request(binding, &native, self.owner, pid));
            if let (true, Some(card)) = (self.report.card(&mut out, request), card) {
                let agent = card.details["native_agent"].as_str();
                if self.asked_by.as_deref() != agent || self.asked.as_ref() != Some(&card.call) {
                    self.denial = None;
                    self.expected = None;
                }
                self.asked_identity = card.details["native_identity"].as_str().map(String::from);
                self.asked_by = agent.map(String::from);
                self.asked = Some(card.call);
            }
            if !self.bound {
                if let Some(why) = self.blocked(screen) {
                    self.end = Some(Err(why.into()));
                } else if let Some(text) = self.input(screen) {
                    // A paste already includes Enter. An uncertain submit cannot be nudged.
                    self.proposed = Some((text.clone(), false));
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
                if text == LOOSE || text == "follow_up_unconfirmed" {
                    // The runtime then ends the process.
                    out.insert("draft".into(), json!(true));
                }
                self.told_end = true;
            }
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
        let native = self.mark.native.clone().unwrap_or_default();
        let stale = || fail(NotFound, "the request is no longer open on the screen");
        let (card, panel) = self.current(screen).ok_or_else(stale)?;
        let now = card.request(binding, &native, self.owner, self.pid);
        if now["command"] != request["command"]
            || now["tool"] != request["tool"]
            || now["call_id"] != request["call_id"]
            || now["option_digest"] != request["option_digest"]
            || self.asked.as_deref() != Some(card.call.as_str())
            || self.asked_by.as_deref() != card.details["native_agent"].as_str()
            || self.closed.is_some()
            || self.refused
            || self.end.is_some()
        {
            return Err(stale());
        }
        if !super::strings(&now["options"]).any(|o| o == decision) {
            return Err(fail(InvalidInput, "the request does not offer this"));
        }
        let claim = &request["claim"];
        let mut denial = None;
        let keys = match (decision, panel.question) {
            ("deny", false) => {
                let reason = claim["deny_reason"]
                    .as_str()
                    .map(|s| clean(&s.replace('\n', " ")));
                let reason = reason.filter(|s| !s.is_empty());
                let keys = panel.deny(reason.as_deref());
                denial = reason.map(|why| {
                    if panel.key("Reject with feedback").is_some() {
                        Denial::Inline(why)
                    } else {
                        Denial::FollowUp(format!("Tool request denied. Reason: {why}"))
                    }
                });
                keys
            }
            ("deny", true) => {
                denial = claim["deny_reason"]
                    .as_str()
                    .map(|s| Denial::FollowUp(format!("Question skipped. Reason: {}", clean(s))));
                "\u{1b}".into()
            }
            ("approve", false) => panel.approve().ok_or_else(stale)?.to_string(),
            ("answer", true) => {
                let text = claim["text"].as_str().map(clean).unwrap_or_default();
                match panel.key(&text).filter(|_| text != "Other") {
                    Some(key) => format!("{key}\r"),
                    None if text.is_empty() => return Err(InvalidInput.into()),
                    // The second Enter confirms the review page.
                    None => format!(
                        "{}{}\r\r",
                        panel.key("Other").ok_or_else(stale)?,
                        paste(&text)
                    ),
                }
            }
            (label, _) => format!("{}\r", panel.key(label).ok_or_else(stale)?),
        };
        self.expected = match (panel.question, decision) {
            (true, "answer") => claim["text"].as_str().map(clean),
            (true, label) if label != "deny" => Some(label.into()),
            _ => None,
        };
        self.denial = denial;
        self.proposed = Some((keys.clone(), true));
        Ok(keys.into_bytes())
    }

    fn steer(&mut self, b: &Binding, _: &str, text: &str, shown: &str) -> io::Result<Vec<u8>> {
        self.check(b)?;
        if self.end.is_none()
            && self.bound
            && self.open.is_empty()
            && panel::read(shown).is_none()
            && panel::composer(shown).as_deref() == Some("")
        {
            self.interjections.stage(text)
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
        if self.end.is_none() || self.owner == 0 {
            return Err(fail(ResourceBusy, "Kimi is still in another turn"));
        }
        self.read()?;
        if !self.open.is_empty() {
            return Err(ResourceBusy.into());
        }
        let mark = Mark {
            turn: binding.turn_id.clone(),
            text: message(text),
            offset: self.wires.get("main").map_or(0, Tail::offset),
            after: self.seen.max(self.mark.after),
            agents: self
                .wires
                .iter()
                .filter(|(id, _)| id.as_str() != "main")
                .map(|(id, t)| (id.clone(), t.offset()))
                .collect(),
            ..self.mark.clone()
        };
        mark.save(&self.root)?;
        // Everything else describes the previous turn.
        *self = Self {
            instance: std::mem::take(&mut self.instance),
            root: std::mem::take(&mut self.root),
            mark,
            started: self.started,
            pid: self.pid,
            owner: self.owner,
            greeted: true,
            asking: self.asking,
            asks: self.asks,
            loose: self.loose,
            dir: self.dir.take(),
            wires: std::mem::take(&mut self.wires),
            seen: self.seen,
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
                if answer {
                    self.denial = None;
                    self.expected = None;
                } else {
                    self.refused = true;
                }
                Ok(json!({}))
            }
            Some("interrupt") if !self.bound || self.end.is_some() => {
                Err(fail(InvalidInput, "Kimi is not in a turn"))
            }
            Some("interrupt") if self.resting || self.pending_answer.is_some() => Err(fail(
                Unsupported,
                "only background tasks of the turn still run",
            )),
            Some("interrupt") => {
                let screen = command["screen"]
                    .as_str()
                    .filter(|s| !s.trim().is_empty())
                    .ok_or(Unsupported)?;
                self.read()?;
                if self.end.is_some()
                    || self.resting
                    || self.pending_answer.is_some()
                    || !self.open.is_empty()
                    || self.asked.is_some()
                    || panel::read(screen).is_some()
                    || screen.contains("↵ choose")
                    || screen.contains("choose · ↵ confirm")
                    || panel::modes(screen).is_some()
                    || panel::keep_history(screen).is_some()
                {
                    return Err(Unsupported.into());
                }
                Ok(json!({"input":"\u{1b}"}))
            }
            _ => Err(Unsupported.into()),
        }
    }

    fn recover(&mut self, runs: &Path, binding: &Binding, saved: &Value) -> io::Result<()> {
        let root = runs.join(&binding.session_instance);
        let mark = Mark::recover(&root, binding)?;
        let claim = &saved["request"]["claim"];
        let mut next = Self {
            instance: binding.session_instance.clone(),
            root,
            mark,
            expected: claim["text"]
                .as_str()
                .or_else(|| claim["decision"].as_str())
                .map(clean),
            asked: saved["request"]["call_id"].as_str().map(String::from),
            denial: saved["request"]["claim"]["deny_reason"]
                .is_string()
                .then_some(Denial::Unknown),
            asked_identity: saved["request"]["details"]["native_identity"]
                .as_str()
                .map(String::from),
            asked_by: saved["request"]["details"]["native_agent"]
                .as_str()
                .map(String::from),
            ..Self::default()
        };
        let dir = next.find(next.mark.native.as_deref().ok_or(NotFound)?);
        let dir = dir.ok_or(NotFound)?;
        let main = next.mark.tail(dir.join("agents/main/wire.jsonl"))?;
        next.wires.insert("main".into(), main);
        for entry in fs::read_dir(dir.join("agents"))? {
            let entry = entry?;
            let agent = entry.file_name().into_string().map_err(|_| InvalidData)?;
            if let Some(&offset) = next.mark.agents.get(&agent) {
                next.wires.insert(
                    agent,
                    Tail::at(entry.path().join("wire.jsonl"), Some(offset))?,
                );
            }
        }
        next.dir = Some(dir);
        *self = next;
        Ok(())
    }

    fn poll(&self) -> Option<Duration> {
        let soon = !self.bound || self.asked.is_some() || self.pending_answer.is_some();
        Some(Duration::from_millis(if soon { 250 } else { 1000 }))
    }

    fn take_feed(&mut self) -> Vec<Value> {
        self.evidence.take_feed()
    }
}

#[cfg(test)]
#[path = "../../insights/checks/kimi.rs"]
mod insights_native;
