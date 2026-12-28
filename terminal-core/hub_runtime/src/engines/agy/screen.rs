//! The boxes and the composer of the Antigravity terminal interface.
use crate::engines::records::{choice, draws, heads, list, rows, rule, squash};
use serde_json::{json, Value};

pub(super) struct Box {
    pub question: bool,
    /// The conversation of the helper on whose page it is, if that is visible.
    pub helper: Option<String>,
    title: String,
    framed: bool,
    body: Vec<String>,
    keys: Vec<(char, String)>,
}

/// The last box on the screen. Its choices are numbered, act at once, and stand
/// right above the key hints. Their number differs between boxes. In a small
/// window the upper part of a box can be missing. It can still be denied.
pub(super) fn read(screen: &str) -> Option<Box> {
    let rows = rows(screen);
    if let Some(focus) = page(&rows) {
        return helper(&rows).filter(|_| focus);
    }
    let hint = rows.iter().rposition(|r| r.starts_with("↑/↓ Navigate"))?;
    let question = rows[hint].contains("esc Skip");
    let status = rows.get(hint + 1);
    if !question && !status.is_some_and(|r| r.starts_with("esc to cancel")) {
        return None;
    }
    let (mut keys, mut rest) = (vec![], String::new());
    let mut first = hint;
    while first > 0 && keys.last().is_none_or(|(key, _)| *key != '1') {
        first -= 1;
        match choice(rows[first]) {
            Some((key, label)) => keys.push((key, format!("{label}{rest}"))),
            None => {
                // A long label goes on in the next row.
                rest = format!(" {}{rest}", rows[first]);
                continue;
            }
        }
        rest.clear();
    }
    keys.reverse();
    let start = keys.first()?.0;
    let ordered = keys
        .iter()
        .zip(start..)
        .all(|((key, _), want)| *key == want);
    let last = first.saturating_sub(1);
    let title = if first > 0 { rows[last] } else { "" };
    let known = if question {
        start == '1' && title.starts_with("Question ")
    } else {
        title.ends_with('?') && start == '1' || first == 0
    };
    if keys.len() < 2 && first > 0 || !ordered || !known {
        return None;
    }
    // A long preview fills the screen and pushes the upper edge out of it.
    let top = rows[..last]
        .iter()
        .rposition(|r| *r == "Requesting permission for:" || rule(r))
        .map_or(0, |edge| edge + 1);
    let body = rows[top..last].iter();
    Some(Box {
        question,
        helper: None,
        title: title.into(),
        framed: top > 0,
        body: body.map(|r| r.to_string()).collect(),
        keys,
    })
}

/// Whether a request has the keyboard on the page of a helper. `None` on the
/// main page. The key hints at the end can fill two rows.
fn page(rows: &[&str]) -> Option<bool> {
    let mut last = rows.iter().rev().take(3);
    last.find_map(|r| match r.split_once(" · ")?.0 {
        "↑/↓ navigate" => Some(true),
        "↑/↓ scroll" => Some(false),
        _ => None,
    })
}
/// Whether the page of a helper has the place of the main one.
pub(super) fn visiting(screen: &str) -> bool {
    page(&rows(screen)).is_some()
}
/// Whether a text can look like a request on that page, or like the identifier
/// of another helper.
pub(super) fn poses(text: &str) -> bool {
    squash(text).contains("ApprovalRequired")
}
pub(super) fn names(args: &Value) -> bool {
    let shown = [&args["Role"], &args["TypeName"]];
    shown.iter().any(|name| name.to_string().contains("ID:"))
}
/// Whether a command can look like the box of another one that waits with it.
pub(super) fn mimics(command: &str) -> bool {
    let flat = squash(command);
    let parts = [
        "Requestingpermissionfor:",
        "1.Yes",
        "[1]Yes",
        "lineshidden",
        "linehidden",
        ">Bash",
        "…",
        "⋯",
    ];
    draws(command) || parts.iter().any(|part| flat.contains(part))
}
/// The request that has the keyboard on a helper's page. Such a page begins with
/// the helper's identifier and task. Several requests can follow, and the first
/// marked row names the one with the choices. In a small window these can be
/// missing. They work all the same, but nobody should press what cannot be seen.
fn helper(rows: &[&str]) -> Option<Box> {
    let id = rows.get(2).and_then(|r| r.strip_prefix("ID: "));
    let id = id.filter(|_| rows[0].starts_with("main ›"));
    let title = rows.iter().position(|r| *r == "⚠ Approval Required");
    let part = &rows[title.unwrap_or(rows.len())..];
    let part = &part[..part.iter().position(|r| rule(r)).unwrap_or(part.len())];
    let mark = part.iter().position(|r| r.starts_with("> "));
    let title = mark
        .map(|i| part[i].trim_start_matches("> "))
        .unwrap_or_default();
    let part = &part[mark.map_or(part.len(), |mark| mark + 1)..];
    let yes =
        |r: &&str| choice(r).is_some_and(|(key, label)| key == '1' && label.starts_with("Yes"));
    let (body, keys) = part.split_at(part.iter().position(yes).unwrap_or(part.len()));
    let keys = keys.iter().map_while(|r| choice(r)).zip('1'..);
    let keys = keys.take_while(|((key, _), want)| key == want);
    Some(Box {
        question: false,
        helper: Some(id.unwrap_or_default().into()),
        title: title.into(),
        framed: mark.is_some(),
        body: body.iter().map(|r| r.to_string()).collect(),
        keys: keys.map(|((key, label), _)| (key, label.into())).collect(),
    })
}

/// A choice that lasts beyond the one call, for the conversation or for good.
fn lasting(label: &str) -> bool {
    [
        "always",
        "persist",
        "settings.json",
        "conversation",
        "session",
        "don't ask",
    ]
    .iter()
    .any(|word| label.contains(word))
}

impl Box {
    pub fn shown(&self) -> Value {
        json!([self.helper, self.title, self.body, self.keys, self.framed])
    }
    /// Whether the visible part agrees with a recorded call.
    pub fn fits(&self, name: &str, args: &Value) -> bool {
        if self.question {
            let labels = labels(args);
            let asked = list(&args["questions"]).next();
            let asked = asked
                .and_then(|q| q["question"].as_str())
                .unwrap_or_default();
            let title = self.title.split_once(": ").map_or("", |(_, text)| text);
            return name == "ask_question"
                && !asked.trim().is_empty()
                && !labels.is_empty()
                && self
                    .keys
                    .last()
                    .is_some_and(|(_, label)| label == "Write-in...")
                && squash(&(title.to_owned() + &self.body.concat())) == squash(asked)
                && self.keys.len() == labels.len() + 1
                && self
                    .keys
                    .iter()
                    .zip(&labels)
                    .all(|((_, shown), l)| squash(shown) == squash(l));
        }
        let title = self.title.as_str();
        if self.body.is_empty() {
            return false;
        }
        if name == "run_command" {
            if !self.framed
                || !matches!(
                    (self.helper.is_some(), title),
                    (false, "Run this command?") | (true, "Bash")
                )
            {
                return false;
            }
            let Some(raw) = args["CommandLine"].as_str() else {
                return false;
            };
            if mimics(raw) {
                return false;
            }
            // Only a terminal fold can identify a unique prefix. The card
            // must still carry the full native command.
            let mut rows = self.body.as_slice();
            let folded = rows.last().is_some_and(|r| {
                r.strip_prefix("… (")
                    .or_else(|| r.strip_prefix("⋯ ("))
                    .and_then(|s| {
                        s.strip_suffix(" lines hidden)")
                            .or_else(|| s.strip_suffix(" line hidden)"))
                    })
                    .and_then(|s| s.parse::<u32>().ok())
                    .is_some_and(|n| n > 0)
            });
            if folded {
                rows = &rows[..rows.len() - 1];
            }
            let shown = squash(&rows.concat());
            let command = squash(raw);
            return !shown.is_empty()
                && if folded {
                    command.len() > shown.len() && command.starts_with(&shown)
                } else {
                    shown == command
                };
        }
        if name == "call_mcp_tool" && title == "Allow calling this tool?" {
            let (Some(server), Some(tool)) =
                (args["ServerName"].as_str(), args["ToolName"].as_str())
            else {
                return false;
            };
            let subject = self.body[0].strip_prefix("Tool: ").unwrap_or(&self.body[0]);
            let valid =
                |s: &str| !s.is_empty() && !s.contains('/') && !s.contains(char::is_whitespace);
            let payload = &args["ToolArgs"];
            return valid(server)
                && valid(tool)
                && subject == format!("{server}/{tool}")
                && (payload.is_object()
                    || payload
                        .as_str()
                        .and_then(|s| serde_json::from_str::<Value>(s).ok())
                        .is_some_and(|v| v.is_object()));
        }
        let Some(path) = args["Path"].as_str() else {
            return false;
        };
        let first = self.body[0].as_str();
        let op = ["Edit:", "Read:", "Write:"]
            .into_iter()
            .find(|p| first.starts_with(p));
        let edit = args["Target"].is_string() && args["Replacement"].is_string();
        let write = args["Content"].is_string();
        let fits = match (name, title, op) {
            ("read_file", "Allow access to this file?" | "Read", Some("Read:") | None) => true,
            ("write_file", "Allow creation of this file?" | "Write", Some("Write:") | None) => {
                write
            }
            ("write_file", "Accept this file edit?" | "Edit", Some("Edit:") | None) => write,
            ("edit_file", "Accept this file edit?" | "Edit", Some("Edit:") | None) => edit,
            ("write_file", "Allow access to this file?", Some("Write:")) => write,
            ("edit_file", "Allow access to this file?", Some("Edit:")) => edit,
            _ => false,
        };
        let rows = self.body.iter().enumerate().map(|(i, r)| {
            let line = if i == 0 {
                &r[op.map_or(0, str::len)..]
            } else {
                r
            };
            &line[..line.find("  +").or(line.find("  -")).unwrap_or(line.len())]
        });
        fits && heads(rows, path)
    }
    pub fn key(&self, label: &str) -> Option<char> {
        self.keys
            .iter()
            .find(|(_, l)| l == label)
            .map(|(key, _)| *key)
    }
    fn once(&self, word: &str) -> Option<char> {
        let mut fits = self.keys.iter().filter(|(_, label)| {
            let label = label.to_lowercase();
            let first = label.split(|c: char| !c.is_alphabetic()).next();
            first == Some(word) && !lasting(&label)
        });
        let key = fits.next()?.0;
        fits.next().is_none().then_some(key)
    }
    pub fn approve(&self) -> Option<char> {
        self.once("yes")
    }
    pub fn deny(&self) -> Option<char> {
        self.once("no")
    }
    pub fn write_in(&self) -> Option<char> {
        self.keys
            .iter()
            .find(|(_, l)| l.starts_with("Write-in"))
            .map(|(key, _)| *key)
    }
}

/// What a call will do, in full, for the reader and the approval policy.
pub(super) fn command(name: &str, args: &Value) -> String {
    if name == "run_command" {
        return args["CommandLine"].as_str().unwrap_or_default().into();
    }
    let asked: Vec<&str> = list(&args["questions"])
        .filter_map(|q| q["question"].as_str())
        .collect();
    if name == "ask_question" && !asked.is_empty() {
        return asked.join("\n");
    }
    format!("{name} {args:#}")
}

/// The choices of a single question. Several, or one with more than one
/// choice, need a dialog that this adapter does not drive.
pub(super) fn labels(args: &Value) -> Vec<String> {
    match args["questions"].as_array().map(Vec::as_slice) {
        Some([one]) if one["is_multi_select"] != true => list(&one["options"])
            .filter_map(Value::as_str)
            .map(String::from)
            .collect(),
        _ => vec![],
    }
}

/// Text in the composer. `None` while the engine works or a box has its place.
pub(super) fn composer(screen: &str) -> Option<String> {
    if visiting(screen) {
        return None;
    }
    let rows: Vec<&str> = screen.lines().map(str::trim).collect();
    let status = rows.iter().rposition(|r| !r.is_empty())?;
    if rows[status].starts_with("esc to") {
        return None;
    }
    let mut bottom = rows
        .iter()
        .rposition(|r| rule(r))
        .filter(|b| status - b <= 3)?;
    // Below it can be a list of the helpers at work.
    let list = rows[..bottom].iter().rposition(|r| rule(r))?;
    if rows[list + 1..bottom]
        .iter()
        .any(|r| r.starts_with("● Agent("))
    {
        bottom = list;
    }
    let top = rows[..bottom].iter().rposition(|r| rule(r))?;
    let text = rows[top + 1..bottom].join("\n");
    let text = text.strip_prefix('>')?.trim();
    // An empty composer names the current mode, and only it has this hint.
    let empty = rows[status].starts_with("? for shortcuts");
    Some(if empty { "" } else { text }.into())
}

/// Whether the screen ends in the bottom quota modal captured from AGY CLI
/// 1.6.4. The screen is only diagnostic evidence: screen text can also be
/// quoted model/tool output, so this never classifies a quota or names a model.
fn quota_modal(screen: &str) -> bool {
    if composer(screen).is_some() {
        return false;
    }
    let lines = rows(screen);
    let Some(foot) = lines.iter().rposition(|row| row.contains("esc Close")) else {
        return false;
    };
    let keyboard = if lines[foot].contains("Keyboard:") {
        lines[foot].to_owned()
    } else if foot > 0 && lines[foot - 1].contains("Keyboard:") {
        format!("{} {}", lines[foot - 1], lines[foot])
    } else {
        return false;
    };
    let flat = squash(&keyboard);
    if !flat.contains("Navigate") || !flat.contains("enterSelect") || !flat.contains("escClose") {
        return false;
    }
    // Only AGY's status line (possibly wrapped) and at most one rule may follow.
    let trailing = &lines[foot + 1..];
    if trailing.iter().filter(|row| rule(row)).count() > 1 {
        return false;
    }
    let status: Vec<&str> = trailing.iter().copied().filter(|row| !rule(row)).collect();
    let chrome = |text: &str| {
        text.chars()
            .all(|c| c.is_ascii_alphanumeric() || matches!(c, ' ' | '·' | '.' | '-'))
    };
    if let Some((first, rest)) = status.split_first() {
        if !chrome(first) || !first.contains('·') {
            return false;
        }
        match rest {
            [] => {}
            [second]
                if first.ends_with('·')
                    && second.chars().count() <= 20
                    && second.chars().all(|c| c.is_ascii_alphabetic()) => {}
            _ => return false,
        }
    }
    // The captured title and at least two options sit above the footer.
    let modal = &lines[foot.saturating_sub(36)..foot];
    let title = modal.windows(2).any(|pair| {
        let first = squash(pair[0]).to_ascii_lowercase();
        let second = squash(pair[1]).to_ascii_lowercase();
        first.starts_with("antigravitycliquotalimitreached")
            || (first == "antigravitycli" && second.starts_with("quotalimitreached"))
    });
    if !title {
        return false;
    }
    modal
        .iter()
        .filter(|row| {
            let label = row.trim_start_matches(['>', '❯', '›', '▶']).trim();
            matches!(
                label,
                "Add AI credits" | "Switch model" | "Manage billing" | "Not now"
            )
        })
        .count()
        >= 2
}

/// A page that keeps the CLI from working until a person deals with it.
pub(super) fn blocked(screen: &str, bound: bool) -> Option<&'static str> {
    let has = |text| screen.contains(text);
    if bound {
        // A bound turn can show the captured quota modal, but screen text is
        // also ordinary model/tool output. Report only the bottom-anchored
        // layout as an unconfirmed diagnostic: never quota usage or a model hint.
        return quota_modal(screen).then_some(
            "screen_notice: Antigravity showed a quota-limit notice on screen; not confirmed by an engine error, so no account or routing change was made",
        );
    }
    if has("Select login method:") {
        Some("Antigravity is not signed in")
    } else if has("Do you trust the contents of this project?") {
        Some("Antigravity does not trust the working directory")
    } else if has("enter Confirm") && has("[Next]") {
        Some("Antigravity needs its first-run setup")
    } else {
        None
    }
}

/// Why the engine stopped without an answer, as it told the user.
pub(super) fn reason(screen: &str) -> String {
    let rows: Vec<&str> = screen.lines().map(str::trim).collect();
    // Older messages may still be visible above the last prompt.
    let end = rows.iter().rposition(|r| rule(r)).unwrap_or(rows.len());
    let end = rows[..end].iter().rposition(|r| rule(r)).unwrap_or(end);
    let from = rows[..end]
        .iter()
        .rposition(|r| r.starts_with("> "))
        .unwrap_or(0);
    let rows = &rows[from..end];
    if let Some(at) = rows.iter().position(|r| r.starts_with('⚠')) {
        let text = rows[at..]
            .iter()
            .take_while(|r| !r.is_empty() && !r.starts_with("Error ID"));
        let text = text.copied().collect::<Vec<_>>().join(" ");
        return format!(
            "screen_notice: {} (from screen text only; not confirmed by an engine error)",
            text.trim_start_matches(['⚠', ' '])
        );
    }
    if rows.iter().any(|r| r.contains("Interrupted ·")) {
        return "interrupted".into();
    }
    "Antigravity stopped without an answer".into()
}
