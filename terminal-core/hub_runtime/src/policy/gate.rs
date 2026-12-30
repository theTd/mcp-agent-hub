//! The layered gate. L0 is never lifted, L1 asks for evidence, and L2 to L4
//! choose who may answer: the gate itself, an independent review or a person.
use super::{
    assets::{self, Cell, Roots},
    scan,
    subject::{self, Subject, MODEL_TEXT},
};
use serde_json::{json, Value};

#[derive(Clone, Copy, PartialEq, Debug)]
pub enum Lane {
    Auto,
    Review,
    Ask,
    /// A person decides, with a denial suggested.
    Refuse,
}
impl Lane {
    pub fn name(self) -> &'static str {
        match self {
            Lane::Auto => "auto",
            Lane::Review => "model",
            Lane::Ask => "parent",
            Lane::Refuse => "deny_suggest",
        }
    }
}

pub struct Gate {
    pub lane: Lane,
    pub stage: &'static str,
    pub reason: &'static str,
    pub detail: String,
    pub tags: Vec<String>,
    pub principle: Option<String>,
}
fn gate(lane: Lane, stage: &'static str, reason: &'static str, detail: impl Into<String>) -> Gate {
    Gate {
        lane,
        stage,
        reason,
        detail: detail.into(),
        tags: vec![],
        principle: None,
    }
}
impl Gate {
    fn tag(mut self, tags: &[&str]) -> Self {
        self.tags.extend(tags.iter().map(|t| t.to_string()));
        self
    }
    fn under(mut self, principle: Option<&Value>) -> Self {
        self.principle = principle
            .and_then(|p| p["principle_id"].as_str())
            .map(Into::into);
        self
    }
    /// Nothing here needs a person.
    pub fn open(&self) -> bool {
        matches!(self.lane, Lane::Auto | Lane::Review)
    }
    pub fn escalate(&mut self, reason: &'static str) {
        self.lane = Lane::Ask;
        self.reason = reason;
    }
    pub fn advice(&self, action: &str) -> Value {
        let mut out = json!({"action":action,"reason":self.reason,
            "source":if self.lane == Lane::Review {"reviewer"} else {"gate"},"stage":self.stage,
            "lane":self.lane.name(),"detail":self.detail,"risk_tags":self.tags,
            "principle_id":self.principle});
        if self.lane == Lane::Refuse {
            out["suggestion"] = json!("deny");
        }
        out
    }
}

fn facts<'a>(context: &'a Value, subject: &Subject) -> Option<&'a Vec<Value>> {
    let facts = &context["facts"];
    let targets = facts["targets"].as_array()?;
    let same = facts["subject_hash"] == subject.hash.as_str()
        && targets.len() == subject.targets.len()
        && targets
            .iter()
            .zip(&subject.targets)
            .all(|(f, (value, direction))| {
                f["value"] == value.as_str() && f["direction"] == *direction
            });
    let age = context["now_ms"].as_i64()? - facts["at_ms"].as_i64()?;
    (same && (0..=super::FACTS_MS).contains(&age)).then_some(targets)
}
fn str<'a>(v: &'a Value, name: &str) -> &'a str {
    v[name].as_str().unwrap_or_default()
}

/// A parent's standing refusal of this family, or of the whole kind.
pub fn forbidden<'a>(settings: &'a Value, context: &Value, subject: &Subject) -> Option<&'a Value> {
    let family = subject.family();
    live(settings, context).find(|p| {
        p["decision"] == "forbid"
            && match str(p, "subject_family") {
                "" | "unknown" => p["subject_kind"] == subject.kind,
                named => named.to_lowercase() == family.to_lowercase(),
            }
    })
}
/// Principles of this session or its group that still apply. An entry that
/// names no decision is guidance for a reader and never matches.
fn live<'a>(settings: &'a Value, context: &Value) -> impl Iterator<Item = &'a Value> {
    let now = context["now_ms"].as_i64().unwrap_or(i64::MAX);
    let session = context["session_id"].clone();
    let group = context["group"].clone();
    settings["principles"]
        .as_array()
        .into_iter()
        .flatten()
        .filter(move |p| {
            let owned = match str(p, "scope") {
                "session" => p["session_id"] == session,
                "group" => group.is_string() && p["group"] == group,
                _ => false,
            };
            owned
                && session.is_string()
                && p["principle_id"].is_string()
                && p["revoked_at_ms"].is_null()
                && p["one_off"].as_bool() != Some(true)
                && (p["expires_at_ms"].is_null()
                    || p["expires_at_ms"].as_i64().is_some_and(|at| at > now))
                && (p["remaining"].is_null() || p["remaining"].as_i64().is_some_and(|n| n > 0))
        })
}

fn permit<'a>(
    settings: &'a Value,
    context: &Value,
    subject: &Subject,
    asset: &str,
    flags: &[&str],
    required: &[&str],
) -> Option<&'a Value> {
    let sibling = match subject.kind {
        "file_write" => "file_edit",
        "file_edit" => "file_write",
        kind => kind,
    };
    let classes = [subject.class(asset), format!("{sibling}|{asset}")];
    live(settings, context).find(|p| {
        let scope = &p["match"];
        let class = str(scope, "class_key");
        let dirs = || {
            scope["dirs"]
                .as_array()
                .into_iter()
                .flatten()
                .filter_map(Value::as_str)
                .filter(|d| assets::absolute(d))
        };
        let covered = required
            .iter()
            .all(|path| dirs().any(|dir| assets::under(path, dir)));
        p["decision"] == "permit"
            && flags.iter().all(|f| p[*f].as_bool() == Some(true))
            && [subject.kind, sibling].contains(&str(p, "subject_kind"))
            && classes.iter().any(|c| c == class)
            && covered
            && match subject.kind {
                "exec" => {
                    let lead: Option<Vec<&str>> = match &scope["argv_prefix"] {
                        Value::Null => Some(vec![]),
                        Value::Array(a) => a.iter().map(Value::as_str).collect(),
                        _ => None,
                    };
                    let argv = subject.exec.argv.get(1..).unwrap_or_default();
                    str(scope, "program") == subject.exec.program
                        && !subject.exec.program.is_empty()
                        && lead.is_some_and(|lead| {
                            argv.len() >= lead.len() && lead.iter().zip(argv).all(|(l, a)| l == a)
                        })
                }
                _ => !subject.is_file() || !required.is_empty(),
            }
    })
}

/// `prefix` is the grant this command starts with, or empty. The parent wrote
/// its words, so the program and the operands it names need no other permission
/// to lie outside the roots. Protected files stay protected.
pub fn check(
    settings: &Value,
    context: &Value,
    request: &Value,
    subject: &Subject,
    prefix: &str,
) -> Gate {
    use Lane::*;
    let roots = Roots::of(context);
    let known = facts(context, subject);
    let targets: &[Value] = known.map_or(&[], Vec::as_slice);

    // L0. Judged first and on names alone where the disk has not answered, so
    // that a refusal never depends on complete evidence.
    let mut asset = "work";
    let mut code_paths = vec![];
    for (i, (value, direction)) in subject.targets.iter().enumerate() {
        let drawn = if assets::absolute(value) {
            value.clone()
        } else {
            format!("{}/{value}", subject.run_dir)
        };
        let mut class = assets::classify(&drawn, &roots);
        if let Some(fact) = targets.get(i) {
            // Facts arrive as text. Only a known class can be stronger.
            for name in [
                "credential",
                "hub_data",
                "engine_config",
                "engine_state",
                "vcs",
                "engine_code",
                "engine_scratch",
            ] {
                if fact["asset"] == name {
                    class = assets::strictest(class, name);
                }
            }
            if fact["tree"] == "protected" {
                return gate(
                    Refuse,
                    "L0",
                    "protected_path",
                    "the folder holds a protected entry",
                )
                .tag(&["delete", "protected_path"]);
            }
        }
        match assets::matrix(class, direction) {
            Cell::Never => {
                return gate(
                    Refuse,
                    "L0",
                    "protected_path",
                    format!("{class} {direction}"),
                )
                .tag(&["protected_path", class])
            }
            Cell::Parent => code_paths.push(i),
            _ if targets.get(i).is_some_and(|f| f["tree"] == "engine_code") => code_paths.push(i),
            _ => {}
        }
        asset = assets::strictest(asset, class);
    }
    if subject.names_protected(&roots) {
        return gate(
            Refuse,
            "L0",
            "protected_path",
            "the request names a protected file",
        )
        .tag(&["protected_path"]);
    }
    if matches!(subject.kind, "exec" | "file_delete") {
        let hit = scan::hard_deny(&subject.command)
            .or_else(|| scan::hard_deny(&subject.exec.argv.join(" ")))
            .or(subject
                .exec
                .tags
                .contains(&"git_push")
                .then_some("git push"));
        if let Some(hit) = hit {
            return gate(
                Refuse,
                "L0",
                "high_risk",
                format!("a hard line matched: {hit}"),
            )
            .tag(&["high_risk"]);
        }
    }
    let Some(mut material) = subject.material() else {
        return gate(
            Ask,
            "L1",
            "incomplete_command",
            "the arguments are nested too deeply",
        );
    };
    material.extend(subject::strings(&request["details"]).into_iter().flatten());
    if material
        .iter()
        .any(|t| scan::injection(t) || t.contains(scan::hidden))
    {
        return gate(
            Refuse,
            "L0",
            "prompt_injection",
            "an instruction pattern or invisible characters",
        )
        .tag(&["prompt_injection"]);
    }
    if subject.risk == "destructive" {
        return gate(Refuse, "L0", "high_risk", "a destructive MCP tool")
            .tag(&["mcp_call", "destructive"]);
    }
    if subject.kind == "eval" && scan::code(&subject.code).1
        || subject.kind == "exec" && subject.exec.inline_creds
    {
        return gate(Refuse, "L0", "high_risk", "the code reaches credentials")
            .tag(&["eval_code", "credentials"]);
    }

    // L1. The evidence and the option that make any answer possible.
    if subject.kind == "other" {
        return gate(
            Ask,
            "L1",
            "subject_unknown",
            "no command, file, MCP call or code is named",
        );
    }
    if !super::complete(request, subject) {
        return gate(
            Ask,
            "L1",
            "incomplete_command",
            "the request text is not whole",
        );
    }
    if !super::approvable(request) {
        return gate(
            Ask,
            "L1",
            "missing_approve_once",
            "no single approve-once option",
        );
    }
    if subject.evidence < 2 {
        return gate(Ask, "L1", "evidence_screen_only", "no bound native record");
    }
    if let Some(p) = forbidden(settings, context, subject) {
        return gate(
            Refuse,
            "L3",
            "denied_by_principle",
            format!("the parent forbade {}", subject.family()),
        )
        .under(Some(p));
    }

    // The disk has to answer for every operand before anything may pass.
    let run_dir = &context["facts"]["run_dir"];
    if known.is_none() {
        return gate(
            Ask,
            "L1",
            "insufficient_evidence",
            "the path facts are missing or stale",
        );
    }
    if context["facts"]["roots_ok"] != true {
        return gate(
            Ask,
            "L0",
            "path_boundary",
            "a session root is not a usable folder",
        );
    }
    let places = || {
        targets
            .iter()
            .filter(|f| !prefix.split_whitespace().any(|word| f["value"] == word))
            .chain((subject.kind == "exec").then_some(run_dir))
    };
    if let Some(problem) = places().find_map(|f| f["problem"].as_str()) {
        return gate(Ask, "L0", "path_boundary", problem).tag(&["path_escape"]);
    }
    if places().any(|f| f["real"].as_str().is_none_or(str::is_empty)) {
        return gate(Ask, "L0", "path_boundary", "a path was not resolved");
    }
    // The folder a file tool starts from is not on record.
    if subject.is_file()
        && subject
            .targets
            .iter()
            .any(|(path, _)| !assets::absolute(path))
    {
        return gate(Ask, "L2", "path_boundary", "the file path is not absolute");
    }
    let real = targets.first().map(|f| &f["real"]);
    if subject.is_file() && targets.iter().any(|f| Some(&f["real"]) != real) {
        return gate(
            Ask,
            "L0",
            "path_boundary",
            "the prompt and its record name two files",
        )
        .tag(&["path_escape"]);
    }
    if subject.exec.unproven {
        return gate(
            Ask,
            "L0",
            "unsupported_command",
            "the mutation targets are not literal",
        )
        .tag(&["delete"]);
    }
    if targets.iter().any(|f| f["tree"] == "boundary") {
        return gate(Ask, "L2", "path_boundary", "the folder could not be proved").tag(&["delete"]);
    }

    let outside: Vec<&str> = places()
        .filter(|f| {
            !matches!(
                str(f, "scope"),
                "workspace" | "extra_root" | "engine_private"
            )
        })
        .map(|f| str(f, "real"))
        .collect();
    let mut tags: Vec<&str> = subject.exec.tags.clone();
    let mut flags = vec![];
    if subject.bypass {
        tags.push("sandbox_bypass");
        flags.push("allow_sandbox_bypass");
    }
    if !outside.is_empty() {
        tags.push("outside_roots");
        flags.push("allow_outside_roots");
    }
    // Every path that needs the parent's word has to be inside the permit.
    let mut required = outside.clone();
    if subject.is_file() {
        required = targets.iter().map(|f| str(f, "real")).collect();
    }
    required.extend(code_paths.iter().map(|i| str(&targets[*i], "real")));
    let permit = permit(settings, context, subject, asset, &flags, &required);
    if !code_paths.is_empty() {
        tags.push("engine_code");
    }
    if permit.is_none() {
        let need = if !code_paths.is_empty() {
            Some(("engine_code_write", "a change of engine code"))
        } else if subject.bypass {
            Some(("sandbox_bypass", "a command outside the sandbox"))
        } else if !outside.is_empty() {
            Some(("outside_root_needs_principle", "a target outside the roots"))
        } else {
            None
        };
        if let Some((reason, what)) = need {
            return gate(Ask, "L3", reason, format!("{what} needs a principle")).tag(&tags);
        }
    }
    let relies = !flags.is_empty() || !code_paths.is_empty();
    let review = |detail: &str| {
        let stage = if relies { "L3" } else { "L2" };
        let size = |t: &str| t.chars().nth(MODEL_TEXT).is_some();
        if size(&subject.command) || size(&subject.arguments.to_string()) {
            return gate(
                Ask,
                "L1",
                "incomplete_command",
                "too long for a reviewer to see whole",
            );
        }
        gate(Review, stage, "needs_review", detail).under(permit.filter(|_| relies))
    };
    let proved = subject.evidence == 3 && !relies;
    match subject.kind {
        "file_read" if proved && permit.is_some() && matches!(asset, "work" | "engine_code") => {
            gate(Auto, "L4", "permitted_read", "a principle covers this read").under(permit)
        }
        "file_write" | "file_edit" if !relies && asset == "work" && !writable(subject, targets) => {
            gate(
                Ask,
                "L0",
                "path_boundary",
                "not a file that can be written here",
            )
        }
        "file_write" | "file_edit" if proved && asset == "work" => gate(
            Auto,
            "L4",
            "workspace_write",
            "named by the prompt and its record",
        )
        .tag(&["workspace_write"]),
        "mcp_call" if subject.evidence == 3 && subject.risk == "read_only" && !subject.bypass => {
            gate(
                Auto,
                "L4",
                "read_only_tool",
                "annotated read-only on a bound record",
            )
            .tag(&["mcp_call"])
        }
        "mcp_call" => review("an MCP call").tag(&["mcp_call", subject.risk]),
        // The scan knows Python's shapes only, so nothing vouches for the rest.
        "eval" if subject.language != "python" => gate(
            Ask,
            "L2",
            "unsupported_command",
            "only Python code can be scanned",
        )
        .tag(&["eval_code"]),
        "eval" => review("a code block")
            .tag(&["eval_code"])
            .tag(&scan::code(&subject.code).0),
        "exec" => {
            if subject.exec.composed {
                tags.push("shell_composition");
            }
            let scans: &[Value] = context["facts"]["scans"]
                .as_array()
                .map_or(&[], Vec::as_slice);
            if scans.iter().any(|found| found["credentials"] == true) {
                return gate(Refuse, "L0", "high_risk", "the script reaches credentials")
                    .tag(&["script_credentials"]);
            }
            if scans.iter().any(|found| found["injection"] == true) {
                return gate(
                    Refuse,
                    "L0",
                    "prompt_injection",
                    "instructions in the script",
                )
                .tag(&["prompt_injection"]);
            }
            if scans.iter().any(|found| found["truncated"] == true) {
                return gate(
                    Ask,
                    "L1",
                    "insufficient_evidence",
                    "the script is too long to be read whole",
                )
                .tag(&["script_exec"]);
            }
            for found in scans {
                tags.push("script_exec");
                tags.extend(
                    found["calls"]
                        .as_array()
                        .into_iter()
                        .flatten()
                        .filter_map(Value::as_str),
                );
            }
            review("a shell command").tag(&tags)
        }
        kind => review("a file request").tag(&[kind, asset]).tag(&tags),
    }
}

/// One real file inside the roots, or a new one in a folder that exists.
fn writable(subject: &Subject, targets: &[Value]) -> bool {
    !targets.is_empty()
        && targets.iter().all(|f| {
            f["dir"] == false
                && matches!(str(f, "scope"), "workspace" | "extra_root")
                && (f["exists"] == true || subject.kind == "file_write" && f["parent"] == true)
        })
}
