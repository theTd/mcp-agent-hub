//! Engine boundary. An adapter reports native evidence and proposes input.
//! The runtime alone authorizes, persists, writes to a terminal and retries.
mod agy;
pub mod claude;
mod codex;
pub(crate) use codex::retire_account_daemon;
mod doubao;
mod kimi;
mod records;

use crate::contract::Binding;
use conpty_session::SpawnRequest;
use serde_json::{json, Value};
use std::{collections::HashMap, env, fs, io, path::Path, time::Duration};

/// Calls for one session never overlap. `launch` runs on its own thread, the
/// others share the single writer, so they must return promptly (~100 ms).
/// `Err(InvalidData)` is a broken evidence chain and fails the turn. Any other
/// error is transient: the same call is repeated with backoff.
pub trait Adapter: Send {
    /// `profile` is trusted configuration. `spawn` is the validated payload,
    /// plus `native_session` when an earlier conversation is continued.
    /// Private files belong in `runs/<session_instance>`, created here.
    /// `SpawnRequest.session_id` must be `binding.session_instance`.
    fn launch(
        &mut self,
        profile: &Value,
        spawn: &Value,
        runs: &Path,
        binding: &Binding,
    ) -> io::Result<SpawnRequest>;

    /// `{}` when nothing changed. Otherwise `session_instance` and `turn_id`
    /// of the evidence, plus any of `native_session`, `input`, `request`,
    /// `resolved:{call_id,approved}`, `final_response`, `error`, `trace`.
    /// `input` is written at most once per turn and exact text. If certainly
    /// nothing was written, `extra` is told `{"action":"input_refused","input"}`
    /// and the key is dropped: only a new look may propose it again.
    /// `resolved` of a refusal may add what its model heard of the reason, as
    /// `feedback:"delivered"|"failed"|"unconfirmed"`, or leave it to the Hub as
    /// `feedback_text`, which then opens the next turn.
    /// `trace` without an `error` is a remark. It is shown and ends nothing.
    /// `trace.retryable:true` beside an `error` says that only the link to the
    /// engine's own service was lost. The Hub then resumes the conversation a
    /// few times by itself, and never repeats a task. `unsent:true` beside such
    /// an error says that the text of this turn certainly never left the Hub. It
    /// is sent again, by a process that gets the old instance as `relaunch_of`.
    /// `gone:true` beside an error says that this process cannot work any more.
    /// It is ended, whatever its composer holds. The session can be resumed.
    /// `draft:true` beside an `error` says that a message may still stand in the
    /// composer. The process then ends, so that nothing is typed behind it.
    /// Repeat `request` while it is open: a change of `option_digest` (or its
    /// absence, as `request:null`) retires the published card.
    /// `pid` is 0 after the process ended: report only what is on record.
    fn observe(&mut self, binding: &Binding, pid: u32, screen: &str) -> io::Result<Value>;

    /// Drain bounded structured transcript feed deltas observed since the last call.
    /// Read projection only: never participates in control-plane decisions.
    fn take_feed(&mut self) -> Vec<Value> {
        Vec::new()
    }

    /// Verify that this exact request is still open and return the bytes that
    /// answer it. Return nothing if a hook or daemon took the answer. An error
    /// states that no answer was delivered. Only `resolved` confirms one.
    fn respond(
        &mut self,
        binding: &Binding,
        request: &Value,
        decision: &str,
        screen: &str,
    ) -> io::Result<Vec<u8>>;

    /// A definite refusal is safe to queue. TimedOut means delivery is uncertain.
    fn steer(
        &mut self,
        _binding: &Binding,
        _id: &str,
        _text: &str,
        _screen: &str,
    ) -> io::Result<Vec<u8>> {
        Err(io::ErrorKind::Unsupported.into())
    }
    /// Begin the turn named by `binding` in the live process. Return the bytes
    /// to write now, or nothing and offer them as `input` once ready.
    fn follow_up(&mut self, _binding: &Binding, _text: &str) -> io::Result<Vec<u8>> {
        Err(io::ErrorKind::Unsupported.into())
    }

    /// Engine specific operations, such as interrupting the current turn.
    fn extra(&mut self, _binding: &Binding, _command: &Value) -> io::Result<Value> {
        Err(io::ErrorKind::Unsupported.into())
    }

    /// Reattach to the files of a process that no longer exists. `saved` is the
    /// session image. The next `observe` has pid 0. Without support the turn
    /// ends as interrupted.
    fn recover(&mut self, _runs: &Path, _binding: &Binding, _saved: &Value) -> io::Result<()> {
        Err(io::ErrorKind::Unsupported.into())
    }

    /// How often to observe an open turn without terminal output or a change
    /// below `runs/<session_instance>`. Windows may report an appended row late
    /// or never while the file stays open, so `None` is only for engines without turns.
    fn poll(&self) -> Option<Duration> {
        Some(Duration::from_secs(1))
    }

    /// Whether terminal output matters now. Without it the runtime neither
    /// renders the screen nor observes on output, and passes an empty one.
    fn watches_screen(&self) -> bool {
        true
    }

    /// Release hooks, sockets and daemon subscriptions. Runs on its own thread,
    /// and the session starts no other process before it returns.
    fn close(&mut self) {}

    /// Optional bounded graceful-cancel bytes written before `core.kill` during
    /// `terminate_subagent` (for engines whose local tools run in a detached shared service).
    /// Must never emit consent-capable keys or persist cancellation before write succeeds.
    fn cancel_before_kill(&mut self, _screen: &str) -> Option<Vec<u8>> {
        None
    }

    /// Called only after `cancel_before_kill` bytes were actually accepted by the terminal.
    fn cancel_written(&mut self) {}

    /// Whether the cancel initiated by `cancel_before_kill` has visibly settled.
    fn cancel_settled(&self, _screen: &str) -> bool {
        true
    }
}

/// Stands in where only the record of a session is left.
pub(crate) struct Missing;
impl Adapter for Missing {
    fn launch(&mut self, _: &Value, _: &Value, _: &Path, _: &Binding) -> io::Result<SpawnRequest> {
        Err(io::ErrorKind::Unsupported.into())
    }
    fn observe(&mut self, _: &Binding, _: u32, _: &str) -> io::Result<Value> {
        Ok(Value::Null)
    }
    fn respond(&mut self, _: &Binding, _: &Value, _: &str, _: &str) -> io::Result<Vec<u8>> {
        Err(io::ErrorKind::Unsupported.into())
    }
}

/// An adapter's explicit refusal that typed nothing, with fixed words for a
/// caller. Only an `io::Error` carrying this exact type reaches a receipt; the
/// text of any other error is never copied.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Refusal {
    /// A subagent's request is on screen, but its choices do not fit the terminal.
    HelperHidden,
}
impl Refusal {
    /// Fixed reason code kept in the `input_refused` event.
    pub fn code(self) -> &'static str {
        match self {
            Self::HelperHidden => "helper_hidden",
        }
    }
    /// Fixed guidance safe to show; never taken from an arbitrary error.
    pub fn detail(self) -> &'static str {
        match self {
            Self::HelperHidden => agy::HIDDEN,
        }
    }
    /// The error an adapter returns to refuse without typing anything.
    pub fn error(self) -> io::Error {
        io::Error::new(io::ErrorKind::Unsupported, self)
    }
    /// The typed refusal in `error`, if it carries one.
    pub fn of(error: &io::Error) -> Option<Self> {
        error.get_ref()?.downcast_ref::<Self>().copied()
    }
    /// The refusal named by a static reason code, if the code is known.
    pub fn by_code(code: &str) -> Option<Self> {
        match code {
            "helper_hidden" => Some(Self::HelperHidden),
            _ => None,
        }
    }
}
impl std::fmt::Display for Refusal {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(self.detail())
    }
}
impl std::error::Error for Refusal {}

/// What an engine supports. The runtime refuses the rest before any effect.
#[derive(Clone, Copy, Default)]
pub struct Features {
    pub follow_up: bool,
    pub resume: bool,
    pub interrupt: bool,
    /// A shell of the owner: no turns, slots or approvals, and its console may type.
    pub interactive: bool,
    /// Flags of the adapter that a profile may not repeat.
    pub reserved: &'static [&'static str],
}
pub fn features(engine: &str) -> Features {
    match engine {
        "agy" => agy::FEATURES,
        "claude" => claude::FEATURES,
        "codex" => codex::FEATURES,
        "doubao" => doubao::FEATURES,
        "kimi" => kimi::FEATURES,
        "omp" => crate::omp::FEATURES,
        "pwsh" => crate::pwsh::FEATURES,
        #[cfg(test)]
        "script" => crate::runtime::SCRIPT,
        _ => Features::default(),
    }
}
/// The settings of a session that only some engines honour. The runtime
/// refuses the others, because an ignored one would look applied.
fn settings(engine: &str) -> &'static [&'static str] {
    match engine {
        "claude" => &[
            "compaction_threshold",
            "disabled_mcp_servers",
            "extra_roots",
            "mcp_servers",
            "strict_mcp_config",
        ],
        "codex" => &[
            "compaction_threshold",
            "disabled_mcp_servers",
            "extra_roots",
            "mcp_servers",
        ],
        "doubao" => &["mcp_servers", "strict_mcp_config"],
        "omp" => &["compaction_threshold", "extra_roots"],
        "agy" | "kimi" => &["extra_roots"],
        #[cfg(test)]
        "script" => &["extra_roots", "mcp_servers"],
        _ => &[],
    }
}
/// Only a matching native echo may extend the current Hub turn. Keep the
/// protected composer text, including any guard against slash/shell commands.
#[derive(Default)]
pub(crate) struct Interjections(std::collections::VecDeque<(String, Vec<u8>)>);

impl Interjections {
    pub(crate) fn is_empty(&self) -> bool {
        self.0.is_empty()
    }
    pub(crate) fn len(&self) -> usize {
        self.0.len()
    }
    pub(crate) fn stage(&mut self, text: &str) -> io::Result<Vec<u8>> {
        self.stage_encoded(text, |s| format!("{}\r", records::paste(s)))
    }
    pub(crate) fn stage_encoded(
        &mut self,
        text: &str,
        encode: impl FnOnce(&str) -> String,
    ) -> io::Result<Vec<u8>> {
        if self.0.len() >= 16 {
            return Err(io::ErrorKind::WouldBlock.into());
        }
        let expected = records::message(text);
        if expected.is_empty() {
            return Err(io::ErrorKind::InvalidInput.into());
        }
        let bytes = encode(&expected).into_bytes();
        self.0.push_back((expected, bytes.clone()));
        Ok(bytes)
    }
    pub(crate) fn accept(&mut self, text: &str) -> bool {
        if self
            .0
            .front()
            .is_some_and(|(expected, _)| records::same(text, expected))
        {
            self.0.pop_front();
            return true;
        }
        false
    }
    // Adapter calls are serialized. A refused write can only be the newest one.
    pub(crate) fn rollback(&mut self, input: &Value) -> bool {
        if let (Some((_, sent)), Some(keys)) = (self.0.back(), input.as_str()) {
            if sent.as_slice() == keys.as_bytes() {
                self.0.pop_back();
                return true;
            }
        }
        false
    }
}

#[cfg(test)]
pub(crate) fn submit_text(text: &str) -> Vec<u8> {
    format!("{}\r", records::paste(text)).into_bytes()
}
/// Whether the engine honours this setting with this value.
pub fn honours(engine: &str, name: &str, value: &Value) -> bool {
    settings(engine).contains(&name)
        && match (engine, name) {
            ("claude", "compaction_threshold") => value["unit"] == "percent",
            ("codex", "compaction_threshold") => value["unit"] == "tokens",
            _ => true,
        }
}
/// Whether the adapter can start a session that has no tool at all, and proves
/// that with the engine's own record. Only such a session may review.
pub fn toolless(engine: &str) -> bool {
    match engine {
        "claude" => true,
        #[cfg(test)]
        "script" => true,
        _ => false,
    }
}
/// Point a profile at another login of its engine. False where the Hub cannot
/// keep the logins of an engine apart.
pub fn sign_in(engine: &str, profile: &mut Value, home: &Path) -> bool {
    match engine {
        "agy" => {
            profile["home"] = json!(home);
            // Its default is one login for the whole Windows user.
            profile["env"]["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"] = json!("true");
        }
        "codex" => profile["env"]["CODEX_HOME"] = json!(home),
        #[cfg(test)]
        "script" => profile["home"] = json!(home),
        _ => return false,
    }
    true
}
/// How a session asks: as the caller said, or else as its profile does. Only two
/// engines have a review of their own, so they default to `auto` when bypass is
/// off; the others ask instead.
pub fn mode(engine: &str, asked: Option<&str>, bypass: bool) -> &'static str {
    match asked {
        Some("bypass") => "bypass",
        None if bypass => "bypass",
        None | Some("auto") if matches!(engine, "claude" | "codex") => "auto",
        _ => "ask",
    }
}
/// For `recover` alone. `profile` is what the owner trusts now for this session,
/// or null. An adapter that has to reach a service again gets its address and
/// login from there, never from the record.
pub fn for_recovery(engine: &str, profile: &Value) -> Option<Box<dyn Adapter>> {
    match engine {
        "codex" => Some(codex::for_recovery(profile)),
        #[cfg(test)]
        "script" => Some(crate::runtime::script_again(profile)),
        _ => create(engine),
    }
}
/// Process-local facilities for live launches only. Recovery and read-only
/// analysis never acquire service ownership or attach a wake callback.
#[derive(Default)]
pub(crate) struct Services {
    doubao: doubao::DoubaoRecycler,
}
impl Services {
    pub fn create_with_wake(
        &self,
        engine: &str,
        wake: impl Fn() + Send + Sync + 'static,
    ) -> Option<Box<dyn Adapter>> {
        match engine {
            "codex" => Some(codex::with_wake(std::sync::Arc::new(wake))),
            "doubao" => Some(self.doubao.adapter()),
            _ => create(engine),
        }
    }
    pub fn maintain(&mut self, idle: impl FnOnce() -> bool) {
        if self.doubao.pending() {
            if let Some((instance, reason)) = self.doubao.maintain(idle()) {
                eprintln!("service {instance} {reason}");
            }
        }
    }
}

pub fn create(engine: &str) -> Option<Box<dyn Adapter>> {
    match engine {
        "agy" => Some(agy::create()),
        "claude" => Some(claude::create()),
        "codex" => Some(codex::create()),
        "doubao" => Some(doubao::create()),
        "kimi" => Some(kimi::create()),
        "omp" => Some(crate::omp::create()),
        "pwsh" => Some(crate::pwsh::create()),
        #[cfg(test)]
        "script" => Some(crate::runtime::script()),
        _ => None,
    }
}

const MACHINE: [&str; 11] = [
    "SystemRoot",
    "WINDIR",
    "SystemDrive",
    "ProgramData",
    "ProgramFiles",
    "ProgramFiles(x86)",
    "CommonProgramFiles",
    "NUMBER_OF_PROCESSORS",
    "PROCESSOR_ARCHITECTURE",
    "OS",
    "PUBLIC",
];
const PRIVATE: [&str; 11] = [
    "PATH",
    "PATHEXT",
    "ComSpec",
    "USERPROFILE",
    "HOME",
    "LOCALAPPDATA",
    "APPDATA",
    "TEMP",
    "TMP",
    "TMPDIR",
    "NO_PROXY",
];
/// Whether a profile may define this variable.
pub fn settable(name: &str) -> bool {
    let fixed = |known: &&str| known.eq_ignore_ascii_case(name);
    !name.is_empty()
        && name.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'_')
        && !name.to_ascii_uppercase().starts_with("HUB_")
        && !MACHINE.iter().chain(&PRIVATE).any(|known| fixed(&known))
}

/// The complete environment of an engine, built from the profile. Only facts
/// about the machine are read from the Hub's own. In particular its bearer,
/// account overrides and provider credentials never enter a terminal.
/// `root` is the instance directory and gets the private `tmp`.
pub fn environment(profile: &Value, root: &Path) -> io::Result<HashMap<String, String>> {
    let home = Path::new(
        profile["home"]
            .as_str()
            .ok_or(io::ErrorKind::InvalidInput)?,
    );
    let mut vars = HashMap::new();
    for name in MACHINE {
        if let Ok(value) = env::var(name) {
            vars.insert(name.to_owned(), value);
        }
    }
    let windows = vars.get("SystemRoot").ok_or(io::ErrorKind::NotFound)?;
    let system = Path::new(windows).join("System32");
    let tmp = root.join("tmp");
    fs::create_dir(&tmp)?;
    let mut path = vec![system.display().to_string()];
    path.extend(strings(&profile["path"]).map(String::from));
    let mut put = |names: &[&str], value: String| {
        for name in names {
            vars.insert(name.to_string(), value.clone());
        }
    };
    put(&["PATH"], path.join(";"));
    put(&["PATHEXT"], ".COM;.EXE;.BAT;.CMD".into());
    put(&["ComSpec"], system.join("cmd.exe").display().to_string());
    put(&["USERPROFILE", "HOME"], home.display().to_string());
    put(
        &["LOCALAPPDATA"],
        home.join("AppData/Local").display().to_string(),
    );
    put(
        &["APPDATA"],
        home.join("AppData/Roaming").display().to_string(),
    );
    put(&["TEMP", "TMP", "TMPDIR"], tmp.display().to_string());
    if let Some(url) = profile["loopback_proxy"].as_str() {
        put(&["HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"], url.into());
        put(&["NO_PROXY"], "127.0.0.1".into());
    }
    for (name, value) in profile["env"].as_object().into_iter().flatten() {
        put(&[name], value.as_str().unwrap_or_default().into());
    }
    Ok(vars)
}
pub(crate) fn strings(list: &Value) -> impl Iterator<Item = &str> {
    list.as_array()
        .into_iter()
        .flatten()
        .filter_map(Value::as_str)
}

#[cfg(test)]
pub(crate) fn steer_note(engine: &mut dyn Adapter, b: &Binding, screen: &str) {
    let rejected = engine.steer(b, "reject", "not submitted", screen).unwrap();
    let refusal =
        serde_json::json!({"action":"input_refused","input":String::from_utf8(rejected).unwrap()});
    engine.extra(b, &refusal).unwrap();
    assert!(engine.extra(b, &refusal).is_err());
    let bytes = engine.steer(b, "note", "mid-turn note", screen).unwrap();
    assert_eq!(bytes, submit_text("mid-turn note"));
}

#[cfg(test)]
pub(crate) fn assert_steered(engine: &mut dyn Adapter, result: &Value) {
    assert!(result["error"].is_null(), "{result}");
    assert_eq!(result["final_response"], "after note", "{result}");
    let rows = engine.take_feed();
    assert!(
        rows.iter()
            .any(|r| r["kind"] == "assistant" && r["payload"]["text"] == "after note"),
        "{rows:?}"
    );
    let notes = rows
        .iter()
        .filter(|r| r["kind"] == "user" && r["payload"]["text"] == "mid-turn note")
        .collect::<Vec<_>>();
    assert_eq!(notes.len(), 1, "{rows:?}");
    assert_ne!(notes[0]["payload"]["direct"], true);
}

#[test]
fn r1_interjections_are_bounded_ordered_and_match_guarded_input() {
    let mut pending = Interjections::default();
    let guarded = records::message("/clear");
    assert_eq!(pending.stage("/clear").unwrap(), submit_text(&guarded));
    for _ in 1..16 {
        pending.stage("next").unwrap();
    }
    assert_eq!(
        pending.stage("overflow").unwrap_err().kind(),
        io::ErrorKind::WouldBlock
    );
    assert!(!pending.accept("next"));
    assert!(!pending.accept("/clear"));
    assert!(pending.accept(&guarded));
    for _ in 1..16 {
        assert!(pending.accept("next"));
    }
    assert!(!pending.accept("next"));
}
