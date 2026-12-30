//! What the daemon proves about one conversation. Pure state, no IO.
use crate::contract::digest;
use serde_json::{json, Map, Value};
use std::{
    collections::{HashMap, HashSet, VecDeque},
    time::{Duration, Instant},
};

/// How long an answer without a visible effect holds the next request back.
/// Time alone never decides what became of it.
const PATIENCE: Duration = Duration::from_secs(5);
/// How long a confirmed refusal waits to tell whether its reason arrived.
const FEEDBACK: Duration = Duration::from_secs(2);
/// A longer text cannot be reviewed, so it is cut and marked incomplete.
const TEXT: usize = 64 << 10;

#[derive(Clone, Copy, PartialEq)]
enum Kind {
    Command,
    Patch,
    Tool,
    Permissions,
    Form,
    Question,
}

/// Conversation, turn and item, which is empty if the request names none. An
/// item id alone may occur in two conversations.
type Key = (String, String, String);

struct Ask {
    /// Null for a question that Codex does not wait for.
    rpc: Value,
    kind: Kind,
    at: Key,
    method: String,
    params: Value,
    /// Digest of all that an answer would allow.
    identity: String,
    card: Value,
    sent: Option<bool>,
    /// Why it was refused. Codex has no field for it.
    reason: Option<String>,
    /// The daemon no longer waits, since then.
    closed: Option<Instant>,
    /// The daemon offered it on this connection.
    live: bool,
    /// The runtime has the card. Nothing else needs a verdict.
    shown: bool,
}
impl Ask {
    fn waits(&self) -> bool {
        self.live && self.closed.is_none() && self.sent.is_none()
    }
    /// Message id of the answer to a question that Codex does not wait for.
    fn echo(&self) -> String {
        format!("answer-{}", text(&self.card, "option_digest"))
    }
}

/// How an answer reaches Codex.
pub enum Act {
    Reply(Value),
    Say { client: String, text: String },
    Nothing,
}

struct Run {
    turn: String,
    /// The turn that led to this one, in whatever conversation. Codex names it.
    root: String,
}
#[derive(Default)]
struct Verdict {
    call: String,
    approved: bool,
    feedback: Option<&'static str>,
    until: Option<Instant>,
}

#[derive(Default)]
pub struct Thread {
    pub account_rate: Option<Value>,
    pub id: String,
    /// `thread/resume` with the options of this session, for a new connection.
    pub resume: Value,
    /// What Codex applied of them. It must be the same again.
    pub terms: Value,
    /// What runs is known: no gap in the events is left to look into.
    pub attached: bool,
    /// The session is over and only its turns have yet to stop.
    pub closing: bool,
    /// Turns that run now, here and in native subagents.
    running: HashMap<String, Run>,
    ended: HashSet<String>,
    /// Turns that this session began. Nothing else may be stopped.
    begun: HashSet<String>,
    /// Subagents that a gap could hide. Being named here grants nothing.
    kids: HashSet<String>,
    pub turn: Option<String>,
    /// A turn that another client began.
    guest: Option<String>,
    /// `clientUserMessageId` of our input. It is what names the native turn.
    client: String,
    pub(super) interjections: HashSet<String>,
    pub(super) evidence: crate::insights::Evidence,
    /// Input was under way when the connection broke.
    doubt: bool,
    asks: Vec<Ask>,
    asked: HashSet<String>,
    items: HashMap<Key, Value>,
    looked: Option<Instant>,
    /// A request that an earlier Hub process had answered.
    pub claimed: Option<String>,
    resolved: VecDeque<Verdict>,
    /// Reasons to tell Codex, by call: parameters of `turn/steer`.
    pub notes: Vec<(String, Value)>,
    outcome: Option<Result<(), String>>,
    /// The last message, by item, and all that the result will hold.
    answer: Option<(String, String)>,
    said: Vec<(String, String)>,
    introduced: bool,
    retired: bool,
    pub(super) over: bool,
    pub(super) wake: Option<super::Wake>,
    /// Nobody can answer any more, so a result need not wait.
    lone: bool,
}

pub fn text<'a>(v: &'a Value, key: &str) -> &'a str {
    v[key].as_str().unwrap_or_default()
}
pub fn list(v: &Value) -> impl DoubleEndedIterator<Item = &Value> {
    v.as_array().into_iter().flatten()
}
fn cut(s: &str, limit: usize) -> &str {
    &s[..s.floor_char_boundary(limit)]
}
pub fn input(text: &str) -> Value {
    json!([{"type":"text","text":text}])
}

impl Thread {
    pub fn new(id: &str) -> Self {
        Self {
            id: id.into(),
            attached: true,
            ..Self::default()
        }
    }
    /// The next turn. Nothing the last one left behind may leak into it.
    pub fn begin(&mut self, client: &str) {
        let old = std::mem::take(self);
        *self = Self {
            client: client.into(),
            id: old.id,
            resume: old.resume,
            terms: old.terms,
            attached: old.attached,
            running: old.running,
            ended: old.ended,
            begun: old.begun,
            introduced: old.introduced,
            wake: old.wake,
            ..Self::default()
        };
    }
    // Once the result has been reported the runtime no longer polls.
    fn notify(&self) {
        if let Some(wake) = self.wake.as_ref().filter(|_| self.over && !self.closing) {
            wake();
        }
    }
    pub fn busy(&self) -> bool {
        self.runs(&self.id)
    }
    pub fn runs(&self, thread: &str) -> bool {
        self.running.contains_key(thread)
    }
    /// The turn that a message can join, if it is part of ours.
    pub fn open_turn(&self) -> Option<String> {
        let run = self.running.get(&self.id)?;
        // A late answer starts its own turn. Never steer a later active turn.
        (!self.over && self.mine(&self.id, &run.turn)).then(|| run.turn.clone())
    }
    /// What may be interrupted: turns that this session began, and whatever
    /// they led to. `all` includes those that an earlier turn left behind.
    pub fn stoppable(&self, all: bool) -> Vec<Value> {
        self.running
            .iter()
            .filter(|(id, run)| {
                // Another main turn may share our root. Only its own input
                // (or our acknowledged answer) proves we started that turn.
                self.begun.contains(&run.root)
                    && (**id != self.id || self.begun.contains(&run.turn))
                    && (all || self.mine(id, &run.turn))
            })
            .map(|(id, run)| json!({"threadId":id,"turnId":run.turn}))
            .collect()
    }
    /// Nothing that this session began still runs or may yet start.
    pub fn quiet(&self) -> bool {
        let unbound = self.turn.is_none() && !self.client.is_empty();
        self.attached && !unbound && self.stoppable(true).is_empty()
    }
    pub fn client(&self) -> &str {
        &self.client
    }
    /// This conversation and the subagents worth asking about.
    pub fn conversations(&self) -> HashSet<String> {
        let known = self.running.keys().chain(&self.kids).chain([&self.id]);
        known.cloned().collect()
    }
    /// Facts are waiting that one report could not carry.
    pub fn backlog(&self, now: Instant) -> bool {
        !self.resolved.is_empty()
            || self.outcome.is_some() && self.asks.is_empty() && self.running.is_empty()
            || (self.asks.iter()).any(|a| a.closed.is_some_and(|t| now < t + PATIENCE))
    }

    pub fn apply(&mut self, message: &Value, now: Instant) {
        let p = &message["params"];
        let (method, thread) = (text(message, "method"), text(p, "threadId"));
        if method == "turn/started" {
            return self.start(thread, &p["turn"]);
        }
        if thread != self.id && !self.running.contains_key(thread) {
            return;
        }
        if let Some(rpc) = message.get("id") {
            if !self.over && !rpc.is_null() {
                self.ask(rpc, method, p);
            }
            return;
        }
        let turn = text(p, "turnId");
        match method {
            "item/started" | "item/completed" => {
                self.item(thread, turn, &p["item"], method == "item/completed")
            }
            "item/fileChange/patchUpdated" => {
                let key = (thread.into(), turn.into(), text(p, "itemId").into());
                let updated = self.items.get_mut(&key).map(|item| {
                    item["changes"] = p["changes"].clone();
                    item.clone()
                });
                if let Some(updated) = updated {
                    if self.observing(thread, turn) {
                        self.evidence.codex_item(&updated, false);
                    }
                    self.revise(key);
                }
            }
            "serverRequest/resolved" if !p["requestId"].is_null() => {
                let rpc = &p["requestId"];
                for ask in self.asks.iter_mut().filter(|a| a.rpc == *rpc && a.live) {
                    ask.closed.get_or_insert(now);
                }
            }
            "turn/completed" => self.finish(thread, &p["turn"]),
            _ => {}
        }
        self.tick(now);
    }

    fn start(&mut self, thread: &str, turn: &Value) {
        let id = text(turn, "id");
        let root = turn["rootTurnId"].as_str().unwrap_or(id);
        // A list can be older than the event that ended the turn.
        if (thread == self.id || self.begun.contains(root)) && !self.ended.contains(id) {
            let (turn, root) = (id.into(), root.into());
            self.running.insert(thread.into(), Run { turn, root });
        }
    }
    /// Whether this native turn is ours or part of the work that ours led to.
    fn mine(&self, thread: &str, turn: &str) -> bool {
        self.turn.as_deref().is_some_and(|bound| {
            let run = self.running.get(thread);
            thread == self.id && turn == bound
                || run.is_some_and(|r| r.turn == turn && r.root == bound)
        })
    }
    fn owns(&self, ask: &Ask) -> bool {
        // Our own turn asked, whether or not it still runs.
        ask.rpc.is_null() || self.mine(&ask.at.0, &ask.at.1)
    }

    fn observing(&self, thread: &str, turn: &str) -> bool {
        !self.client.is_empty()
            && thread == self.id
            && self.turn.as_deref() == Some(turn)
            && self.guest.as_deref() != Some(turn)
            && !turn.is_empty()
            && self.running.get(thread).is_some_and(|run| run.turn == turn)
    }

    /// A local daemon reports limits for the whole account. Emit them only
    /// during our own live main turn. Never infer a turn from a helper.
    pub(super) fn tracks_account(&self, params: &Value) -> bool {
        self.attached
            && !self.closing
            && self.turn.as_deref().is_some_and(|turn| {
                self.observing(&self.id, turn)
                    && params.get("threadId").is_none_or(|id| *id == self.id)
                    && params.get("turnId").is_none_or(|id| *id == turn)
            })
    }

    pub(super) fn usage(&mut self, message: &Value) {
        let p = &message["params"];
        if self.observing(text(p, "threadId"), text(p, "turnId")) {
            self.evidence.observe("codex", message);
        }
    }

    fn item(&mut self, thread: &str, turn: &str, item: &Value, done: bool) {
        if self.observing(thread, turn) {
            if text(item, "type") == "userMessage" {
                let client = text(item, "clientId");
                let direct = !self.client.is_empty()
                    && client != self.client
                    && !self.interjections.contains(client);
                self.evidence.codex_user_message(item, direct);
            } else {
                self.evidence.codex_item(item, done);
            }
        }
        let id = text(item, "id");
        let mine = self.mine(thread, turn);
        match text(item, "type") {
            "userMessage" if thread == self.id => self.heard(turn, text(item, "clientId")),
            "agentMessage"
                if done
                    && mine
                    && thread == self.id
                    && item["delivery"] == "async"
                    && list(&item["questions"]).next().is_some() =>
            {
                self.question(turn, item);
            }
            _ if self.over => {}
            "collabAgentToolCall" | "subAgentActivity" if mine => {
                let named = list(&item["receiverThreadIds"]).chain([&item["agentThreadId"]]);
                self.kids
                    .extend(named.filter_map(|v| v.as_str().map(String::from)));
            }
            "agentMessage" if done && mine && thread == self.id => {
                let said = (id.to_owned(), text(item, "text").to_owned());
                if item["delivery"] != "async" {
                    if item["phase"] != "commentary" {
                        self.answer = Some(said);
                    }
                } else {
                    self.keep(said);
                }
            }
            "commandExecution" | "fileChange" | "mcpToolCall" => {
                let key = (thread.into(), turn.into(), id.into());
                if !done {
                    self.items.insert(key.clone(), item.clone());
                    return self.revise(key);
                }
                self.items.remove(&key);
                let proof = verdict(item);
                // It was tried and went wrong, after our approval had been taken.
                let tried = |a: &Ask| a.sent.filter(|yes| *yes && a.closed.is_some());
                self.settle(|a| a.at == key, |a| proof.or(tried(a)));
                if let Some(approved) = proof.filter(|_| mine) {
                    let same = |call: &mut String| call.split('#').next() == Some(id);
                    let call = self.claimed.take_if(same);
                    self.resolved.extend(call.map(|call| Verdict {
                        call,
                        approved,
                        ..Verdict::default()
                    }));
                }
            }
            _ => {}
        }
    }
    /// A message of a user. Its id tells whose it is, and so whose turn.
    fn heard(&mut self, turn: &str, client: &str) {
        if self.client.is_empty() || turn.is_empty() {
            return;
        }
        if self.turn.is_none() {
            if client != self.client {
                self.guest = Some(turn.into());
            } else {
                self.turn = Some(turn.into());
                // Ours joined what another client had begun: theirs to stop.
                if self.guest.as_deref() != Some(turn) {
                    self.begun.insert(turn.into());
                }
            }
        }
        if self.mine(&self.id, turn) {
            let echo = |a: &Ask| a.rpc.is_null() && a.sent.is_some() && a.echo() == client;
            if self.asks.iter().any(echo) {
                if self.turn.as_deref() != Some(turn) {
                    self.begun.insert(turn.into());
                }
                self.settle(echo, |a| a.sent);
            }
        }
    }
    fn keep(&mut self, said: (String, String)) {
        if self.said.iter().all(|(known, _)| *known != said.0) {
            self.said.push(said);
        }
    }

    /// Without a verdict an answer stays unreported, the runtime keeps it uncertain.
    fn settle(&mut self, which: impl Fn(&Ask) -> bool, verdict: impl Fn(&Ask) -> Option<bool>) {
        let all = std::mem::take(&mut self.asks).into_iter();
        let (gone, kept) = all.partition(|a| which(a));
        self.asks = kept;
        for ask in gone.into_iter().filter(|a: &Ask| a.shown) {
            self.notify();
            let Some(approved) = verdict(&ask) else {
                self.retired |= ask.sent.is_none();
                continue;
            };
            let call = text(&ask.card, "call_id").to_owned();
            let reason = ask.reason.as_ref().filter(|_| !approved);
            if let Some(reason) = reason {
                let what = if ask.kind == Kind::Question {
                    "Question skipped."
                } else {
                    "Tool request denied."
                };
                self.notes.push((
                    call.clone(),
                    json!({"threadId":ask.at.0,"expectedTurnId":ask.at.1,"clientUserMessageId":ask.echo(),
                        "input":input(&format!("{what} Reason: {reason}"))}),
                ));
            }
            self.resolved.push_back(Verdict {
                call,
                approved,
                until: reason.map(|_| Instant::now() + FEEDBACK),
                ..Verdict::default()
            });
        }
    }
    /// What became of the reason for a refusal.
    pub fn fed(&mut self, call: &str, arrived: bool) {
        for verdict in self.resolved.iter_mut().filter(|v| v.call == call) {
            verdict.feedback = Some(if arrived { "delivered" } else { "failed" });
        }
    }

    /// Runs with every event and report, so nothing here needs a timer.
    fn tick(&mut self, now: Instant) {
        // These have no item to show the effect, so the daemon's word that our
        // answer ended the request has to do.
        self.settle(
            |a| !a.rpc.is_null() && a.at.2.is_empty() && a.closed.is_some(),
            |a| a.sent,
        );
        // Another client answered, or our message was lost, and nothing shows it.
        self.settle(
            |a| {
                let silent = a.sent.is_none() || a.rpc.is_null();
                silent && a.closed.is_some_and(|t| now >= t + PATIENCE)
            },
            |_| None,
        );
    }
    /// The conversation whose processes may prove that an approved command
    /// runs. Its item only tells once it has ended. Asked less often with time.
    pub fn unproven(&mut self, now: Instant) -> Option<String> {
        let (since, id) = self.asks.iter().find_map(|a| {
            let item = a.kind == Kind::Command && !a.at.2.is_empty();
            Some((a.closed.filter(|_| item)?, a.at.0.clone()))
        })?;
        let pause = (now - since) / 4;
        let pause = pause.clamp(Duration::from_millis(200), PATIENCE);
        let last = self.looked.map_or(since, |t| t.max(since));
        (now >= last + pause).then(|| {
            self.looked = Some(now);
            id
        })
    }
    pub fn executing(&mut self, thread: &str, processes: &Value) {
        let known = |a: &Ask| list(processes).any(|p| p["itemId"] == a.at.2.as_str());
        self.settle(
            |a| a.at.0 == thread && a.closed.is_some() && known(a),
            |_| Some(true),
        );
    }

    fn finish(&mut self, thread: &str, turn: &Value) {
        let id = text(turn, "id");
        let mine = self.mine(thread, id);
        if self.running.get(thread).is_some_and(|r| r.turn == id) {
            self.running.remove(thread);
        }
        self.ended.insert(id.into());
        let here = |at: &Key| at.0 == thread && at.1 == id;
        self.items.retain(|at, _| !here(at));
        self.settle(|a| !a.rpc.is_null() && here(&a.at), |_| None);
        if !mine || thread != self.id || self.over {
            return;
        }
        let error = match text(turn, "status") {
            "completed" => {
                let last = list(&turn["items"]).rev().find(|i| {
                    i["type"] == "agentMessage"
                        && i["delivery"] != "async"
                        && i["phase"] != "commentary"
                });
                let last = last.map(|i| (text(i, "id").into(), text(i, "text").into()));
                if let Some(said) = last.or(self.answer.take()) {
                    self.keep(said);
                }
                self.outcome = Some(Ok(()));
                return;
            }
            "interrupted" => "interrupted".into(),
            _ => {
                let error = &turn["error"];
                let code = error["codexErrorInfo"].as_str().unwrap_or("failed");
                format!("{code}: {}", cut(text(error, "message"), 500))
            }
        };
        // It also overrules the turn that led to it.
        self.outcome = None;
        self.fail(&error);
    }

    fn ask(&mut self, rpc: &Value, method: &str, p: &Value) {
        let kind = match method {
            "item/commandExecution/requestApproval" => Kind::Command,
            "item/fileChange/requestApproval" => Kind::Patch,
            "item/permissions/requestApproval" => Kind::Permissions,
            "item/tool/requestUserInput" => Kind::Question,
            "mcpServer/elicitation/request"
                if p["_meta"]["codex_approval_kind"] == "mcp_tool_call" =>
            {
                Kind::Tool
            }
            "mcpServer/elicitation/request" => Kind::Form,
            _ => return,
        };
        let (thread, turn) = (text(p, "threadId"), text(p, "turnId"));
        let item = match kind {
            // Its item is a process that runs already, or one command of many.
            Kind::Command if p["approvalId"].is_string() || p["kind"] == "writeStdin" => "",
            Kind::Command | Kind::Patch => text(p, "itemId"),
            // An elicitation does not name its item.
            Kind::Tool => {
                let (meta, server) = (&p["_meta"], &p["serverName"]);
                let mut calls = self.items.iter().filter(|(at, i)| {
                    at.0 == thread
                        && at.1 == turn
                        && i["type"] == "mcpToolCall"
                        && (&i["server"], &i["tool"]) == (server, &meta["tool_name"])
                        && (meta["tool_params"].is_null() || i["arguments"] == meta["tool_params"])
                });
                let one = calls.next().filter(|_| calls.next().is_none());
                one.map_or("", |(at, _)| at.2.as_str())
            }
            _ => "",
        };
        let at = (thread.into(), turn.into(), item.into());
        self.open(rpc.clone(), method, kind, at, p);
    }
    /// The changes of a patch are not in the request but in its item.
    fn revise(&mut self, at: Key) {
        let ask = self.asks.iter().find(|a| a.at == at && a.waits());
        if let Some(ask) = ask.filter(|a| a.kind == Kind::Patch) {
            let (rpc, method, params) = (ask.rpc.clone(), ask.method.clone(), ask.params.clone());
            self.open(rpc, &method, Kind::Patch, at, &params);
        }
    }
    /// Codex goes on after such a question, even past the end of the turn. It
    /// takes the answer as another message.
    fn question(&mut self, turn: &str, item: &Value) {
        // After a result only its original main turn can still ask.
        let id = text(item, "id");
        let bad = |q: &Value| {
            text(q, "title").trim().is_empty() || q["isSecret"] == true || q["is_secret"] == true
        };
        if self.lone
            || self.closing
            || id.is_empty()
            || self.asked.contains(id)
            || list(&item["questions"]).any(bad)
            || (self.over && (self.turn.as_deref() != Some(turn) || !self.begun.contains(turn)))
        {
            return;
        }
        let questions = list(&item["questions"]).enumerate().map(|(n, q)| {
            let options = list(&q["options"]).map(|o| json!({"label":o}));
            json!({"id":n.to_string(),"question":q["title"],"options":options.collect::<Vec<_>>()})
        });
        let p = json!({"itemId":item["id"],"questions":questions.collect::<Vec<_>>()});
        let at = (self.id.clone(), turn.into(), String::new());
        self.open(Value::Null, "", Kind::Question, at, &p);
        self.notify();
    }
    fn open(&mut self, rpc: Value, method: &str, kind: Kind, at: Key, p: &Value) {
        let mut card = card(kind, p, self.items.get(&at));
        if at.0 != self.id {
            card["details"]["native_agent"] = json!(at.0);
        }
        let identity = if rpc.is_null() {
            card["details"]["async"] = json!(true);
            digest(&json!([at, p, card]))
        } else {
            digest(&json!([method, p, card]))
        };
        let same = |a: &Ask| !rpc.is_null() && a.rpc == rpc;
        if let Some(old) = self.asks.iter_mut().find(|a| same(a)) {
            if old.identity == identity && old.sent.is_none() {
                // Replayed to a new subscription: still open.
                (old.live, old.closed) = (true, None);
                return;
            }
            // Its content changed, or it is open although it was answered, or
            // a restarted daemon counts from zero again. Whatever was decided
            // about the old one is not a decision about this one.
            self.settle(same, |_| None);
        }
        let name = [text(p, "approvalId"), &at.2, text(p, "itemId")];
        let name = name.into_iter().find(|n| !n.is_empty());
        let mut call = name.map_or_else(|| format!("{}:{rpc}", at.1), String::from);
        if !self.asked.insert(call.clone()) {
            // The same item asks again, for example to retry outside the
            // sandbox. A refusal would have ended it.
            self.settle(
                |a| !at.2.is_empty() && a.at == at && a.closed.is_some(),
                |_| Some(true),
            );
            call = format!("{call}#{}", self.asked.len());
            self.asked.insert(call.clone());
        }
        card["option_digest"] = json!(digest(&json!([call, identity])));
        card["call_id"] = json!(call);
        card["native_session"] = json!(self.id);
        self.asks.push(Ask {
            rpc,
            kind,
            at,
            method: method.into(),
            params: p.clone(),
            identity,
            card,
            sent: None,
            reason: None,
            closed: None,
            live: true,
            shown: false,
        });
    }

    fn current(&self, now: Instant) -> Option<usize> {
        let find = |test: &dyn Fn(&Ask) -> bool| {
            let mut asks = self.asks.iter();
            asks.position(|a| self.owns(a) && test(a))
        };
        // Once another card takes its place the runtime gives up on an answer,
        // so one whose effect may still show goes first.
        let fresh = |a: &Ask| a.closed.is_none_or(|t| now < t + PATIENCE);
        find(&|a| a.sent.is_some() && fresh(a))
            .or_else(|| find(&Ask::waits))
            .or_else(|| find(&|a| a.shown))
    }

    /// How to give this answer to exactly this card, if it is still open.
    pub fn answer(&self, request: &Value, decision: &str) -> Result<Act, &'static str> {
        if self.closing || (self.over && (self.lone || !self.attached)) {
            return Err("this turn is no longer available");
        }
        let same = |a: &Ask, key: &str| a.card[key] == request[key];
        let mut asks = self.asks.iter().filter(|a| self.owns(a));
        let ask = asks
            .find(|a| same(a, "call_id") && same(a, "option_digest") && a.waits())
            .ok_or("this request is no longer open")?;
        let free = request["claim"]["text"].as_str();
        let result = list(&ask.card["options"])
            .any(|option| option == decision)
            .then(|| reply(ask.kind, &ask.params, decision, free))
            .flatten()
            .ok_or("not an answer to this request")?;
        Ok(match (&ask.rpc, decision) {
            (Value::Null, "deny") => Act::Nothing,
            (Value::Null, _) => Act::Say {
                client: ask.echo(),
                text: script_of(&ask.params, &result["answers"]),
            },
            (rpc, _) => Act::Reply(json!({"id":rpc,"result":result})),
        })
    }
    /// Our answer is on its way. `None` takes that back: it did not leave.
    pub fn answered(&mut self, request: &Value, decision: Option<&str>) {
        let call = &request["call_id"];
        for ask in self.asks.iter_mut().filter(|a| a.card["call_id"] == *call) {
            ask.sent = decision.map(|d| d != "deny");
            let reason = request["claim"]["deny_reason"].as_str();
            ask.reason = reason
                .filter(|r| ask.sent == Some(false) && !r.is_empty())
                .map(String::from);
            if ask.rpc.is_null() {
                ask.closed = decision.map(|_| Instant::now());
            }
        }
    }
    /// Codex took the answer to a question that it does not wait for, and may
    /// have begun a turn for it.
    pub fn taken(&mut self, request: &Value, turn: &Value) {
        if let (Some(id), Some(bound)) = (turn["id"].as_str(), self.turn.clone()) {
            let thread = self.id.clone();
            self.begun.insert(id.into());
            self.start(&thread, &json!({"id":id,"rootTurnId":bound}));
        }
        let call = &request["call_id"];
        self.settle(|a| a.card["call_id"] == *call, |a| a.sent);
    }

    pub fn lost(&mut self) {
        self.attached = false;
        let here = &self.id;
        let running = self.running.drain().map(|(id, _)| id);
        self.kids.extend(running.filter(|id| id != here));
        self.doubt = !self.client.is_empty();
        for ask in self.asks.iter_mut().filter(|a| !a.rpc.is_null()) {
            ask.live = false;
        }
    }
    /// Compare with the daemon's own list, newest turn first, by going through
    /// it like through the events that a gap swallowed.
    pub fn reconcile(&mut self, thread: &str, turns: &Value, now: Instant) {
        for turn in list(turns).rev() {
            self.start(thread, turn);
            for item in list(&turn["items"]) {
                self.item(
                    thread,
                    text(turn, "id"),
                    item,
                    item["status"] != "inProgress",
                );
            }
            if turn["status"] != "inProgress" {
                self.finish(thread, turn);
            }
        }
        // Not offered again, so no longer open. Who answered, and how, only an
        // item can still tell.
        self.settle(
            |a| a.at.0 == thread && !a.live && (a.sent.is_none() || a.at.2.is_empty()),
            |_| None,
        );
        for ask in self.asks.iter_mut().filter(|a| a.at.0 == thread && !a.live) {
            ask.closed.get_or_insert(now);
        }
        if thread == self.id && std::mem::take(&mut self.doubt) {
            self.settle(|a| a.rpc.is_null() && a.sent.is_some(), |_| None);
            let bound = self.turn.as_deref();
            if !list(turns).any(|t| bound == Some(text(t, "id"))) {
                // The input never arrived, or a killed daemon had not saved it yet.
                self.fail("interrupted");
            }
        }
    }
    /// Codex answered that this turn does not run any more. Its own events tell
    /// the rest, but those of a subagent no longer count.
    pub fn stopped(&mut self, thread: &str, turn: &str) {
        if self.running.get(thread).is_some_and(|r| r.turn == turn) {
            self.running.remove(thread);
            self.ended.insert(turn.into());
            if thread != self.id {
                self.settle(|a| a.at.0 == thread, |_| None);
            }
        }
    }
    /// Give up on a turn that can neither go on nor be answered any more. A
    /// result that only waited for the rest still counts.
    pub fn fail(&mut self, reason: &str) {
        self.settle(|_| true, |_| None);
        self.lone = true;
        if !self.over && !matches!(self.outcome, Some(Ok(()))) {
            self.outcome = Some(Err(reason.into()));
        }
    }

    pub fn report(&mut self, pid: u32, now: Instant) -> Map<String, Value> {
        self.tick(now);
        let mut delta = Map::new();
        if let Some(rate) = self.account_rate.take() {
            delta.insert("account_rate".into(), rate);
        }
        if !std::mem::replace(&mut self.introduced, true) {
            delta.insert("native_session".into(), json!(self.id));
        }
        // One fact at a time: the next card must not overtake a resolution.
        if let Some(next) = self.resolved.front() {
            if next.feedback.is_some() || next.until.is_none_or(|t| now >= t) {
                let mut fact = json!({"call_id":next.call,"approved":next.approved});
                if next.until.is_some() {
                    fact["feedback"] = json!(next.feedback.unwrap_or("unconfirmed"));
                }
                self.resolved.pop_front();
                delta.insert("resolved".into(), fact);
            }
            return delta;
        }
        if let Some(at) = self.current(now).filter(|_| pid != 0) {
            (self.asks[at].shown, self.retired) = (true, false);
            let mut card = self.asks[at].card.clone();
            card["native_pid"] = json!(pid);
            card["root_pid"] = json!(pid);
            delta.insert("request".into(), card);
            return delta;
        }
        if std::mem::take(&mut self.retired) {
            delta.insert("request".into(), Value::Null);
        }
        // The turn is done when all that it led to is, while someone can still
        // answer for it.
        let goes_on = || {
            !self.attached
                || self.asks.iter().any(|a| self.owns(a))
                || (self.running.iter()).any(|(id, run)| self.mine(id, &run.turn))
        };
        if matches!(self.outcome, Some(Ok(()))) && pid != 0 && !self.lone && goes_on() {
            return delta;
        }
        if let Some(outcome) = self.outcome.take() {
            self.over = true;
            self.lone |= pid == 0;
            self.asks.clear();
            self.claimed = None;
            let (key, value) = match outcome {
                Ok(()) => {
                    let said: Vec<&str> = self.said.iter().map(|(_, t)| &**t).collect();
                    ("final_response", said.join("\n\n"))
                }
                Err(error) => ("error", error),
            };
            delta.insert(key.into(), json!(value));
        }
        delta
    }
}

/// What a finished item proves about the request for it: that it was carried
/// out, that it never was, or neither.
fn verdict(item: &Value) -> Option<bool> {
    let ran = !item["processId"].is_null() || !item["exitCode"].is_null();
    match (text(item, "type"), text(item, "status")) {
        (_, "declined") => Some(false),
        ("mcpToolCall", _) if item["error"]["message"] == "user rejected MCP tool call" => {
            Some(false)
        }
        (_, "completed") => Some(true),
        ("commandExecution", "failed") => Some(ran),
        _ => None,
    }
}

/// `decision` is one of the card's options, `free` the text of an `answer`.
fn reply(kind: Kind, p: &Value, decision: &str, free: Option<&str>) -> Option<Value> {
    // Codex also offers to change its rules for good. Nothing here does that.
    let session = decision == "approve_session";
    let approve = match decision {
        "approve" | "approve_session" => Some(true),
        "deny" => Some(false),
        _ => None,
    };
    Some(match kind {
        Kind::Command | Kind::Patch => json!({"decision":match (approve?, session) {
            (false, _) => "decline",
            (_, false) => "accept",
            (_, true) => "acceptForSession",
        }}),
        Kind::Tool if approve? => {
            let mut result = json!({"action":"accept","content":{}});
            if session {
                result["_meta"] = json!({"persist":"session"});
            }
            result
        }
        Kind::Form if approve? => return None,
        Kind::Tool | Kind::Form => json!({"action":"decline"}),
        Kind::Permissions => {
            let granted = if approve? {
                p["permissions"].clone()
            } else {
                json!({})
            };
            json!({"scope":if session { "session" } else { "turn" },"permissions":granted})
        }
        Kind::Question => match decision {
            "deny" => json!({"answers":{}}),
            "answer" => json!({"answers":answers(p, free?)?}),
            label if labels(p).any(|l| l == label) => json!({"answers":answers(p, label)?}),
            _ => return None,
        },
    })
}

/// Plain text answers a single question. Several need `{question id: text}`,
/// with a list of texts where more than one choice applies.
fn answers(p: &Value, free: &str) -> Option<Value> {
    let ids: Vec<&str> = list(&p["questions"]).map(|q| text(q, "id")).collect();
    let by_id = match (serde_json::from_str(free), &ids[..]) {
        (Ok(Value::Object(by_id)), _) if by_id.keys().all(|k| ids.contains(&k.as_str())) => by_id,
        (_, [id]) => Map::from_iter([((*id).into(), json!(free))]),
        _ => return None,
    };
    by_id
        .into_iter()
        .map(|(id, given)| {
            let words = match given {
                Value::String(one) => json!([one]),
                Value::Array(all) if all.iter().all(Value::is_string) => json!(all),
                _ => return None,
            };
            Some((id, json!({"answers":words})))
        })
        .collect::<Option<Map<_, _>>>()
        .map(Value::Object)
}
/// Choices of a single question that no fixed decision shadows.
fn labels(p: &Value) -> impl Iterator<Item = &str> {
    let one = match p["questions"].as_array().map(Vec::as_slice) {
        Some([one]) => &one["options"],
        _ => &Value::Null,
    };
    list(one)
        .filter_map(|o| o["label"].as_str())
        .filter(|l| !matches!(*l, "approve" | "approve_session" | "deny" | "answer"))
}

/// The answers as a message that says what each of them is about.
fn script_of(p: &Value, answers: &Value) -> String {
    let lines = list(&p["questions"]).filter_map(|q| {
        let given = list(&answers[text(q, "id")]["answers"]).filter_map(Value::as_str);
        let given = given.collect::<Vec<_>>().join(", ");
        (!given.is_empty()).then(|| format!("Question: {}\nAnswer: {given}", text(q, "question")))
    });
    lines.collect::<Vec<_>>().join("\n")
}

fn card(kind: Kind, p: &Value, item: Option<&Value>) -> Value {
    // Only what is there in full, and what Codex would take, can be approved.
    let mut whole;
    let mut allowed = true;
    // What a grant for the rest of the conversation would cover, if there is one.
    let mut scope = None;
    let mut options = None;
    let mut details = Map::new();
    let mut put = |key: &str, value: &Value| {
        if !value.is_null() {
            details.insert(key.into(), value.clone());
        }
    };
    let named = |v: &Value, keys: &[&str]| keys.iter().all(|k| !text(v, k).is_empty());
    put("cwd", &p["cwd"]);
    put("reason", &p["reason"]);
    let (tool, command) = match kind {
        Kind::Command => {
            let (full, net) = (text(p, "command"), &p["networkApprovalContext"]);
            put("shell_command", &p["command"]);
            put("network", net);
            put("additional_permissions", &p["additionalPermissions"]);
            let shown = script(full).unwrap_or_else(|| full.into());
            let offers = &p["availableDecisions"];
            let offered = |what: &str| list(offers).any(|d| d == what);
            allowed = offers.is_null() || offered("accept");
            let (tool, shown) = if !net.is_null() {
                whole = named(net, &["host", "protocol"]);
                scope = Some("this host");
                let host = format!("{} {}", text(net, "protocol"), text(net, "host"));
                ("network", format!("{host}\n{shown}").trim_end().into())
            } else if p["kind"] == "writeStdin" {
                (whole, scope) = (!full.is_empty(), Some("this input"));
                ("write_stdin", shown)
            } else {
                whole = named(p, &["command", "cwd"])
                    && (p["kind"].is_null() || p["kind"] == "command");
                scope = Some("this command");
                ("exec_command", shown)
            };
            scope = scope.filter(|_| offered("acceptForSession"));
            (tool.into(), shown)
        }
        Kind::Patch => {
            let changes: Vec<&Value> = item.map_or(vec![], |i| list(&i["changes"]).collect());
            whole = !changes.is_empty()
                && changes.iter().all(|c| {
                    named(c, &["path"])
                        && c["diff"].is_string()
                        && matches!(text(&c["kind"], "type"), "add" | "delete" | "update")
                });
            scope = Some("later changes of the same files");
            let short = |c: &&Value| json!({"path":c["path"],"kind":c["kind"]});
            put("changes", &changes.iter().map(short).collect());
            // One plain write is a file that a rule can judge. A move, a
            // deletion or several files are left to the reader.
            if let [one] = &changes[..] {
                if one["kind"]["type"] != "delete" && one["kind"]["move_path"].is_null() {
                    put("path", &one["path"]);
                }
            }
            let mut body = String::from("apply_patch");
            for change in changes {
                let (kind, path) = (text(&change["kind"], "type"), text(change, "path"));
                body += &format!("\n{kind} {path}");
                if let Some(to) = change["kind"]["move_path"].as_str() {
                    body += &format!(" -> {to}");
                }
                body += &format!("\n{}", text(change, "diff"));
            }
            if let Some(root) = p["grantRoot"].as_str() {
                // More than these changes, and Codex does not say for how long.
                allowed = false;
                put("grant_root", &p["grantRoot"]);
                body += &format!("\nallow writing below {root}");
            }
            ("apply_patch".into(), body)
        }
        Kind::Tool => {
            let (server, meta) = (text(p, "serverName"), &p["_meta"]);
            // A tool without parameters may have none here. Its item proves that.
            let known = item.map_or(&Value::Null, |i| &i["arguments"]);
            let given = &meta["tool_params"];
            let bare =
                given.is_null() && item.is_some() && (known.is_null() || *known == json!({}));
            whole = named(p, &["serverName"])
                && named(meta, &["tool_name"])
                && (given.is_object() || bare);
            let given = if bare { &json!({}) } else { given };
            put("arguments", given);
            let persist = &meta["persist"];
            let session = persist == "session" || list(persist).any(|v| v == "session");
            scope = session.then_some("every call of this tool");
            let tool = format!("mcp__{server}__{}", text(meta, "tool_name"));
            (tool, given.to_string())
        }
        Kind::Permissions => {
            let asked = p["permissions"].as_object();
            whole = asked.is_some_and(|all| {
                all.keys().all(|k| k == "fileSystem" || k == "network")
                    && all.values().any(|v| v.is_object())
                    && all.values().all(|v| v.is_object() || v.is_null())
            });
            scope = Some("these permissions");
            ("request_permissions".into(), p["permissions"].to_string())
        }
        Kind::Form => {
            // The form's fields are no part of a decision: it can only be refused.
            whole = false;
            put("form", &p["requestedSchema"]);
            put("url", &p["url"]);
            let tool = format!("mcp__{}__elicitation", text(p, "serverName"));
            (tool, text(p, "message").into())
        }
        Kind::Question => {
            let all: Vec<&Value> = list(&p["questions"]).collect();
            whole = !all.is_empty() && all.iter().all(|q| named(q, &["id", "question"]));
            // A secret must not pass through here.
            allowed = all.iter().all(|q| q["isSecret"] != true);
            put("question", &json!(true));
            put("questions", &p["questions"]);
            options = Some(labels(p).chain(["answer", "deny"]).collect());
            let lines: Vec<&str> = all.iter().map(|q| text(q, "question")).collect();
            ("request_user_input".into(), lines.join("\n"))
        }
    };
    let shown = cut(&command, TEXT);
    whole &= shown.len() == command.len();
    let options: Vec<&str> = match (whole && allowed, options, scope) {
        (false, ..) => vec!["deny"],
        (_, Some(own), _) => own,
        (_, None, None) => vec!["approve", "deny"],
        (_, None, Some(scope)) => {
            put("session_scope", &json!(scope));
            // Callers also choose by position, so the wider grant comes last.
            vec!["approve", "deny", "approve_session"]
        }
    };
    json!({
        "tool":tool,"command":shown,"options":options,"details":details,
        "incomplete_command":!whole,"principle_required":false
    })
}

/// The script inside `shell -Command '<script>'`. Codex joins its argv with
/// POSIX quoting. Anything else is shown as it is.
fn script(command: &str) -> Option<String> {
    let mut argv = vec![];
    let mut word: Option<String> = None;
    let mut chars = command.chars();
    while let Some(c) = chars.next() {
        match c {
            c if c.is_whitespace() => argv.extend(word.take()),
            '\'' => {
                let word = word.get_or_insert_default();
                loop {
                    match chars.next()? {
                        '\'' => break,
                        c => word.push(c),
                    }
                }
            }
            '"' => {
                let word = word.get_or_insert_default();
                loop {
                    match chars.next()? {
                        '"' => break,
                        '\\' => match chars.next()? {
                            c @ ('$' | '`' | '"' | '\\') => word.push(c),
                            c => word.extend(['\\', c]),
                        },
                        c => word.push(c),
                    }
                }
            }
            '\\' => word.get_or_insert_default().push(chars.next()?),
            c => word.get_or_insert_default().push(c),
        }
    }
    argv.extend(word);
    let [shell, flags @ .., script] = &argv[..] else {
        return None;
    };
    let name = shell.rsplit(['\\', '/']).next()?.to_ascii_lowercase();
    let known = ["pwsh", "powershell", "bash", "sh", "zsh", "cmd"];
    let last = flags.last()?.to_ascii_lowercase();
    (known.contains(&name.trim_end_matches(".exe"))
        && ["-command", "-c", "-lc", "/c"].contains(&last.as_str())
        && flags.iter().all(|f| f.starts_with(['-', '/'])))
    .then(|| script.clone())
}
