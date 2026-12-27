//! OMP adapter. This module owns neither approval decisions nor database state.
use crate::contract::{digest, id, Binding, Request};
use conpty_session::{job_tree, SpawnRequest};
use serde::Deserialize;
use serde_json::{json, Value};
use std::{
    collections::{HashMap, HashSet, VecDeque},
    env, fs,
    io::{self, Read, Seek, SeekFrom},
    path::{Path, PathBuf},
    time::{Duration, Instant},
};

#[derive(Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Profile {
    #[serde(alias = "path")]
    pub executable: PathBuf,
    pub cwd: PathBuf,
    pub home: PathBuf,
    pub model: String,
    pub loopback_proxy: Option<String>,
}
impl Profile {
    pub fn valid(&self) -> bool {
        self.executable.is_absolute()
            && self.executable.is_file()
            && self.cwd.is_absolute()
            && self.cwd.is_dir()
            && self.home.is_absolute()
            && self.home.is_dir()
            && !self.model.is_empty()
            && !self.model.chars().any(char::is_control)
            && self.loopback_proxy.as_deref().is_none_or(|url| {
                url.strip_prefix("http://127.0.0.1:")
                    .and_then(|port| port.parse::<u16>().ok())
                    .is_some_and(|p| p != 0 && url == format!("http://127.0.0.1:{p}"))
            })
    }
    // No process-wide environment copy. In particular, the parent's bearer,
    // account overrides and provider credentials never enter the terminal.
    fn environment(&self, root: &Path) -> io::Result<HashMap<String, String>> {
        let mut vars = HashMap::new();
        let sys = env::var("SystemRoot").map_err(|_| io::ErrorKind::NotFound)?;
        let system = Path::new(&sys).join("System32");
        let home = &self.home;
        let tmp = root.join("tmp");
        fs::create_dir(&tmp)?;
        let mut put = |name: &str, path: &Path| {
            vars.insert(name.to_owned(), path.display().to_string());
        };
        for k in ["SystemRoot", "WINDIR"] {
            put(k, Path::new(&sys))
        }
        put("ComSpec", &system.join("cmd.exe"));
        put("PATH", &system);
        for k in ["USERPROFILE", "HOME"] {
            put(k, home)
        }
        put("LOCALAPPDATA", &home.join("local"));
        put("APPDATA", &home.join("roaming"));
        for k in ["TEMP", "TMP", "TMPDIR"] {
            put(k, &tmp)
        }
        put("PI_CODING_AGENT_DIR", &home.join(".omp/agent"));
        put("BUN_INSTALL_CACHE_DIR", &home.join("cache"));
        put("OMP_DAEMON_DIR", &root.join("daemon"));
        put("HUB_OMP_APPROVAL_LOG", &root.join("approval.jsonl"));
        put(
            "GIT_CEILING_DIRECTORIES",
            self.cwd.parent().unwrap_or(&self.cwd),
        );
        if let Some(dir) = env::var_os("ProgramFiles") {
            put("GIT_INSTALL_ROOT", &Path::new(&dir).join("Git"))
        }
        for (k, v) in [
            ("PATHEXT", ".EXE;.COM;.BAT;.CMD"),
            ("GIT_CONFIG_NOSYSTEM", "1"),
            ("DO_NOT_TRACK", "1"),
            ("PI_BASH_NO_LOGIN", "1"),
            ("PI_NO_INTENT", "1"),
            ("OMP_SKIP_SETUP", "1"),
            ("PI_NO_DESKTOP_NOTIFY", "1"),
            ("OMP_DAEMON_IDLE_GRACE_MS", "300"),
            ("OMP_DAEMON_RESUME_LEASE_GRACE_MS", "500"),
        ] {
            vars.insert(k.into(), v.into());
        }
        if let Some(url) = &self.loopback_proxy {
            for k in [
                "HTTP_PROXY",
                "HTTPS_PROXY",
                "ALL_PROXY",
                "PI_PROXY",
                "OLLAMA_BASE_URL",
                "LM_STUDIO_BASE_URL",
                "LLAMA_CPP_BASE_URL",
            ] {
                vars.insert(k.into(), url.clone());
            }
            vars.insert("NO_PROXY".into(), "127.0.0.1".into());
        }
        Ok(vars)
    }

    pub fn launch(
        &self,
        runs: &Path,
        b: &Binding,
        task: &str,
        leaf: bool,
    ) -> io::Result<SpawnRequest> {
        let root = runs.join(&b.session_instance);
        fs::create_dir(&root)?;
        let sessions = root.join("sessions");
        fs::create_dir(&sessions)?;
        let policy = root.join("omp-approval.yml");
        let extension = root.join("omp_approval_event_log.ts");
        fs::write(
            &policy,
            include_bytes!("../../../engine_policies/omp-approval.yml"),
        )?;
        fs::write(
            &extension,
            include_bytes!("../../../engine_policies/omp_approval_event_log.ts"),
        )?;
        let mut argv = vec![self.executable.display().to_string()];
        argv.extend(
            [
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
            ]
            .map(String::from),
        );
        argv.extend([
            format!("--model={}", self.model),
            "--thinking=off".into(),
            "--approval-mode=write".into(),
            format!("--config={}", policy.display()),
            format!("--extension={}", extension.display()),
            format!("--session-dir={}", sessions.display()),
        ]);
        let note = if leaf {
            "You are a leaf worker. Do this task yourself. Do not delegate.\n"
        } else {
            ""
        };
        argv.push(format!(
            "[Hub Session: session_id={}]\n{note}{task}",
            b.session_id
        ));
        Ok(SpawnRequest {
            session_id: b.session_instance.clone(),
            argv,
            cwd: Some(self.cwd.display().to_string()),
            env: self.environment(&root)?,
            cols: 160,
            rows: 48,
            flags: Default::default(),
            seed_history: None,
            ws_prefix: None,
        })
    }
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
        const LIMIT: u64 = 8 * 1024 * 1024;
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

pub struct Omp {
    pub binding: Binding,
    root: PathBuf,
    transcript: Option<PathBuf>,
    native: Tail,
    events: Tail,
    native_id: Option<String>,
    logger: Option<u64>,
    pub root_pid: u32,
    pub input_count: u64,
    // Recovery uses only the identity recorded while this instance was live.
    pub recovered_logger: Option<u64>,
    pending: VecDeque<Value>,
    calls: HashMap<String, String>,
    resolved: HashMap<String, bool>,
    results: HashSet<String>,
    pub outcome: Option<std::result::Result<String, String>>,
    focus: Option<(String, Instant)>,
    invalid: bool,
}
impl Omp {
    pub fn new(runs: &Path, b: &Binding, root_pid: u32) -> Self {
        Self {
            binding: b.clone(),
            root: runs.join(&b.session_instance),
            transcript: None,
            native: Tail::default(),
            events: Tail::default(),
            native_id: None,
            logger: None,
            root_pid,
            input_count: 0,
            recovered_logger: None,
            pending: VecDeque::new(),
            calls: HashMap::new(),
            resolved: HashMap::new(),
            results: HashSet::new(),
            outcome: None,
            focus: None,
            invalid: false,
        }
    }
    pub fn logs_changed(&self) -> bool {
        let changed = |file: &Path, offset: u64| match fs::metadata(file) {
            Ok(meta) => meta.len() != offset,
            Err(e) => offset > 0 || e.kind() != io::ErrorKind::NotFound,
        };
        self.transcript
            .as_ref()
            .is_none_or(|p| changed(p, self.native.offset))
            || changed(&self.root.join("approval.jsonl"), self.events.offset)
    }
    pub fn logger_pid(&self) -> Option<u64> {
        self.logger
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
    pub fn refresh(&mut self) -> io::Result<()> {
        // A bad row cannot become valid just because a subsequent read starts
        // at a later offset. Never continue past a broken evidence chain.
        if self.invalid {
            return Err(io::ErrorKind::InvalidData.into());
        }
        let result = self.read_logs();
        if let Err(e) = &result {
            self.invalid = e.kind() == io::ErrorKind::InvalidData;
        }
        result
    }
    fn read_logs(&mut self) -> io::Result<()> {
        if self.transcript.is_none() {
            for entry in fs::read_dir(self.root.join("sessions"))? {
                let entry = entry?;
                if entry.file_type()?.is_file()
                    && entry.path().extension().is_some_and(|s| s == "jsonl")
                {
                    if self.transcript.is_some() {
                        return Err(io::ErrorKind::InvalidData.into());
                    }
                    self.transcript = Some(entry.path());
                }
            }
        }
        if let Some(path) = &self.transcript {
            for row in self.native.read(path)? {
                self.record(row)?;
            }
        }
        for row in self.events.read(&self.root.join("approval.jsonl"))? {
            let pid = row["pid"].as_u64().ok_or(io::ErrorKind::InvalidData)?;
            if row["event"] == "extension_loaded" && self.logger.is_none() {
                if !self.owns_logger(pid) {
                    return Err(io::ErrorKind::InvalidData.into());
                }
                self.logger = Some(pid);
                continue;
            }
            if Some(pid) != self.logger || row["tool_name"] != "bash" {
                return Err(io::ErrorKind::InvalidData.into());
            }
            self.pending.push_back(row);
        }
        if let Some(native) = &self.native_id {
            while let Some(row) = self.pending.front() {
                if row["omp_session_id"] != *native {
                    return Err(io::ErrorKind::InvalidData.into());
                }
                let call = row["call_id"]
                    .as_str()
                    .ok_or(io::ErrorKind::InvalidData)?
                    .to_string();
                if row["event"] == "tool_approval_resolved" {
                    return Err(io::ErrorKind::InvalidData.into());
                }
                if row["event"] != "tool_approval_requested"
                    || row["approval_mode"] != "write"
                    || self.resolved.contains_key(&call)
                {
                    return Err(io::ErrorKind::InvalidData.into());
                }
                let Some(i) = self.pending.iter().position(|r| {
                    r["event"] == "tool_approval_resolved"
                        && r["call_id"] == call
                        && r["omp_session_id"] == *native
                }) else {
                    break;
                };
                let resolved = self.pending.remove(i).unwrap();
                self.resolved.insert(
                    call,
                    resolved["approved"]
                        .as_bool()
                        .ok_or(io::ErrorKind::InvalidData)?,
                );
                self.pending.pop_front();
                self.focus = None;
            }
        }
        Ok(())
    }
    fn record(&mut self, row: Value) -> io::Result<()> {
        if row["type"] == "session" {
            if self.native_id.is_some() {
                return Err(io::ErrorKind::InvalidData.into());
            }
            self.native_id = Some(row["id"].as_str().ok_or(io::ErrorKind::InvalidData)?.into());
        }
        if row["type"] != "message" {
            return Ok(());
        }
        if self.native_id.is_none() {
            return Err(io::ErrorKind::InvalidData.into());
        }
        let msg = &row["message"];
        match msg["role"].as_str() {
            Some("toolResult") => {
                if let Some(call) = msg["toolCallId"].as_str() {
                    if msg["toolName"] == "bash" && self.calls.contains_key(call) {
                        self.results.insert(call.into());
                    }
                }
            }
            Some("assistant") => {
                let mut text = Vec::new();
                let mut tool = false;
                for part in msg["content"].as_array().into_iter().flatten() {
                    match part["type"].as_str() {
                        Some("toolCall" | "tool_use") => {
                            tool = true;
                            self.outcome = None;
                            let call = part["id"]
                                .as_str()
                                .filter(|c| !c.is_empty())
                                .ok_or(io::ErrorKind::InvalidData)?;
                            let cmd = part["arguments"]["command"].as_str().unwrap_or_default();
                            if part["name"] != "bash"
                                || self.calls.insert(call.into(), cmd.into()).is_some()
                            {
                                return Err(io::ErrorKind::InvalidData.into());
                            }
                        }
                        Some("text") => {
                            if let Some(t) = part["text"].as_str() {
                                text.push(t)
                            }
                        }
                        _ => {}
                    }
                }
                if !tool {
                    match msg["stopReason"].as_str() {
                        Some("stop" | "end_turn" | "stop_sequence")
                            if !text.join("").trim().is_empty() =>
                        {
                            self.outcome = Some(Ok(text.join("\n")))
                        }
                        Some("error" | "aborted") => {
                            self.outcome = Some(Err("engine_error".into()))
                        }
                        _ => {}
                    }
                }
            }
            _ => {}
        }
        Ok(())
    }
    pub fn finished(&self) -> bool {
        self.logger.is_some()
            && self.native_id.is_some()
            && self.outcome.is_some()
            && self.pending.is_empty()
            && self
                .calls
                .keys()
                .chain(self.resolved.keys())
                .all(|k| self.results.contains(k))
    }
    pub fn pending(&self) -> bool {
        !self.pending.is_empty()
    }
    pub fn resolution(&self, req: &Request) -> Option<bool> {
        if self.native_id.as_ref() != Some(&req.native_session)
            || self.logger != Some(req.native_pid)
            || req.root_pid != self.root_pid
            || self.calls.get(&req.call_id) != Some(&req.command)
            || self.binding.session_id != req.session_id
        {
            return None;
        }
        self.resolved.get(&req.call_id).copied()
    }
    // A native request and complete assistant tool call must agree with
    // the visible box. Neither echoed user text nor a screen alone can ask.
    pub fn prompt(&mut self, screen: &str) -> Option<Request> {
        let Some(req) = self.match_box(screen) else {
            self.focus = None;
            return None;
        };
        if self
            .focus
            .as_ref()
            .is_none_or(|(key, _)| key != &req.option_digest)
        {
            self.focus = Some((req.option_digest.clone(), Instant::now()));
        }
        Some(req)
    }
    pub fn guard(&self) -> Duration {
        self.focus.as_ref().map_or(Duration::ZERO, |(_, at)| {
            Duration::from_millis(650).saturating_sub(at.elapsed())
        })
    }
    fn match_box(&self, screen: &str) -> Option<Request> {
        let row = self.pending.front()?;
        let native_session = self.native_id.clone()?;
        let native_pid = self.logger?;
        let call = row["call_id"].as_str()?;
        let cmd = self.calls.get(call)?;
        let rows = screen.lines().map(str::trim).collect::<Vec<_>>();
        let start = rows
            .iter()
            .rposition(|line| line.contains("Allow tool: bash"))?;
        let header = rows[start];
        if !header.starts_with(['╭', '┌'])
            || !header.ends_with(['╮', '┐'])
            || header.trim_matches(['╭', '┌', '╮', '┐', '─', ' ']) != "Allow tool: bash"
        {
            return None;
        }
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
            } else if let Some(arg) = inner.strip_prefix("Command:") {
                if !parts.is_empty() || !options.is_empty() {
                    return None;
                }
                parts.push(arg.trim());
            } else if !inner.is_empty() {
                if !options.is_empty() || parts.is_empty() {
                    return None;
                }
                parts.push(inner);
            }
        }
        let focus = focus?;
        if !closed
            || parts.is_empty()
            || !options.contains(&"Approve")
            || !options.iter().any(|s| s.starts_with("Deny"))
        {
            return None;
        }
        // Accept wrapping only at actual visual line boundaries. Never
        // normalize quoted whitespace inside a command or approve an ellipsis.
        let multiline = cmd.chars().any(char::is_control);
        let joined;
        let mut rest = if multiline {
            joined = cmd.split_whitespace().collect::<Vec<_>>().join(" ");
            joined.as_str()
        } else {
            cmd.trim()
        };
        let mut incomplete = rest.is_empty() || multiline;
        for part in &parts {
            let text;
            let part = if multiline {
                text = part.split_whitespace().collect::<Vec<_>>().join(" ");
                text.as_str()
            } else {
                *part
            };
            let shown = part.strip_suffix('…').unwrap_or(part);
            incomplete |= shown != part;
            if !cmd.trim().is_empty() {
                rest = rest.trim_start().strip_prefix(shown)?;
            }
        }
        if !rest.is_empty() && !incomplete {
            return None;
        }
        let option_digest = digest(&json!([
            self.binding,
            native_session,
            native_pid,
            call,
            cmd,
            reason,
            parts,
            options,
            focus
        ]));
        Some(Request {
            request_id: id("request-"),
            session_id: self.binding.session_id.clone(),
            call_id: call.into(),
            native_session,
            native_pid,
            root_pid: self.root_pid,
            command: cmd.clone(),
            tool: "bash".into(),
            option_digest,
            principle_required: false,
            incomplete_command: incomplete,
            options: if incomplete {
                vec!["deny".into()]
            } else {
                vec!["approve".into(), "deny".into()]
            },
            claim: None,
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn truncated_real_box_and_incomplete_tool_cannot_report_success() {
        let mut omp = Omp::new(Path::new("."), &Binding::new(), 42);
        omp.native_id = Some("native".into());
        omp.logger = Some(42);
        omp.pending.push_back(json!({"call_id":"C"}));
        let screen =
            include_str!("../../../tools/fixtures/terminal/live-omp-approval-box/screen_final.txt");
        let first = screen
            .lines()
            .find_map(|l| l.strip_prefix("│ Command: "))
            .unwrap()
            .split_once('…')
            .unwrap()
            .0;
        omp.calls.insert("C".into(), format!("{first}nue"));
        let req = omp.prompt(screen).unwrap();
        assert!(req.incomplete_command);
        assert_eq!(req.options, ["deny"]);
        omp.calls.insert("C".into(), "echo a\necho b".into());
        let multiline = screen.replace(&format!("{first}…"), "echo a echo b");
        assert!(omp.prompt(&multiline).unwrap().incomplete_command);
        omp.pending.clear();
        omp.results.insert("C".into());
        omp.outcome = Some(Ok("previous".into()));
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
        let mut omp = Omp::new(Path::new("."), &Binding::new(), 42);
        let card = "╭─ Allow tool: bash ─╮\n│ Command: echo HUB_OK │\n│ ❯ Approve │\n│ Deny │\n╰─╯";
        assert!(omp.prompt(card).is_none());
        omp.native_id = Some("native".into());
        omp.logger = Some(42);
        omp.pending.push_back(json!({"call_id":"C"}));
        assert!(omp.prompt(card).is_none());
        omp.calls.insert("C".into(), "echo HUB_OK".into());
        assert!(omp.prompt(&card.replace("❯", " ")).is_none());
        assert!(omp.prompt(&card.replace('╭', "")).is_none());
        assert!(omp.prompt(&card.replace("╰─╯", "")).is_none());
        assert!(omp.prompt(&card.replace("HUB_OK", "other")).is_none());
        let short = omp.prompt(&card.replace("HUB_OK", "HUB_…")).unwrap();
        assert!(short.incomplete_command);
        assert_eq!(short.options, ["deny"]);
        assert!(
            !omp.prompt(&card.replace("echo HUB_OK", "echo │\n│ HUB_OK"))
                .unwrap()
                .incomplete_command
        );
        assert!(omp.owns_logger(42));
        assert!(!omp.owns_logger(u64::MAX));
        assert!(omp
            .prompt(&card.replace("Approve", "Always Approve"))
            .is_none());
        let req = omp.prompt(card).unwrap();
        let explicit_reason = card.replace(
            "│ Command:",
            "│ Reason: Prompt required by bash pattern: echo HUB_OK │\n│ Command:",
        );
        assert_ne!(
            req.option_digest,
            omp.prompt(&explicit_reason).unwrap().option_digest
        );
        assert!(!omp.guard().is_zero());
        let changed = omp
            .prompt(
                &card
                    .replace("❯ Approve", "Approve")
                    .replace("Deny", "❯ Deny"),
            )
            .unwrap();
        assert_ne!(req.option_digest, changed.option_digest);
        assert!(!omp.finished());
        omp.pending.clear();
        omp.resolved.insert("C".into(), true);
        assert!(omp.prompt(card).is_none());
        assert_eq!(omp.resolution(&req), Some(true));
        omp.outcome = Some(Ok("HUB_OK".into()));
        assert!(!omp.finished());
        omp.results.insert("C".into());
        assert!(omp.finished());
    }
}
