//! What one request asks for. Built only from the bound request and the
//! server's context, so the same card always yields the same subject.
use super::{
    assets::{self, Roots},
    command::{self, Exec},
    scan,
};
use crate::contract::{digest, parse_object};
use serde_json::{json, Value};

/// A model must see the whole request or none of it.
pub const MODEL_TEXT: usize = 4000;

pub struct Subject {
    pub kind: &'static str,
    pub engine: String,
    pub tool: String,
    pub command: String,
    pub exec: Exec,
    pub run_dir: String,
    pub targets: Vec<(String, &'static str)>,
    /// 0 nothing readable, 1 screen only, 2 bound native record, 3 the record
    /// and the screen name the same request.
    pub evidence: u8,
    pub bypass: bool,
    pub server: String,
    pub mcp_tool: String,
    pub risk: &'static str,
    pub language: String,
    pub code: String,
    pub arguments: Value,
    pub hash: String,
}

fn text(v: &Value) -> &str {
    v.as_str().unwrap_or_default().trim()
}
/// A path is judged as it is written, with every space.
fn raw(v: &Value) -> &str {
    v.as_str().unwrap_or_default()
}

/// A field of the request, or of the engine's own description of it. Either may
/// hold words of the worker, so nothing here grants anything by itself.
pub fn field<'a>(request: &'a Value, name: &str) -> &'a Value {
    match &request[name] {
        Value::Null => &request["details"][name],
        value => value,
    }
}
/// A warning counts wherever it stands.
pub fn flagged(request: &Value, name: &str) -> bool {
    [&request[name], &request["details"][name]]
        .iter()
        .any(|v| !matches!(v, Value::Null | Value::Bool(false)))
}
/// A question, a folder grant or a change of permissions. Its command or path,
/// if it has one, is not all that an approval would allow.
fn special(request: &Value) -> bool {
    const MARKS: &[&str] = &[
        "additional_permissions",
        "permissions",
        "network",
        "grant_root",
        "question",
        "questions",
        "form",
    ];
    let folders = |label: &Value| {
        let label = text(label).to_lowercase();
        ["folder", "director", "目录", "文件夹"]
            .iter()
            .any(|w| label.contains(w))
    };
    MARKS.iter().any(|name| flagged(request, name))
        || request["details"]["labels"]
            .as_array()
            .is_some_and(|all| all.iter().any(folders))
}
/// Every source that names it has to name the same thing.
fn agreed<'a>(names: &[&'a str]) -> &'a str {
    let mut named = names.iter().filter(|n| !n.is_empty());
    let first = named.next().copied().unwrap_or_default();
    if named.all(|n| assets::key(n) == assets::key(first)) {
        first
    } else {
        ""
    }
}
fn argument<'a>(arguments: &'a Value, names: &[&str]) -> &'a str {
    arguments
        .as_object()
        .into_iter()
        .flatten()
        .find(|(k, _)| {
            let k = k.to_lowercase().replace('_', "");
            names.contains(&k.as_str())
        })
        .map_or("", |(_, v)| raw(v))
}

/// Every decoded string inside structured arguments, keys included. `None`
/// when the nesting is too deep to have been read whole.
pub fn strings(value: &Value) -> Option<Vec<&str>> {
    let mut found = vec![];
    let mut pending = vec![(value, 0)];
    while let Some((value, depth)) = pending.pop() {
        if depth > 32 {
            return None;
        }
        match value {
            Value::String(s) => found.push(s.as_str()),
            Value::Array(a) => pending.extend(a.iter().map(|v| (v, depth + 1))),
            Value::Object(o) => {
                for (k, v) in o {
                    found.push(k);
                    pending.push((v, depth + 1));
                }
            }
            _ => {}
        }
    }
    Some(found)
}

impl Subject {
    pub fn of(context: &Value, request: &Value) -> Self {
        let engine = text(&context["engine"]).to_lowercase();
        let named = text(&request["tool"]);
        let tool = named.rsplit(':').next().unwrap_or(named).to_lowercase();
        let details = &request["details"];
        let arguments = match field(request, "arguments") {
            Value::Null => details.clone(),
            Value::String(raw) => parse_object(raw.as_bytes()).unwrap_or(Value::Null),
            whole => whole.clone(),
        };
        let command = text(&request["command"]).to_owned();
        // The tool's own name decides. Its arguments cannot rename a shell.
        let kind = match tool.as_str() {
            _ if special(request) => "other",
            "bash" | "shell" | "powershell" | "pwsh" | "cmd" | "sh" | "zsh" | "exec_command"
            | "shell_command" | "run_command" | "terminal" | "execute" | "run_shell" => "exec",
            "write_file" | "create_file" | "write" | "create" | "save_file" | "file_create" => {
                "file_write"
            }
            "edit_file" | "edit" | "apply_patch" | "patch_file" | "notebookedit" | "multiedit"
            | "file_edit" => "file_edit",
            "read_file" | "read" | "view" | "view_file" | "open_file" | "list_dir"
            | "file_read" | "file_access" => "file_read",
            "delete_file" | "file_delete" => "file_delete",
            "eval" | "execute_python" | "python" | "javascript" => "eval",
            "mcp" | "call_mcp_tool" | "mcp_call" | "use_mcp_tool" => "mcp_call",
            name if name.starts_with("mcp_") => "mcp_call",
            _ => "other",
        };
        let (server, mcp_tool) = match named.strip_prefix("mcp__").and_then(|n| n.split_once("__"))
        {
            Some(names) => names,
            None if kind == "mcp_call" => (
                agreed(&[
                    text(field(request, "mcp_server")),
                    text(&details["server"]),
                    argument(&arguments, &["servername", "server"]),
                ]),
                agreed(&[
                    text(field(request, "mcp_tool")),
                    text(&details["tool"]),
                    argument(&arguments, &["toolname", "tool"]),
                ]),
            ),
            None => ("", ""),
        };
        let (server, mcp_tool) = (server.to_owned(), mcp_tool.to_owned());
        let exec = if kind == "exec" {
            command::read(&tool, &command)
        } else {
            Exec::default()
        };

        let folders = [
            raw(&request["cwd"]),
            raw(&details["cwd"]),
            argument(
                &arguments,
                &["cwd", "workdir", "workingdirectory", "workingdir"],
            ),
        ];
        // Two different folders prove neither.
        let run_dir = if folders.iter().all(|f| f.is_empty()) {
            raw(&context["cwd"])
        } else {
            agreed(&folders)
        }
        .to_owned();

        let direction = match kind {
            "file_read" => "read",
            "file_delete" => "delete",
            _ => "write",
        };
        let mut targets = exec.targets.clone();
        if kind.starts_with("file_") {
            let recorded = argument(
                &arguments,
                &[
                    "filepath",
                    "path",
                    "targetfile",
                    "absolutepath",
                    "filename",
                    "notebookpath",
                ],
            );
            let drawn = [
                raw(&request["path"]),
                raw(&details["path"]),
                raw(&details["screen_path"]),
                recorded,
            ];
            for path in drawn {
                if !path.is_empty()
                    && !targets
                        .iter()
                        .any(|(t, _)| assets::key(t) == assets::key(path))
                {
                    targets.push((path.into(), direction));
                }
            }
        }
        let code = argument(&arguments, &["code", "expression", "sourcecode"]).to_owned();
        let declared = [
            text(&details["language"]),
            argument(&arguments, &["language", "lang"]),
        ];
        let language = if agreed(&declared).is_empty() && declared.iter().any(|l| !l.is_empty()) {
            "mixed"
        } else {
            agreed(&declared)
        }
        .to_lowercase();
        // OMP's `eval` runs JavaScript unless it says otherwise.
        let language = match (language.as_str(), tool.as_str()) {
            ("py" | "python" | "python3", _) | ("", "python" | "execute_python") => "python",
            ("js" | "javascript", _) | ("", _) => "javascript",
            ("ts" | "typescript", _) => "typescript",
            (other, _) => other,
        }
        .to_owned();

        // Doubao numbers a card itself when no record of the call matches it.
        let call = text(&request["call_id"]);
        let native = !call.is_empty()
            && !call.starts_with("card:")
            && !text(&request["native_session"]).is_empty()
            && !flagged(request, "opaque");
        // The record and the card have to hold one and the same command.
        let recorded = argument(&arguments, &["command", "cmd", "commandline"]);
        let same = recorded.is_empty() || recorded.trim() == command;
        let readable = match kind {
            "exec" => !command.is_empty() && same,
            "eval" => !code.is_empty(),
            "mcp_call" => !server.is_empty() && !mcp_tool.is_empty() && arguments.is_object(),
            "other" => false,
            _ => !targets.is_empty(),
        };
        let seen = context["screen_matched"] == true;
        let evidence = match (readable, native) {
            (false, _) => 0,
            // OMP's log alone does not say which call its box is asking about.
            (_, false) => 1,
            _ if !seen && engine == "omp" => 1,
            _ if !seen => 2,
            _ => 3,
        };
        let bypass = flagged(request, "sandbox_bypass")
            || flagged(request, "bypass_sandbox")
            || arguments.as_object().into_iter().flatten().any(|(k, v)| {
                matches!(
                    k.to_lowercase().replace('_', "").as_str(),
                    "bypasssandbox" | "dangerouslydisablesandbox"
                ) && !matches!(v, Value::Null | Value::Bool(false))
            });
        let risk = risk(&mcp_tool, &context["mcp_annotations"][&server][&mcp_tool]);
        let hash = digest(&json!([
            engine,
            context["cwd"],
            named,
            command,
            field(request, "argv"),
            arguments,
            targets,
            run_dir,
            server,
            mcp_tool,
            bypass
        ]));
        Self {
            kind,
            engine,
            tool,
            command,
            exec,
            run_dir,
            targets,
            evidence,
            bypass,
            server,
            mcp_tool,
            risk,
            language,
            code,
            arguments,
            hash,
        }
    }

    pub fn is_file(&self) -> bool {
        self.kind.starts_with("file_")
    }

    /// The narrow name a denial or a one-subject permit is written for.
    pub fn family(&self) -> String {
        match self.kind {
            "exec" if !self.exec.script.is_empty() => {
                let script = self.exec.script.rsplit(['/', '\\']).next();
                format!(
                    "exec|{}|{}",
                    self.exec.program,
                    script.unwrap_or_default().to_lowercase()
                )
            }
            "exec" => format!("exec|{}", self.exec.program),
            "eval" => format!("eval|{}", self.language),
            "mcp_call" => format!("mcp_call|{}|{}", self.server, self.mcp_tool).to_lowercase(),
            "other" => format!("other|{}", self.engine),
            kind => {
                let path = self.targets.first().map_or("", |(p, _)| p.as_str());
                let whole = if assets::absolute(path) {
                    path.to_owned()
                } else {
                    format!("{}/{path}", self.run_dir)
                };
                format!("{kind}|{}", assets::key(&whole))
            }
        }
    }

    /// The class a scoped permit covers. No path spelling enters it.
    pub fn class(&self, asset: &str) -> String {
        match self.kind {
            "exec" => format!("exec|{}", self.exec.program),
            kind if self.is_file() => format!("{kind}|{asset}"),
            _ => self.family(),
        }
    }

    /// The text a model would judge, for scanning and for the size limit.
    pub fn material(&self) -> Option<Vec<&str>> {
        let mut all = strings(&self.arguments)?;
        all.push(&self.command);
        Some(all)
    }

    /// A literal name of an asset nothing may touch, in either reading of a
    /// backslash. This needs no disk and also guards rules and prefixes.
    pub fn names_protected(&self, roots: &Roots) -> bool {
        let sealed = |word: &str| {
            let word = word.trim_end_matches(['.', ':', ',']);
            let value = match word.split_once('=') {
                Some((_, value)) if word.starts_with('-') => value,
                _ => word,
            };
            [value.to_owned(), value.replace('\\', "")].iter().any(|v| {
                let whole = if assets::absolute(v) || v.starts_with(['/', '\\']) {
                    v.clone()
                } else {
                    format!("{}/{v}", self.run_dir)
                };
                assets::sealed(assets::classify(&whole, roots))
            })
        };
        let arguments = strings(&self.arguments).unwrap_or_default();
        sealed(&self.run_dir)
            || self.exec.words.iter().any(|w| sealed(w))
            || self.exec.argv.iter().any(|w| sealed(w))
            || scan::names(&self.command).any(&sealed)
            || scan::names(&self.code).any(&sealed)
            || self.kind == "mcp_call"
                && arguments
                    .iter()
                    .any(|a| sealed(a) || scan::names(a).any(&sealed))
    }
}

/// The argv this command certainly runs with: a native one that agrees with the
/// text, or a text that has a single plain reading.
pub fn argv(request: &Value, subject: &Subject) -> Option<Vec<String>> {
    match field(request, "argv") {
        Value::Null => command::plain_argv(&subject.tool, &subject.command),
        native => {
            let native: Option<Vec<String>> = native
                .as_array()?
                .iter()
                .map(|v| v.as_str().map(Into::into))
                .collect();
            native.filter(|a| !a.is_empty() && subject.exec.simple && *a == subject.exec.argv)
        }
    }
}

/// Only an explicit annotation from the server's own MCP registry makes a tool
/// read-only. A name can only make it worse.
fn risk(tool: &str, annotations: &Value) -> &'static str {
    const VERBS: &[&str] = &[
        "delete",
        "remove",
        "drop",
        "purge",
        "destroy",
        "kill",
        "terminate",
        "wipe",
        "reset",
        "truncate",
        "format",
        "uninstall",
    ];
    let flag = |name: &str| {
        annotations[name]
            .as_bool()
            .or_else(|| annotations["annotations"][name].as_bool())
    };
    let spaced = tool.to_lowercase().replace(['_', '-', '.'], " ");
    if flag("destructiveHint") == Some(true) {
        "destructive"
    } else if flag("readOnlyHint") == Some(true) {
        "read_only"
    } else if VERBS.iter().any(|v| scan::word(&spaced, v)) {
        "destructive"
    } else if flag("readOnlyHint") == Some(false) {
        "mutating"
    } else {
        "unknown"
    }
}
