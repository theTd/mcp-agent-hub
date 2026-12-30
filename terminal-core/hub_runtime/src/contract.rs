use serde::{Deserialize, Serialize};
use serde_json::{json, Map, Value};
use sha2::{Digest, Sha256};
use std::collections::BTreeMap;

pub type Result<T> = std::result::Result<T, Error>;

#[derive(Debug, Clone, Copy, PartialEq)]
pub struct Error(pub u16, pub &'static str);

impl Error {
    pub fn body(self) -> Value {
        json!({"v":1,"error":self.1,"code":self.1,"message":self.1,"retryable":self.0==503})
    }
}
pub(crate) const INVALID: Error = Error(400, "invalid");
pub(crate) const UNKNOWN: Error = Error(404, "unknown");
pub(crate) const STALE: Error = Error(409, "stale");
pub(crate) const UNAVAILABLE: Error = Error(503, "unavailable");
/// Receipts of the approval policy are kept under this name. No client may use it.
pub(crate) const REVIEWER: &str = "policy";
/// Who answers a card. The proven identity decides that, nothing in the command.
#[derive(Debug, Clone, Copy, PartialEq)]
pub(crate) enum Caller {
    /// The owner, at the console of this Hub.
    Person,
    Agent,
    Policy,
}
/// Prefix of a wait handle for several sessions.
pub(crate) const GROUP: &str = "wg_";
impl From<rusqlite::Error> for Error {
    fn from(_: rusqlite::Error) -> Self {
        UNAVAILABLE
    }
}

pub(crate) fn id(prefix: &str) -> String {
    format!("{prefix}{}", uuid::Uuid::new_v4().simple())
}
pub(crate) fn digest(v: &impl Serialize) -> String {
    format!(
        "{:x}",
        Sha256::digest(serde_json::to_vec(v).expect("wire values serialize"))
    )
}
pub fn key(s: &str) -> bool {
    !matches!(s, "." | "..")
        && (1..=128).contains(&s.len())
        && s.bytes()
            .all(|b| b.is_ascii_alphanumeric() || b"._:-".contains(&b))
}

// JSON object keys must remain unique after escape decoding. In a valid
// document every colon outside a string denotes one field, including arrays.
pub fn parse_object(bytes: &[u8]) -> std::result::Result<Value, Error> {
    fn fields(v: &Value) -> usize {
        match v {
            Value::Object(m) => m.len() + m.values().map(fields).sum::<usize>(),
            Value::Array(a) => a.iter().map(fields).sum(),
            _ => 0,
        }
    }
    let v: Value = serde_json::from_slice(bytes).map_err(|_| INVALID)?;
    let mut chars = bytes.iter();
    let (mut n, mut quoted) = (0, false);
    while let Some(&ch) = chars.next() {
        match ch {
            b'\\' if quoted => {
                chars.next();
            }
            b'"' => quoted = !quoted,
            b':' if !quoted => n += 1,
            _ => {}
        }
    }
    if !v.is_object() || n != fields(&v) {
        return Err(INVALID);
    }
    Ok(v)
}

#[derive(Clone, Deserialize, Serialize, Debug)]
#[serde(deny_unknown_fields)]
pub struct Command {
    pub v: u8,
    pub command_id: String,
    pub action: String,
    #[serde(default)]
    pub target: Value,
    pub payload: Value,
}
impl Command {
    pub fn fingerprint(&self) -> String {
        fn normalize(action: &str, payload: &mut Value) {
            let Some(obj) = payload.as_object_mut() else {
                return;
            };
            match action {
                "spawn_subagent" => obj.retain(|k, v| match k.as_str() {
                    "strict_mcp_config" => v.as_bool() != Some(false),
                    "auto_approve_once_prefixes" | "disabled_mcp_servers" | "extra_roots" => {
                        v != &json!([])
                    }
                    "mcp_servers" => v != &json!({}),
                    "brief_markdown" => !v.is_null() && v.as_str() != Some(""),
                    _ => !v.is_null(),
                }),
                "respond_to_subagent" => obj.retain(|k, v| {
                    !v.is_null()
                        && !(matches!(k.as_str(), "principle_one_off" | "principle_group_scope")
                            && v.as_bool() == Some(false))
                }),
                "spawn_subagents" | "create_wait_group" | "respond_to_subagents" => {
                    if action != "respond_to_subagents"
                        && obj.get("mode").is_some_and(|v| v == "all")
                    {
                        obj.remove("mode");
                    }
                    let (field, member) = if action == "spawn_subagents" {
                        ("tasks", "spawn_subagent")
                    } else {
                        ("answers", "respond_to_subagent")
                    };
                    for item in obj
                        .get_mut(field)
                        .and_then(Value::as_array_mut)
                        .into_iter()
                        .flatten()
                    {
                        normalize(member, item);
                    }
                }
                _ => {}
            }
        }
        let mut payload = self.payload.clone();
        normalize(&self.action, &mut payload);
        digest(
            &json!({"v":self.v,"action":self.action,"command_id":self.command_id,"target":self.target,"payload":payload}),
        )
    }
    pub fn validate(&self) -> Result<()> {
        if self.v != 1 || !key(&self.command_id) || !self.payload.is_object() {
            return Err(INVALID);
        }
        Ok(())
    }
}

#[derive(Deserialize, Debug)]
#[serde(deny_unknown_fields)]
pub(crate) struct Spawn {
    pub agent_type: String,
    pub leaf_worker: bool,
    pub env: Option<BTreeMap<String, String>>,
    pub extra_args: Option<Vec<String>>,
    pub approval_reviewer_notes: Option<String>,
    pub approval_reviewer_max_auto_approvals: Option<u32>,
    #[serde(default)]
    pub task: String,
    #[serde(default)]
    pub title: Option<String>,
    #[serde(default)]
    pub approval_mode: Option<String>,
    #[serde(default)]
    pub approval_reviewer: Option<bool>,
    /// Commands that are approved once each without asking.
    #[serde(default)]
    pub auto_approve_once_prefixes: Vec<String>,
    #[serde(default)]
    pub cwd: Option<String>,
    #[serde(default)]
    pub model: Option<String>,
    #[serde(default)]
    pub thinking_level: Option<String>,
    #[serde(default)]
    pub mcp_servers: BTreeMap<String, Value>,
    #[serde(default)]
    pub disabled_mcp_servers: Vec<String>,
    /// Only the servers named here, none of the profile or the engine.
    #[serde(default)]
    pub strict_mcp_config: bool,
    #[serde(default)]
    pub extra_roots: Vec<String>,
    #[serde(default)]
    pub compaction_threshold: Option<Threshold>,
}
pub(crate) fn valid_server(name: &str, s: &Value, owner: bool) -> bool {
    let plain = |v: &str| !v.is_empty() && v.len() <= 4096 && !v.contains(char::is_control);
    let map = |field: &str| {
        s.get(field).is_none_or(|v| {
            v.as_object().is_some_and(|m| {
                m.iter()
                    .all(|(k, v)| plain(k) && v.as_str().is_some_and(plain))
            })
        })
    };
    let Some(fields) = s.as_object() else {
        return false;
    };
    key(name)
        && if let Some(url) = s["url"].as_str() {
            fields
                .keys()
                .all(|k| matches!(k.as_str(), "url" | "headers"))
                && plain(url)
                && (url.starts_with("http://") || url.starts_with("https://"))
                && map("headers")
        } else {
            owner
                && fields
                    .keys()
                    .all(|k| matches!(k.as_str(), "command" | "args" | "env"))
                && s["command"].as_str().is_some_and(plain)
                && map("env")
                && s.get("args").is_none_or(|v| {
                    v.as_array()
                        .is_some_and(|a| a.iter().all(|v| v.as_str().is_some_and(plain)))
                })
        }
}
#[derive(Deserialize, Serialize, Debug)]
#[serde(deny_unknown_fields)]
pub(crate) struct Threshold {
    /// `percent` or `tokens`, whichever the engine counts.
    unit: String,
    value: u32,
}
impl Threshold {
    fn sound(&self) -> bool {
        match self.unit.as_str() {
            "percent" => (1..=99).contains(&self.value),
            "tokens" => self.value >= 1000,
            _ => false,
        }
    }
}
/// Folders that one session may have beside its own.
const ROOTS: usize = 8;
impl Spawn {
    /// What the caller set of the settings that only some engines honour.
    pub fn settings(&self) -> Result<Map<String, Value>> {
        let plain = |s: &str| !s.is_empty() && s.len() <= 4096 && !s.chars().any(char::is_control);
        let server = |(name, s): (&String, &Value)| valid_server(name, s, true);
        let off = &self.disabled_mcp_servers;
        if self.mcp_servers.len().max(off.len()) > 32
            || self.extra_roots.len() > ROOTS
            || !self.mcp_servers.iter().all(server)
            || !off.iter().all(|name| plain(name))
            || !self
                .title
                .iter()
                .all(|t| plain(t) && t.chars().count() <= 200)
            || !self
                .compaction_threshold
                .as_ref()
                .is_none_or(Threshold::sound)
        {
            return Err(INVALID);
        }
        let mut all = Map::new();
        let mut set = |name: &str, used: bool, value: Value| {
            if used {
                all.insert(name.into(), value);
            }
        };
        set(
            "mcp_servers",
            !self.mcp_servers.is_empty(),
            json!(self.mcp_servers),
        );
        set("disabled_mcp_servers", !off.is_empty(), json!(off));
        set("strict_mcp_config", self.strict_mcp_config, json!(true));
        set(
            "extra_roots",
            !self.extra_roots.is_empty(),
            json!(self.extra_roots),
        );
        let limit = &self.compaction_threshold;
        set("compaction_threshold", limit.is_some(), json!(limit));
        Ok(all)
    }
}
/// Text reaches a terminal, a command line or an engine API. The same bounds apply to each.
pub(crate) fn text(raw: &str) -> Result<()> {
    // Another control character could leave a paste and press a key.
    let key = |c: char| c.is_control() && !matches!(c, '\n' | '\r' | '\t');
    if raw.trim().is_empty() || raw.contains(key) || raw.encode_utf16().count() > 16000 {
        return Err(INVALID);
    }
    Ok(())
}

#[derive(Deserialize, Debug)]
#[serde(deny_unknown_fields)]
pub(crate) struct Answer {
    /// One of the offered options, or the next three fields choose it.
    #[serde(default)]
    pub decision: String,
    /// Counts from 1.
    option_index: Option<usize>,
    /// The wording of an option, or free text.
    answer: Option<String>,
    custom_input: Option<String>,
    pub deny_reason: Option<String>,
    pub approval_principle: Option<String>,
    /// Free text for a question that offers `answer`.
    pub text: Option<String>,
    #[serde(default)]
    pub principle_one_off: bool,
    #[serde(default)]
    pub principle_group_scope: bool,
}
impl Answer {
    /// Reduce the ways to choose to one decision. Two choices at once are refused.
    /// A reason alone is a refusal, and so is free text beside one.
    pub fn choose(mut self, req: &Request) -> Result<Self> {
        for said in [
            &mut self.answer,
            &mut self.custom_input,
            &mut self.deny_reason,
            &mut self.approval_principle,
        ] {
            said.take_if(|said| said.trim().is_empty());
        }
        let mut free = self.custom_input.take();
        let named = (!self.decision.is_empty()).then(|| std::mem::take(&mut self.decision));
        let chosen = match (named, self.option_index, self.answer.take()) {
            (Some(decision), None, None) => Some(decision),
            (None, Some(n), None) => n.checked_sub(1).and_then(|n| req.options.get(n)).cloned(),
            (None, None, Some(said)) if req.options.contains(&said) => Some(said),
            (None, None, Some(said)) => {
                self.text = Some(said);
                Some("answer".into())
            }
            (None, None, None) if self.deny_reason.is_some() => Some("deny".into()),
            (None, None, None) if free.is_some() => {
                self.text = free.take();
                Some("answer".into())
            }
            _ => None,
        };
        self.decision = chosen.ok_or(INVALID)?;
        if let Some(said) = free {
            let reason = self.deny_reason.get_or_insert_with(|| said.clone());
            if self.decision != "deny" || *reason != said {
                return Err(INVALID);
            }
        }
        Ok(self)
    }
    /// Whether this text says enough to stand as a reason or a principle.
    fn usable(said: &Option<String>) -> bool {
        const EMPTY: [&str; 29] = [
            "no",
            "nope",
            "deny",
            "denied",
            "reject",
            "rejected",
            "decline",
            "declined",
            "cancel",
            "stop",
            "拒绝",
            "不行",
            "不允许",
            "不同意",
            "不可以",
            "不要",
            "不批准",
            "不通过",
            "不放行",
            "禁止",
            "取消",
            "算了",
            "ok",
            "yes",
            "approve",
            "可以",
            "你看着办",
            "na",
            "none",
        ];
        said.as_deref().is_some_and(|said| {
            let letters = said.chars().filter(|c| c.is_alphanumeric());
            let word = letters.flat_map(char::to_lowercase).collect::<String>();
            word.chars().count() >= 2 && line(said) && !EMPTY.contains(&word.as_str())
        })
    }
    /// The words that may hold beyond this one card. A bare "no" is an answer,
    /// not a rule, and what is said to a question is not one either.
    pub fn standing(&self, req: &Request) -> (Option<&str>, bool) {
        let principle = Some(&self.approval_principle).filter(|said| Self::usable(said));
        let reason = self.decision == "deny" && Self::usable(&self.deny_reason);
        let once = self.principle_one_off || req.question || principle.is_none() && !reason;
        (principle.and_then(|said| said.as_deref()), once)
    }
    pub fn validate(&self, req: &Request, caller: Caller) -> Result<()> {
        if self.decision != "deny" && self.deny_reason.is_some()
            || (self.decision == "answer") != self.text.is_some()
        {
            return Err(INVALID);
        }
        if req.incomplete_command && self.decision != "deny" {
            return Err(Error(403, "incomplete_command_cannot_approve"));
        }
        // An engine's own question may offer other choices. Nothing outside the card is accepted.
        if !req.options.contains(&self.decision) {
            return Err(INVALID);
        }
        self.text.as_deref().map_or(Ok(()), text)?;
        // An agent answers for somebody else and has to say why.
        if caller == Caller::Agent && !req.question {
            if req.principle_required && !Self::usable(&self.approval_principle) {
                return Err(Error(403, "principle_required"));
            }
            if self.decision == "deny" && !Self::usable(&self.deny_reason) {
                return Err(Error(403, "deny_reason_required"));
            }
        }
        let said = [&self.deny_reason, &self.approval_principle];
        if !said.into_iter().flatten().all(|said| line(said)) {
            return Err(INVALID);
        }
        Ok(())
    }
}
/// A remark of a caller that is shown and handed on as one line.
fn line(said: &str) -> bool {
    said.chars().count() <= 1024 && !said.chars().any(char::is_control)
}

#[derive(Clone, Debug, Default, Serialize, Deserialize, PartialEq, Eq)]
pub struct Binding {
    pub task_id: String,
    pub session_id: String,
    pub session_instance: String,
    pub turn_id: String,
}
impl Binding {
    pub fn new(agent: &str) -> Self {
        Self {
            task_id: id("task-"),
            session_id: id(&format!("{agent}-")),
            session_instance: id("instance-"),
            turn_id: id("turn-"),
        }
    }
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub(crate) struct Request {
    #[serde(default)]
    pub request_id: String,
    #[serde(default)]
    pub session_id: String,
    pub call_id: String,
    pub native_session: String,
    pub native_pid: u64,
    #[serde(default)]
    pub root_pid: u32,
    pub command: String,
    pub tool: String,
    pub option_digest: String,
    #[serde(default)]
    pub incomplete_command: bool,
    #[serde(default)]
    pub principle_required: bool,
    /// The engine asks something. That is no approval: it can be left open by
    /// anyone, and the policy has no say in it.
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    pub question: bool,
    pub options: Vec<String>,
    /// The engine's own description, for the reader and the approval policy.
    #[serde(default, skip_serializing_if = "Value::is_null")]
    pub details: Value,
    #[serde(default)]
    pub at_ms: i64,
    /// The policy still judges it. Nobody is asked until it has.
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    pub held: bool,
    /// What the policy found, for whoever decides.
    #[serde(default, skip_serializing_if = "Value::is_null")]
    pub advice: Value,
    pub claim: Option<Claim>,
}
#[derive(Clone, Debug, Serialize, Deserialize)]
pub(crate) struct Claim {
    #[serde(default)]
    pub actor: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub owner: Option<String>,
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    pub transferred: bool,
    pub command_id: String,
    pub decision: String,
    pub deny_reason: Option<String>,
    pub approval_principle: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub text: Option<String>,
}
impl Request {
    /// Offer only what this Hub can answer for. The rest of the card is evidence.
    pub fn narrow(&mut self) {
        // A form without a field for free text offers only its own choices.
        self.question = self.details["question"] == true
            || self.options.iter().any(|option| option == "answer");
        if self.incomplete_command {
            self.options.retain(|option| option == "deny");
        } else if !self.question {
            // A session answer needs a reach that the engine itself has named.
            let named = self.details["session_scope"].as_str();
            let named = named.is_some_and(|scope| !scope.trim().is_empty());
            self.options.retain(|option| match option.as_str() {
                "approve" | "deny" => true,
                "approve_session" => named,
                _ => false,
            });
        }
    }
}
/// What the current turn was asked for, for the policy.
#[derive(Clone, Debug, Serialize, Deserialize)]
pub(crate) struct Intent {
    pub turn_id: String,
    pub text: String,
}
/// An answered card that the engine replaced before it had proved the answer.
#[derive(Clone, Debug, Serialize, Deserialize)]
pub(crate) struct Replaced {
    pub request_id: String,
    pub call_id: String,
    pub command: String,
    pub claim: Claim,
}
/// The reason of a refusal, for an engine whose own box takes none. It opens a
/// turn of its own as soon as the one of the refusal has ended.
#[derive(Clone, Debug, Serialize, Deserialize)]
pub(crate) struct Feedback {
    #[serde(flatten)]
    pub origin: Origin,
    pub text: String,
    /// The turn that carries it.
    pub turn_id: Option<String>,
}
/// What the Hub itself says after a lost link. It asks for nothing new.
pub(crate) const CONTINUE: &str = "上一次运行时与共享服务断开连接，任务中途中断。请从断开处继续完成原任务；已完成的部分不要重做，完成后按原要求汇报。";
/// Pauses before each new start, in milliseconds.
const PAUSES: [i64; 3] = if cfg!(test) {
    [200; 3]
} else {
    [1500, 5000, 15_000]
};
/// The link between an engine and its own service was lost, and the Hub resumes
/// the conversation. Bounded per word of the caller and over time.
#[derive(Clone, Debug, Default, Serialize, Deserialize)]
pub(crate) struct Relink {
    /// Since the caller last said something.
    pub tries: usize,
    /// All within the last half hour.
    pub past: Vec<i64>,
    /// When the next one is due.
    pub due_ms: Option<i64>,
    /// The engine never got what the caller said last, so that is said again.
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    pub unsent: bool,
}
impl Relink {
    const MOST: usize = 6;
    const WINDOW_MS: i64 = 30 * 60 * 1000;
    /// Plan the next one, if there is one left. `unsent` is about the turn that
    /// was lost. If that only told the engine to go on, it has the rest.
    pub fn plan(&mut self, unsent: bool) -> bool {
        self.unsent = unsent && (self.tries == 0 || self.unsent);
        let now = now_ms();
        self.past.retain(|at| now - at < Self::WINDOW_MS);
        let pause = PAUSES.get(self.tries);
        let pause = pause.filter(|_| self.past.len() < Self::MOST);
        self.due_ms = pause.map(|pause| now + pause);
        self.unsent &= self.due_ms.is_some();
        self.due_ms.is_some()
    }
}
/// Who asked. The owner of a session and the desktop use separate receipts.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub(crate) struct Origin {
    pub actor: String,
    pub command_id: String,
}
impl Origin {
    pub fn new(actor: &str, c: &Command) -> Self {
        Self {
            actor: actor.into(),
            command_id: c.command_id.clone(),
        }
    }
}
/// A change of the policy's own tables that belongs to the next commit.
#[derive(Clone, Debug)]
pub(crate) enum Audit {
    Configure(Value),
    Revoke(String),
    /// An answer of the policy, by the digest of the advice it rests on.
    Claim {
        request: Value,
        review: Value,
        digest: String,
        command_id: String,
    },
    /// An answer of a person or a parent.
    Answered {
        request: Value,
        answer: Value,
    },
    Note {
        request: Value,
        advice: Value,
    },
    Open {
        request: Value,
        review: Value,
    },
    /// The end of a review. It must come out as `approve` says, or nothing changes.
    Close {
        request: Value,
        review: Value,
        review_id: String,
        reply: Option<String>,
        command_id: String,
        approve: bool,
    },
    Withdraw,
}
pub(crate) fn now_ms() -> i64 {
    let now = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH);
    now.map_or(0, |at| at.as_millis() as i64)
}
/// A follow-up that has not reached the engine.
#[derive(Clone, Debug, Serialize, Deserialize)]
pub(crate) struct Message {
    #[serde(flatten)]
    pub origin: Origin,
    pub ticket: i64,
    pub text: String,
}
#[derive(Clone, Copy, Debug, Serialize, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub(crate) enum Status {
    Queued,
    Starting,
    Running,
    Idle,
    Done,
    Failed,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub(crate) struct Session {
    #[serde(flatten)]
    pub binding: Binding,
    pub owner: String,
    pub wait_handle: String,
    pub revision: i64,
    pub task: String,
    /// The profile and its engine.
    #[serde(default = "omp")]
    pub agent_type: String,
    #[serde(default = "omp")]
    pub engine: String,
    #[serde(default)]
    pub model: Option<String>,
    /// The login of its engine for good, or that of the profile.
    #[serde(default)]
    pub account: Option<String>,
    /// The guide that held when it was sent, without its text.
    #[serde(default)]
    pub route: Value,
    #[serde(default)]
    pub created_at_ms: i64,
    /// Kept by the store, like the revision.
    #[serde(default)]
    pub updated_at_ms: i64,
    #[serde(default)]
    pub ended_at_ms: Option<i64>,
    /// The validated launch options, kept for a delayed start or a resume.
    #[serde(default)]
    pub spawn: Value,
    #[serde(default)]
    pub spawned_by: Value,
    #[serde(default)]
    pub step_count: u64,
    #[serde(default)]
    pub current_activity: Option<String>,
    #[serde(default)]
    pub last_output_at_ms: Option<i64>,
    #[serde(default)]
    pub files_changed: Vec<String>,
    #[serde(default)]
    pub dispatch: Value,
    pub status: Status,
    #[serde(default)]
    pub pid: Option<u32>,
    // The approval card is cleared before the final message may be committed.
    #[serde(default)]
    pub logger_pid: Option<u64>,
    /// The engine's conversation, and the instance whose directory first held it.
    #[serde(default)]
    pub native_session: Option<String>,
    #[serde(default)]
    pub native_instance: Option<String>,
    #[serde(default)]
    pub launching: Option<Origin>,
    #[serde(default)]
    pub closing: Option<Origin>,
    /// Place in the queue of a start that waits for a slot.
    #[serde(default)]
    pub ticket: Option<i64>,
    #[serde(default)]
    pub messages: Vec<Message>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub message_origin: Option<Origin>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub draft_rev: Option<u64>,
    #[serde(default)]
    pub clear_pending: bool,
    /// Missing in a session from before it was kept. The policy then asks.
    #[serde(default)]
    pub intent: Option<Intent>,
    /// The batch that it was started with. Its members may share a principle.
    #[serde(default)]
    pub group: Option<String>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub replaced: Vec<Replaced>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub feedback: Vec<Feedback>,
    #[serde(default)]
    pub relink: Relink,
    /// What the engine remarked in this turn, short of an error.
    #[serde(default)]
    pub notice: Value,
    #[serde(default)]
    pub insights: Value,
    #[serde(skip)]
    pub routing_audit: Option<crate::critic::Permit>,
    /// Receipts that the next commit finalizes.
    #[serde(skip)]
    pub finish: Vec<(Origin, &'static str)>,
    /// What has become of a reason, for the receipt of its refusal.
    #[serde(skip)]
    pub told: Vec<(Origin, &'static str)>,
    /// With the context that the policy judges in.
    #[serde(skip)]
    pub audit: Vec<(Value, Audit)>,
    /// The policy looks at each card first.
    #[serde(default)]
    pub judged: bool,
    #[serde(default)]
    pub input_count: u64,
    pub request: Option<Request>,
    pub final_response: Option<String>,
    pub error: Option<String>,
    /// The engine's own words for the error.
    #[serde(default)]
    pub error_detail: Option<String>,
    /// What the next commit adds to the record of its login: `pick` or `quota`.
    #[serde(skip)]
    pub usage: Option<&'static str>,
    #[serde(default)]
    pub exit_code: Option<i32>,
    pub archived: bool,
}
fn omp() -> String {
    "omp".into()
}
impl Session {
    pub fn new(owner: &str, agent: &str, engine: &str, task: &str) -> Self {
        let binding = Binding::new(agent);
        Self {
            intent: Some(Intent {
                turn_id: binding.turn_id.clone(),
                text: task.into(),
            }),
            binding,
            owner: owner.into(),
            wait_handle: id("wh_"),
            revision: 0,
            task: task.into(),
            agent_type: agent.into(),
            engine: engine.into(),
            model: None,
            account: None,
            route: Value::Null,
            created_at_ms: now_ms(),
            updated_at_ms: 0,
            ended_at_ms: None,
            spawn: Value::Null,
            spawned_by: Value::Null,
            step_count: 0,
            current_activity: None,
            last_output_at_ms: None,
            files_changed: vec![],
            dispatch: Value::Null,
            status: Status::Starting,
            pid: None,
            logger_pid: None,
            native_session: None,
            native_instance: None,
            launching: None,
            closing: None,
            ticket: None,
            messages: vec![],
            message_origin: None,
            draft_rev: None,
            clear_pending: false,
            group: None,
            replaced: vec![],
            feedback: vec![],
            relink: Relink::default(),
            notice: Value::Null,
            insights: Value::Null,
            routing_audit: None,
            finish: vec![],
            told: vec![],
            audit: vec![],
            judged: false,
            input_count: 0,
            request: None,
            final_response: None,
            error: None,
            error_detail: None,
            usage: None,
            exit_code: None,
            archived: false,
        }
    }
    /// Nothing waits for an archived session. Its unsent messages are cancelled with it.
    pub(crate) fn async_question(&self) -> bool {
        self.engine == "codex"
            && self.status == Status::Done
            && self.request.as_ref().is_some_and(|r| {
                r.question
                    && r.tool == "request_user_input"
                    && r.details["async"] == true
                    && r.details["question"] == true
                    && self.native_session.as_ref() == Some(&r.native_session)
                    && self.pid == Some(r.root_pid)
            })
    }
    pub(crate) fn retire_question(&mut self) {
        if self.async_question() && self.request.as_ref().is_some_and(|r| r.claim.is_none()) {
            self.request = None;
        }
    }
    pub fn archive(&mut self) {
        self.retire_question();
        self.archived = true;
        self.clear_pending = false;
        self.draft_rev = None;
        self.ticket = None;
        self.relink.due_ms = None;
        self.cancel_messages();
    }
    pub fn cancel_messages(&mut self) {
        self.finish
            .extend(self.messages.drain(..).map(|m| (m.origin, "cancelled")));
    }
    /// Begin another turn, for a command unless the Hub itself has something to
    /// say. The old identity stays the fence of the commit that records it.
    pub fn next_turn(&mut self, origin: Option<Origin>, text: String) {
        let turn_id = id("turn-");
        self.binding.turn_id = turn_id.clone();
        let again = self.repeats(&text);
        self.relink.due_ms = None;
        let same = self.intent.as_mut().filter(|_| again || text == CONTINUE);
        if let Some(intent) = same {
            intent.turn_id = turn_id;
            self.relink.tries += 1;
            self.relink.past.push(now_ms());
        } else {
            self.intent = Some(Intent { turn_id, text });
            self.relink.tries = 0;
            self.relink.unsent = false;
        }
        self.launching = origin;
        self.message_origin = None;
        self.draft_rev = None;
        self.status = Status::Starting;
        self.request = None;
        self.replaced.clear();
        self.notice = Value::Null;
        self.insights = Value::Null;
        self.final_response = None;
        self.error = None;
        self.error_detail = None;
        self.exit_code = None;
    }
    /// Whether this is the text that the lost turn certainly did not send, and
    /// that is due to be sent. Later the same words are a turn of their own.
    pub fn repeats(&self, text: &str) -> bool {
        let due = self.relink.unsent && self.relink.due_ms.is_some();
        due && self.intent.as_ref().is_some_and(|i| i.text == text)
    }
    /// Settle the reasons that this state decides. Each is told at most once:
    /// one that was written and not answered stays unconfirmed for good.
    pub fn conclude_feedback(&mut self) {
        let over = self.archived || self.status == Status::Failed;
        let unwritten = self.error.as_deref() == Some("follow_up_failed");
        let turn = &self.binding.turn_id;
        for told in std::mem::take(&mut self.feedback) {
            let state = match &told.turn_id {
                Some(at) if at == turn && self.status == Status::Done => "delivered",
                Some(_) if over && !unwritten => "unconfirmed",
                _ if over => "failed",
                _ => {
                    self.feedback.push(told);
                    continue;
                }
            };
            self.told.push((told.origin, state));
        }
    }
    /// Whether something still follows the turn that has ended.
    pub fn owes(&self) -> bool {
        !self.messages.is_empty() || !self.feedback.is_empty() || self.relink.due_ms.is_some()
    }
    /// What a restart has to preserve. A message that waits would be lost.
    pub fn standing(&self) -> String {
        match self.owes() {
            false => json!(self.status).as_str().unwrap_or_default().into(),
            true => "messages".into(),
        }
    }
    pub fn settled(&self) -> bool {
        matches!(self.status, Status::Done | Status::Failed)
    }
    /// The start has not begun, or has begun without a committed result.
    pub fn opening(&self) -> bool {
        matches!(self.status, Status::Queued | Status::Starting)
    }
    pub fn fail(&mut self, reason: &str) {
        // A claimed card remains queryable as unconfirmed even after exit.
        if self.request.as_ref().is_some_and(|r| r.claim.is_none()) {
            self.request = None;
        }
        self.status = Status::Failed;
        self.error = Some(reason.into());
    }
    pub fn view(&self) -> Value {
        let ticket = self.ticket.or(self.messages.first().map(|m| m.ticket));
        let mut v = json!({"v":1,"agent_type":self.agent_type,"engine":self.engine,"model":self.model,
            "context_window":self.insights["context_window"],
            "status":self.status,"wait_handle":self.wait_handle,"revision":self.revision,
            "input_count":self.input_count,"archived":self.archived,"read_only":false,
            "resumable":self.native_session.is_some() && crate::engines::features(&self.engine).resume,
            "queue":ticket.map(|ticket| json!({"ticket":ticket,"messages":self.messages.len()})),
            "title":self.spawn["title"],"route":self.route,"exit_code":self.exit_code,"notice":self.notice,
            "final_response":self.final_response,"error":self.error,"error_detail":self.error_detail});
        let reference = self.native_session.as_deref().and_then(|id| {
            let id = if self.engine == "omp" && id.ends_with(".jsonl") {
                let stem = id.strip_suffix(".jsonl")?;
                stem.get(stem.len().checked_sub(36)?..)?
            } else {
                id
            };
            if id.is_empty()
                || id.len() > 128
                || !id
                    .bytes()
                    .all(|c| c.is_ascii_alphanumeric() || b"_-".contains(&c))
            {
                return None;
            }
            Some(match self.engine.as_str() {
                "agy" => json!({"conversation_id":id}),
                "codex" => json!({"thread_id":id}),
                "claude" | "kimi" | "omp" | "doubao" => json!({"session_id":id}),
                _ => return None,
            })
        });
        let alive = self.pid.is_some() && self.exit_code.is_none() && !self.archived;
        v["process_alive"] = json!(alive);
        v["turn_open"] =
            json!(!self.archived && matches!(self.status, Status::Running | Status::Starting));
        v["spawned_by"] = self.spawned_by.clone();
        v["conversation_ref"] = json!(reference);
        v["approval_principle_group"] = json!(self.group);
        v["step_count"] = json!(self.step_count);
        v["files_changed"] = json!(self.files_changed);
        v["current_activity"] = json!(self.current_activity);
        v["effective_model_label"] = json!(self.model.as_deref().map(crate::discovery::label));
        v.as_object_mut()
            .unwrap()
            .extend(json!(&self.binding).as_object().unwrap().clone());
        v
    }
    pub fn transcript(&self) -> Value {
        let task = self
            .intent
            .as_ref()
            .filter(|i| i.turn_id == self.binding.turn_id)
            .map_or("", |i| i.text.as_str());
        crate::insights::summary(&self.view(), task, &self.insights)
    }
    pub fn wait(&self) -> Value {
        let mut v = self.view();
        v["state"] = if self.closing.is_some()
            && !self.archived
            && !self.request.as_ref().is_some_and(|r| r.claim.is_some())
        {
            json!("waiting")
        } else if let Some(req) = self
            .request
            .as_ref()
            .filter(|r| !r.held || self.settled() || self.archived)
        {
            if let Some(claim) = &req.claim {
                v["command_id"] = json!(claim.command_id);
                v["request_id"] = json!(req.request_id);
                json!("unconfirmed")
            } else {
                v["requests"] = json!([req]);
                json!("ask")
            }
        } else {
            match self.status {
                _ if !self.replaced.is_empty() => {
                    let old = &self.replaced[0];
                    v["command_id"] = json!(old.claim.command_id);
                    v["request_id"] = json!(old.request_id);
                    json!("unconfirmed")
                }
                // The caller waits for the answer to what it last sent.
                _ if self.owes() => json!("waiting"),
                Status::Done => {
                    v["outcome"] = json!(if self.final_response.is_some() {
                        "answered"
                    } else {
                        "exited"
                    });
                    json!("done")
                }
                Status::Failed => {
                    v["outcome"] = json!(if self.error.as_deref() == Some("cancelled") {
                        "cancelled"
                    } else {
                        "error"
                    });
                    json!("failed")
                }
                _ => json!("waiting"),
            }
        };
        v
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn command_keys_and_json_are_unambiguous() {
        for bad in ["", ".", "..", "~", "a/b", "a?x", "雪", &"x".repeat(129)] {
            assert!(!key(bad))
        }
        assert!(key("turn:1._-") && key(&"a".repeat(128)));
        assert_eq!(parse_object(br#"{"a":[{"x":1,"\u0078":2}]}"#), Err(INVALID));
        assert_eq!(parse_object(br#"{"x":"a:\"b:c"}"#).unwrap()["x"], "a:\"b:c");
    }
}
