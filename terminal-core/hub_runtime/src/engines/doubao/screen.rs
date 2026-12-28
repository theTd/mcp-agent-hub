//! What Doubao CLI 2.37/2.38 (Ink) draws. Pure functions over one rendered
//! screen. Answers may quote cards, errors and prompts, so every reader works
//! on the live region below the newest `◆`/`▍` block.
use crate::contract::digest;

pub const PLACEHOLDER: &str = "Ask Doubao to do anything";
const SUBMITTING: &str = "submitting, waiting for confirmation";
const SPINNERS: &str = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏✦✧⋄◈";
const TOOLS: [&str; 20] = [
    "bash",
    "terminal",
    "powershell",
    "shell",
    "cmd",
    "read",
    "write",
    "edit",
    "glob",
    "grep",
    "webfetch",
    "websearch",
    "web_fetch",
    "web_search",
    "delete",
    "move",
    "copy",
    "task",
    "agent",
    "patch",
];
const VERBS: [&str; 10] = [
    "正在执行代码",
    "正在执行命令",
    "执行终端命令",
    "执行代码",
    "执行命令",
    "运行命令",
    "running command",
    "running code",
    "executing command",
    "executing code",
];
const LABELS: [&str; 24] = [
    "allow once",
    "allow similar",
    "allow folder access once",
    "allow listed folders once",
    "always allow",
    "allow always",
    "allow all",
    "reject",
    "deny",
    "skip",
    "cancel",
    "允许一次",
    "仅允许一次",
    "允许类似",
    "本会话允许",
    "允许所有",
    "全部允许",
    "始终允许",
    "总是允许",
    "拒绝",
    "取消",
    "跳过",
    "不允许",
    "禁止",
];

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Act {
    Once,
    Session,
    /// An account-wide allow. Never selected by the Hub.
    Persist,
    Deny,
    /// Rejects and also ends the turn.
    Stop,
}

/// Negations win: `不允许` contains `允许`. An unknown label is a refusal.
pub fn act(label: &str) -> Act {
    let low = plain(label).to_lowercase();
    let has = |words: &[&str]| words.iter().any(|w| low.contains(w));
    let starts = |words: &[&str]| words.iter().any(|w| low.starts_with(w));
    if starts(&["reject and stop", "deny and stop"]) || has(&["拒绝并停止", "拒绝并终止"])
    {
        Act::Stop
    } else if starts(&["reject", "deny", "cancel", "skip", "no"])
        || has(&[
            "不允许",
            "禁止",
            "不同意",
            "不批准",
            "不继续",
            "拒绝",
            "取消",
            "跳过",
        ])
    {
        Act::Deny
    } else if starts(&["always allow", "allow always", "allow all"])
        || has(&["始终允许", "总是允许", "允许所有", "全部允许"])
    {
        Act::Persist
    } else if starts(&["allow similar"]) || has(&["允许类似", "本会话允许"]) {
        Act::Session
    } else if starts(&[
        "allow once",
        "allow folder access once",
        "allow listed folders once",
    ]) || has(&["允许一次"])
    {
        Act::Once
    } else {
        Act::Deny
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord)]
pub enum Kind {
    /// A radio button or a check box.
    Choice,
    /// `Other:` or `Answer:`.
    Text,
    /// Enter runs it.
    Button,
}
/// A row that the cursor can stand on.
#[derive(Clone, Debug, PartialEq)]
pub struct Row {
    pub kind: Kind,
    pub label: String,
    pub checked: bool,
    /// What a text row holds by now.
    pub typed: String,
}

#[derive(Clone, Debug)]
pub struct Card {
    /// An `ask` form.
    pub question: bool,
    pub tool: String,
    /// Everything the card says about the action, or the raw command alone
    /// when nothing else stands there. The title and the rows of a question.
    pub command: String,
    /// False when the action is clipped or not shown at all, or when a form
    /// may hold more than one question.
    pub complete: bool,
    pub rows: Vec<Row>,
    /// Index into `rows` of the row with the cursor.
    pub selected: usize,
    /// What the footer says that Esc does: `stop`, `skip`, or nothing.
    pub esc: &'static str,
    /// Identity of the card without cursor, check marks and typed text.
    pub signature: String,
    /// The rows below the name of the tool, or the title of a question.
    pub shown: Vec<String>,
    /// The command in the running row above the card, as far as it is shown.
    pub waiting: String,
}
impl Card {
    /// The only row that does this.
    pub fn button(&self, does: Act) -> Option<usize> {
        self.only(|r| r.kind == Kind::Button && act(&r.label) == does)
    }
    pub fn only(&self, wanted: impl Fn(&Row) -> bool) -> Option<usize> {
        let mut all = (0..self.rows.len()).filter(|i| wanted(&self.rows[*i]));
        all.next().filter(|_| all.next().is_none())
    }
    /// Whether the rows of the card begin with this whole command.
    pub fn begins(&self, command: &str) -> bool {
        let shown: Vec<&str> = self.shown.iter().map(String::as_str).collect();
        agrees(command, &shown).is_some()
    }
}

pub struct Screen<'a> {
    rows: Vec<&'a str>,
    agents: bool,
    prose: Vec<bool>,
    live: Vec<usize>,
}

/// Text without any whitespace: Ink wraps and indents at arbitrary columns.
pub fn squash(s: &str) -> String {
    s.split_whitespace().collect()
}
fn cursor(row: &str) -> Option<&str> {
    let row = row.trim();
    row.strip_prefix('❯')
        .or_else(|| row.strip_prefix('›'))
        .map(str::trim)
}
fn rule(row: &str) -> bool {
    let row = row.trim();
    row.chars().count() >= 3 && row.chars().all(|c| "─━═".contains(c))
}
fn fence(row: &str) -> bool {
    let row = row.trim_start();
    row.starts_with("```") || row.starts_with("~~~")
}
fn mark(row: &str) -> Option<&str> {
    ["( )", "(●)", "(✓)", "()", "[ ]", "[✓]", "[x]", "[X]", "[]"]
        .iter()
        .find_map(|m| row.strip_prefix(m))
        .map(str::trim)
}
/// A label without its cursor, check mark and `[Enter]` badge.
fn plain(row: &str) -> &str {
    let row = cursor(row).unwrap_or(row.trim());
    let row = mark(row).unwrap_or(row);
    match row.rfind('[') {
        Some(at) if at > 0 && row.ends_with(']') && row[at..].chars().count() <= 18 => {
            row[..at].trim_end()
        }
        _ => row,
    }
}
fn label(row: &str) -> bool {
    let row = cursor(row).unwrap_or(row.trim());
    let low = plain(row).to_lowercase();
    mark(row).is_none() && LABELS.iter().any(|l| low.starts_with(l))
}
fn action(row: &str) -> bool {
    let low = plain(row).to_lowercase();
    matches!(
        low.as_str(),
        "submit" | "answer" | "提交" | "回答" | "跳过" | "取消" | "拒绝"
    ) || matches!(
        low.as_str(),
        "skip" | "cancel" | "reject" | "deny" | "reject and stop" | "deny and stop"
    )
}
fn field(row: &str) -> bool {
    let row = cursor(row).unwrap_or(row.trim());
    let row = mark(row).unwrap_or(row).to_lowercase();
    row.starts_with("other:") || row.starts_with("answer:")
}
#[derive(PartialEq)]
enum Footer {
    Confirm,
    Question,
}
fn footer(text: &str) -> Option<Footer> {
    let low = text.to_lowercase();
    if low.contains("number to select") || !low.contains("esc") {
        return None;
    }
    let submit = low.contains("ctrl+s submit");
    if !submit
        && (low.contains("↑↓") || low.contains("navigate"))
        && (low.contains("enter / shortcut confirm") || low.contains("enter confirm"))
    {
        return Some(Footer::Confirm);
    }
    (submit
        && ["space/enter select", "type to answer", "↑↓ move"]
            .iter()
            .any(|s| low.contains(s)))
    .then_some(Footer::Question)
}
/// Rows a live card, composer or footer owns. Never status chrome.
fn owned(row: &str) -> bool {
    rule(row)
        || cursor(row).is_some()
        || mark(row.trim()).is_some()
        || label(row)
        || action(row)
        || row.contains(PLACEHOLDER)
        || footer(row).is_some()
        || row.to_lowercase().contains(SUBMITTING)
}
/// Chrome that ends a `◆` or `▍` block.
fn boundary(row: &str) -> bool {
    let row = row.trim();
    row.is_empty()
        || row.starts_with(['◆', '▍', '◇', '❯', '›', '>'])
        || row.starts_with(|c| SPINNERS.contains(c))
        || loading(row)
        || owned(row)
        || field(row)
        || row.contains("↑↓") && row.contains("Esc")
}
fn loading(row: &str) -> bool {
    row.trim_start().starts_with("Loading") && row.contains("sending is paused")
}
fn agents_head(row: &str) -> bool {
    let row = row.trim();
    let count = row.trim_start_matches(|c: char| c.is_ascii_digit());
    count.len() < row.len() && count.trim_start().starts_with("active agent")
        || row.starts_with("Loading agents")
        || row.starts_with("load_failed:") && row.contains("Agent")
}
fn queued(row: &str) -> bool {
    let row = row.trim();
    let row = row
        .strip_prefix("Queue paused")
        .map_or(row, |r| r.trim_start_matches([' ', '·']));
    let rest = row.trim_start_matches(|c: char| c.is_ascii_digit());
    rest.len() < row.len()
        && rest.trim_start().strip_prefix("queued").is_some_and(|r| {
            let r = r.trim_start();
            r.is_empty() || r.starts_with(['·', '…'])
        })
}
fn clipped(row: &str) -> bool {
    row.trim_end().ends_with(['…']) || row.trim_end().ends_with("...")
}
fn status(row: &str) -> Option<&str> {
    let (head, tail) = row.trim_end().rsplit_once(['·', '•'])?;
    matches!(
        tail.trim().to_lowercase().as_str(),
        "running"
            | "done"
            | "failed"
            | "handled"
            | "cancelled"
            | "canceled"
            | "skipped"
            | "error"
            | "completed"
    )
    .then(|| head.trim_end())
}
fn running(row: &str) -> Option<&str> {
    status(row).filter(|_| row.trim_end().ends_with("Running"))
}

impl<'a> Screen<'a> {
    pub fn new(text: &'a str) -> Self {
        let mut rows: Vec<&str> = text.lines().map(str::trim_end).collect();
        // The agent block below the composer may itself use `◆` glyphs.
        let agents = {
            let used: Vec<usize> = (0..rows.len()).filter(|i| !rows[*i].is_empty()).collect();
            let tail = &used[used.len().saturating_sub(4)..];
            tail.iter()
                .position(|i| agents_head(rows[*i]))
                .map(|at| &tail[at..])
                .filter(|b| b.windows(2).all(|w| w[1] == w[0] + 1))
                .filter(|b| b[1..].iter().all(|i| !owned(rows[*i])))
                .map(|b| b[0])
                .filter(|head| rows[..*head].iter().filter(|r| fence(r)).count() % 2 == 0)
        };
        if let Some(head) = agents {
            rows.truncate(head);
        }
        let agents = agents.is_some_and(|head| {
            let row = text.lines().nth(head).unwrap_or_default().trim();
            !row.starts_with("load_failed:") && !row.starts_with("0 ")
        });
        let mut prose = vec![false; rows.len()];
        let mut i = 0;
        while i < rows.len() {
            let start = rows[i].trim_start().starts_with(['◆', '▍']);
            if !start {
                i += 1;
                continue;
            }
            prose[i] = true;
            i += 1;
            let mut fenced = false;
            while i < rows.len() {
                if fence(rows[i]) {
                    fenced = !fenced;
                } else if !fenced && rows[i].is_empty() {
                    // One blank line may sit inside a paragraph.
                    let next = rows[i..].iter().find(|r| !r.is_empty());
                    if next.is_none_or(|r| boundary(r)) {
                        break;
                    }
                } else if !fenced && boundary(rows[i]) {
                    break;
                }
                prose[i] = true;
                i += 1;
            }
        }
        let first = prose.iter().rposition(|p| *p).map_or(0, |i| i + 1);
        let mut live: Vec<usize> = (first..rows.len())
            .filter(|i| !rows[*i].is_empty())
            .collect();
        while live.last().is_some_and(|i| rows[*i].trim() == "(null)") {
            live.pop();
        }
        if live.last().is_some_and(|i| queued(rows[*i])) {
            live.pop();
        }
        while live.last().is_some_and(|i| rows[*i].trim() == "(null)") {
            live.pop();
        }
        Self {
            rows,
            agents,
            prose,
            live,
        }
    }

    fn footer(&self) -> Option<(usize, Footer)> {
        let last = *self.live.last()?;
        let mut text = String::new();
        // Ink wraps the footer over up to three rows.
        for start in (last.saturating_sub(2)..=last).rev() {
            let row = self.rows[start];
            if row.is_empty() || !self.live.contains(&start) {
                return None;
            }
            if start < last && owned(row) && footer(row).is_none() {
                return None;
            }
            text = format!("{} {text}", row.trim());
            if let Some(kind) = footer(&text) {
                return Some((start, kind));
            }
        }
        None
    }

    /// The command of the tool row that is waiting right above the card, and
    /// whether that row is shown up to its own ` · Running` end.
    fn waiting(&self, top: usize) -> (String, bool) {
        for at in (0..top).rev().filter(|i| !self.prose[*i]) {
            let Some(body) = self.rows[at].trim_start().strip_prefix('◇') else {
                continue;
            };
            let body = body.trim();
            // A finished tool, or one without a command, is an earlier step.
            if body.ends_with(['?', '？']) {
                continue;
            }
            let low = body.to_lowercase();
            let Some(verb) = VERBS.iter().find(|v| low.starts_with(**v)) else {
                if status(body).is_some() {
                    break;
                }
                continue;
            };
            let mut parts = Vec::new();
            let more = self.rows[at + 1..top]
                .iter()
                .map(|r| r.trim())
                .take_while(|r| !r.is_empty() && !r.starts_with(['◇', '◆', '▍']) && !rule(r));
            for row in std::iter::once(body[verb.len()..].trim()).chain(more) {
                if let Some(end) = running(row) {
                    parts.push(end);
                    let text = parts.join("\n");
                    let whole = !clipped(end) && !squash(&text).is_empty();
                    return (text, whole);
                }
                if status(row).is_some() {
                    return Default::default();
                }
                parts.push(row);
            }
            return (parts.join("\n"), false);
        }
        Default::default()
    }

    pub fn card(&self) -> Option<Card> {
        let (end, kind) = self.footer()?;
        let foot = squash(&self.rows[end..].join(" ").to_lowercase());
        let esc = ["skip", "stop"]
            .into_iter()
            .find(|does| foot.contains(&format!("esc{does}")))
            .unwrap_or_default();
        if self.live.iter().any(|i| {
            let row = self.rows[*i].trim();
            row.starts_with("Permissions") && row.contains('·')
        }) {
            return None;
        }
        let top = self
            .live
            .iter()
            .rev()
            .copied()
            .find(|i| *i < end && rule(self.rows[*i]));
        if kind == Footer::Question {
            let tool = |i: &&usize| **i < end && self.rows[**i].trim().starts_with('◇');
            let above = top.or(self.live.iter().rfind(tool).copied());
            return self.question(above.map_or(self.live[0], |i| i + 1), end, esc);
        }
        let top = top?;
        let mut body: Vec<&str> = self.rows[top + 1..end].to_vec();
        while body.last().is_some_and(|r| r.is_empty()) {
            body.pop();
        }
        let split = body.iter().rposition(|r| !label(r)).map_or(0, |i| i + 1);
        let options = body.split_off(split);
        let selected = options.iter().position(|r| cursor(r).is_some())?;
        let options = options.iter().map(|r| Row {
            kind: Kind::Button,
            label: plain(r).to_owned(),
            checked: false,
            typed: String::new(),
        });
        let options: Vec<Row> = options.collect();
        let labels: Vec<&str> = options.iter().map(|r| r.label.as_str()).collect();
        let rows: Vec<&str> = body
            .iter()
            .map(|r| r.trim())
            .filter(|r| !r.is_empty())
            .collect();
        let badge = rows
            .iter()
            .position(|r| TOOLS.contains(&r.to_lowercase().as_str()));
        let (waiting, whole) = self.waiting(top);
        let shown = badge.map_or(&[][..], |i| &rows[i + 1..]);
        let folders = badge.is_none()
            && rows.len() > 1
            && {
                let title = rows[0].to_lowercase();
                ["director", "folder", "目录", "文件夹"]
                    .iter()
                    .any(|w| title.contains(w))
            }
            && rows[1..]
                .iter()
                .all(|r| r.get(1..3) == Some(":\\") || r.starts_with(['/', '\\', '~']));
        let running = !waiting.is_empty();
        let same = agrees(&waiting, shown);
        let (command, complete) = if folders {
            (rows.join("\n"), !rows.iter().any(|r| clipped(r)))
        } else if whole && (shown.is_empty() || same == Some(shown.len())) {
            (waiting.clone(), true)
        } else if !shown.is_empty() {
            // Where the command ends and the remarks begin is not marked, so
            // the reader gets all of it.
            let same = !running || same.is_some();
            let whole = !shown.iter().any(|r| clipped(r));
            (shown.join("\n"), same && whole)
        } else if running {
            (waiting.clone(), false)
        } else {
            (rows.join("\n"), false)
        };
        Some(Card {
            question: false,
            tool: match badge {
                Some(i) => rows[i].to_owned(),
                None if folders => "folder_access".into(),
                None if running => "shell".into(),
                None => "unknown".into(),
            },
            signature: digest(&("confirm", &rows, &command, &labels)),
            command,
            complete,
            selected,
            esc,
            shown: shown.iter().map(|r| (*r).to_owned()).collect(),
            waiting,
            rows: options,
        })
    }

    /// The renderer puts all questions of a form into one list. Only a list
    /// that can hold no more than one is `complete`.
    fn question(&self, first: usize, end: usize, esc: &'static str) -> Option<Card> {
        let (mut title, mut rows) = (Vec::new(), Vec::<Row>::new());
        let (mut selected, mut clear) = (None, true);
        for raw in self.rows[first..end].iter().filter(|r| !r.is_empty()) {
            let row = cursor(raw).unwrap_or(raw.trim());
            let body = mark(row).unwrap_or(row);
            let kind = if field(row) {
                Kind::Text
            } else if mark(row).is_some() {
                Kind::Choice
            } else if action(row) {
                Kind::Button
            } else {
                match rows.last_mut() {
                    // A long answer wraps.
                    Some(last) if last.kind == Kind::Text && !row.starts_with('(') => {
                        last.typed += row;
                    }
                    last => {
                        clear &= last.is_none();
                        title.push(row.to_owned());
                    }
                }
                continue;
            };
            if cursor(raw).is_some() {
                selected = Some(rows.len());
            }
            let (label, typed) = match body.split_once(':') {
                Some((name, typed)) if kind == Kind::Text => (name, typed.trim()),
                _ => (plain(body), ""),
            };
            // An empty row shows a hint in brackets.
            let hint = typed.starts_with('[') && typed.ends_with(']');
            rows.push(Row {
                kind,
                label: label.to_owned(),
                checked: mark(row).is_some() && !row[1..].trim_start().starts_with([')', ']']),
                typed: if hint { "" } else { typed }.to_owned(),
            });
        }
        let count = |kind: Kind| rows.iter().filter(|r| r.kind == kind).count();
        let form = match (count(Kind::Choice), count(Kind::Text)) {
            (0, 1) => true,
            (0, _) => false,
            (_, 0) => true,
            (_, n) => n == 1 && rows.iter().any(|r| r.label.eq_ignore_ascii_case("other")),
        };
        let twice = |(i, r): (usize, &Row)| rows[..i].iter().any(|o| o.label == r.label);
        let complete = clear
            && form
            && !title.is_empty()
            && rows.is_sorted_by_key(|r| r.kind)
            && !rows.iter().enumerate().any(twice);
        let labels = rows.iter().map(|r| &r.label);
        let command: Vec<String> = title.iter().chain(labels).cloned().collect();
        (!command.is_empty()).then(|| Card {
            question: true,
            tool: "ask".into(),
            signature: digest(&("question", &command)),
            command: command.join("\n"),
            complete: complete && selected.is_some(),
            selected: selected.unwrap_or_default(),
            esc,
            shown: title,
            waiting: String::new(),
            rows,
        })
    }

    /// A receipt needs one unambiguous tool row on non-prose column-0 chrome
    /// separated from any preceding `◆`/`▍` prose block. A prefix, a suffix,
    /// an inline/quoted row, or the newest of several identical commands cannot
    /// distinguish two calls.
    pub fn fate(&self, waiting: &str) -> Option<String> {
        self.fate_with_prose_count(waiting)
            .map(|(status, _)| status)
    }

    /// Like `fate`, also returning how many `◆` assistant prose blocks appear
    /// above the matched row so callers can reject a newly printed `◆ ...\n\n◇ ...`
    /// block forged after card submission.
    pub fn fate_with_prose_count(&self, waiting: &str) -> Option<(String, usize)> {
        if waiting.is_empty() {
            return None;
        }
        let want = waiting.replace('\n', " ");
        let mut found = None;
        for at in (0..self.rows.len()).rev().filter(|i| !self.prose[*i]) {
            // Real Doubao tool chrome sits at column 0 and never immediately below
            // a prose row without a blank separator.
            if at > 0 && self.prose[at - 1] {
                continue;
            }
            let Some(first) = self.rows[at].strip_prefix('◇') else {
                continue;
            };
            let first = first.trim();
            let low = first.to_lowercase();
            let Some(verb) = VERBS.iter().find(|v| low.starts_with(**v)) else {
                continue;
            };
            let more = self.rows[at + 1..].iter().map(|r| r.trim());
            let more = more.take_while(|r| !r.is_empty() && !boundary(r));
            let mut parts = Vec::new();
            for row in std::iter::once(first[verb.len()..].trim()).chain(more) {
                let Some(head) = status(row) else {
                    parts.push(row);
                    continue;
                };
                parts.push(head);
                if parts.join(" ") == want {
                    if found.is_some() {
                        return None;
                    }
                    let outcome = row.rsplit(['·', '•']).next()?.trim().to_lowercase();
                    let above = self.rows[..at]
                        .iter()
                        .enumerate()
                        .filter(|(i, r)| self.prose[*i] && r.trim_start().starts_with('◆'))
                        .count();
                    found = Some((outcome, above));
                }
                break;
            }
        }
        found
    }

    /// The card's footer while the CLI closes it. Still the same open card.
    pub fn submitting(&self) -> bool {
        self.live
            .iter()
            .any(|i| self.rows[*i].to_lowercase().contains(SUBMITTING))
    }

    /// The composer is back in the place of a card, and empty.
    pub fn free(&self) -> bool {
        let first = |text: String| text.lines().next().map(|r| r.trim().to_owned());
        self.footer().is_none()
            && !self.submitting()
            && self.composer().and_then(first).is_some_and(|text| {
                // The placeholder is sometimes overprinted with `(null)`.
                let rest = text.strip_prefix("(null)").unwrap_or(&text);
                text.is_empty()
                    || text.starts_with(PLACEHOLDER)
                    || rest.len() < text.len() && rest.len() >= 10 && PLACEHOLDER.ends_with(rest)
            })
    }

    /// The text in the composer, wrapped rows and status line included.
    pub fn composer(&self) -> Option<String> {
        let at = self
            .live
            .iter()
            .rposition(|i| cursor(self.rows[*i]).is_some())?;
        let first = cursor(self.rows[self.live[at]])?;
        let rest = self.live[at + 1..].iter().map(|i| self.rows[*i]);
        Some(
            std::iter::once(first)
                .chain(rest)
                .collect::<Vec<_>>()
                .join("\n"),
        )
    }

    pub fn idle(&self) -> bool {
        self.free() && !self.busy() && !self.live.iter().any(|i| loading(self.rows[*i]))
    }

    pub fn busy(&self) -> bool {
        let used: Vec<usize> = (0..self.rows.len())
            .filter(|i| !self.rows[*i].is_empty())
            .collect();
        used[used.len().saturating_sub(12)..].iter().any(|i| {
            let row = self.rows[*i].trim();
            let spins = row.starts_with(|c| SPINNERS.contains(c) || c == '◇');
            let text = row.trim_start_matches(|c| SPINNERS.contains(c) || c == '◇');
            !self.prose[*i]
                && (["Responding…", "Responding...", "esc to interrupt"]
                    .iter()
                    .any(|w| row.contains(w))
                    || text.trim_start().starts_with("Running a command")
                    || spins && text.trim_start().starts_with("Processing"))
        })
    }

    /// Sub-agents still work although the composer is ready again.
    pub fn agents(&self) -> bool {
        self.agents
    }

    /// The CLI's own failure row, as `(code, row)`. `auth_unavailable` means
    /// that the shared service is gone; a missing login is `login_required`.
    /// Above a newer prompt or answer it is history.
    pub fn failure(&self) -> Option<(&'static str, &'a str)> {
        // An echoed prompt or an answer may contain these very words.
        let mut quoted = false;
        let newest = self.prose.iter().rposition(|p| *p).unwrap_or(0);
        for (i, row) in self.rows.iter().enumerate().skip(newest) {
            let row = row.trim();
            if row.is_empty() || rule(row) || row.starts_with('◇') {
                quoted = false;
                continue;
            }
            quoted |= self.prose[i];
            if quoted {
                continue;
            }
            let flat = squash(row);
            // The CLI gives an expired login the code of a lost service, too.
            if flat.contains("登录授权已失效") || flat.contains("请运行`doubaologin`") {
                return Some(("login_required", row));
            }
            if flat.contains("运行时与共享服务断开连接") || row.contains("uth_unavailable:")
            {
                return Some(("auth_unavailable", row));
            }
            let text = cursor(row).unwrap_or(row);
            let text = text.strip_prefix("Error:").unwrap_or(text).trim_start();
            for code in [
                "login_required",
                "invalid_arguments",
                "auth_failed",
                "session_expired",
                "network_offline",
                "server_error",
                "permission_denied",
                "internal_error",
            ] {
                let tail = text.strip_prefix(code).map(str::trim_start);
                if tail.is_some_and(|t| t.len() > 1 && t.starts_with(':')) {
                    return Some((code, row));
                }
            }
            for (banner, code) in [
                ("Your session has expired", "session_expired"),
                ("SESSION_EXPIRED", "session_expired"),
                ("Too many requests", "too_many_requests"),
                ("交互模式需要 TTY 终端", "invalid_arguments"),
                ("无法启动豆包 CLI：", "cli_unavailable"),
            ] {
                if text.starts_with(banner) {
                    return Some((code, row));
                }
            }
        }
        None
    }

    /// The last thing on the screen.
    pub fn last(&self) -> Option<&'a str> {
        let mut rows = self.rows.iter().rev().map(|r| r.trim());
        rows.find(|r| !r.is_empty())
    }

    /// `stop_failed: …` rows: the cloud refused to stop the turn.
    pub fn stop_failures(&self) -> usize {
        let quoted = |i: usize| self.prose[i];
        (0..self.rows.len())
            .filter(|i| !quoted(*i) && self.rows[*i].contains("stop_failed:"))
            .count()
    }

    /// The newest `◆` block, only if it answers the prompt that starts with
    /// `probe` (squashed). Tool echoes and status rows are not part of it.
    pub fn reply(&self, probe: &str) -> Option<String> {
        let glyph = |c: char| {
            (0..self.rows.len())
                .rev()
                .find(|i| self.prose[*i] && self.rows[*i].trim_start().starts_with(c))
        };
        let (asked, said) = (glyph('▍')?, glyph('◆')?);
        let echo = squash(&self.rows[asked..said.max(asked)].join("")).replace('▍', "");
        if said < asked || probe.is_empty() || !echo.contains(probe) {
            return None;
        }
        let first = self.rows[said].trim_start().trim_start_matches('◆');
        let rest = self.rows[said + 1..]
            .iter()
            .zip(&self.prose[said + 1..])
            .take_while(|(_, prose)| **prose)
            .map(|(row, _)| *row);
        let text: Vec<&str> = std::iter::once(first)
            .chain(rest)
            .map(str::trim)
            .filter(|r| {
                !r.starts_with(|c| SPINNERS.contains(c))
                    && status(r).is_none()
                    && !["Processing", "Running tool", "Responding", "Worked for "]
                        .iter()
                        .any(|w| r.starts_with(w))
            })
            .collect();
        let text = text.join("\n").trim().to_owned();
        (!text.is_empty()).then_some(text)
    }
}

/// How many of the card's rows under its badge are this whole command.
fn agrees(command: &str, shown: &[&str]) -> Option<usize> {
    let command = squash(command);
    (1..=shown.len()).find(|n| squash(&shown[..*n].join("")) == command)
}

#[cfg(test)]
mod tests {
    use super::*;

    const FOOT: &str = "  ↑↓ navigate | Enter / shortcut confirm | Esc stop\n";
    const RULE: &str = "\n─────────────────────────────\n\n";

    fn wide() -> String {
        format!("◇ Processing\n◇ 正在执行代码 Remove-Item -Force E:\\work\\risky · Running\n◇ 是否允许删除 E:\\work\\risky？\n{RULE}  是否允许删除 E:\\work\\risky？\n❯ Allow once\n  Reject\n  Reject and stop\n\n\n{FOOT}")
    }
    fn module(command: &str) -> String {
        format!("◇ 请求执行命令\n{RULE}  Allow PowerShell to run a command?\n  Windows\n  PowerShell\n  {command}\n  Deletes the build folder.\n❯ Allow once\n  Reject\n  Reject and stop\n\n{FOOT}")
    }

    #[test]
    fn a_card_exposes_the_whole_command_or_is_incomplete() {
        let text = wide();
        let card = Screen::new(&text).card().unwrap();
        assert_eq!(card.command, "Remove-Item -Force E:\\work\\risky");
        assert!(card.complete && card.esc == "stop" && card.selected == 0);
        let rows = [Act::Once, Act::Deny, Act::Stop].map(|does| card.button(does));
        assert_eq!(rows, [Some(0), Some(1), Some(2)]);

        // Without proof of where the command ends the remarks stay visible.
        let text = module("Remove-Item -Recurse .\\build");
        let card = Screen::new(&text).card().unwrap();
        assert_eq!(card.tool, "PowerShell");
        assert_eq!(
            card.command,
            "Remove-Item -Recurse .\\build\nDeletes the build folder."
        );
        assert!(card.complete);

        let text = module("Remove-Item -Recurse .\\bui…");
        assert!(!Screen::new(&text).card().unwrap().complete);
        // Another command is running than the one the card shows.
        let text = format!("◇ 正在执行代码 dir · Running\n{}", module("del x"));
        assert!(!Screen::new(&text).card().unwrap().complete);
        // It shows less than the card. Nobody can tell a remark from the rest
        // of a command, so nothing of the card is left out.
        let text = format!("◇ 正在执行代码 dir · Running\n{}", module("dir\n  del x"));
        let card = Screen::new(&text).card().unwrap();
        assert_eq!(card.command, "dir\ndel x\nDeletes the build folder.");
        assert!(card.begins("dir") && !card.begins("del x"));
        // A finished tool never lends its command to the card below it.
        let text = wide().replace("· Running", "· Done");
        let card = Screen::new(&text).card().unwrap();
        assert!(!card.complete && !card.command.contains("Remove-Item"));
        // The row is cut before its own end marker.
        let text = wide().replace(" · Running", "");
        assert!(!Screen::new(&text).card().unwrap().complete);
    }

    #[test]
    fn folder_cards_differ_by_folder_and_opaque_cards_cannot_be_approved() {
        let folder = |path: &str| {
            format!("◇ 继续处理任务中 · Running\n{RULE}  Allow access to these directories?\n  {path}\n❯ Allow once\n  Reject\n\n{FOOT}")
        };
        let (a, b) = (folder("D:\\project\\a"), folder("D:\\project\\b"));
        let (a, b) = (
            Screen::new(&a).card().unwrap(),
            Screen::new(&b).card().unwrap(),
        );
        assert!(a.complete && a.command.ends_with("D:\\project\\a"));
        assert_ne!(a.signature, b.signature);
        let opaque = folder("Runs a script");
        assert!(!Screen::new(&opaque).card().unwrap().complete);
    }

    #[test]
    fn identity_ignores_the_cursor_and_chrome_below_the_card() {
        let text = wide();
        let want = Screen::new(&text).card().unwrap();
        let moved = text
            .replace("❯ Allow once\n  Reject\n", "  Allow once\n❯ Reject\n")
            .replace(
                FOOT,
                "  ↑↓ navigate | Enter /\n  shortcut confirm | Esc stop\n  1 queued · 稍后再跑…\n\n  2 active agents · Ctrl+T view agents\n  ◆ fix · running\n",
            );
        let card = Screen::new(&moved).card().unwrap();
        assert_eq!(card.signature, want.signature);
        assert_eq!((card.selected, card.button(Act::Deny)), (1, Some(1)));
    }

    #[test]
    fn quotes_menus_and_half_frames_are_not_cards() {
        let composer = "\n❯  Ask Doubao to do anything\nAuto · high · E:\\work\n";
        let quoted = format!("◆ 卡片如下\n```\n{}```\n{composer}", wide());
        let scrolled = format!("{}{composer}", wide().replace("◇ Processing\n", ""));
        let menu = "  Permissions · Next turn\n\n  1. Always ask\n❯ 2. Ask when risky (current)\n\n  ↑↓ navigate | Enter confirm | Esc back | number to select\n";
        let half = wide().replace(FOOT, "");
        for text in [&quoted, &scrolled, menu, &half] {
            assert!(Screen::new(text).card().is_none(), "{text}");
        }
        assert!(Screen::new(&quoted).idle() && Screen::new(&scrolled).idle());
    }

    #[test]
    fn a_form_with_one_question_can_be_answered() {
        let foot = "\n  Ctrl+S submit | Space/Enter select | ↑↓\n  move | Esc skip\n";
        let text = format!("  (required) Which environment?\n❯ ( ) staging · test\n  (●) production\n  ( ) Other:  typed\n  and wrapped\n  Submit\n  Skip\n{foot}");
        let card = Screen::new(&text).card().unwrap();
        assert!(card.question && card.esc == "skip" && card.complete && card.selected == 0);
        assert!(card.command.contains("production") && !card.command.contains("typed"));
        let rows: Vec<_> = card.rows.iter().map(|r| (r.kind, r.checked)).collect();
        let (choice, button) = (Kind::Choice, (Kind::Button, false));
        let want = [(choice, false), (choice, true), (Kind::Text, false)];
        assert_eq!(rows, [&want[..], &[button, button]].concat());
        assert_eq!(squash(&card.rows[2].typed), "typedandwrapped");
        let other = text.replace("(●)", "( )").replace("typed", "[hint...]");
        let other = other.replace("  and wrapped\n", "");
        let other = Screen::new(&other).card().unwrap();
        assert_eq!(other.signature, card.signature);
        assert_eq!(other.rows[2].typed, "");

        // One list may hold several questions. Nobody may answer half of them.
        let two = "  ( ) x\n  (required) Second?\n  ( ) y\n";
        for rows in [
            two,
            "  ( ) x\n  Second one\n  ( ) y\n",
            "  Other:\n  ( ) y\n",
            "  Answer:\n  (required) Second?\n  Answer:\n",
            "  ( ) x\n  Answer:\n",
            "  ( ) x\n  ( ) x\n",
        ] {
            let text = format!("  (required) First?\n❯ ( ) a\n{rows}  Submit\n  Skip\n{foot}");
            assert!(!Screen::new(&text).card().unwrap().complete, "{rows}");
        }
    }

    #[test]
    fn the_row_of_a_tool_tells_what_became_of_it() {
        let screen = |rows: &str| format!("◇ 正在执行代码 dir · Done\n{rows}\n❯\n");
        let fate = |rows: &str, of: &str| Screen::new(&screen(rows)).fate(of);
        let cut = "◇ 正在执行代码 rm\n  W:\\a · Cancelled";
        assert_eq!(fate(cut, "rm W:\\a").unwrap(), "cancelled");
        assert_eq!(fate(cut, "rm W:…"), None);
        assert_eq!(fate("◇ 正在执行代码 dir · Running", "dir"), None);
        assert_eq!(fate(cut, "dir").unwrap(), "done");
        // Another command, or an answer that quotes the row.
        for other in ["◇ 正在执行代码 cd x; rm y · Done", "◆ see\n◆ ◇ rm y · Done"]
        {
            assert_eq!(fate(other, "rm y"), None, "{other}");
        }
        assert_eq!(fate(cut, ""), None);
    }

    #[test]
    fn negations_and_unknown_labels_never_approve() {
        for (label, want) in [
            ("不允许", Act::Deny),
            ("禁止删除", Act::Deny),
            ("允许一次 [Enter]", Act::Once),
            ("Always allow", Act::Persist),
            ("Allow similar commands", Act::Session),
            ("拒绝并停止", Act::Stop),
            ("Proceed", Act::Deny),
        ] {
            assert_eq!(act(label), want, "{label}");
        }
    }

    #[test]
    fn readiness_and_activity() {
        let idle = "DOUBAO CLI\n◆ done\n\n❯  Ask Doubao to do anything\nAuto · high · E:\\work";
        assert!(Screen::new(idle).idle());
        for (from, to) in [
            ("◆ done\n", "✦ Responding… (8s • esc to interrupt)\n"),
            (
                "❯  Ask Doubao to do anything",
                "Loading… sending is paused\n❯",
            ),
            ("❯  Ask Doubao to do anything", "❯ my draft"),
        ] {
            assert!(!Screen::new(&idle.replace(from, to)).idle(), "{to}");
        }
        assert!(Screen::new(&idle.replace("Ask Doubao to", "(null)oubao to")).idle());
        // An answer that quotes the busy row does not hold the turn open.
        assert!(Screen::new(&idle.replace("done", "press esc to interrupt")).idle());
    }

    #[test]
    fn failures_are_rows_of_the_cli_not_of_the_conversation() {
        let row = "❯ auth_unavailable: 运行时与共享服务断开连接，任务已停止。请重试";
        let real = format!("◆ working\n────────\n{row}\n────────\n");
        assert_eq!(Screen::new(&real).failure().unwrap().0, "auth_unavailable");
        for login in [
            "auth_unavailable: 登录授权已失效，后台任务已停止",
            "当前未登录，请运行 `doubao login` 登录",
        ] {
            assert_eq!(
                Screen::new(login).failure(),
                Some(("login_required", login))
            );
            assert_eq!(Screen::new(&format!("◆ 日志：\n  {login}")).failure(), None);
        }
        let clipped = "Auto · high uth_unavailable: 运行时";
        assert!(Screen::new(clipped).failure().is_some());
        assert_eq!(
            Screen::new("Error: session_expired: login").failure(),
            Some(("session_expired", "Error: session_expired: login"))
        );
        for quote in [
            format!("◆ the log says\n  {row}\n"),
            format!("▍ explain\n  {row}\n"),
            "◆ internal_error: means a bug".into(),
            "network_offline is a code".into(),
        ] {
            assert_eq!(Screen::new(&quote).failure(), None, "{quote}");
        }
    }

    #[test]
    fn trailing_null_rows_do_not_hide_a_live_card() {
        let foot = "\n  Ctrl+S submit | Space/Enter select | ↑↓ move | Esc skip\n";
        let q = format!(
            "  (required) Which environment?\n❯ ( ) staging · test\n  ( ) production · prod\n  Submit\n  Skip\n{foot}\n\n(null)\n(null)\n"
        );
        let card = Screen::new(&q).card().expect("question card behind (null)");
        assert!(card.question && card.complete && card.selected == 0);
        let confirm = format!("{}\n\n(null)\n", wide());
        assert!(Screen::new(&confirm).card().is_some());
    }

    #[test]
    fn a_screen_reply_must_follow_our_own_prompt() {
        let text = "▍ [Hub] first task\n\n◆ 答案\n  第二行\n◇ 读取 · Done\n\n❯  Ask Doubao to do anything\n";
        let screen = Screen::new(text);
        assert_eq!(screen.reply("[Hub]first").unwrap(), "答案\n第二行");
        assert_eq!(screen.reply("other"), None);
        assert_eq!(
            Screen::new("◆ old\n▍ [Hub] first").reply("[Hub]first"),
            None
        );
    }
}
