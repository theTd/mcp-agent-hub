//! Codex adapter. The TUI and the hub join the same conversation on a shared
//! app-server daemon. The daemon's protocol, not the screen, carries approvals,
//! questions, results and interrupts.
mod daemon;
pub(crate) use daemon::retire_account_daemon;
mod socket;
#[cfg(test)]
mod tests;
mod thread;

use crate::contract::Binding;
use conpty_session::SpawnRequest;
use daemon::{fail, lock, same_path, Fault, Link, Shared, PROMPT, SETUP};
use serde_json::{json, Map, Value};
use socket::Place;
use std::{
    fs,
    io::{self, ErrorKind::*},
    path::{Path, PathBuf},
    sync::Arc,
    time::{Duration, Instant},
};
use thread::{input, list, Act, Thread};

const RECORD: &str = "codex.json";
/// A Hub start asks every daemon it left behind, so none may take long.
const REACH: Duration = Duration::from_secs(5);
const REMOTE: &str = "--remote";
const TOKEN: &str = "--remote-auth-token-env";

pub const FEATURES: super::Features = super::Features {
    follow_up: true,
    resume: true,
    interrupt: true,
    interactive: false,
    // The conversation's options are set on the daemon. A flag of the TUI must
    // not change them, or move it to another conversation or server.
    reserved: &[
        "--",
        "-a",
        "-c",
        "-i",
        "-m",
        "-p",
        "-s",
        "--add-dir",
        "--cd",
        "--cloud",
        "--config",
        "--disable",
        "--enable",
        "--env",
        "--image",
        "--last",
        "--local-provider",
        "--model",
        "--no-daemon",
        "--oss",
        "--profile",
        "--worktree",
    ],
};

pub fn create() -> Box<dyn super::Adapter> {
    Box::new(Codex::default())
}

pub(super) type Wake = Arc<dyn Fn() + Send + Sync>;

/// Called under the thread lock. The callback only signals the owning worker.
pub(super) fn with_wake(wake: Wake) -> Box<dyn super::Adapter> {
    let mut adapter = Box::<Codex>::default();
    adapter.wake = Some(wake);
    adapter
}

#[derive(Default)]
struct Codex {
    wake: Option<Wake>,
    binding: Option<Binding>,
    link: Option<Arc<Link>>,
    thread: Option<Shared>,
    /// The first prompt. It waits until the terminal process exists.
    prompt: Option<String>,
    /// Which conversation this session drives, on disk.
    record: PathBuf,
    recovery: Option<(PathBuf, Place)>,
}

fn strings(v: &Value) -> io::Result<Vec<&str>> {
    match v {
        Value::Null => Ok(vec![]),
        v => v
            .as_array()
            .and_then(|a| a.iter().map(Value::as_str).collect())
            .ok_or(InvalidInput.into()),
    }
}
// The service pins native_instance once. Its record is authoritative for all
// later launches of that conversation, including an outstanding interrupt.
fn record_path(runs: &Path, instance: &str) -> io::Result<PathBuf> {
    if instance.is_empty() || instance.contains(['/', '\\', ':']) || instance.starts_with('.') {
        return Err(InvalidInput.into());
    }
    Ok(runs.join(instance).join(RECORD))
}

fn save_record(path: &Path, data: &Value) -> io::Result<()> {
    let part = path.with_extension("tmp");
    fs::write(&part, data.to_string())?;
    fs::rename(part, path)
}

/// The payload wins over the profile.
fn setting<'a>(spawn: &'a Value, profile: &'a Value, key: &str) -> Option<&'a str> {
    [spawn, profile]
        .iter()
        .find_map(|v| v[key].as_str().filter(|s| !s.is_empty()))
}

/// Options of `thread/start` and `thread/resume`. The running daemon applies
/// them to this conversation only, whatever other clients use.
fn options(profile: &Value, spawn: &Value, servers: &Value) -> io::Result<Value> {
    let cwd = setting(spawn, profile, "cwd").ok_or(InvalidInput)?;
    let mode = match spawn["approval_mode"].as_str() {
        None => super::mode("codex", None, profile["bypass_approvals"] == true),
        Some(mode) => mode,
    };
    let (policy, sandbox) = match mode {
        "bypass" => ("never", "danger-full-access"),
        "ask" | "auto" => ("on-request", "workspace-write"),
        _ => return Err(InvalidInput.into()),
    };
    let mut roots = vec![cwd];
    roots.extend(strings(&spawn["extra_roots"])?);
    let mut config = Map::new();
    if let Some(level) = setting(spawn, profile, "thinking_level") {
        config.insert("model_reasoning_effort".into(), json!(level));
    }
    let limit = &spawn["compaction_threshold"];
    if !limit.is_null() {
        let tokens = limit.as_u64().or(limit["value"]
            .as_u64()
            .filter(|_| limit["unit"] == "tokens"));
        config.insert(
            "model_auto_compact_token_limit".into(),
            json!(tokens.ok_or_else(|| fail(InvalidInput, "Codex compacts by tokens only"))?),
        );
    }
    let mcp = mcp(spawn, servers)?;
    if !mcp.is_empty() {
        config.insert("mcp_servers".into(), json!(mcp));
    }
    let mut options = json!({
        "cwd":cwd,"runtimeWorkspaceRoots":roots,"approvalPolicy":policy,"sandbox":sandbox,
        "approvalsReviewer":if mode == "auto" { "auto_review" } else { "user" },"config":config
    });
    if let Some(model) = setting(spawn, profile, "model") {
        options["model"] = json!(model);
    }
    Ok(options)
}

/// Codex merges these over the servers it already has.
fn mcp(spawn: &Value, effective: &Value) -> io::Result<Map<String, Value>> {
    if spawn["strict_mcp_config"] == true {
        return Err(fail(Unsupported, "Codex has no strict MCP mode"));
    }
    let mut servers = Map::new();
    for (name, server) in spawn["mcp_servers"].as_object().into_iter().flatten() {
        if server["command"].is_string() {
            if effective[name].is_object() {
                return Err(InvalidInput.into());
            }
            let mut entry = server.clone();
            entry["enabled"] = json!(true);
            servers.insert(name.clone(), entry);
            continue;
        }
        let url = server["url"].as_str().ok_or(InvalidInput)?;
        let old = &effective[name];
        // The merge keeps every other field of the old server, such as the
        // credentials that it sends. They are for that address alone.
        if old.is_object() && old["url"] != url {
            return Err(fail(
                InvalidInput,
                format!("MCP server {name} exists in Codex with another address"),
            ));
        }
        let mut entry = json!({"enabled":true,"url":url});
        if server["headers"].is_object() {
            entry["http_headers"] = server["headers"].clone();
        }
        servers.insert(name.clone(), entry);
    }
    for name in strings(&spawn["disabled_mcp_servers"])? {
        // Codex rejects an entry without a transport for an unknown name.
        if effective[name].is_object() {
            servers.insert(name.into(), json!({"enabled":false}));
        } else {
            servers.remove(name);
        }
    }
    Ok(servers)
}

/// Both clients receive the same normalized endpoint. Never consult spawn
/// arguments, the process environment or a previous run for the credential.
fn remote(profile: &Value) -> io::Result<(Option<Place>, Vec<&str>)> {
    let (mut url, mut token, mut rest) = (None, None, vec![]);
    let mut args = strings(&profile["args"])?.into_iter();
    while let Some(arg) = args.next() {
        let (flag, value) = arg
            .split_once('=')
            .map_or((arg, None), |(f, v)| (f, Some(v)));
        let slot = match flag {
            REMOTE => &mut url,
            TOKEN => &mut token,
            _ => {
                rest.push(arg);
                continue;
            }
        };
        if slot.is_some() {
            return Err(InvalidInput.into());
        }
        *slot = Some(value.or_else(|| args.next()).ok_or(InvalidInput)?);
    }
    let Some(raw) = url else {
        return token
            .is_none()
            .then_some((None, rest))
            .ok_or(InvalidInput.into());
    };
    let (_, authority) = raw.split_once("://").ok_or(InvalidInput)?;
    let mut url = url::Url::parse(raw).map_err(|_| InvalidInput)?;
    if !matches!(url.scheme(), "ws" | "wss")
        || raw.contains(['\\', '?', '#'])
        || raw.chars().any(|c| c.is_control() || c.is_whitespace())
        || authority.starts_with('/')
        || authority
            .split('/')
            .next()
            .unwrap_or_default()
            .contains('@')
        || url.host().is_none()
        || url.port() == Some(0)
    {
        return Err(InvalidInput.into());
    }
    let auth = if let Some(name) = token {
        if !super::settable(name) || name.eq_ignore_ascii_case("CODEX_HOME") {
            return Err(InvalidInput.into());
        }
        if url.scheme() == "ws" {
            // Pin localhost for the TUI too: never trust a name resolving to
            // loopback for one client but to a different host for the other.
            match url.host() {
                Some(url::Host::Ipv4(ip)) if ip.is_loopback() => {}
                Some(url::Host::Ipv6(ip)) if ip.is_loopback() => {}
                Some(url::Host::Domain("localhost")) => url
                    .set_ip_host(std::net::Ipv4Addr::LOCALHOST.into())
                    .map_err(|_| InvalidInput)?,
                _ => {
                    return Err(fail(
                        InvalidInput,
                        "Codex authentication requires TLS or loopback",
                    ))
                }
            }
        }
        let value = profile["env"][name]
            .as_str()
            .filter(|_| !ambiguous(profile, name))
            .filter(|v| !v.is_empty() && v.bytes().all(|b| b.is_ascii_graphic()))
            .ok_or_else(|| fail(InvalidInput, "no usable token for this server"))?;
        rest.extend([TOKEN, name]);
        Some(socket::Bearer {
            name: name.into(),
            value: value.into(),
        })
    } else {
        None
    };
    Ok((Some(Place::Server(url, auth)), rest))
}

// Win32 resolves environment names without regard to case. Ensure the TUI
// will read exactly the value the adapter selected.
fn ambiguous(profile: &Value, name: &str) -> bool {
    profile["env"].as_object().is_some_and(|env| {
        env.keys()
            .any(|k| k != name && k.eq_ignore_ascii_case(name))
    })
}

fn codex_home(profile: &Value) -> io::Result<PathBuf> {
    if ambiguous(profile, "CODEX_HOME") {
        return Err(InvalidInput.into());
    }
    let home = match &profile["env"]["CODEX_HOME"] {
        Value::Null => Path::new(profile["home"].as_str().ok_or(InvalidInput)?).join(".codex"),
        path => PathBuf::from(path.as_str().ok_or(InvalidInput)?),
    };
    home.is_absolute()
        .then_some(home)
        .ok_or(InvalidInput.into())
}

fn control(home: &Path) -> PathBuf {
    home.join("app-server-control")
        .join("app-server-control.sock")
}

pub(super) fn for_recovery(profile: &Value) -> Box<dyn super::Adapter> {
    let recovery = codex_home(profile)
        .and_then(|home| {
            if profile["engine"] != "codex" || profile["enabled"] == false {
                return Err(PermissionDenied.into());
            }
            let place = remote(profile)?
                .0
                .unwrap_or_else(|| Place::Socket(control(&home)));
            Ok((home, place))
        })
        .ok();
    let mut adapter = Box::<Codex>::default();
    adapter.recovery = recovery;
    adapter
}

impl Place {
    fn url(&self) -> String {
        match self {
            Self::Socket(path) => format!("unix://{}", path.display()),
            Self::Server(url, _) => url.as_str().into(),
        }
    }
    fn matches(&self, home: &Path, saved: &Value) -> bool {
        match self {
            Self::Socket(path) => {
                saved.get("server").is_none()
                    && saved["home"]
                        .as_str()
                        .is_some_and(|p| Path::new(p) == home || same_path(Path::new(p), home))
                    && saved["socket"]
                        .as_str()
                        .is_some_and(|p| daemon::same_socket(Path::new(p), path))
            }
            Self::Server(url, auth) => {
                saved.get("home").is_none()
                    && saved.get("socket").is_none()
                    && saved["server"]
                        .as_str()
                        .and_then(|s| url::Url::parse(s).ok())
                        .as_ref()
                        == Some(url)
                    && saved
                        .get("client_home")
                        .is_none_or(|p| p.as_str().is_some_and(|s| Path::new(s) == home))
                    && saved["token"] == auth.is_some()
                    && saved
                        .get("token_env")
                        .is_none_or(|n| n.as_str() == auth.as_ref().map(|a| a.name.as_str()))
            }
        }
    }
}

/// What Codex applied of the options that decide who approves and what a
/// command can reach.
fn terms(got: &Value) -> Value {
    let keys = [
        "approvalPolicy",
        "approvalsReviewer",
        "cwd",
        "runtimeWorkspaceRoots",
        "sandbox",
    ];
    keys.iter().map(|key| got[key].clone()).collect()
}
/// `own` is the owner's `sandbox_workspace_write`, which Codex adds to ours.
fn applied(asked: &Value, own: &Value, got: &Value) -> bool {
    let known = |root: &Value, among: &[&Value]| {
        let path = |v: &Value| PathBuf::from(v.as_str().unwrap_or_default());
        let mut among = among.iter();
        among.any(|other| root == *other || same_path(&path(root), &path(other)))
    };
    let sandbox = &got["sandbox"];
    let given: Vec<&Value> = list(&asked["runtimeWorkspaceRoots"]).collect();
    let taken: Vec<&Value> = list(&got["runtimeWorkspaceRoots"]).collect();
    let may: Vec<&Value> = list(&own["writable_roots"]).chain(given.clone()).collect();
    let writes = list(&sandbox["writableRoots"]).all(|root| known(root, &may));
    ["approvalPolicy", "approvalsReviewer"]
        .iter()
        .all(|key| asked[key] == got[key])
        && known(&got["cwd"], &[&asked["cwd"]])
        && taken.iter().all(|root| known(root, &given))
        && given.iter().all(|root| known(root, &taken))
        && match sandbox["type"].as_str() {
            // Without a Windows sandbox Codex falls back to asking for more.
            Some("readOnly" | "workspaceWrite") => {
                writes && (sandbox["networkAccess"] != true || own["network_access"] == true)
            }
            Some("dangerFullAccess") => asked["sandbox"] == "danger-full-access",
            _ => false,
        }
}
fn within(path: &Value, home: &Path) -> bool {
    path.as_str().is_none_or(|p| {
        let p = p.strip_prefix(r"\\?\").unwrap_or(p);
        Path::new(p).ancestors().any(|dir| same_path(dir, home))
    })
}

impl Codex {
    fn bound(&self, binding: &Binding) -> io::Result<(&Arc<Link>, &Shared)> {
        match (&self.link, &self.thread) {
            (Some(link), Some(thread)) if self.binding.as_ref() == Some(binding) => {
                Ok((link, thread))
            }
            _ => Err(NotFound.into()),
        }
    }

    fn open(
        &mut self,
        profile: &Value,
        spawn: &Value,
        runs: &Path,
        binding: &Binding,
    ) -> io::Result<SpawnRequest> {
        let program = PathBuf::from(profile["executable"].as_str().ok_or(InvalidInput)?);
        // A batch shim would run the prompt through cmd.exe.
        if !program
            .extension()
            .is_some_and(|e| e.eq_ignore_ascii_case("exe"))
        {
            return Err(fail(InvalidInput, "Codex needs its native codex.exe"));
        }
        let root = runs.join(&binding.session_instance);
        fs::create_dir(&root)?;
        let mut env = super::environment(profile, &root)?;
        let home = codex_home(profile)?;
        env.insert("CODEX_HOME".into(), home.display().to_string());
        let (server, args) = remote(profile)?;
        let place = server.unwrap_or_else(|| Place::Socket(control(&home)));
        // Check ownership before contacting a server, even for config/read.
        let local = root.join(RECORD);
        let mut anchor = local.clone();
        let previous = if let Some(id) = spawn["native_session"].as_str() {
            let first = spawn["native_instance"].as_str().ok_or(InvalidInput)?;
            anchor = record_path(runs, first)?;
            let saved: Value = serde_json::from_slice(&fs::read(&anchor)?)?;
            if saved["thread"] != id || !place.matches(&home, &saved) {
                return Err(fail(
                    InvalidInput,
                    "this conversation belongs to another session",
                ));
            }
            Some((id, saved))
        } else {
            None
        };
        let (link, program) = match &place {
            Place::Server(..) => (Link::attach(&home, &place)?, program),
            Place::Socket(socket) => {
                // The daemon outlives this session. Its temp must too.
                let mut shared = env.clone();
                let tmp = home.join("tmp");
                fs::create_dir_all(&tmp)?;
                for key in ["TEMP", "TMP", "TMPDIR"] {
                    shared.insert(key.into(), tmp.display().to_string());
                }
                Link::start(&home, &program, &shared, socket)?
            }
        };
        self.link = Some(link.clone());

        let cwd = setting(spawn, profile, "cwd").ok_or(InvalidInput)?;
        let config = link.call("config/read", json!({"cwd":cwd}), SETUP)?["config"].take();
        let mut options = options(profile, spawn, &config["mcp_servers"])?;
        let url = place.url();
        let task = spawn["task"].as_str().ok_or(InvalidInput)?;
        let note = if spawn["leaf_worker"] == true {
            "You are a leaf worker. Do this task yourself. Do not delegate.\n"
        } else {
            ""
        };
        let prompt = format!(
            "[Hub Session: session_id={}]\n{note}{task}",
            binding.session_id
        );
        let (method, wanted) = match previous {
            Some((id, saved)) => {
                // Claimed first: nothing may be missed, no one else may join.
                let mut thread = Thread::new(id);
                let stop = saved["stop"].as_str();
                thread.begin(stop.unwrap_or_default());
                thread.attached = stop.is_none();
                let thread = self.thread.insert(link.claim(thread)?);
                if stop.is_some() {
                    link.clear(thread)?;
                }
                options["threadId"] = json!(id);
                ("thread/resume", Some(id))
            }
            None => ("thread/start", None),
        };
        let got = link.call(method, options.clone(), SETUP)?;
        let id = got["thread"]["id"]
            .as_str()
            .filter(|s| !s.is_empty() && !s.starts_with('-'));
        let id = id.ok_or(InvalidData)?.to_owned();
        let thread = match self.thread.take() {
            Some(thread) => thread,
            None => link.claim(Thread::new(&id))?,
        };
        self.thread = Some(thread.clone());
        let ours = matches!(place, Place::Server(..)) || within(&got["thread"]["path"], &home);
        if wanted.is_some_and(|w| w != id)
            || !ours
            || !applied(&options, &config["sandbox_workspace_write"], &got)
        {
            return Err(fail(
                InvalidData,
                "Codex did not open the conversation as asked",
            ));
        }
        if got["thread"]["status"]["type"] == "active" {
            return Err(fail(ResourceBusy, "another client uses this conversation"));
        }
        options["threadId"] = json!(id);
        options["excludeTurns"] = json!(true);
        {
            let mut thread = lock(&thread);
            thread.begin("");
            thread.wake = self.wake.clone();
            (thread.resume, thread.terms) = (options, terms(&got));
        }
        // Naming also writes the conversation to disk, so the TUI can join it.
        link.call(
            "thread/name/set",
            json!({"threadId":id,"name":format!("hub {}", binding.session_id)}),
            SETUP,
        )?;
        let mut record = match &place {
            Place::Socket(socket) => json!({"home":home,"socket":socket}),
            // The token stays in the profile.
            Place::Server(_, token) => {
                json!({"server":url,"client_home":home,"token":token.is_some(),"token_env":token.as_ref().map(|a|&a.name)})
            }
        };
        record["thread"] = json!(id);
        record["instance"] = json!(binding.session_instance);
        // Keep the run's own snapshot for crash recovery. Publish the new
        // owner (and retire the old stop) only after a successful, idle resume.
        if local != anchor {
            save_record(&local, &record)?;
        }
        save_record(&anchor, &record)?;
        self.record = anchor;
        let program = program.display().to_string();
        // No prompt here: a page that the TUI may open first, such as its question
        // whether to trust the folder, would hold it back.
        let mut argv = vec![&*program, REMOTE, &url, "resume", &id, "-C", cwd];
        argv.extend(args);
        self.prompt = (!task.is_empty()).then_some(prompt);
        Ok(SpawnRequest {
            session_id: binding.session_instance.clone(),
            argv: argv.into_iter().map(String::from).collect(),
            cwd: Some(cwd.into()),
            env,
            cols: 160,
            rows: 48,
            flags: Default::default(),
            seed_history: None,
            ws_prefix: None,
        })
    }

    /// Begin a turn. Its message id proves what became of it, whatever the call
    /// returns, so nothing is ever sent twice.
    fn submit(&self, turn: &str, text: &str) -> io::Result<()> {
        let (Some(link), Some(thread)) = (&self.link, &self.thread) else {
            return Err(NotFound.into());
        };
        let id = {
            let mut thread = lock(thread);
            if !thread.attached {
                return Err(Fault::Unsent.into());
            }
            if thread.busy() {
                return Err(fail(ResourceBusy, "Codex is still in another turn"));
            }
            // Before the call: its events can arrive ahead of its answer.
            thread.begin(turn);
            thread.id.clone()
        };
        match link.call(
            "turn/start",
            json!({"threadId":id,"clientUserMessageId":turn,"input":input(text)}),
            PROMPT,
        ) {
            Ok(_) | Err(Fault::Unknown) => Ok(()),
            Err(e) => {
                // It has no turn, so there is none to wait for.
                lock(thread).begin("");
                Err(e.into())
            }
        }
    }

    fn detach(&mut self) {
        self.prompt = None;
        if let (Some(link), Some(thread)) = (self.link.take(), self.thread.take()) {
            link.leave(thread, std::mem::take(&mut self.record));
        }
    }
}

impl super::Adapter for Codex {
    fn launch(
        &mut self,
        profile: &Value,
        spawn: &Value,
        runs: &Path,
        binding: &Binding,
    ) -> io::Result<SpawnRequest> {
        self.detach();
        self.binding = Some(binding.clone());
        self.open(profile, spawn, runs, binding)
            .inspect_err(|_| self.detach())
    }

    fn observe(&mut self, binding: &Binding, pid: u32, _screen: &str) -> io::Result<Value> {
        self.bound(binding)?;
        if let Some(text) = self.prompt.take_if(|_| pid != 0) {
            if let (Err(e), Some(thread)) = (self.submit(&binding.turn_id, &text), &self.thread) {
                lock(thread).fail(&e.to_string());
            }
        }
        let (link, thread) = self.bound(binding)?;
        link.tend(thread);
        let mut state = lock(thread);
        let late = state.over;
        let mut delta = state.report(pid, Instant::now());
        if late {
            delta.retain(|k, _| pid != 0 && matches!(k.as_str(), "request" | "resolved"));
            if !delta.is_empty() {
                delta.insert("late_question".into(), json!(true));
            }
        } else {
            state
                .evidence
                .append(&binding.session_instance, &binding.turn_id, &mut delta);
        }
        if !delta.is_empty() {
            delta.insert("session_instance".into(), json!(binding.session_instance));
            delta.insert("turn_id".into(), json!(binding.turn_id));
        }
        Ok(delta.into())
    }

    fn respond(
        &mut self,
        binding: &Binding,
        request: &Value,
        decision: &str,
        _screen: &str,
    ) -> io::Result<Vec<u8>> {
        let (link, thread) = self.bound(binding)?;
        let mut state = lock(thread);
        let act = state
            .answer(request, decision)
            .map_err(|why| fail(InvalidInput, why))?;
        // Before the send, so that no confirmation can overtake it.
        state.answered(request, Some(decision));
        let sent = match act {
            Act::Reply(reply) => match link.reply(&reply) {
                Ok(()) | Err(Fault::Unknown) => Ok(()),
                Err(e) => Err(e.into()),
            },
            Act::Nothing => {
                state.taken(request, &Value::Null);
                Ok(())
            }
            Act::Say { client, text } => {
                drop(state);
                let said = link.say(thread, &client, &text);
                state = lock(thread);
                match said {
                    Ok(got) => {
                        state.taken(request, &got["turn"]);
                        Ok(())
                    }
                    // Its message shows up if it did arrive.
                    Err(Fault::Unknown) => Ok(()),
                    Err(e) => Err(e.into()),
                }
            }
        };
        if sent.is_err() {
            state.answered(request, None);
        }
        sent.map(|()| vec![])
    }

    fn steer(&mut self, b: &Binding, id: &str, text: &str, _: &str) -> io::Result<Vec<u8>> {
        let (link, thread) = self.bound(b)?;
        let params = {
            let mut t = lock(thread);
            if t.client() != b.turn_id || !t.attached || t.interjections.len() >= 256 {
                return Err(WouldBlock.into());
            }
            let turn = t.open_turn().ok_or(WouldBlock)?;
            // Native item notifications can arrive before the RPC response.
            t.interjections.insert(id.into());
            json!({"threadId":t.id,"expectedTurnId":turn,"clientUserMessageId":id,"input":input(text)})
        };
        match link.call("turn/steer", params, Duration::from_millis(900)) {
            Ok(_) => Ok(vec![]),
            Err(Fault::Unknown) => Err(TimedOut.into()),
            Err(_) => {
                lock(thread).interjections.remove(id);
                Err(WouldBlock.into())
            }
        }
    }
    fn follow_up(&mut self, binding: &Binding, text: &str) -> io::Result<Vec<u8>> {
        let old = self.binding.as_ref().ok_or(NotFound)?;
        if old.session_instance != binding.session_instance || old.turn_id == binding.turn_id {
            return Err(InvalidInput.into());
        }
        self.submit(&binding.turn_id, text)?;
        self.binding = Some(binding.clone());
        Ok(vec![])
    }

    fn extra(&mut self, binding: &Binding, command: &Value) -> io::Result<Value> {
        if command["action"] != "interrupt" {
            return Err(Unsupported.into());
        }
        let (link, thread) = self.bound(binding)?;
        match link.stop(thread, false)? {
            0 => Err(fail(NotFound, "this turn is not running")),
            _ => Ok(json!({})),
        }
    }

    fn recover(&mut self, runs: &Path, binding: &Binding, saved: &Value) -> io::Result<()> {
        let instance = &binding.session_instance;
        let local = record_path(runs, instance)?;
        let first = saved["native_instance"].as_str().unwrap_or(instance);
        self.record = record_path(runs, first)?;
        let read = |path: &Path| {
            let bytes = fs::read(path).map_err(|_| NotFound)?;
            serde_json::from_slice::<Value>(&bytes).map_err(|_| InvalidData)
        };
        let mut record = read(&self.record)?;
        if record
            .get("instance")
            .is_some_and(|owner| owner != instance)
        {
            return Err(InvalidData.into());
        }
        if local != self.record {
            let mut snapshot = read(&local)?;
            for copy in [&mut record, &mut snapshot] {
                copy.as_object_mut().ok_or(InvalidData)?.remove("stop");
            }
            if snapshot != record {
                return Err(InvalidData.into());
            }
        }
        let text = |key: &str| record[key].as_str().unwrap_or_default();
        let id = text("thread");
        if id.is_empty() || saved["native_session"].as_str().is_some_and(|s| s != id) {
            return Err(InvalidData.into());
        }
        // Disk describes what we expect. It never chooses where to connect.
        let link = self
            .recovery
            .take()
            .filter(|(home, place)| place.matches(home, &record))
            .and_then(|(home, place)| Link::attach(&home, &place).ok())
            .ok_or_else(|| {
                daemon::mark(&self.record, id, &binding.turn_id, true);
                NotFound
            })?;
        let mut thread = Thread::new(id);
        thread.begin(&binding.turn_id);
        thread.attached = false;
        thread.claimed = saved["request"]["call_id"].as_str().map(String::from);
        let thread = link.claim(thread).map_err(|_| NotFound)?;
        (self.link, self.thread) = (Some(link.clone()), Some(thread.clone()));
        self.binding = Some(binding.clone());
        let known = link.review(&thread, REACH);
        {
            let mut thread = lock(&thread);
            match known {
                Err(Fault::Unsent | Fault::Unknown) => thread.fail("codex_daemon_lost"),
                // Its terminal is gone, and nobody could answer it any more.
                Ok(()) if thread.busy() => thread.fail("interrupted"),
                Ok(()) if thread.turn.is_some() => {}
                _ => {
                    // There is no such turn, so nothing of it is left to stop.
                    thread.begin("");
                    thread.attached = true;
                    return Err(NotFound.into());
                }
            }
        }
        let _ = link.stop(&thread, true);
        Ok(())
    }

    fn poll(&self) -> Option<Duration> {
        let state = self.thread.as_ref().map(|t| lock(t));
        let backlog = state.as_ref().is_some_and(|t| t.backlog(Instant::now()));
        if !backlog && state.is_some_and(|t| t.over && t.wake.is_some()) {
            return None;
        }
        Some(Duration::from_millis(if backlog { 50 } else { 250 }))
    }

    fn watches_screen(&self) -> bool {
        false
    }

    fn take_feed(&mut self) -> Vec<Value> {
        self.thread
            .as_ref()
            .map_or_else(Vec::new, |t| lock(t).evidence.take_feed())
    }

    fn close(&mut self) {
        self.detach();
    }
}
impl Drop for Codex {
    fn drop(&mut self) {
        self.detach();
    }
}
