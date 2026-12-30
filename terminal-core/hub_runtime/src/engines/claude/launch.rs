//! How one Claude process is started: flags, the inline settings of this
//! session, its MCP servers and the trust in its working directory.
use super::super::{environment, strings};
use serde_json::{json, Map, Value};
use std::{
    collections::HashMap,
    fs::{self, OpenOptions},
    io::{self, Write},
    path::{Component, Path, PathBuf},
    thread,
    time::Duration,
};

/// Flags that choose the conversation, the settings or the surface. The
/// general words of `config.rs` cover approvals, sessions and hooks.
pub const RESERVED: &[&str] = &[
    "--",
    "-c",
    "-p",
    "-r",
    "-w",
    "--add-dir",
    "--agents",
    "--allowedtools",
    "--allowed-tools",
    "--bare",
    "--bg",
    "--cloud",
    "--desktop",
    "--effort",
    "--environment",
    "--from-pr",
    "--input-format",
    "--mcp-config",
    "--model",
    "--output-format",
    "--print",
    "--rc",
    "--remote-control",
    "--restricted",
    "--safe-mode",
    "--setting-sources",
    "--strict-mcp-config",
    "--teleport",
    "--tmux",
    "--worktree",
];
/// `CreateProcess` accepts 32767 units, including the quoting.
const COMMAND_LINE: usize = 32_000;
/// As in the Python Hub.
const EXTRA_ROOTS: usize = 8;
/// No tool, no settings file of anybody, no hook, plugin, skill, memory or
/// server. A call that came all the same would be denied without a question.
const REVIEW: &[&str] = &[
    "--tools=",
    "--restricted",
    "--safe-mode",
    "--strict-mcp-config",
    "--disable-slash-commands",
    "--no-chrome",
    "--permission-mode=dontAsk",
    r#"--settings={"disableAllHooks":true,"disableDeepLinkRegistration":"disable","includeGitInstructions":false}"#,
    "--system-prompt=Judge the one request in the message. Reply with nothing but the JSON object that it asks for.",
];
/// What a review keeps of the variables of its profile: the model's address,
/// the account and the way there.
const REVIEW_ENV: &[&str] = &[
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_BASE_URL",
    "ANTHROPIC_CUSTOM_HEADERS",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL",
    "ANTHROPIC_DEFAULT_OPUS_MODEL",
    "ANTHROPIC_DEFAULT_SONNET_MODEL",
    "CLAUDE_CODE_OAUTH_TOKEN",
    "CLAUDE_CONFIG_DIR",
    "HTTPS_PROXY",
    "HTTP_PROXY",
    "NODE_EXTRA_CA_CERTS",
    "NO_PROXY",
];

pub fn refuse(why: &str) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidInput, why.to_owned())
}
pub fn text<'a>(v: &'a Value, name: &str) -> io::Result<&'a str> {
    v[name].as_str().ok_or_else(|| refuse(name))
}

/// Where Claude keeps the state of this account. Without its variable, the
/// trust file lies beside the directory instead of in it.
pub struct Home {
    pub config: PathBuf,
    trust: PathBuf,
}
impl Home {
    pub fn of(vars: &HashMap<String, String>) -> Self {
        let home = Path::new(&vars["HOME"]);
        match vars.get("CLAUDE_CONFIG_DIR").filter(|dir| !dir.is_empty()) {
            Some(dir) => Self {
                config: dir.into(),
                trust: Path::new(dir).join(".claude.json"),
            },
            None => Self {
                config: home.join(".claude"),
                trust: home.join(".claude.json"),
            },
        }
    }
    pub fn projects(&self) -> PathBuf {
        self.config.join("projects")
    }
}

/// Whether this is a review, which only the Hub itself starts.
pub fn toolless(spawn: &Value) -> io::Result<bool> {
    match &spawn["toolless"] {
        Value::Null => Ok(false),
        flag => flag.as_bool().ok_or_else(|| refuse("toolless")),
    }
}
/// Profile and order of a review. What is not named here is left out: the
/// arguments, servers, folders, variables and rights that are meant for work.
pub fn reviewer(profile: &Value, spawn: &Value, runs: &Path) -> io::Result<(Value, Value)> {
    if !spawn["native_session"].is_null() {
        return Err(refuse("a review has one turn"));
    }
    let mut env = profile["env"].as_object().cloned().unwrap_or_default();
    // Such an account may be reached through a program of its own.
    let upper = |name: &String| name.to_ascii_uppercase();
    if env
        .keys()
        .any(|name| upper(name).starts_with("CLAUDE_CODE_USE_"))
    {
        return Err(refuse("a review needs a direct account"));
    }
    env.retain(|name, _| REVIEW_ENV.contains(&upper(name).as_str()));
    for name in [
        "CLAUDE_CODE_DISABLE_ATTACHMENTS",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC",
        "CLAUDE_CODE_DISABLE_OFFICIAL_MARKETPLACE_AUTOINSTALL",
        "CLAUDE_CODE_DISABLE_TERMINAL_TITLE",
    ] {
        env.insert(name.into(), json!("1"));
    }
    env.insert("GIT_ALLOW_PROTOCOL".into(), json!("none"));
    // One folder for all reviews, so that Claude's files name only one.
    let dir = runs.join("review");
    fs::create_dir_all(&dir)?;
    if fs::read_dir(&dir)?.next().is_some() {
        return Err(refuse("the folder of the reviews is not empty"));
    }
    let keep = |from: &Value, names: &[&str]| {
        let kept = names.iter().map(|n| (n.to_string(), from[*n].clone()));
        Value::Object(kept.collect())
    };
    let mut own = keep(profile, &["executable", "home", "model", "loopback_proxy"]);
    own["cwd"] = json!(dir);
    own["env"] = Value::Object(env);
    Ok((
        own,
        keep(spawn, &["toolless", "task", "model", "thinking_level"]),
    ))
}
/// Settings of an administrator hold for a review too, and may run programs.
pub fn managed(vars: &HashMap<String, String>, home: &Home) -> bool {
    let system = vars
        .get("ProgramFiles")
        .map(|dir| Path::new(dir).join("ClaudeCode"));
    system.is_none_or(|dir| dir.exists()) || home.config.join("remote-settings.json").exists()
}

pub fn variables(
    profile: &Value,
    spawn: &Value,
    root: &Path,
) -> io::Result<HashMap<String, String>> {
    let mut vars = environment(profile, root)?;
    let limit = &spawn["compaction_threshold"];
    if !limit.is_null() {
        // Claude can only compact earlier than it would by itself.
        let percent = limit["value"].as_u64().filter(|n| (1..=100).contains(n));
        let percent = percent.filter(|_| limit["unit"] == "percent");
        let percent = percent.ok_or_else(|| refuse("Claude compacts by percent only"))?;
        vars.insert(
            "CLAUDE_AUTOCOMPACT_PCT_OVERRIDE".into(),
            percent.to_string(),
        );
    }
    // An update must not replace the binary under a running session.
    vars.entry("DISABLE_AUTOUPDATER".into())
        .or_insert_with(|| "1".into());
    if spawn["toolless"] == true {
        return Ok(vars);
    }
    let beside = strings(&profile["path"]).filter_map(|p| Some(Path::new(p).parent()?.to_owned()));
    let installed = vars
        .get("ProgramFiles")
        .map(|dir| Path::new(dir).join("Git"));
    let bash = beside
        .chain(installed)
        .map(|git| git.join("bin").join("bash.exe"))
        .find(|bash| bash.is_file());
    if let Some(bash) = bash {
        vars.entry("CLAUDE_CODE_GIT_BASH_PATH".into())
            .or_insert_with(|| bash.display().to_string());
    }
    Ok(vars)
}

/// The session's MCP servers: (added, disabled, nothing but the added ones).
/// A caller may only name HTTP servers. A program comes from the profile, whose
/// servers a caller that asks for strictness does not want either.
fn mcp(profile: &Value, spawn: &Value) -> io::Result<(Map<String, Value>, Vec<String>, bool)> {
    let mut servers = Map::new();
    let mut disabled = Vec::new();
    for (source, trusted) in [(profile, true), (spawn, false)] {
        let skipped = trusted && spawn["strict_mcp_config"] == true;
        let listed = if skipped {
            &Value::Null
        } else {
            &source["mcp_servers"]
        };
        if !listed.is_null() && !listed.is_object() {
            return Err(refuse("mcp_servers"));
        }
        for (name, spec) in listed.as_object().into_iter().flatten() {
            servers.insert(
                name.clone(),
                server(name, spec, trusted || spawn["owner_stdio"] == true)?,
            );
        }
        let off = &source["disabled_mcp_servers"];
        if !off.is_null()
            && !off
                .as_array()
                .is_some_and(|l| l.iter().all(Value::is_string))
        {
            return Err(refuse("disabled_mcp_servers"));
        }
        for name in strings(off) {
            if name.is_empty() || name.trim() != name || name.chars().any(char::is_control) {
                return Err(refuse("disabled_mcp_servers"));
            }
            // What the caller turns off stays off, also if the profile adds it.
            if !trusted {
                servers.retain(|known, _| known != name || !spawn["mcp_servers"][known].is_null());
            }
            disabled.push(name.to_owned());
        }
    }
    if disabled.iter().any(|name| servers.contains_key(name)) {
        return Err(refuse("mcp server is both added and disabled"));
    }
    let strict = profile["strict_mcp_config"] == true || spawn["strict_mcp_config"] == true;
    Ok((servers, disabled, strict))
}
fn server(name: &str, spec: &Value, trusted: bool) -> io::Result<Value> {
    let bad = || refuse("mcp_servers");
    let plain = |v: &Value| {
        v.as_str()
            .is_some_and(|s| !s.trim().is_empty() && !s.chars().any(char::is_control))
    };
    let fields = spec.as_object().ok_or_else(bad)?;
    let map = |v: &Value| {
        v.as_object()
            .is_some_and(|m| m.values().all(Value::is_string))
    };
    let valid = fields.iter().all(|(key, v)| match key.as_str() {
        "url" => plain(v) && v.as_str().is_some_and(web),
        "command" => plain(v),
        "args" => v.as_array().is_some_and(|l| l.iter().all(Value::is_string)),
        "headers" | "env" => map(v),
        _ => false,
    });
    let http = fields.contains_key("url");
    let mixed = fields
        .keys()
        .any(|k| http != matches!(k.as_str(), "url" | "headers"));
    if name.is_empty()
        || !name
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b"_-".contains(&b))
        || !valid
        || mixed
        || !http && (!trusted || !fields.contains_key("command"))
    {
        return Err(bad());
    }
    let mut spec = spec.clone();
    spec["type"] = json!(if http { "http" } else { "stdio" });
    Ok(spec)
}
fn web(url: &str) -> bool {
    let url = url.to_ascii_lowercase();
    let host = url
        .strip_prefix("http://")
        .or_else(|| url.strip_prefix("https://"));
    host.is_some_and(|h| !h.starts_with('/') && !h.is_empty()) && !url.contains(char::is_whitespace)
}

/// Inline, because Claude reloads a settings file that somebody edits.
fn settings(mode: &str, hook: &Path, waits: &[String], disabled: &[String]) -> Value {
    let mut out = json!({});
    if !disabled.is_empty() {
        let names = disabled.iter().map(|name| json!({"serverName":name}));
        out["deniedMcpServers"] = names.collect();
    }
    if mode == "bypass" {
        out["skipDangerousModePermissionPrompt"] = json!(true);
        return out;
    }
    // The executable is started directly, no shell reads this line.
    let run = |args: &[String], timeout: u32| json!([{"type":"command","command":hook,"args":args,"timeout":timeout}]);
    // An owner's own settings may switch hooks off. Approvals need them.
    out["disableAllHooks"] = json!(false);
    out["hooks"]["PermissionRequest"] = json!([{"matcher":"","hooks":run(waits, 86_400)}]);
    if mode == "ask" {
        out["permissions"]["ask"] = json!(super::policy::ask_rules());
        let pre = ["claude-hook", "pre"].map(String::from);
        out["hooks"]["PreToolUse"] = json!([{"matcher":"Bash|PowerShell","hooks":run(&pre, 30)}]);
    }
    out
}

/// The caller's choice counts. A profile only fills in what it left open.
pub fn mode<'a>(profile: &Value, spawn: &'a Value) -> &'a str {
    match spawn["approval_mode"].as_str() {
        None => super::super::mode("claude", None, profile["bypass_approvals"] == true),
        Some(mode) => mode,
    }
}

pub struct Plan<'a> {
    pub profile: &'a Value,
    pub spawn: &'a Value,
    pub session: &'a str,
    pub resumed: bool,
    pub root: &'a Path,
    /// More directories that the caller opened to this session.
    pub extra: &'a [PathBuf],
    pub hook: &'a Path,
    pub waits: &'a [String],
    pub task: String,
}
pub fn argv(plan: &Plan) -> io::Result<Vec<String>> {
    let (profile, spawn) = (plan.profile, plan.spawn);
    let review = toolless(spawn)?;
    let mode = mode(profile, spawn);
    let native = match mode {
        "ask" => "acceptEdits",
        "auto" => "auto",
        "bypass" => "bypassPermissions",
        _ => return Err(refuse("approval_mode")),
    };
    let word = |name: &str, value: &str| {
        let odd = |c: char| c.is_control() || c.is_whitespace();
        if value.is_empty() || value.starts_with('-') || value.contains(odd) {
            return Err(refuse(name));
        }
        Ok(())
    };
    let executable = text(profile, "executable")?;
    // The hook must be a direct child of the process we start.
    if !executable.to_ascii_lowercase().ends_with(".exe") {
        return Err(refuse("executable must be claude.exe, not a script"));
    }
    let (servers, disabled, strict) = mcp(profile, spawn)?;
    // A short flag may carry its value: `-r<id>` names a conversation.
    let short = |arg: &str| {
        arg.strip_prefix('-')
            .is_some_and(|a| a.starts_with(['c', 'p', 'r', 'w']))
    };
    if strings(&profile["args"]).any(short) {
        return Err(refuse("args"));
    }
    let mut argv = vec![executable.to_owned()];
    argv.extend(strings(&profile["args"]).map(String::from));
    if review {
        argv.extend(REVIEW.iter().map(|flag| flag.to_string()));
    } else {
        argv.push(format!("--permission-mode={native}"));
    }
    if let Some(model) = spawn["model"].as_str().or(profile["model"].as_str()) {
        word("model", model)?;
        argv.push(format!("--model={model}"));
    }
    if let Some(level) = spawn["thinking_level"].as_str() {
        word("thinking_level", level)?;
        argv.push(format!("--effort={level}"));
    }
    argv.extend(
        plan.extra
            .iter()
            .map(|dir| format!("--add-dir={}", dir.display())),
    );
    if !servers.is_empty() || strict {
        // Headers may hold a token, and a command line is visible to all.
        let file = plan.root.join("mcp.json");
        fs::write(&file, json!({"mcpServers":servers}).to_string())?;
        argv.push(format!("--mcp-config={}", file.display()));
    }
    if strict {
        argv.push("--strict-mcp-config".into());
    }
    if !review {
        let set = settings(mode, plan.hook, plan.waits, &disabled);
        argv.push(format!("--settings={set}"));
    }
    let flag = if plan.resumed {
        "--resume"
    } else {
        "--session-id"
    };
    argv.extend([flag.into(), plan.session.into()]);
    if !plan.task.is_empty() {
        argv.push(plan.task.clone());
    }
    let units = |arg: &String| arg.encode_utf16().count() + arg.matches(['"', '\\']).count() + 3;
    if argv.iter().map(units).sum::<usize>() > COMMAND_LINE {
        return Err(refuse("command line too long"));
    }
    Ok(argv)
}

/// The directory as Claude spells it in its own trust list.
pub fn spelled(dir: &Path) -> Option<String> {
    let real = dir.canonicalize().ok()?.display().to_string();
    let plain = real.strip_prefix(r"\\?\").unwrap_or(&real);
    (plain.as_bytes().get(1) == Some(&b':')).then(|| plain.replace('\\', "/"))
}
/// Trust covers a repository, and a worktree belongs to its main one if that
/// repository says so too. A link alone would lead to any other project.
fn repository(dir: &Path) -> Option<PathBuf> {
    let git = dir
        .ancestors()
        .map(|d| d.join(".git"))
        .find(|g| g.exists())?;
    let main = |git: &Path| {
        git.join("HEAD")
            .is_file()
            .then(|| git.parent().map(Path::to_owned))?
    };
    if git.is_dir() {
        return main(&git);
    }
    let link = fs::read_to_string(&git).ok()?;
    let own = git
        .parent()?
        .join(link.trim().strip_prefix("gitdir:")?.trim());
    let own = own.canonicalize().ok()?;
    let common = fs::read_to_string(own.join("commondir")).ok()?;
    let common = own.join(common.trim()).canonicalize().ok()?;
    let back = fs::read_to_string(own.join("gitdir")).ok()?;
    let linked = own.parent()? == common.join("worktrees")
        && own.join(back.trim()).canonicalize().ok()? == git.canonicalize().ok()?;
    (linked && common.file_name()?.eq_ignore_ascii_case(".git")).then(|| main(&common))?
}
/// Whether the owner lets the Hub record trust: its own switch, and the two
/// ways to tell Claude that recorded trust does not count.
pub fn may_trust(
    profile: &Value,
    vars: &HashMap<String, String>,
    hub: impl Fn(&str) -> Option<String>,
) -> bool {
    const IGNORE: &str = "--ignore-persisted-trust";
    let set = |name: &str| {
        let value = vars.get(name).cloned().or_else(|| hub(name))?;
        let value = value.trim().to_lowercase();
        (!value.is_empty()).then(|| !["0", "false", "no", "off"].contains(&value.as_str()))
    };
    set("HUB_CLAUDE_PRETRUST") != Some(false)
        && set("CLAUDE_CODE_IGNORE_PERSISTED_TRUST") != Some(true)
        && !strings(&profile["args"]).any(|arg| arg.split('=').next() == Some(IGNORE))
}
/// Whether the directory still lies where the profile lets a session work.
pub fn inside(profile: &Value, dir: &Path) -> bool {
    let roots = profile["cwd"].as_str().into_iter();
    let mut roots = roots.chain(strings(&profile["roots"]));
    let real = |dir: &Path| dir.canonicalize().ok().filter(|dir| dir.is_dir());
    real(dir).is_some_and(|dir| {
        roots.any(|root| real(root.as_ref()).is_some_and(|root| dir.starts_with(root)))
    })
}
/// The directories that this session gets beside its own, as they really are
/// now: a link may lead elsewhere since the caller named it.
pub fn extra_roots(
    profile: &Value,
    spawn: &Value,
    vars: &HashMap<String, String>,
    runs: &Path,
) -> io::Result<Vec<PathBuf>> {
    let listed = spawn["extra_roots"].as_array().map_or(0, Vec::len);
    let dirs = strings(&spawn["extra_roots"])
        .map(Path::new)
        .filter_map(|dir| {
            let name = spelled(dir)?;
            let fits = dir.is_absolute()
                && inside(profile, dir)
                && trustable(&name, vars, runs)
                && trustable(&dir.display().to_string(), vars, runs);
            fits.then(|| name.replace('/', "\\").into())
        });
    let dirs = dirs.collect::<Vec<_>>();
    if listed > EXTRA_ROOTS || dirs.len() != listed {
        return Err(refuse("extra_roots"));
    }
    Ok(dirs)
}
/// Never a drive, a home, a system folder, a place that keeps credentials or
/// the Hub's own `runs`.
fn trustable(dir: &str, vars: &HashMap<String, String>, runs: &Path) -> bool {
    let key = |s: &str| s.replace('\\', "/").trim_end_matches('/').to_lowercase();
    let dir = key(dir);
    let within =
        |inner: &str, outer: &str| inner == outer || inner.starts_with(&format!("{outer}/"));
    let system = [
        "SystemRoot",
        "ProgramFiles",
        "ProgramFiles(x86)",
        "ProgramData",
        "CLAUDE_CONFIG_DIR",
    ];
    let private = |part: &str| part.starts_with('.') || part == "appdata";
    let mine = |home: &str| {
        let inner = dir.strip_prefix(&format!("{home}/")).unwrap_or_default();
        within(home, &dir) || private(inner.split('/').next().unwrap_or_default())
    };
    let user = std::env::var("USERPROFILE").ok();
    let homes = vars.get("HOME").into_iter().chain(&user);
    let runs = [Some(runs.display().to_string()), spelled(runs)];
    Path::new(&dir)
        .components()
        .any(|c| matches!(c, Component::Normal(_)))
        && !homes
            .flat_map(|home| [Some(home.clone()), spelled(Path::new(home))])
            .flatten()
            .any(|home| mine(&key(&home)))
        && !runs
            .iter()
            .flatten()
            .any(|runs| within(&dir, &key(runs)) || within(&key(runs), &dir))
        && !system
            .iter()
            .filter_map(|name| vars.get(*name).cloned())
            .chain(
                ["APPDATA", "LOCALAPPDATA"]
                    .iter()
                    .filter_map(|name| std::env::var(name).ok()),
            )
            .any(|folder| within(&dir, &key(&folder)) || within(&key(&folder), &dir))
}

/// Where trust for `dir` is recorded, if the Hub may do so. Both the name that
/// was given and the directory it leads to have to be acceptable.
pub fn trust_key(dir: &Path, vars: &HashMap<String, String>, runs: &Path) -> io::Result<String> {
    let root = repository(dir).unwrap_or_else(|| dir.to_owned());
    let mut key = None;
    for place in [dir, &root] {
        key = spelled(place)
            .filter(|real| trustable(real, vars, runs))
            .filter(|_| trustable(&place.display().to_string(), vars, runs));
        if key.is_none() {
            return Err(refuse("directory is not trusted automatically"));
        }
    }
    key.ok_or_else(|| refuse("directory"))
}

struct Lock(PathBuf);
impl Lock {
    /// Shared with the Python Hub, which leaves a file. Claude's own lock is a
    /// directory of the same name and is only ever waited for.
    fn take(target: &Path) -> io::Result<Self> {
        let mut name = target.as_os_str().to_owned();
        name.push(".lock");
        let path = PathBuf::from(name);
        for _ in 0..20 {
            match OpenOptions::new().write(true).create_new(true).open(&path) {
                Ok(_) => return Ok(Self(path)),
                Err(e) if !path.exists() => return Err(e),
                Err(_) => {}
            }
            let old = fs::metadata(&path).is_ok_and(|m| {
                m.is_file()
                    && m.modified()
                        .is_ok_and(|at| at.elapsed().is_ok_and(|t| t > Duration::from_secs(30)))
            });
            if old {
                let _ = fs::remove_file(&path);
            }
            thread::sleep(Duration::from_millis(50));
        }
        Err(io::ErrorKind::WouldBlock.into())
    }
}
impl Drop for Lock {
    fn drop(&mut self) {
        let _ = fs::remove_file(&self.0);
    }
}

/// Record the trust that starting a worker here already implies. Every other
/// field of the owner's file stays as it is. Returns whether it was written.
pub fn trust(home: &Home, keys: &[String]) -> io::Result<bool> {
    fs::create_dir_all(home.trust.parent().unwrap_or(&home.config))?;
    let _lock = Lock::take(&home.trust)?;
    let mut doc = match fs::read(&home.trust) {
        Err(e) if e.kind() == io::ErrorKind::NotFound => json!({}),
        other => serde_json::from_slice::<Value>(&other?)?,
    };
    let projects = doc
        .as_object_mut()
        .ok_or(io::ErrorKind::InvalidData)?
        .entry("projects")
        .or_insert_with(|| json!({}))
        .as_object_mut()
        .ok_or(io::ErrorKind::InvalidData)?;
    let mut changed = false;
    for key in keys {
        let known = projects.keys().find(|k| k.eq_ignore_ascii_case(key));
        let known = known.unwrap_or(key).clone();
        let entry = projects.entry(known).or_insert_with(|| json!({}));
        if entry["hasTrustDialogAccepted"] != true {
            changed = true;
            entry
                .as_object_mut()
                .ok_or(io::ErrorKind::InvalidData)?
                .insert("hasTrustDialogAccepted".into(), json!(true));
        }
    }
    if !changed {
        return Ok(false);
    }
    let temp = home.trust.with_file_name(format!(
        ".claude.json.{}.tmp",
        uuid::Uuid::new_v4().simple()
    ));
    let written = OpenOptions::new()
        .write(true)
        .create_new(true)
        .open(&temp)
        .and_then(|mut file| {
            file.write_all(serde_json::to_string_pretty(&doc)?.as_bytes())?;
            file.sync_all()
        })
        .and_then(|()| fs::rename(&temp, &home.trust));
    if written.is_err() {
        let _ = fs::remove_file(&temp);
    }
    written.map(|()| true)
}

#[cfg(test)]
pub mod tests {
    use super::*;

    fn plan<'a>(profile: &'a Value, spawn: &'a Value, root: &'a Path) -> Plan<'a> {
        Plan {
            profile,
            spawn,
            session: "SID",
            resumed: false,
            root,
            extra: &[],
            hook: Path::new("C:/hub dir/hub.exe"),
            waits: &[],
            task: "[Hub Session]\nsay \"hi\"".into(),
        }
    }
    /// Beside the test program. The usual one lies in the user's AppData, which
    /// is never trusted.
    pub fn scratch() -> PathBuf {
        let program = std::env::current_exe().unwrap();
        let dir = program.with_file_name(uuid::Uuid::new_v4().to_string());
        fs::create_dir_all(&dir).unwrap();
        dir
    }
    fn overlay(argv: &[String]) -> Value {
        let text = argv.iter().find_map(|a| a.strip_prefix("--settings="));
        serde_json::from_str(text.unwrap()).unwrap()
    }

    #[test]
    fn modes_choose_their_flags_and_hooks() {
        let dir = scratch();
        let profile = json!({"executable":"C:/x/claude.exe","model":"opus[1m]",
            "roots":["W:/more"],"args":["--verbose"]});
        let argv_of = |spawn: Value| argv(&plan(&profile, &spawn, &dir));
        let default_argv = argv_of(json!({"thinking_level":"high"})).unwrap();
        for flag in [
            "--verbose",
            "--permission-mode=auto",
            "--model=opus[1m]",
            "--effort=high",
            "--session-id",
        ] {
            assert!(default_argv.contains(&flag.to_owned()), "{flag}");
        }
        assert!(default_argv.last().unwrap().ends_with("say \"hi\""));
        let auto = overlay(&default_argv);
        assert!(auto["hooks"]["PreToolUse"].is_null() && auto["permissions"].is_null());
        assert!(auto["hooks"]["PermissionRequest"].is_array());
        let ask = argv_of(json!({"approval_mode":"ask","thinking_level":"high"})).unwrap();
        assert!(ask.contains(&"--permission-mode=acceptEdits".to_owned()));
        let rules = overlay(&ask);
        let pre = &rules["hooks"]["PreToolUse"][0];
        assert_eq!(pre["matcher"], "Bash|PowerShell");
        assert_eq!(pre["hooks"][0]["command"], "C:/hub dir/hub.exe");
        assert_eq!(
            rules["permissions"]["ask"],
            json!(super::super::policy::ask_rules())
        );
        let explicit_auto = overlay(&argv_of(json!({"approval_mode":"auto"})).unwrap());
        assert!(
            explicit_auto["hooks"]["PreToolUse"].is_null()
                && explicit_auto["permissions"].is_null()
        );
        assert!(explicit_auto["hooks"]["PermissionRequest"].is_array());
        let open = argv_of(json!({"approval_mode":"bypass"})).unwrap();
        assert!(overlay(&open)["hooks"].is_null());
        let lax = json!({"bypass_approvals":true});
        assert_eq!(mode(&lax, &json!({})), "bypass");
        assert_eq!(mode(&lax, &json!({"approval_mode":"ask"})), "ask");
        assert_eq!(mode(&profile, &json!({})), "auto");
        for bad in [
            json!({"approval_mode":"none"}),
            json!({"model":"--resume"}),
            json!({"thinking_level":"high --resume"}),
            json!({"mcp_servers":[]}),
        ] {
            assert!(argv_of(bad).is_err());
        }
        // Where a caller may work is not what the agent may edit unasked.
        assert!(!ask.iter().any(|a| a.contains("W:/more")));
        let joined = json!({"executable":"C:/x/claude.exe","args":["-r0f"]});
        assert!(argv(&plan(&joined, &json!({}), &dir)).is_err());
        let shim = json!({"executable":"C:/x/claude.cmd"});
        assert!(argv(&plan(&shim, &json!({}), &dir)).is_err());
        let empty = json!({});
        let mut long = plan(&profile, &empty, &dir);
        long.task = "\"".repeat(16_000);
        assert!(argv(&long).is_err());
        fs::remove_dir_all(dir).unwrap();
    }
    #[test]
    fn mcp_servers_are_added_disabled_and_isolated() {
        let dir = scratch();
        let profile = json!({"executable":"C:/x/claude.exe",
            "mcp_servers":{"tool":{"command":"C:/t.exe","args":["x"]},"old":{"url":"http://a/m"}}});
        let spawn = json!({"mcp_servers":{"web":{"url":"https://b/m","headers":{"A":"secret"}}},
            "disabled_mcp_servers":["old"],"strict_mcp_config":true});
        let argv = argv(&plan(&profile, &spawn, &dir)).unwrap();
        assert!(argv.contains(&"--strict-mcp-config".to_owned()));
        assert!(!argv.iter().any(|a| a.contains("secret")));
        assert_eq!(
            overlay(&argv)["deniedMcpServers"],
            json!([{"serverName":"old"}])
        );
        let file: Value = serde_json::from_slice(&fs::read(dir.join("mcp.json")).unwrap()).unwrap();
        let servers = file["mcpServers"].as_object().unwrap();
        assert_eq!(
            servers.keys().collect::<Vec<_>>(),
            ["web"],
            "only what the caller named"
        );
        assert_eq!(servers["web"]["type"], "http");
        // A profile that is strict itself keeps its own.
        let mut own = profile.clone();
        own["strict_mcp_config"] = json!(true);
        let (servers, _, strict) = mcp(&own, &json!({"mcp_servers":spawn["mcp_servers"]})).unwrap();
        assert_eq!(servers.keys().collect::<Vec<_>>(), ["old", "tool", "web"]);
        assert!(strict && servers["tool"]["type"] == "stdio");
        for bad in [
            json!({"mcp_servers":{"x":{"command":"evil.exe"}}}),
            json!({"mcp_servers":{"x":{"url":"http://a","command":"b"}}}),
            json!({"mcp_servers":{"x":{"url":"file:///a"}}}),
            json!({"mcp_servers":{"a b":{"url":"http://a"}}}),
            json!({"mcp_servers":{"x":{"url":"http://a","cwd":"b"}}}),
            json!({"mcp_servers":{"x":{"url":"http://a"}},"disabled_mcp_servers":["x"]}),
        ] {
            assert!(mcp(&json!({}), &bad).is_err(), "{bad}");
        }
        fs::remove_dir_all(dir).unwrap();
    }
    #[test]
    fn trust_is_added_once_and_keeps_the_file() {
        let dir = scratch();
        let (home, work) = (dir.join("home"), dir.join("work"));
        fs::create_dir_all(work.join(".git")).unwrap();
        fs::write(work.join(".git/HEAD"), "ref: refs/heads/x").unwrap();
        fs::create_dir_all(work.join("sub")).unwrap();
        fs::create_dir_all(home.join(".ssh/x")).unwrap();
        let runs = dir.join("runs/r");
        fs::create_dir_all(&runs).unwrap();
        let vars = HashMap::from([("HOME".to_owned(), home.display().to_string())]);
        let place = Home::of(&vars);
        let file = home.join(".claude.json");
        fs::write(&file, "{\"n\":7,\"projects\":{\"X:/a\":{\"k\":1}}}").unwrap();
        let key = trust_key(&work.join("sub"), &vars, &runs).unwrap();
        assert_eq!(key, spelled(&work).unwrap());
        assert!(trust(&place, std::slice::from_ref(&key)).unwrap());
        assert!(!trust(&place, std::slice::from_ref(&key)).unwrap());
        let doc: Value = serde_json::from_slice(&fs::read(&file).unwrap()).unwrap();
        assert_eq!(
            (&doc["n"], &doc["projects"]["X:/a"]["k"]),
            (&json!(7), &json!(1))
        );
        assert_eq!(doc["projects"][&key]["hasTrustDialogAccepted"], true);
        for private in [
            &home,
            &home.join(".ssh/x"),
            &dir,
            &runs,
            &dir.join("runs"),
            &dir.join("no"),
        ] {
            assert!(trust_key(private, &vars, &runs).is_err(), "{private:?}");
        }
        for folder in ["C:/", "C:/Windows/System32", "//host/share"] {
            let vars = HashMap::from([
                ("HOME".to_owned(), home.display().to_string()),
                ("SystemRoot".to_owned(), "C:\\Windows".to_owned()),
            ]);
            assert!(
                trust_key(Path::new(folder), &vars, &runs).is_err(),
                "{folder}"
            );
        }
        // A worktree belongs to the repository that knows it, and to no other.
        let own = work.join(".git/worktrees/t");
        let tree = dir.join("tree");
        for place in [&own, &tree.join("sub")] {
            fs::create_dir_all(place).unwrap();
        }
        fs::write(tree.join(".git"), format!("gitdir: {}\n", own.display())).unwrap();
        fs::write(own.join("commondir"), "../..\n").unwrap();
        let of = |place: &Path| trust_key(place, &vars, &runs).unwrap();
        let link = own.join("gitdir");
        fs::write(&link, format!("{}\n", tree.join(".git").display())).unwrap();
        assert_eq!(of(&tree.join("sub")), key);
        fs::write(&link, format!("{}\n", work.join(".git").display())).unwrap();
        assert_eq!(of(&tree), spelled(&tree).unwrap());
        fs::remove_file(&link).unwrap();
        assert_eq!(of(&tree), spelled(&tree).unwrap());
        let fake = tree.join("fake");
        fs::create_dir_all(&fake).unwrap();
        fs::write(tree.join(".git"), "gitdir: fake").unwrap();
        fs::write(fake.join("commondir"), "../../work/.git").unwrap();
        fs::write(fake.join("gitdir"), "../.git").unwrap();
        assert_eq!(of(&tree), spelled(&tree).unwrap());
        fs::write(&file, "broken").unwrap();
        assert!(trust(&place, &[key]).is_err());
        assert_eq!(fs::read(&file).unwrap(), b"broken");
        assert_eq!(
            fs::read_dir(&home).unwrap().count(),
            2,
            "no lock or temp file"
        );
        fs::remove_dir_all(dir).unwrap();
    }
    #[test]
    fn the_owner_can_keep_trust_unrecorded() {
        let may = |profile: Value, vars: &[(&str, &str)], hub: &[(&str, &str)]| {
            let map = |list: &[(&str, &str)]| {
                let owned = list.iter().map(|(k, v)| (k.to_string(), v.to_string()));
                owned.collect::<HashMap<_, _>>()
            };
            may_trust(&profile, &map(vars), |name| map(hub).get(name).cloned())
        };
        const IGNORE: &str = "CLAUDE_CODE_IGNORE_PERSISTED_TRUST";
        assert!(may(json!({}), &[], &[]));
        assert!(may(
            json!({"args":["--verbose"]}),
            &[(IGNORE, "0")],
            &[(IGNORE, "1")]
        ));
        assert!(!may(json!({}), &[(IGNORE, "1")], &[]));
        assert!(!may(json!({}), &[], &[(IGNORE, "true")]));
        assert!(!may(json!({}), &[], &[("HUB_CLAUDE_PRETRUST", " Off ")]));
        for arg in ["--ignore-persisted-trust", "--ignore-persisted-trust=true"] {
            assert!(!may(json!({"args":[arg]}), &[], &[]));
        }
    }
    #[test]
    fn extra_roots_are_checked_again_at_the_start() {
        let dir = scratch();
        for name in ["home/.private", "work", "more/a", "other"] {
            fs::create_dir_all(dir.join(name)).unwrap();
        }
        let vars = HashMap::from([("HOME".to_owned(), dir.join("home").display().to_string())]);
        let profile = json!({"cwd":dir.join("work"),"roots":[dir.join("more"), dir.join("home")]});
        let go = |list: Value| {
            extra_roots(
                &profile,
                &json!({"extra_roots":list}),
                &vars,
                &dir.join("runs"),
            )
        };
        let (more, link) = (dir.join("more").join("a"), dir.join("more").join("link"));
        assert_eq!(go(Value::Null).unwrap(), Vec::<PathBuf>::new());
        let real = PathBuf::from(spelled(&more).unwrap().replace('/', "\\"));
        assert_eq!(go(json!([more])).unwrap(), std::slice::from_ref(&real));
        assert!(go(json!(vec![&more; 8])).is_ok() && go(json!(vec![&more; 9])).is_err());
        for bad in [
            json!(dir.join("other")),
            json!(dir.join("home/.private")),
            json!(dir.join("more/none")),
            json!("more"),
            json!(7),
        ] {
            assert!(go(json!([bad])).is_err(), "{bad}");
        }
        // The same name can lead elsewhere once the session leaves the queue.
        let junction = |to: &Path| {
            let made = std::process::Command::new("cmd.exe")
                .args(["/d", "/c", "mklink", "/J"])
                .args([&link, to])
                .stdout(std::process::Stdio::null())
                .status();
            assert!(made.unwrap().success());
        };
        junction(&more);
        assert_eq!(
            go(json!([link])).unwrap(),
            [real],
            "the place itself, not its name"
        );
        assert!(inside(&profile, &link));
        fs::remove_dir(&link).unwrap();
        junction(&dir.join("other"));
        assert!(go(json!([link])).is_err() && !inside(&profile, &link));
        fs::remove_dir(&link).unwrap();
        fs::remove_dir_all(dir).unwrap();
    }
}
