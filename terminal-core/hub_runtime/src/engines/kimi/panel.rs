//! The panels that Kimi draws in place of its composer.
use crate::engines::records::{choice, heads, list, paste, rows, rule, squash};
use serde_json::{json, Value};

/// `[N] label` in a question, `N. label` in an approval.
fn key(row: &str, question: bool) -> Option<(char, &str)> {
    let boxed = row.trim_start_matches(['→', ' ']).starts_with('[');
    choice(row).filter(|_| question == boxed)
}

pub(super) struct Panel {
    pub question: bool,
    title: String,
    body: Vec<String>,
    /// Part of the body is scrolled away or folded.
    clipped: bool,
    keys: Vec<(char, String)>,
}

/// The last panel on the screen. It lies between two rules and ends with its keys.
pub(super) fn read(screen: &str) -> Option<Panel> {
    let rows = rows(screen);
    let hint = rows
        .iter()
        .rposition(|r| r.contains("↵ choose") || r.contains("choose · ↵ confirm"))?;
    let question = rows[hint].contains("↵ choose");
    if !rows.get(hint + 1).is_some_and(|r| rule(r)) {
        return None;
    }
    let top = rows[..hint].iter().rposition(|r| rule(r))?;
    let inner = &rows[top + 1..hint];
    let first = if question {
        inner.iter().position(|r| key(r, question).is_some())?
    } else {
        // A command may contain numbered lines. The keys are the last block.
        inner
            .iter()
            .rposition(|r| key(r, question).is_none())
            .map_or(0, |i| i + 1)
    };
    let keys: Vec<(char, String)> = inner[first..]
        .iter()
        .filter_map(|r| key(r, question))
        .map(|(key, label)| (key, label.into()))
        .collect();
    let ordered = keys.iter().zip('1'..).all(|((key, _), want)| *key == want);
    let title = inner.first()?.trim_start_matches(['▶', ' ']);
    if keys.len() < 2 || !ordered || first == 0 {
        return None;
    }
    let body: Vec<_> = inner[1..first]
        .iter()
        .map(|r| r.trim_end_matches(['┃', '│']).trim_end())
        .filter(|row| !row.is_empty())
        .map(String::from)
        .collect();
    let clipped = rows[hint].contains("scroll")
        || body
            .iter()
            .any(|row| row.contains("more line") && row.contains("hidden"));
    Some(Panel {
        question,
        title: title.into(),
        body,
        clipped,
        keys,
    })
}

pub(super) fn truncated(request: &Value) -> bool {
    [
        "command_truncated",
        "content_truncated",
        "truncated",
        "is_truncated",
    ]
    .iter()
    .any(|&k| {
        [&request["display"][k], &request[k]]
            .into_iter()
            .any(|v| !v.is_null() && v != false)
    })
}

impl Panel {
    pub fn shown(&self) -> Value {
        json!([self.title, self.body, self.clipped, self.keys])
    }
    /// A visible directory can contradict a match. It cannot disambiguate two
    /// otherwise identical commands from different directories.
    pub fn agrees(&self, request: &Value) -> bool {
        if request["toolName"] != "Bash" {
            return true;
        }
        self.body
            .iter()
            .take_while(|line| !line.starts_with("$ "))
            .filter_map(|line| line.strip_prefix("cwd: "))
            .all(|path| {
                request["display"]["cwd"]
                    .as_str()
                    .is_some_and(|cwd| cwd.replace('/', "\\") == path.replace('/', "\\"))
            })
    }
    /// Whether the visible part agrees with a recorded request.
    pub fn fits(&self, request: &Value) -> bool {
        if self.question {
            let labels = labels(request);
            let prompt = self
                .body
                .iter()
                .position(|r| r.starts_with("? "))
                .unwrap_or(self.body.len());
            let body = squash(&self.body[prompt..].concat());
            let asked = list(&request["questions"]).next();
            let asked = asked
                .and_then(|q| q["question"].as_str())
                .unwrap_or_default();
            return !labels.is_empty()
                && self.title == "question"
                && !asked.trim().is_empty()
                && (prompt == 0
                    || prompt == 1
                        && self.body[0].ends_with("Submit")
                        && request["questions"][0]["header"].as_str().is_none_or(|h| {
                            squash(&self.body[0]) == squash(&format!("{h}Submit"))
                        }))
                && body == squash(&format!("?{asked}"))
                && !labels.iter().any(|label| label == "Other")
                && self.keys.last().is_some_and(|(_, label)| label == "Other")
                && self.keys.len() == labels.len() + 1
                && self
                    .keys
                    .iter()
                    .zip(&labels)
                    .all(|((_, shown), l)| shown == l);
        }
        let display = &request["display"];
        let text = |name: &str| squash(display[name].as_str().unwrap_or_default());
        let tool = request["toolName"].as_str().unwrap_or_default();
        if truncated(request) {
            return false;
        }
        let command = text("command");
        if command.is_empty() {
            let matches = match (tool, self.title.as_str()) {
                ("Write", "Write this file?") => {
                    display["operation"] == "write" && display["content"].is_string()
                }
                ("Edit", "Apply these edits?") => {
                    display["operation"] == "edit"
                        && display["before"].is_string()
                        && display["after"].is_string()
                }
                ("Read", "Read this file?") => display["operation"] == "read",
                _ => false,
            };
            if !matches || !display["command"].is_null() {
                return false;
            }
            // Edits show their path and a preview. Others only the tool's own view.
            // `+1 -1 W:/a.txt`
            let count = |c: char| c.is_ascii_digit() || "+- ".contains(c);
            let bare = |r: &'_ str| match r.starts_with(['+', '-']) {
                true => r.len() - r.trim_start_matches(count).len(),
                false => 0,
            };
            let rows = self.body.iter().map(|r| r.trim_end_matches(['┃', '│']));
            let rows = rows.map(|r| &r[bare(r)..]);
            return heads(rows, display["path"].as_str().unwrap_or_default());
        }
        if tool != "Bash"
            || self.title != "Run this command?"
            || display["kind"] != "command"
            || self.clipped
        {
            return false;
        }
        // Above the command are its directory and a warning, below its description.
        let shown: String = self
            .body
            .iter()
            .skip_while(|row| !row.starts_with("$ "))
            .map(|row| {
                squash(
                    row.strip_prefix("$ ")
                        .or(row.strip_prefix("· "))
                        .unwrap_or(row),
                )
            })
            .collect();
        let whole = format!("{command}{}", text("description"));
        !shown.is_empty() && (shown == whole || shown == command)
    }
    pub fn key(&self, label: &str) -> Option<char> {
        self.keys
            .iter()
            .find(|(_, l)| l == label)
            .map(|(key, _)| *key)
    }
    /// Never the approval for the whole session.
    pub fn approve(&self) -> Option<char> {
        self.key("Approve once")
    }
    pub fn deny(&self, reason: Option<&str>) -> String {
        let reason = reason.unwrap_or_default();
        match (self.key("Reject with feedback"), self.key("Reject")) {
            (Some(key), _) if !reason.is_empty() => format!("{key}{}\r", paste(reason)),
            (_, Some(key)) => key.into(),
            // Escape rejects as well.
            _ => "\u{1b}".into(),
        }
    }
}

/// What a request will do, in full, for the reader and the approval policy.
pub(super) fn command(request: &Value) -> String {
    let display = &request["display"];
    if let Some(command) = display["command"].as_str() {
        return command.into();
    }
    let asked: Vec<&str> = list(&request["questions"])
        .filter_map(|q| q["question"].as_str())
        .collect();
    if !asked.is_empty() {
        return asked.join("\n");
    }
    let action = request["action"].as_str().unwrap_or_default();
    match (display["path"].as_str(), display["content"].as_str()) {
        (Some(_), Some(content)) => format!("{action}\n{content}"),
        _ if display.is_object() => format!("{action}\n{display:#}"),
        _ => action.into(),
    }
}

/// The choices of a single question. Several, or one with more than one
/// choice, need a dialog that this adapter does not drive.
pub(super) fn labels(request: &Value) -> Vec<String> {
    match request["questions"].as_array().map(Vec::as_slice) {
        Some([one])
            if ["multi_select", "multiSelect"]
                .iter()
                .all(|&key| one[key].is_null() || one[key] == false) =>
        {
            list(&one["options"])
                .filter_map(|o| o["label"].as_str())
                .map(String::from)
                .collect()
        }
        _ => vec![],
    }
}

/// Text in the composer. `None` while something else has its place.
pub(super) fn composer(screen: &str) -> Option<String> {
    let rows: Vec<&str> = screen.lines().map(str::trim).collect();
    let bottom = rows
        .iter()
        .rposition(|r| r.starts_with("╰─") && r.ends_with('╯'))?;
    let top = rows[..bottom].iter().rposition(|r| r.starts_with("╭─"))?;
    let inner = rows[top + 1..bottom]
        .iter()
        .map(|r| r.trim_matches('│').trim())
        .collect::<Vec<_>>()
        .join("\n");
    Some(inner.strip_prefix('>')?.trim().into())
}

/// How far the mode in force stands below the one that asks for everything, in
/// Kimi's list of permission modes.
pub(super) fn modes(screen: &str) -> Option<usize> {
    let rows = rows(screen);
    let title = rows.iter().rposition(|r| *r == "Select permission mode")?;
    if rows.get(title + 1) != Some(&"↑↓ navigate · Enter select · Esc cancel") {
        return None;
    }
    let end = rows[title + 2..].iter().position(|r| rule(r))? + title + 2;
    let rows = &rows[title + 2..end];
    let mut items = Vec::new();
    let mut current = None;
    for &row in rows {
        let bare = row.trim_start_matches(['❯', ' ']);
        let name = bare.strip_suffix("← current").unwrap_or(bare).trim();
        let active = bare.ends_with("← current");
        if active != row.starts_with('❯') {
            return None;
        }
        if active && current.replace(items.len()).is_some() {
            return None;
        }
        if ["Always Ask", "Ask When Needed", "Never Ask"].contains(&name) {
            items.push(name);
        } else if active {
            return None;
        }
    }
    if items != ["Always Ask", "Ask When Needed", "Never Ask"] {
        return None;
    }
    current
}
/// Whether Kimi's last word on its mode is that it asks for everything now.
pub(super) fn asks(screen: &str) -> bool {
    let last = rows(screen)
        .into_iter()
        .rfind(|r| r.starts_with("Permission mode"));
    last == Some("Permission mode: Always Ask")
}

/// After a long pause Kimi asks whether to compact the conversation first. Go on
/// with the conversation as it is, which is the only choice that changes nothing.
pub(super) fn keep_history(screen: &str) -> Option<String> {
    let rows = rows(screen);
    let title = rows.iter().rposition(|r| r.starts_with("Cache expired"))?;
    if composer(screen).is_some()
        || !rows[..title].ends_with(&["↑↓ navigate · Enter select · Esc cancel"])
    {
        return None;
    }
    let options = rows.get(title + 1..title + 5)?;
    let mut at = None;
    for (index, (row, expected)) in options
        .iter()
        .zip([
            "Compact and continue",
            "Start a new session",
            "Continue as-is",
            "Don't ask me again",
        ])
        .enumerate()
    {
        let bare = row.trim_start_matches(['❯', '▶', '→', '>', ' ']);
        if !bare
            .strip_prefix(expected)
            .is_some_and(|s| s.is_empty() || s.starts_with("  "))
        {
            return None;
        }
        if bare != *row && at.replace(index).is_some() {
            return None;
        }
    }
    let at = at?;
    let keep: usize = 2;
    let step = if keep > at { "\u{1b}[B" } else { "\u{1b}[A" };
    Some(format!("{}\r", step.repeat(keep.abs_diff(at))))
}
