//! Structured transcript feed for the console's default 「记录」 view.
//!
//! Engine adapters push bounded per-turn deltas through `Evidence` into the
//! `transcript_items` table (keyed by `(sid, instance, turn, item_key)` so
//! replays and Hub restarts are idempotent). `build_feed` merges those items
//! with Hub lifecycle/approval events into the engine-neutral entry list
//! rendered by `static/js/transcript-view.js`.

use super::clean;
use crate::contract::{digest, now_ms};
use crate::policy::scan::hidden;
use rusqlite::Transaction;
use serde_json::{json, Map, Value};
use std::collections::{HashMap, HashSet};

pub(crate) const SCHEMA: &str = "
    CREATE TABLE IF NOT EXISTS transcript_items(
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        sid TEXT NOT NULL REFERENCES sessions(sid) ON DELETE CASCADE,
        instance TEXT NOT NULL,
        turn TEXT NOT NULL,
        item_key TEXT NOT NULL,
        kind TEXT NOT NULL,
        payload TEXT NOT NULL,
        at_ms INTEGER NOT NULL,
        updated_at_ms INTEGER NOT NULL,
        UNIQUE(sid, instance, turn, item_key)
    );
    CREATE INDEX IF NOT EXISTS transcript_items_sid ON transcript_items(sid, seq);
    CREATE INDEX IF NOT EXISTS transcript_items_sid_at ON transcript_items(sid, at_ms, seq);
    CREATE TABLE IF NOT EXISTS transcript_meta(
        sid TEXT PRIMARY KEY REFERENCES sessions(sid) ON DELETE CASCADE,
        gen INTEGER NOT NULL DEFAULT 0
    );";

/// Initialize rollback-safe transcript tables and migrate any earlier table missing ON DELETE CASCADE.
pub(crate) fn init_schema(tx: &Transaction<'_>) -> rusqlite::Result<()> {
    let existing_sql: Option<String> = tx
        .query_row(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='transcript_items'",
            [],
            |r| r.get(0),
        )
        .ok();
    if let Some(sql) = existing_sql {
        if !sql.to_ascii_uppercase().contains("ON DELETE CASCADE") {
            tx.execute_batch(
                "ALTER TABLE transcript_items RENAME TO transcript_items_old;
                 CREATE TABLE transcript_items(
                     seq INTEGER PRIMARY KEY AUTOINCREMENT,
                     sid TEXT NOT NULL REFERENCES sessions(sid) ON DELETE CASCADE,
                     instance TEXT NOT NULL,
                     turn TEXT NOT NULL,
                     item_key TEXT NOT NULL,
                     kind TEXT NOT NULL,
                     payload TEXT NOT NULL,
                     at_ms INTEGER NOT NULL,
                     updated_at_ms INTEGER NOT NULL,
                     UNIQUE(sid, instance, turn, item_key)
                 );
                 INSERT INTO transcript_items(seq,sid,instance,turn,item_key,kind,payload,at_ms,updated_at_ms)
                 SELECT seq,sid,instance,turn,item_key,kind,payload,at_ms,updated_at_ms
                 FROM transcript_items_old WHERE EXISTS(SELECT 1 FROM sessions WHERE sid=transcript_items_old.sid);
                 DROP TABLE transcript_items_old;
                 CREATE INDEX IF NOT EXISTS transcript_items_sid ON transcript_items(sid, seq);",
            )?;
        }
    }
    tx.execute_batch(SCHEMA)
}

pub(crate) const FEED_DEFAULT_LIMIT: usize = 80;
pub(crate) const FEED_MIN_LIMIT: usize = 10;
pub(crate) const FEED_MAX_LIMIT: usize = 400;

pub(crate) const TOOL_TEXT_LIMIT: usize = 4000;
pub(crate) const THINKING_LIMIT: usize = 4000;
pub(crate) const ASSISTANT_LIMIT: usize = 6000;
pub(crate) const PROMPT_LIMIT: usize = 20_000;
const TOOL_DIFF_LIMIT: usize = 12_000;
const FILES_CHANGED_LIMIT: usize = 30;

const TITLE_KEYS: &[&str] = &[
    "toolsummary",
    "intent",
    "description",
    "title",
    "commandline",
    "command",
    "cmd",
    "file_path",
    "filepath",
    "path",
    "pattern",
    "query",
    "url",
    "prompt",
    "text",
    "code",
];
const SEARCH_KEYS: &[&str] = &["pattern", "query"];
const FILE_MUTATORS: &[&str] = &[
    "write",
    "edit",
    "multiedit",
    "notebookedit",
    "write_file",
    "edit_file",
    "create_file",
    "delete_file",
    "replace_file_content",
    "multi_replace_file_content",
    "str_replace",
    "writefile",
    "editfile",
    "createfile",
    "deletefile",
    "patch_file",
    "move_file",
    "filechange",
];
const QUIET_EVENTS: &[&str] = &[
    "spawn_accepted",
    "started",
    "dequeued",
    "message_queued",
    "engine_input",
    "queue_ended",
    "close_requested",
    "archived",
    "insights",
    "approval_published",
    "feedback_observed",
    "approvals_configured",
    "engine_notice",
];

// ------------------------------------------------------------------ text & timestamps

/// Clean control sequences + redact secrets, then clip at `max_chars` Unicode scalar values.
pub(crate) fn clip_text(raw: &str, max_chars: usize) -> String {
    let cleaned = clean(raw).replace('\0', "");
    let trimmed = cleaned.trim();
    let count = trimmed.chars().count();
    if count <= max_chars {
        return trimmed.to_owned();
    }
    let cut = trimmed
        .char_indices()
        .nth(max_chars)
        .map_or(trimmed.len(), |(idx, _)| idx);
    format!("{}\n…（已截断，原文 {count} 字符）", &trimmed[..cut])
}

/// Clean & clip a bounded buffer while reporting the exact original character total (`total_chars`).
pub(crate) fn clip_text_with_total(raw: &str, max_chars: usize, total_chars: usize) -> String {
    let cleaned = clean(raw).replace('\0', "");
    let trimmed = cleaned.trim();
    let count = trimmed.chars().count();
    let orig = total_chars.max(count);
    if count <= max_chars && orig <= max_chars {
        return trimmed.to_owned();
    }
    let cut = trimmed
        .char_indices()
        .nth(max_chars)
        .map_or(trimmed.len(), |(idx, _)| idx);
    format!("{}\n…（已截断，原文 {orig} 字符）", &trimmed[..cut])
}

/// Streaming whitespace-normalized SHA-256 hasher with O(1) memory (R3-3, R3-4).
#[derive(Default, Clone)]
pub(crate) struct NormHasher {
    hasher: sha2::Sha256,
    in_ws: bool,
    started: bool,
}

impl std::fmt::Debug for NormHasher {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("NormHasher")
            .field("started", &self.started)
            .finish()
    }
}

impl NormHasher {
    pub(crate) fn update(&mut self, chunk: &str) {
        use sha2::Digest;
        for ch in chunk.chars() {
            if ch == '\0' || ch == '\r' || hidden(ch) {
                continue;
            }
            if ch.is_whitespace() {
                if self.started {
                    self.in_ws = true;
                }
            } else {
                if self.in_ws {
                    self.hasher.update(b" ");
                    self.in_ws = false;
                }
                let mut buf = [0u8; 4];
                self.hasher.update(ch.encode_utf8(&mut buf).as_bytes());
                self.started = true;
            }
        }
    }

    pub(crate) fn finish_hex(&self) -> String {
        use sha2::Digest;
        let bytes = self.hasher.clone().finalize();
        bytes.iter().map(|b| format!("{b:02x}")).collect()
    }
}

pub(crate) fn norm_hash_str(raw: &str) -> String {
    let mut h = NormHasher::default();
    h.update(raw);
    h.finish_hex()
}

/// Streaming text accumulator with strict per-chunk char cap, exact total char count,
/// and O(1)-memory unclipped normalized digest (NB-2, R3-4).
#[derive(Default, Debug)]
pub(crate) struct BoundedText {
    buf: String,
    stored_chars: usize,
    total_chars: usize,
    hasher: NormHasher,
}

impl BoundedText {
    pub(crate) fn clear(&mut self) {
        self.buf.clear();
        self.stored_chars = 0;
        self.total_chars = 0;
        self.hasher = NormHasher::default();
    }

    pub(crate) fn push(&mut self, sep: &str, chunk: &str, cap: usize) -> bool {
        if chunk.is_empty() {
            return false;
        }
        let add_sep = !self.buf.is_empty() && !sep.is_empty();
        if add_sep {
            self.hasher.update(sep);
        }
        self.hasher.update(chunk);
        let sep_chars = if add_sep { sep.chars().count() } else { 0 };
        let chunk_chars = chunk.chars().count();
        self.total_chars = self.total_chars.saturating_add(sep_chars + chunk_chars);
        if self.stored_chars < cap {
            if add_sep {
                for ch in sep.chars().take(cap - self.stored_chars) {
                    self.buf.push(ch);
                    self.stored_chars += 1;
                }
            }
            if self.stored_chars < cap {
                for ch in chunk.chars().take(cap - self.stored_chars) {
                    self.buf.push(ch);
                    self.stored_chars += 1;
                }
            }
        }
        true
    }

    pub(crate) fn render(&self, max_chars: usize) -> String {
        clip_text_with_total(&self.buf, max_chars, self.total_chars)
    }

    pub(crate) fn digest_hex(&self) -> String {
        self.hasher.finish_hex()
    }

    #[cfg(test)]
    pub(crate) fn stored_chars(&self) -> usize {
        self.stored_chars
    }
}

fn clip_diff_text(raw: &str, max_chars: usize) -> String {
    let cleaned = clean(raw).replace('\0', "");
    let count = cleaned.chars().count();
    if count <= max_chars {
        return cleaned;
    }
    let cut = cleaned
        .char_indices()
        .nth(max_chars)
        .map_or(cleaned.len(), |(idx, _)| idx);
    cleaned[..cut].to_owned()
}

/// Parse an epoch number (ms or s) or RFC3339 timestamp string into epoch milliseconds.
pub(crate) fn parse_ts_ms(v: &Value) -> Option<i64> {
    if let Some(n) = v.as_i64() {
        if n <= 0 {
            return None;
        }
        return Some(if n > 100_000_000_000 { n } else { n.saturating_mul(1000) });
    }
    if let Some(f) = v.as_f64() {
        if !f.is_finite() || f <= 0.0 {
            return None;
        }
        return Some(if f > 1e11 {
            f.round() as i64
        } else {
            (f * 1000.0).round() as i64
        });
    }
    parse_rfc3339_ms(v.as_str()?)
}

pub(crate) fn row_ts_ms(row: &Value) -> i64 {
    for candidate in [
        row.get("at_ms"),
        row.get("timestamp"),
        row.get("created_at"),
        row.get("createdAt"),
        row.get("ts"),
        row.get("message").and_then(|m| m.get("timestamp")),
        row.get("event").and_then(|e| e.get("timestamp")),
    ]
    .into_iter()
    .flatten()
    {
        if let Some(ms) = parse_ts_ms(candidate) {
            return ms;
        }
    }
    now_ms()
}

fn parse_rfc3339_ms(s: &str) -> Option<i64> {
    let s = s.trim();
    if s.len() < 19 {
        return None;
    }
    let b = s.as_bytes();
    if b[4] != b'-'
        || b[7] != b'-'
        || !matches!(b[10], b'T' | b't' | b' ')
        || b[13] != b':'
        || b[16] != b':'
    {
        return None;
    }
    let year: i64 = s.get(0..4)?.parse().ok()?;
    let month: u32 = s.get(5..7)?.parse().ok()?;
    let day: u32 = s.get(8..10)?.parse().ok()?;
    let hour: i64 = s.get(11..13)?.parse().ok()?;
    let min: i64 = s.get(14..16)?.parse().ok()?;
    let sec: i64 = s.get(17..19)?.parse().ok()?;
    if !(1..=12).contains(&month) || !(1..=31).contains(&day) || hour > 23 || min > 59 || sec > 60 {
        return None;
    }
    let mut rest = s.get(19..)?;
    let mut frac_ms: i64 = 0;
    if let Some(after_dot) = rest.strip_prefix('.') {
        let digits_len = after_dot
            .bytes()
            .take_while(|c| c.is_ascii_digit())
            .count();
        let digits = &after_dot[..digits_len];
        let mut mul = 100i64;
        for ch in digits.bytes().take(3) {
            frac_ms += i64::from(ch - b'0') * mul;
            mul /= 10;
        }
        rest = &after_dot[digits_len..];
    }
    let tz_offset_sec: i64 = if rest.is_empty() || rest == "Z" || rest == "z" {
        0
    } else if rest.len() >= 6
        && matches!(rest.as_bytes()[0], b'+' | b'-')
        && rest.as_bytes()[3] == b':'
    {
        let sign = if rest.as_bytes()[0] == b'+' { 1 } else { -1 };
        let th: i64 = rest.get(1..3)?.parse().ok()?;
        let tm: i64 = rest.get(4..6)?.parse().ok()?;
        sign * (th * 3600 + tm * 60)
    } else {
        return None;
    };
    let days = days_from_civil(year, month as i64, day as i64);
    let secs = days * 86_400 + hour * 3600 + min * 60 + sec - tz_offset_sec;
    Some(secs.saturating_mul(1000).saturating_add(frac_ms))
}

/// Howard Hinnant's civil-to-days algorithm (days since 1970-01-01).
fn days_from_civil(y: i64, m: i64, d: i64) -> i64 {
    let y = y - i64::from(m <= 2);
    let era = y.div_euclid(400);
    let yoe = y - era * 400;
    let doy = (153 * (m + if m > 2 { -3 } else { 9 }) + 2) / 5 + d - 1;
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    era * 146_097 + doe - 719_468
}

// ------------------------------------------------------------------ AGY & tool helpers

/// AGY stores every argument value as JSON text (`{"Path": "\"C:\\\\a.txt\"", "StartLine": "1"}`),
/// and clips long values with `\n<truncated N bytes>`. Decode when all values in an object are JSON text.
pub(crate) fn json_valued_arguments(v: &Value) -> Value {
    let Some(map) = v.as_object() else {
        return v.clone();
    };
    if map.is_empty() || !map.values().all(Value::is_string) {
        return v.clone();
    }
    let mut decoded = Map::with_capacity(map.len());
    for (k, raw) in map {
        let s = raw.as_str().unwrap_or_default();
        if let Ok(parsed) = serde_json::from_str::<Value>(s) {
            decoded.insert(k.clone(), parsed);
            continue;
        }
        if let Some((head, bytes)) = split_agy_truncated(s) {
            if let Some(unquoted) = decode_json_string_head(head) {
                decoded.insert(k.clone(), json!(format!("{unquoted}…（已截断 {bytes} 字节）")));
                continue;
            }
        }
        return v.clone();
    }
    Value::Object(decoded)
}

fn split_agy_truncated(s: &str) -> Option<(&str, &str)> {
    if !s.starts_with('"') || !s.ends_with(" bytes>") {
        return None;
    }
    let marker = "\n<truncated ";
    let idx = s.rfind(marker)?;
    let num_part = s.get(idx + marker.len()..s.len() - " bytes>".len())?;
    if !num_part.is_empty() && num_part.bytes().all(|b| b.is_ascii_digit()) {
        Some((&s[..idx], num_part))
    } else {
        None
    }
}

fn decode_json_string_head(raw: &str) -> Option<String> {
    for trim in 0..=6 {
        let Some(end) = raw.len().checked_sub(trim) else {
            break;
        };
        if !raw.is_char_boundary(end) {
            continue;
        }
        let candidate = format!("{}\"", &raw[..end]);
        if let Ok(Value::String(text)) = serde_json::from_str::<Value>(&candidate) {
            return Some(text);
        }
    }
    None
}

fn parse_tool_record(v: &Value) -> Value {
    if let Some(s) = v.as_str() {
        let trimmed = s.trim_start();
        if trimmed.starts_with('{') || trimmed.starts_with('[') {
            if let Ok(parsed) = serde_json::from_str::<Value>(trimmed) {
                return json_valued_arguments(&parsed);
            }
        }
        return v.clone();
    }
    json_valued_arguments(v)
}

pub(crate) fn pretty_tool_input(v: &Value) -> String {
    if v.is_null() {
        return String::new();
    }
    let parsed = parse_tool_record(v);
    let raw = match &parsed {
        Value::String(s) => s.clone(),
        Value::Object(_) | Value::Array(_) => {
            serde_json::to_string_pretty(&parsed).unwrap_or_else(|_| parsed.to_string())
        }
        other => other.to_string(),
    };
    clip_text(&raw, TOOL_TEXT_LIMIT)
}

pub(crate) fn tool_output_text(v: &Value) -> String {
    if v.is_null() {
        return String::new();
    }
    let text = unwrap_content_value(v);
    clip_text(&text, TOOL_TEXT_LIMIT)
}

fn unwrap_content_value(v: &Value) -> String {
    match v {
        Value::Array(parts) => {
            let mut out = Vec::new();
            for part in parts {
                if let Some(obj) = part.as_object() {
                    if let Some(t) = obj.get("text").and_then(Value::as_str).filter(|s| !s.is_empty()) {
                        out.push(t.to_owned());
                    } else if obj
                        .get("type")
                        .and_then(Value::as_str)
                        .is_some_and(|t| t.contains("image"))
                    {
                        out.push("[图片]".to_owned());
                    }
                } else if let Some(s) = part.as_str() {
                    out.push(s.to_owned());
                } else if !part.is_null() {
                    out.push(part.to_string());
                }
            }
            out.join("\n")
        }
        Value::String(s) => {
            let trimmed = s.trim();
            if trimmed.starts_with("[{")
                && trimmed
                    .get(..trimmed.floor_char_boundary(80))
                    .is_some_and(|h| h.contains("\"type\""))
            {
                if let Ok(parsed @ Value::Array(_)) = serde_json::from_str::<Value>(trimmed) {
                    return unwrap_content_value(&parsed);
                }
            }
            trimmed.to_owned()
        }
        Value::Object(map) => {
            if let Some(arr @ Value::Array(_)) = map.get("content") {
                return unwrap_content_value(arr);
            }
            if let Some(s) = map.get("text").and_then(Value::as_str) {
                return s.to_owned();
            }
            serde_json::to_string_pretty(v).unwrap_or_else(|_| v.to_string())
        }
        other => other.to_string(),
    }
}

fn one_line(s: &str, max_chars: usize) -> String {
    for line in s.lines() {
        let t = line.trim();
        if !t.is_empty() && !matches!(t, "{" | "[" | "(" | "```") {
            let count = t.chars().count();
            if count <= max_chars {
                return t.to_owned();
            }
            let cut = t
                .char_indices()
                .nth(max_chars.saturating_sub(1))
                .map_or(t.len(), |(idx, _)| idx);
            return format!("{}…", &t[..cut]);
        }
    }
    String::new()
}

/// Compact long absolute paths (`C:\a\b\c\file.rs` -> `…\file.rs`) in single-line titles.
fn compact_paths(text: &str) -> String {
    let mut out = String::with_capacity(text.len());
    for (idx, tok) in text.split(' ').enumerate() {
        if idx > 0 {
            out.push(' ');
        }
        let sep = if tok.contains('\\') {
            '\\'
        } else if tok.contains('/') {
            '/'
        } else {
            out.push_str(tok);
            continue;
        };
        let parts: Vec<&str> = tok.split(sep).filter(|p| !p.is_empty()).collect();
        if parts.len() >= 4 && (tok.starts_with(sep) || tok.get(1..2) == Some(":")) {
            let last = parts.last().copied().unwrap_or(tok);
            out.push('…');
            out.push(sep);
            out.push_str(last);
        } else {
            out.push_str(tok);
        }
    }
    out
}

fn title_from_fields(fields: &Map<String, Value>) -> String {
    let mut lower: HashMap<String, &Value> = HashMap::with_capacity(fields.len());
    for (k, v) in fields {
        lower.entry(k.to_ascii_lowercase()).or_insert(v);
    }
    if let Some(todos) = lower.get("todos").and_then(|v| v.as_array()).filter(|a| !a.is_empty()) {
        let active = todos
            .iter()
            .filter_map(Value::as_object)
            .find(|t| t.get("status").and_then(Value::as_str) == Some("in_progress"))
            .and_then(|t| {
                ["activeForm", "content", "title"]
                    .iter()
                    .find_map(|k| t.get(*k).and_then(Value::as_str))
                    .map(str::trim)
                    .filter(|s| !s.is_empty())
            });
        return match active {
            Some(label) => format!("待办 {} 项 · 进行中：{label}", todos.len()),
            None => format!("待办 {} 项", todos.len()),
        };
    }
    if let Some(mcp_tool) = lower
        .get("toolname")
        .and_then(|v| v.as_str())
        .map(str::trim)
        .filter(|s| !s.is_empty())
    {
        if let Some(server) = lower
            .get("servername")
            .and_then(|v| v.as_str())
            .map(str::trim)
            .filter(|s| !s.is_empty())
        {
            return format!("{server} · {mcp_tool}");
        }
        return mcp_tool.to_owned();
    }
    let search = SEARCH_KEYS
        .iter()
        .find_map(|k| {
            lower
                .get(*k)
                .and_then(|v| v.as_str())
                .map(str::trim)
                .filter(|s| !s.is_empty())
        })
        .unwrap_or_default();
    for &key in TITLE_KEYS {
        if key == "description" {
            if let Some(s) = lower
                .get("i")
                .and_then(|v| v.as_str())
                .map(str::trim)
                .filter(|s| !s.is_empty())
            {
                return one_line(s, 200);
            }
        }
        let Some(val) = lower.get(key) else {
            continue;
        };
        let owned;
        let text = if let Some(s) = val.as_str() {
            s
        } else if let Some(arr) = val.as_array() {
            owned = arr
                .iter()
                .filter_map(|item| match item {
                    Value::String(s) => Some(s.as_str().to_owned()),
                    Value::Number(n) => Some(n.to_string()),
                    _ => None,
                })
                .collect::<Vec<_>>()
                .join(" ");
            owned.as_str()
        } else {
            continue;
        };
        if text.trim().is_empty() {
            continue;
        }
        if !search.is_empty() && matches!(key, "file_path" | "filepath" | "path") {
            return format!("{} · {}", one_line(search, 120), one_line(text, 120));
        }
        return one_line(text, 200);
    }
    if let Some(items) = lower.get("items").and_then(|v| v.as_array()).filter(|a| !a.is_empty()) {
        if lower.get("op").and_then(|v| v.as_str()).is_some() {
            return format!("待办 {} 项", items.len());
        }
    }
    if let Some(changes) = lower.get("changes") {
        let paths = extract_codex_change_paths(changes);
        if !paths.is_empty() {
            let more = if paths.len() > 1 {
                format!(" 等 {} 个文件", paths.len())
            } else {
                String::new()
            };
            return one_line(&format!("{}{more}", paths[0]), 200);
        }
    }
    let scalars: Vec<String> = fields
        .iter()
        .filter_map(|(k, v)| match v {
            Value::String(s) if !s.trim().is_empty() => Some(format!("{k}={}", one_line(s, 60))),
            Value::Number(n) => Some(format!("{k}={n}")),
            _ => None,
        })
        .take(3)
        .collect();
    if !scalars.is_empty() {
        return one_line(&scalars.join(" · "), 200);
    }
    String::new()
}

pub(crate) fn tool_title(raw_args: &Value, pretty_input: &str, explicit: &str) -> String {
    let raw = if !explicit.trim().is_empty() {
        one_line(explicit, 200)
    } else {
        let parsed = parse_tool_record(raw_args);
        let from_obj = parsed
            .as_object()
            .map(title_from_fields)
            .unwrap_or_default();
        if !from_obj.is_empty() {
            from_obj
        } else if let Some(arr) = parsed.as_array() {
            let paths = extract_codex_change_paths(&parsed);
            if !paths.is_empty() {
                let more = if paths.len() > 1 {
                    format!(" 等 {} 个文件", paths.len())
                } else {
                    String::new()
                };
                one_line(&format!("{}{more}", paths[0]), 200)
            } else {
                let joined: Vec<String> = arr
                    .iter()
                    .filter_map(|v| v.as_str().map(str::to_owned))
                    .collect();
                one_line(&joined.join(" "), 200)
            }
        } else if pretty_input.contains("*** Begin Patch") {
            let files = extract_patch_files(pretty_input);
            if !files.is_empty() {
                let (verb, path) = &files[0];
                let more = if files.len() > 1 {
                    format!(" 等 {} 个文件", files.len())
                } else {
                    String::new()
                };
                one_line(&format!("apply_patch · {verb} {path}{more}"), 200)
            } else {
                one_line(pretty_input, 200)
            }
        } else {
            one_line(pretty_input, 200)
        }
    };
    compact_paths(&clean(&raw))
}

// ------------------------------------------------------------------ diff & file evidence

fn extract_patch_files(text: &str) -> Vec<(String, String)> {
    let mut out = Vec::new();
    for line in text.lines() {
        let t = line.trim();
        for (prefix, verb) in [
            ("*** Add File: ", "Add"),
            ("*** Update File: ", "Update"),
            ("*** Delete File: ", "Delete"),
            ("*** Move to: ", "Move"),
        ] {
            if let Some(rest) = t.strip_prefix(prefix) {
                let p = rest.trim();
                if !p.is_empty() {
                    out.push((verb.to_owned(), p.to_owned()));
                }
            }
        }
    }
    out
}

/// Normalize a file path and enforce credential/control-character redaction policy (B3).
/// Any path altered by secret redaction or containing control/hidden characters is omitted
/// so neither secrets leak nor fabricated `***` paths become file-navigation targets.
fn normalize_path_str(raw: &str) -> Option<String> {
    let s = raw.trim();
    if s.is_empty()
        || s.len() > 4096
        || s.contains(|c: char| c.is_control() || hidden(c))
        || s.contains(['\x1b', '\u{9b}', '\u{9d}', '\u{90}'])
    {
        return None;
    }
    if clean(s) != s {
        return None;
    }
    let slash = s.replace('\\', "/");
    let mut parts: Vec<&str> = Vec::new();
    let drive = slash
        .as_bytes()
        .get(1)
        .filter(|&&b| b == b':')
        .and_then(|_| slash.get(..2));
    let rest = if let Some(d) = drive {
        slash.get(d.len()..).unwrap_or_default()
    } else {
        slash.as_str()
    };
    let rooted = rest.starts_with('/');
    for seg in rest.split('/') {
        match seg {
            "" | "." => {}
            ".." => {
                if let Some(&last) = parts.last() {
                    if last != ".." {
                        parts.pop();
                        continue;
                    }
                }
                if !rooted {
                    parts.push("..");
                }
            }
            other => parts.push(other),
        }
    }
    let joined = format!(
        "{}{}{}",
        drive.unwrap_or(""),
        if rooted { "/" } else { "" },
        parts.join("/")
    );
    if joined.is_empty() || joined == "." || clean(&joined) != joined {
        None
    } else {
        Some(joined)
    }
}

fn dedup_paths(groups: &[Vec<String>]) -> Vec<String> {
    let mut out = Vec::new();
    let mut seen = HashSet::new();
    for group in groups {
        for raw in group {
            let Some(norm) = normalize_path_str(raw) else {
                continue;
            };
            let is_win = norm.as_bytes().get(1) == Some(&b':');
            let key = if is_win {
                norm.to_ascii_lowercase()
            } else {
                norm.clone()
            };
            if seen.insert(key) {
                out.push(norm);
                if out.len() >= FILES_CHANGED_LIMIT {
                    return out;
                }
            }
        }
    }
    out
}

fn extract_codex_change_paths(changes: &Value) -> Vec<String> {
    let mut out = Vec::new();
    if let Some(arr) = changes.as_array() {
        for item in arr {
            if let Some(p) = item
                .get("path")
                .or_else(|| item.get("file"))
                .and_then(Value::as_str)
            {
                out.push(p.to_owned());
            }
        }
    } else if let Some(map) = changes.as_object() {
        for k in map.keys() {
            out.push(k.clone());
        }
    }
    out
}

fn extract_codex_change_diff(changes: &Value) -> Option<Value> {
    let mut chunks = Vec::new();
    if let Some(arr) = changes.as_array() {
        for item in arr {
            let path = item
                .get("path")
                .or_else(|| item.get("file"))
                .and_then(Value::as_str)
                .unwrap_or("");
            if let Some(diff) = item
                .get("diff")
                .or_else(|| item.get("unified_diff"))
                .or_else(|| item.get("patch"))
                .and_then(Value::as_str)
                .filter(|s| !s.trim().is_empty())
            {
                if diff.contains("--- ")
                    || diff.contains("diff --git")
                    || diff.contains("*** Begin Patch")
                {
                    chunks.push(diff.to_owned());
                } else if !path.is_empty() {
                    chunks.push(format!("--- a/{path}\n+++ b/{path}\n{diff}"));
                } else {
                    chunks.push(diff.to_owned());
                }
            }
        }
    } else if let Some(map) = changes.as_object() {
        for (path, item) in map {
            if let Some(diff) = item
                .get("diff")
                .or_else(|| item.get("unified_diff"))
                .or_else(|| item.get("patch"))
                .and_then(Value::as_str)
                .filter(|s| !s.trim().is_empty())
            {
                if diff.contains("--- ")
                    || diff.contains("diff --git")
                    || diff.contains("*** Begin Patch")
                {
                    chunks.push(diff.to_owned());
                } else {
                    chunks.push(format!("--- a/{path}\n+++ b/{path}\n{diff}"));
                }
            }
        }
    }
    if chunks.is_empty() {
        return None;
    }
    Some(json!({"kind": "unified", "text": clip_diff_text(&chunks.join("\n"), TOOL_DIFF_LIMIT)}))
}

fn structured_diff(value: &Value) -> Option<Value> {
    if let Some(s) = value.as_str() {
        let trimmed = s.trim();
        if !trimmed.is_empty() {
            return Some(json!({"kind": "unified", "text": clip_diff_text(trimmed, TOOL_DIFF_LIMIT)}));
        }
        return None;
    }
    let map = value.as_object()?;
    let before = [
        "before",
        "old_string",
        "oldString",
        "old_text",
        "Target",
        "TargetContent",
    ]
    .iter()
    .find_map(|k| map.get(*k).and_then(Value::as_str));
    let after = [
        "after",
        "new_string",
        "newString",
        "new_text",
        "Replacement",
        "ReplacementContent",
    ]
    .iter()
    .find_map(|k| map.get(*k).and_then(Value::as_str));
    if let (Some(b), Some(a)) = (before, after) {
        return Some(json!({
            "kind": "edit",
            "before": clip_diff_text(b, TOOL_DIFF_LIMIT / 2),
            "after": clip_diff_text(a, TOOL_DIFF_LIMIT / 2),
        }));
    }
    if let Some(edits) = map.get("Edits").and_then(Value::as_array) {
        if edits.len() == 1 {
            if let Some(d) = structured_diff(&edits[0]) {
                return Some(d);
            }
        }
    }
    if let Some(text) = map
        .get("text")
        .and_then(Value::as_str)
        .filter(|s| !s.trim().is_empty())
    {
        return Some(json!({"kind": "unified", "text": clip_diff_text(text, TOOL_DIFF_LIMIT)}));
    }
    None
}

fn collect_explicit_paths(obj: &Map<String, Value>, out: &mut Vec<String>) {
    for key in ["files_changed", "changed_paths", "changed_files", "filesChanged"] {
        if let Some(arr) = obj.get(key).and_then(Value::as_array) {
            for item in arr {
                if let Some(s) = item.as_str() {
                    out.push(s.to_owned());
                } else if let Some(s) = item
                    .get("path")
                    .or_else(|| item.get("file"))
                    .and_then(Value::as_str)
                {
                    out.push(s.to_owned());
                }
            }
        }
    }
}

#[derive(Default)]
pub(crate) struct ToolEvidence {
    pub files_changed: Vec<String>,
    pub diff: Option<Value>,
    pub exit_code: Option<i64>,
    pub duration_ms: Option<u64>,
}

pub(crate) fn extract_tool_evidence(
    name: &str,
    args: Option<&Value>,
    result: Option<&Value>,
    meta: Option<&Value>,
) -> ToolEvidence {
    let mut ev = ToolEvidence::default();
    let parsed_args = args.map(parse_tool_record);
    let parsed_res = result.map(parse_tool_record);
    let tool_low = name
        .to_ascii_lowercase()
        .rsplit('.')
        .next()
        .unwrap_or("")
        .to_owned();

    let mut path_groups: Vec<Vec<String>> = Vec::new();
    let mut explicit = Vec::new();
    for src in [meta, parsed_res.as_ref(), parsed_args.as_ref()]
        .into_iter()
        .flatten()
    {
        if let Some(map) = src.as_object() {
            collect_explicit_paths(map, &mut explicit);
            for sub in ["metadata", "details"] {
                if let Some(sub_map) = map.get(sub).and_then(Value::as_object) {
                    collect_explicit_paths(sub_map, &mut explicit);
                }
            }
        }
    }
    if !explicit.is_empty() {
        path_groups.push(explicit);
    }

    if let Some(a) = parsed_args.as_ref() {
        let changes_val = a.get("changes").unwrap_or(a);
        if tool_low == "filechange" || a.get("changes").is_some() {
            let paths = extract_codex_change_paths(changes_val);
            if !paths.is_empty() {
                path_groups.push(paths);
            }
            if ev.diff.is_none() {
                ev.diff = extract_codex_change_diff(changes_val);
            }
        }
    }

    if let Some(a) = parsed_args.as_ref() {
        let patch_str = a
            .get("patch")
            .or_else(|| a.get("input"))
            .and_then(Value::as_str)
            .or_else(|| a.as_str());
        if tool_low == "apply_patch" {
            if let Some(p) = patch_str {
                let paths: Vec<String> = extract_patch_files(p).into_iter().map(|(_, f)| f).collect();
                if !paths.is_empty() {
                    path_groups.push(paths);
                }
                if ev.diff.is_none() && p.contains("*** Begin Patch") {
                    ev.diff = structured_diff(&json!(p));
                }
            }
        }
        if FILE_MUTATORS.contains(&tool_low.as_str()) {
            if let Some(map) = a.as_object() {
                let mut mutated = Vec::new();
                for (k, v) in map {
                    if matches!(
                        k.to_ascii_lowercase().as_str(),
                        "file_path"
                            | "filepath"
                            | "path"
                            | "filename"
                            | "notebook_path"
                            | "targetfile"
                            | "target_file"
                            | "source"
                            | "destination"
                    ) {
                        if let Some(s) = v.as_str() {
                            mutated.push(s.to_owned());
                        }
                    }
                }
                if !mutated.is_empty() {
                    path_groups.push(mutated);
                }
            }
        }
    }

    if ev.diff.is_none() {
        'outer: for src in [meta, parsed_res.as_ref(), parsed_args.as_ref()]
            .into_iter()
            .flatten()
        {
            if let Some(map) = src.as_object() {
                for key in ["diff", "patch", "unified_diff"] {
                    if let Some(d) = map.get(key).and_then(structured_diff) {
                        ev.diff = Some(d);
                        break 'outer;
                    }
                }
                for sub in ["metadata", "details"] {
                    if let Some(sub_map) = map.get(sub).and_then(Value::as_object) {
                        for key in ["diff", "patch", "unified_diff"] {
                            if let Some(d) = sub_map.get(key).and_then(structured_diff) {
                                ev.diff = Some(d);
                                break 'outer;
                            }
                        }
                    }
                }
            }
        }
    }
    if ev.diff.is_none() && FILE_MUTATORS.contains(&tool_low.as_str()) {
        if let Some(a) = parsed_args.as_ref() {
            ev.diff = structured_diff(a);
        }
    }

    for src in [meta, parsed_res.as_ref()].into_iter().flatten() {
        if let Some(map) = src.as_object() {
            if ev.exit_code.is_none() {
                ev.exit_code = map
                    .get("exitCode")
                    .or_else(|| map.get("exit_code"))
                    .and_then(Value::as_i64)
                    .or_else(|| {
                        map.get("details")
                            .and_then(|d| d.get("exitCode").or_else(|| d.get("exit_code")))
                            .and_then(Value::as_i64)
                    });
            }
            if ev.duration_ms.is_none() {
                ev.duration_ms = map
                    .get("durationMs")
                    .or_else(|| map.get("duration_ms"))
                    .and_then(Value::as_u64)
                    .or_else(|| {
                        map.get("details")
                            .and_then(|d| d.get("durationMs").or_else(|| d.get("duration_ms")))
                            .and_then(Value::as_u64)
                    });
            }
        }
    }
    if let Some(s) = result.and_then(Value::as_str) {
        if s.starts_with("Chunk ID: ") {
            let mut lines = s.lines();
            let _ = lines.next();
            if let Some(wall) = lines.next().and_then(|l| l.strip_prefix("Wall time: ")) {
                if let Some(num) = wall
                    .strip_suffix(" seconds")
                    .and_then(|n| n.trim().parse::<f64>().ok())
                {
                    if ev.duration_ms.is_none() && num.is_finite() && num >= 0.0 {
                        ev.duration_ms = Some((num * 1000.0).round() as u64);
                    }
                }
            }
            if let Some(code_line) = lines
                .next()
                .and_then(|l| l.strip_prefix("Process exited with code "))
            {
                if let Some(code) = code_line
                    .split_whitespace()
                    .next()
                    .and_then(|c| c.parse::<i64>().ok())
                {
                    if ev.exit_code.is_none() {
                        ev.exit_code = Some(code);
                    }
                }
            }
        }
    }

    ev.files_changed = dedup_paths(&path_groups);
    ev
}

// ------------------------------------------------------------------ Delta builders & merge

pub(crate) fn delta_tool_call(
    call_id: &str,
    name: &str,
    raw_args: &Value,
    at_ms: i64,
    explicit_title: &str,
) -> Value {
    let input = pretty_tool_input(raw_args);
    let title = tool_title(raw_args, &input, explicit_title);
    let ev = extract_tool_evidence(name, Some(raw_args), None, None);
    let mut payload = json!({
        "call_id": call_id,
        "name": clean(name),
        "title": title,
        "input": input,
        "status": "running",
        "started_at": (at_ms as f64) / 1000.0,
    });
    if let Some(diff) = ev.diff {
        payload["diff"] = diff;
    }
    if !ev.files_changed.is_empty() {
        payload["files_changed"] = json!(ev.files_changed);
    }
    json!({
        "key": format!("tool:{call_id}"),
        "kind": "tool",
        "op": "tool_call",
        "at_ms": at_ms,
        "payload": payload,
    })
}

pub(crate) fn delta_tool_result(
    call_id: &str,
    name: &str,
    raw_output: &Value,
    meta: Option<&Value>,
    failed: bool,
    at_ms: i64,
) -> Value {
    let output = tool_output_text(raw_output);
    let ev = extract_tool_evidence(name, None, Some(raw_output), meta);
    let is_err = failed || ev.exit_code.is_some_and(|c| c != 0);
    let mut payload = json!({
        "call_id": call_id,
        "output": output,
        "status": if is_err { "error" } else { "ok" },
        "ended_at": (at_ms as f64) / 1000.0,
    });
    if !name.is_empty() {
        payload["name"] = json!(clean(name));
    }
    if let Some(code) = ev.exit_code {
        payload["exit_code"] = json!(code);
    }
    if let Some(ms) = ev.duration_ms {
        payload["duration_ms"] = json!(ms);
    }
    if let Some(diff) = ev.diff {
        payload["diff"] = diff;
    }
    if !is_err && !ev.files_changed.is_empty() {
        payload["files_changed"] = json!(ev.files_changed);
    }
    json!({
        "key": format!("tool:{call_id}"),
        "kind": "tool",
        "op": "tool_result",
        "at_ms": at_ms,
        "payload": payload,
    })
}

pub(crate) fn delta_thinking(key: &str, text: &str, at_ms: i64) -> Option<Value> {
    let clipped = clip_text(text, THINKING_LIMIT);
    delta_thinking_clipped(key, clipped, at_ms)
}

pub(crate) fn delta_thinking_bounded(key: &str, text: &BoundedText, at_ms: i64) -> Option<Value> {
    let clipped = text.render(THINKING_LIMIT);
    delta_thinking_clipped(key, clipped, at_ms)
}

fn delta_thinking_clipped(key: &str, clipped: String, at_ms: i64) -> Option<Value> {
    if clipped.is_empty() {
        return None;
    }
    Some(json!({
        "key": format!("think:{key}"),
        "kind": "thinking",
        "op": "set",
        "at_ms": at_ms,
        "payload": { "text": clipped },
    }))
}

pub(crate) fn delta_assistant(key: &str, text: &str, at_ms: i64) -> Option<Value> {
    let clipped = clip_text(text, ASSISTANT_LIMIT);
    let content_digest = norm_hash_str(text);
    delta_assistant_clipped(key, clipped, content_digest, at_ms)
}

pub(crate) fn delta_assistant_bounded(key: &str, text: &BoundedText, at_ms: i64) -> Option<Value> {
    let clipped = text.render(ASSISTANT_LIMIT);
    let content_digest = text.digest_hex();
    delta_assistant_clipped(key, clipped, content_digest, at_ms)
}

fn delta_assistant_clipped(
    key: &str,
    clipped: String,
    content_digest: String,
    at_ms: i64,
) -> Option<Value> {
    if clipped.is_empty() {
        return None;
    }
    Some(json!({
        "key": format!("asst:{key}"),
        "kind": "assistant",
        "op": "set",
        "at_ms": at_ms,
        "payload": { "text": clipped, "digest": content_digest },
    }))
}

/// Filter engine-synthesized user wrappers (Codex AGENTS/environment, Claude command/meta tags).
pub(crate) fn is_engine_user_boilerplate(text: &str) -> bool {
    let t = text.trim();
    if t.is_empty() {
        return true;
    }
    for prefix in [
        "<environment_context>",
        "<INSTRUCTIONS>",
        "# AGENTS.md",
        "<command-name>",
        "<command-message>",
        "<local-command-",
        "<system-reminder>",
        "<user_instructions>",
        "<permissions instructions>",
    ] {
        if t.starts_with(prefix) {
            return true;
        }
    }
    false
}

/// Strip Hub-appended session markers and bridge footer before displaying or deduplicating prompts.
pub(crate) fn strip_hub_task_suffixes(text: &str) -> String {
    let mut s = text.to_owned();
    if let Some(idx) = s.to_ascii_lowercase().find("[sub-agent bridge info") {
        s.truncate(idx);
    }
    while let Some(start) = s.find("[Hub Session: session_id=") {
        if let Some(rel_end) = s[start..].find(']') {
            s.replace_range(start..start + rel_end + 1, "");
        } else {
            break;
        }
    }
    s.trim().to_owned()
}

pub(crate) fn delta_user(key: &str, text: &str, at_ms: i64) -> Option<Value> {
    delta_user_with_origin(key, text, at_ms, false)
}

/// Emit a native user-message delta. Set `direct = true` when the adapter already proved
/// this input is external TUI input rather than a Hub echo (R3-2).
pub(crate) fn delta_user_with_origin(
    key: &str,
    text: &str,
    at_ms: i64,
    direct: bool,
) -> Option<Value> {
    let stripped = strip_hub_task_suffixes(text);
    if is_engine_user_boilerplate(&stripped) {
        return None;
    }
    let clipped = clip_text(&stripped, PROMPT_LIMIT);
    if clipped.is_empty() {
        return None;
    }
    let mut payload = json!({ "text": clipped });
    if direct {
        payload["direct"] = json!(true);
    }
    Some(json!({
        "key": format!("user:{key}"),
        "kind": "user",
        "op": "set",
        "at_ms": at_ms,
        "payload": payload,
    }))
}

/// Merge an incoming `tool_call` or `tool_result` delta with an already persisted row payload.
/// Idempotent across restarts/replays: re-sending `tool_call` never erases a completed result.
pub(crate) fn merge_item_payload(existing: Option<&Value>, incoming: &Value, op: &str) -> Value {
    let Some(old) = existing.and_then(Value::as_object) else {
        return incoming.clone();
    };
    let Some(new) = incoming.as_object() else {
        return incoming.clone();
    };
    let mut merged = old.clone();
    match op {
        "tool_call" => {
            for k in ["call_id", "name", "title", "input", "diff"] {
                if let Some(v) = new.get(k).filter(|v| !v.is_null() && *v != "") {
                    merged.insert(k.to_owned(), v.clone());
                }
            }
            if merged.get("started_at").is_none() {
                if let Some(v) = new.get("started_at") {
                    merged.insert("started_at".into(), v.clone());
                }
            }
            let finished_err = merged.get("status").and_then(Value::as_str) == Some("error");
            if !finished_err {
                if let Some(v) = new.get("files_changed") {
                    merged.insert("files_changed".into(), v.clone());
                }
            }
            merged
                .entry("status".to_owned())
                .or_insert_with(|| json!("running"));
        }
        "tool_result" => {
            let is_err = new.get("status").and_then(Value::as_str) == Some("error");
            for k in ["output", "status", "ended_at", "exit_code", "duration_ms", "diff"] {
                if let Some(v) = new.get(k).filter(|v| !v.is_null()) {
                    merged.insert(k.to_owned(), v.clone());
                }
            }
            if merged
                .get("name")
                .and_then(Value::as_str)
                .map_or(true, str::is_empty)
            {
                if let Some(v) = new.get("name") {
                    merged.insert("name".into(), v.clone());
                }
            }
            if is_err {
                merged.remove("files_changed");
            } else if let Some(new_files) = new.get("files_changed").and_then(Value::as_array) {
                let mut g1 = Vec::new();
                if let Some(old_files) = merged.get("files_changed").and_then(Value::as_array) {
                    g1.extend(old_files.iter().filter_map(Value::as_str).map(str::to_owned));
                }
                let g2: Vec<String> = new_files
                    .iter()
                    .filter_map(Value::as_str)
                    .map(str::to_owned)
                    .collect();
                let combined = dedup_paths(&[g1, g2]);
                if !combined.is_empty() {
                    merged.insert("files_changed".into(), json!(combined));
                }
            }
            if merged.get("duration_ms").is_none() {
                if let (Some(s), Some(e)) = (
                    merged.get("started_at").and_then(Value::as_f64),
                    merged.get("ended_at").and_then(Value::as_f64),
                ) {
                    if e >= s {
                        merged.insert(
                            "duration_ms".into(),
                            json!(((e - s) * 1000.0).round() as u64),
                        );
                    }
                }
            }
        }
        _ => return incoming.clone(),
    }
    Value::Object(merged)
}

// ------------------------------------------------------------------ Feed assembly

pub(crate) struct StoredItem {
    pub seq: i64,
    pub instance: String,
    pub turn: String,
    pub item_key: String,
    pub kind: String,
    pub payload: Value,
    pub at_ms: i64,
}

#[derive(Default)]
pub(crate) struct FeedVersionInput<'a> {
    pub instance: &'a str,
    pub turn: &'a str,
    pub revision: i64,
    pub status: &'a str,
    pub archived: bool,
    pub pending_request_id: Option<&'a str>,
    pub pending_waiting_on: Option<&'a str>,
    pub max_event_seq: i64,
    pub feed_gen: i64,
    pub insights: &'a Value,
    pub limit: usize,
}

pub(crate) fn version_token(v: &FeedVersionInput<'_>) -> String {
    let ins_sig = if v.insights.is_null() {
        String::new()
    } else {
        digest(&v.insights.to_string())
    };
    format!(
        "f2:{}:{}:{}:{}:{}:{}:{}:{}:{}:{}:{}",
        v.instance,
        v.turn,
        v.revision,
        v.status,
        u8::from(v.archived),
        v.pending_request_id.unwrap_or(""),
        v.pending_waiting_on.unwrap_or(""),
        v.max_event_seq,
        v.feed_gen,
        &ins_sig[..ins_sig.len().min(12)],
        v.limit
    )
}

fn norm_compare(s: &str) -> String {
    strip_hub_task_suffixes(s)
        .split_whitespace()
        .collect::<Vec<_>>()
        .join(" ")
}

/// Compare a native user prompt against a turn-scoped Hub prompt (R2-6).
/// Requires exact normalized equality unless explicit truncation (`…（已截断`) is present.
fn prompt_echo_matches(cand: &str, known: &str) -> bool {
    if cand == known {
        return true;
    }
    const MARK: &str = "…（已截断";
    if let Some((prefix, _)) = cand.split_once(MARK) {
        let p = prefix.trim();
        if p.chars().count() >= 40 && known.starts_with(p) {
            return true;
        }
    }
    if let Some((prefix, _)) = known.split_once(MARK) {
        let p = prefix.trim();
        if p.chars().count() >= 40 && cand.starts_with(p) {
            return true;
        }
    }
    false
}

fn consume_turn_hub_echo(
    pending_echoes: &mut HashMap<(String, String), Vec<String>>,
    instance: &str,
    turn: &str,
    candidate: &str,
) -> bool {
    let cand = norm_compare(candidate);
    if cand.is_empty() {
        return true;
    }
    let key = (instance.to_owned(), turn.to_owned());
    let Some(list) = pending_echoes.get_mut(&key) else {
        return false;
    };
    if let Some(pos) = list.iter().position(|known| prompt_echo_matches(&cand, known)) {
        list.remove(pos);
        return true;
    }
    false
}

/// Build the structured feed response for a Rust session (live or archived).
#[allow(clippy::too_many_arguments)]
pub(crate) fn build_feed(
    session_view: &Value,
    task: &str,
    insights: &Value,
    pending_request: Option<&Value>,
    pending_waiting_on: Option<&str>,
    events: &[Value],
    items: &[StoredItem],
    skipped_items: usize,
    limit: usize,
    version: String,
) -> Value {
    let settled =
        matches!(session_view["status"].as_str(), Some("done" | "failed"))
            || session_view["archived"] == true;
    let engine = session_view["engine"].as_str().unwrap_or_default();
    let current_instance = session_view["session_instance"].as_str().unwrap_or_default();
    let current_turn = session_view["turn_id"].as_str().unwrap_or_default();

    let mut advice_by_req: HashMap<String, Value> = HashMap::new();
    // R3-4: Scope final-response deduplication strictly to `(instance, turn)` using both
    // normalized text (legacy rows) and unclipped normalized digest (long truncated finals).
    let mut finals_by_turn: HashMap<(String, String), Vec<(String, String)>> = HashMap::new();
    let mut ended_turns: HashSet<String> = HashSet::new();
    // R2-6: Scope Hub prompt echo suppression strictly to each prompt's own `(instance, turn)`.
    let mut pending_hub_echoes: HashMap<(String, String), Vec<String>> = HashMap::new();
    let initial_binding: (String, String) = events
        .iter()
        .find_map(|ev| {
            let inst = ev["binding"]["session_instance"].as_str().unwrap_or_default();
            let turn = ev["binding"]["turn_id"].as_str().unwrap_or_default();
            (!inst.is_empty() && !turn.is_empty()).then(|| (inst.to_owned(), turn.to_owned()))
        })
        .unwrap_or_else(|| (current_instance.to_owned(), current_turn.to_owned()));
    if !task.trim().is_empty() {
        pending_hub_echoes
            .entry(initial_binding)
            .or_default()
            .push(norm_compare(task));
    }
    let mut started_at_ms: Option<i64> = None;
    let mut ended_at_ms: Option<i64> = None;
    let mut turn_ended_count = 0usize;

    for ev in events {
        let at_ms = ev["at_ms"].as_i64();
        if started_at_ms.is_none() {
            started_at_ms = at_ms;
        }
        let kind = ev["kind"].as_str().unwrap_or_default();
        let payload = &ev["payload"];
        match kind {
            "approval_published" => {
                if let Some(rid) = payload["request_id"].as_str() {
                    if !payload["advice"].is_null() {
                        advice_by_req.insert(rid.to_owned(), payload["advice"].clone());
                    }
                }
            }
            "turn_started" | "interject_sent" | "resume_accepted" | "resume_queued" => {
                if let Some(text) = payload["text"].as_str().filter(|s| !s.trim().is_empty()) {
                    let ev_inst = ev["binding"]["session_instance"]
                        .as_str()
                        .filter(|s| !s.is_empty())
                        .unwrap_or(current_instance)
                        .to_owned();
                    let ev_turn = ev["binding"]["turn_id"]
                        .as_str()
                        .filter(|s| !s.is_empty())
                        .unwrap_or(current_turn)
                        .to_owned();
                    pending_hub_echoes
                        .entry((ev_inst, ev_turn))
                        .or_default()
                        .push(norm_compare(text));
                }
            }
            "turn_ended" => {
                ended_at_ms = at_ms;
                turn_ended_count += 1;
                let ev_inst = ev["binding"]["session_instance"]
                    .as_str()
                    .filter(|s| !s.is_empty())
                    .unwrap_or(current_instance)
                    .to_owned();
                let turn = ev["binding"]["turn_id"]
                    .as_str()
                    .unwrap_or_default()
                    .to_owned();
                if !turn.is_empty() {
                    ended_turns.insert(turn.clone());
                }
                if let Some(fin) = payload["final_response"]
                    .as_str()
                    .filter(|s| !s.trim().is_empty())
                {
                    finals_by_turn
                        .entry((ev_inst, turn))
                        .or_default()
                        .push((norm_compare(fin), norm_hash_str(fin)));
                }
            }
            _ => {}
        }
    }
    // Session-level final_response fallback applies ONLY to the current `(instance, turn)`
    // when no lifecycle `turn_ended` final was recorded for that turn (never cross-turn, R3-4).
    if let Some(fin) = session_view["final_response"]
        .as_str()
        .filter(|s| !s.trim().is_empty())
    {
        let cur_key = (current_instance.to_owned(), current_turn.to_owned());
        finals_by_turn
            .entry(cur_key)
            .or_insert_with(|| vec![(norm_compare(fin), norm_hash_str(fin))]);
    }

    enum Row<'a> {
        Event(&'a Value),
        Item(&'a StoredItem),
    }
    let mut timeline: Vec<(i64, u8, i64, Row<'_>)> = Vec::with_capacity(events.len() + items.len());
    for ev in events {
        let at = ev["at_ms"].as_i64().unwrap_or(0);
        let seq = ev["seq"].as_i64().unwrap_or(0);
        timeline.push((at, 0, seq, Row::Event(ev)));
    }
    for item in items {
        timeline.push((item.at_ms, 1, item.seq, Row::Item(item)));
    }
    timeline.sort_by_key(|&(at, src, seq, _)| (at, src, seq));

    let mut entries: Vec<Value> = Vec::new();
    let mut card_index: HashMap<String, usize> = HashMap::new();
    let mut seen_turn_ends = 0usize;

    for (_, _, _, row) in timeline {
        match row {
            Row::Event(ev) => {
                let kind = ev["kind"].as_str().unwrap_or_default();
                if QUIET_EVENTS.contains(&kind) {
                    continue;
                }
                let seq = ev["seq"].as_i64().unwrap_or(0);
                let id = format!("e{seq}");
                let ts = ev["at_ms"].as_i64().map(|ms| (ms as f64) / 1000.0);
                let payload = &ev["payload"];

                match kind {
                    "approval_requested" => {
                        let rid = payload["request_id"]
                            .as_str()
                            .map(str::to_owned)
                            .unwrap_or_else(|| id.clone());
                        let mut req = payload.clone();
                        if req.get("advice").map_or(true, Value::is_null) {
                            if let Some(adv) = advice_by_req.get(&rid) {
                                req["advice"] = adv.clone();
                            }
                        }
                        let idx = entries.len();
                        card_index.insert(rid.clone(), idx);
                        entries.push(json!({
                            "id": rid,
                            "kind": "interaction",
                            "timestamp": ts,
                            "pending": false,
                            "request": req,
                        }));
                    }
                    "answer_claimed" => {
                        if let Some(rid) = payload["request_id"].as_str() {
                            if let Some(&idx) = card_index.get(rid) {
                                entries[idx]["claim"] = payload["claim"].clone();
                                entries[idx]["resolution_state"] = json!("claimed");
                                entries[idx]["resolution_ts"] = json!(ts);
                            }
                        }
                    }
                    "approval_resolved" => {
                        if let Some(rid) = payload["request_id"].as_str() {
                            if let Some(&idx) = card_index.get(rid) {
                                entries[idx]["resolution_state"] = json!("resolved");
                                entries[idx]["approved"] = payload["approved"].clone();
                                entries[idx]["resolution_ts"] = json!(ts);
                            }
                        }
                    }
                    "request_superseded" => {
                        if let Some(rid) = payload["request_id"].as_str() {
                            if let Some(&idx) = card_index.get(rid) {
                                entries[idx]["resolution_state"] = json!("superseded");
                                entries[idx]["resolution_ts"] = json!(ts);
                            }
                        }
                    }
                    "input_refused" => {
                        if let Some(rid) = payload["request_id"].as_str() {
                            if let Some(&idx) = card_index.get(rid) {
                                if let Some(m) = entries[idx].as_object_mut() {
                                    m.remove("resolution_state");
                                    m.remove("approved");
                                }
                            }
                        }
                        entries.push(json!({
                            "id": id,
                            "kind": "notice",
                            "tone": "warn",
                            "text": "答复没有送达终端",
                            "timestamp": ts,
                        }));
                    }
                    "turn_started" | "interject_sent" | "resume_accepted" | "resume_queued" => {
                        let text = payload["text"]
                            .as_str()
                            .map(strip_hub_task_suffixes)
                            .filter(|s| !s.is_empty());
                        let origin = if payload["command_id"]
                            .as_str()
                            .is_some_and(|c| c.starts_with("web-"))
                        {
                            "console"
                        } else {
                            "parent"
                        };
                        if let Some(text) = text {
                            entries.push(json!({
                                "id": id,
                                "kind": "parent",
                                "origin": origin,
                                "text": clip_text(&text, PROMPT_LIMIT),
                                "timestamp": ts,
                            }));
                        } else if kind != "turn_started" {
                            let label = if kind == "resume_queued" {
                                "恢复请求进入排队"
                            } else {
                                "会话已恢复"
                            };
                            entries.push(json!({
                                "id": id,
                                "kind": "notice",
                                "tone": "info",
                                "text": label,
                                "timestamp": ts,
                            }));
                        }
                    }
                    "turn_ended" => {
                        seen_turn_ends += 1;
                        let is_prev = seen_turn_ends < turn_ended_count;
                        if let Some(err) = payload["error"].as_str().filter(|s| !s.is_empty()) {
                            entries.push(json!({
                                "id": format!("{id}:err"),
                                "kind": "notice",
                                "tone": "error",
                                "end_code": err,
                                "text": err,
                                "timestamp": ts,
                            }));
                        }
                        if let Some(fin) = payload["final_response"]
                            .as_str()
                            .filter(|s| !s.trim().is_empty())
                        {
                            let mut e = json!({
                                "id": id,
                                "kind": "final",
                                "text": fin,
                                "timestamp": ts,
                            });
                            if is_prev {
                                e["previous_turn"] = json!(true);
                            }
                            entries.push(e);
                        }
                    }
                    "input_claimed" => {
                        let text = if payload["action"] == "interrupt_subagent" {
                            "已请求中断"
                        } else {
                            "已向终端发送输入"
                        };
                        entries.push(json!({
                            "id": id,
                            "kind": "notice",
                            "tone": "info",
                            "text": text,
                            "timestamp": ts,
                        }));
                    }
                    "input_ended" => {
                        if payload["sent"] == false {
                            entries.push(json!({
                                "id": id,
                                "kind": "notice",
                                "tone": "warn",
                                "text": "输入没有送达终端",
                                "timestamp": ts,
                            }));
                        }
                    }
                    "launch_failed" => {
                        let reason = payload["reason"].as_str().unwrap_or_default();
                        let text = if reason.is_empty() {
                            "启动失败".to_owned()
                        } else {
                            format!("启动失败：{reason}")
                        };
                        entries.push(json!({
                            "id": id,
                            "kind": "notice",
                            "tone": "error",
                            "text": text,
                            "timestamp": ts,
                        }));
                    }
                    "exit" => {
                        let code = payload["code"]
                            .as_i64()
                            .map(|c| c.to_string())
                            .unwrap_or_else(|| "未知".to_owned());
                        entries.push(json!({
                            "id": id,
                            "kind": "notice",
                            "tone": "info",
                            "text": format!("进程已退出，退出码 {code}"),
                            "timestamp": ts,
                        }));
                    }
                    "recovered" => {
                        entries.push(json!({
                            "id": id,
                            "kind": "notice",
                            "tone": "info",
                            "text": "服务重启后按原始记录核对，没有重发输入",
                            "timestamp": ts,
                        }));
                    }
                    other => {
                        let label = match other {
                            "spawn_queued" => "引擎已满，进入排队",
                            "feedback_started" => "拒绝并反馈",
                            "message_dropped" => "排队的后续消息没有送达",
                            "needs_takeover" => "控制者已解除，等待接管",
                            "handoff" => "已移交给新的控制者",
                            "queue_cancelled" => "排队已取消",
                            _ => other,
                        };
                        let extra = ["text", "content", "message"].iter().find_map(|k| {
                            payload[*k]
                                .as_str()
                                .map(str::trim)
                                .filter(|s| !s.is_empty())
                        });
                        let text = match extra {
                            Some(t) => format!("{label}：{t}"),
                            None => label.to_owned(),
                        };
                        entries.push(json!({
                            "id": id,
                            "kind": "notice",
                            "tone": "info",
                            "text": text,
                            "timestamp": ts,
                        }));
                    }
                }
            }
            Row::Item(item) => {
                let id = format!("i{}:{}", item.seq, item.item_key);
                let ts = (item.at_ms as f64) / 1000.0;
                match item.kind.as_str() {
                    "tool" => {
                        let mut tool = item.payload.clone();
                        // B8: Only tools belonging to the currently active unfinished turn may show `running`.
                        let is_active_turn = !settled
                            && item.instance == current_instance
                            && item.turn == current_turn
                            && !ended_turns.contains(&item.turn);
                        if tool["status"] == "running" && !is_active_turn {
                            tool["status"] = json!("unknown");
                        }
                        entries.push(json!({
                            "id": id,
                            "kind": "tool",
                            "timestamp": ts,
                            "tool": tool,
                        }));
                    }
                    "thinking" => {
                        if let Some(text) = item.payload["text"]
                            .as_str()
                            .filter(|s| !s.trim().is_empty())
                        {
                            entries.push(json!({
                                "id": id,
                                "kind": "thinking",
                                "text": text,
                                "timestamp": ts,
                            }));
                        }
                    }
                    "assistant" => {
                        if let Some(text) = item.payload["text"]
                            .as_str()
                            .filter(|s| !s.trim().is_empty())
                        {
                            let norm = norm_compare(text);
                            let item_digest = item.payload["digest"].as_str();
                            let dup_turn = finals_by_turn
                                .get(&(item.instance.clone(), item.turn.clone()))
                                .is_some_and(|list| {
                                    list.iter().any(|(f_norm, f_dig)| {
                                        *f_norm == norm
                                            || item_digest.is_some_and(|d| d == f_dig.as_str())
                                    })
                                });
                            if !dup_turn {
                                entries.push(json!({
                                    "id": id,
                                    "kind": "assistant",
                                    "text": text,
                                    "timestamp": ts,
                                }));
                            }
                        }
                    }
                    "user" => {
                        if let Some(text) = item.payload["text"]
                            .as_str()
                            .filter(|s| !s.trim().is_empty())
                        {
                            // R3-2: Confirmed direct TUI input is exempt from Hub echo suppression.
                            let is_direct = item.payload["direct"] == true;
                            if is_direct
                                || !consume_turn_hub_echo(
                                    &mut pending_hub_echoes,
                                    &item.instance,
                                    &item.turn,
                                    text,
                                )
                            {
                                entries.push(json!({
                                    "id": id,
                                    "kind": "parent",
                                    "origin": "user",
                                    "text": text,
                                    "timestamp": ts,
                                }));
                            }
                        }
                    }
                    _ => {}
                }
            }
        }
    }

    // Pre-upgrade compatibility fallback: sessions created before `transcript_items` existed
    // may still carry `insights.recent_actions`; project them so they show tool activity immediately.
    if items.is_empty() && skipped_items == 0 {
        if let Some(actions) = insights["recent_actions"].as_array().filter(|a| !a.is_empty()) {
            let same_turn = insights["session_instance"].as_str() == Some(current_instance)
                && insights["turn_id"].as_str() == Some(current_turn)
                && !ended_turns.contains(current_turn);
            for (idx, a) in actions.iter().enumerate() {
                let cid = a["call_id"].as_str().unwrap_or("");
                let name = a["tool"].as_str().unwrap_or("tool");
                let input = pretty_tool_input(&a["input"]);
                let output = tool_output_text(&a["output"]);
                let title = tool_title(&a["input"], &input, "");
                let status = match a["status"].as_str() {
                    Some("completed") => "ok",
                    Some("failed") => "error",
                    Some("pending") if !settled && same_turn => "running",
                    _ => "unknown",
                };
                entries.push(json!({
                    "id": format!("ra:{idx}:{cid}"),
                    "kind": "tool",
                    "timestamp": null,
                    "tool": {
                        "call_id": cid,
                        "name": name,
                        "title": title,
                        "input": input,
                        "output": output,
                        "status": status,
                    },
                }));
            }
        }
    }

    if !task.trim().is_empty() {
        entries.insert(
            0,
            json!({
                "id": "task",
                "kind": "task",
                "text": clip_text(&strip_hub_task_suffixes(task), PROMPT_LIMIT),
                "timestamp": started_at_ms.map(|ms| (ms as f64) / 1000.0),
            }),
        );
    }

    if engine == "pwsh"
        && !matches!(session_view["status"].as_str(), Some("queued" | "starting"))
    {
        let at = usize::from(!task.trim().is_empty());
        entries.insert(
            at,
            json!({
                "id": "steps",
                "kind": "notice",
                "tone": "info",
                "text": "这是 PowerShell 会话，请在「终端」里操作。",
                "timestamp": null,
            }),
        );
    }

    if let Some(req) = pending_request {
        if let Some(rid) = req["request_id"].as_str() {
            let waiting_on = pending_waiting_on.unwrap_or("parent");
            let card = json!({
                "id": rid,
                "kind": "interaction",
                "timestamp": req["at_ms"].as_i64().map(|ms| (ms as f64) / 1000.0),
                "pending": waiting_on == "parent",
                "waiting_on": waiting_on,
                "request": req,
            });
            if let Some(pos) = entries.iter().position(|e| e["id"] == rid) {
                entries[pos] = card;
            } else {
                entries.push(card);
            }
        }
    }

    if let Some(fin) = session_view["final_response"]
        .as_str()
        .filter(|s| !s.trim().is_empty())
    {
        let has_final = entries
            .iter()
            .any(|e| e["kind"] == "final" && e["text"].as_str() == Some(fin));
        if !has_final {
            entries.push(json!({
                "id": "final",
                "kind": "final",
                "text": fin,
                "timestamp": ended_at_ms.map(|ms| (ms as f64) / 1000.0),
            }));
        }
    }

    if let Some(err) = session_view["error"].as_str().filter(|s| !s.is_empty()) {
        let detail = session_view["error_detail"]
            .as_str()
            .filter(|s| !s.is_empty());
        if let Some(last_err) = entries
            .iter_mut()
            .rev()
            .find(|e| e["kind"] == "notice" && e["end_code"].as_str() == Some(err))
        {
            if let Some(d) = detail {
                last_err["error_detail"] = json!(d);
            }
        } else {
            entries.push(json!({
                "id": "error",
                "kind": "notice",
                "tone": "error",
                "end_code": err,
                "error_detail": detail,
                "text": err,
                "timestamp": ended_at_ms.map(|ms| (ms as f64) / 1000.0),
            }));
        }
    }

    let local_hidden = entries.len().saturating_sub(limit);
    let page = if local_hidden > 0 {
        entries.split_off(local_hidden)
    } else {
        entries
    };
    let hidden_count = skipped_items.saturating_add(local_hidden);

    json!({
        "v": 1,
        "session_id": session_view["session_id"],
        "session_instance": session_view["session_instance"],
        "revision": session_view["revision"],
        "engine": engine,
        "status": session_view["status"],
        "error": session_view["error"],
        "error_detail": session_view["error_detail"],
        "archived": session_view["archived"],
        "version": version,
        "context_window": insights["context_window"],
        "pending_request": pending_request,
        "pending_waiting_on": pending_waiting_on,
        "entries": page,
        "hidden_count": hidden_count,
        "has_more": hidden_count > 0,
        "limit": limit,
    })
}

/// Build the structured feed shape for imported `legacy_*` v1.3.7 archive records (B6).
/// Merges `events` (`worker_events`), `records.tool_calls`, `records.intermediate_messages`,
/// and `records.approval_reviews` in chronological order without creating actionable pending cards.
pub(crate) fn build_legacy_feed(archive: &Value, limit: usize, since: Option<&str>) -> Value {
    let sid = archive["session_id"].as_str().unwrap_or_default();
    let version = format!("legacy:{sid}:{limit}");
    if since == Some(version.as_str()) {
        return json!({"v": 1, "session_id": sid, "unchanged": true, "version": version});
    }
    let records = &archive["records"];
    let events = archive["events"].as_array().map(Vec::as_slice).unwrap_or(&[]);
    let tool_calls = records["tool_calls"]
        .as_array()
        .map(Vec::as_slice)
        .unwrap_or(&[]);
    let intermediate_messages = records["intermediate_messages"]
        .as_array()
        .map(Vec::as_slice)
        .unwrap_or(&[]);
    let approval_reviews = records["approval_reviews"]
        .as_array()
        .map(Vec::as_slice)
        .unwrap_or(&[]);

    // Map historical approval review outcomes by request_id.
    let mut review_by_req: HashMap<String, &Value> = HashMap::new();
    for rev in approval_reviews {
        if let Some(rid) = rev["request_id"].as_str().filter(|s| !s.is_empty()) {
            review_by_req.insert(rid.to_owned(), rev);
        }
    }

    let final_digest = archive["final_response"]
        .as_str()
        .filter(|s| !s.trim().is_empty())
        .map(norm_hash_str);
    let task_norm = archive["task"]
        .as_str()
        .map(norm_compare)
        .filter(|s| !s.is_empty());

    struct LegacyEventTool {
        timeline_idx: usize,
        call_id: String,
        name_lc: String,
        full_input_digest: String,
        at_ms: i64,
        matched: bool,
    }
    struct LegacyEventMsg {
        full_msg_digest: String,
        at_ms: i64,
        matched: bool,
    }

    let mut timeline: Vec<(i64, u8, i64, Value)> = Vec::new();
    let mut open_tools: Vec<(String, String, usize)> = Vec::new(); // (call_id, name, timeline_idx)
    let mut event_tools: Vec<LegacyEventTool> = Vec::new();
    let mut event_msgs: Vec<LegacyEventMsg> = Vec::new();
    let mut started_at: Option<f64> = None;
    let mut ended_at: Option<f64> = None;

    for ev in events {
        let kind = ev["kind"].as_str().unwrap_or_default();
        let seq = ev["seq"].as_i64().unwrap_or(0);
        let at_ms = ev["at_ms"]
            .as_i64()
            .or_else(|| parse_ts_ms(&ev["payload"]["timestamp"]))
            .unwrap_or(0);
        let ts = if at_ms > 0 {
            Some((at_ms as f64) / 1000.0)
        } else {
            None
        };
        if started_at.is_none() && ts.is_some() {
            started_at = ts;
        }
        if ts.is_some() {
            ended_at = ts;
        }
        let payload = &ev["payload"];
        let content = payload["content"].as_str().unwrap_or_default();
        let data = payload
            .get("data")
            .filter(|v| v.is_object())
            .cloned()
            .or_else(|| {
                payload["data_json"]
                    .as_str()
                    .and_then(|s| serde_json::from_str::<Value>(s).ok())
            })
            .unwrap_or(Value::Null);

        match kind {
            "tool_call" => {
                if data["step_marker"] == true {
                    continue;
                }
                let (leg_name, leg_body) = split_legacy(content);
                if data.is_null() && leg_name == "llm_inference" {
                    continue;
                }
                let name = data["tool"]
                    .as_str()
                    .filter(|s| !s.is_empty())
                    .unwrap_or(if leg_name.is_empty() { "tool" } else { leg_name });
                let raw_in = if !data["input"].is_null() {
                    data["input"].clone()
                } else {
                    json!(leg_body)
                };
                let input = pretty_tool_input(&raw_in);
                let title = tool_title(&raw_in, &input, data["title"].as_str().unwrap_or_default());
                let ev_meta = if payload["files_changed"].is_array() {
            let mut m = data.as_object().cloned().unwrap_or_default();
            m.entry("files_changed".to_owned())
                .or_insert_with(|| payload["files_changed"].clone());
            Value::Object(m)
        } else {
            data.clone()
        };
        let ev_info = extract_tool_evidence(name, Some(&raw_in), None, Some(&ev_meta));
                let call_id = data["call_id"].as_str().unwrap_or_default().to_owned();
                let mut tool = json!({
                    "name": clean(name),
                    "title": title,
                    "input": input,
                    "output": "",
                    "status": "unknown",
                    "started_at": ts,
                    "ended_at": null,
                });
                if let Some(diff) = ev_info.diff {
                    tool["diff"] = diff;
                }
                if !ev_info.files_changed.is_empty() {
                    tool["files_changed"] = json!(ev_info.files_changed);
                }
                let raw_in_unclipped = raw_value_for_digest(&raw_in);
                let idx = timeline.len();
                event_tools.push(LegacyEventTool {
                    timeline_idx: idx,
                    call_id: call_id.clone(),
                    name_lc: name.to_ascii_lowercase(),
                    full_input_digest: norm_hash_str(&raw_in_unclipped),
                    at_ms,
                    matched: false,
                });
                timeline.push((
                    at_ms,
                    0,
                    seq,
                    json!({"id": format!("tool:{seq}"), "kind": "tool", "timestamp": ts, "tool": tool}),
                ));
                open_tools.push((call_id, name.to_owned(), idx));
            }
            "tool_result" => {
                let (leg_name, leg_body) = split_legacy(content);
                let call_id = data["call_id"].as_str().unwrap_or_default();
                let name = data["tool"]
                    .as_str()
                    .filter(|s| !s.is_empty())
                    .unwrap_or(if leg_name.starts_with("call_") { "" } else { leg_name });
                let raw_out = if !data["output"].is_null() {
                    data["output"].clone()
                } else {
                    json!(leg_body)
                };
                let output = tool_output_text(&raw_out);
                let pos = if !call_id.is_empty() {
                    open_tools.iter().position(|(c, _, _)| c == call_id)
                } else {
                    None
                }
                .or_else(|| {
                    if !name.is_empty() {
                        open_tools.iter().position(|(c, n, _)| n == name && c.is_empty())
                    } else {
                        None
                    }
                })
                .or_else(|| {
                    if call_id.is_empty() {
                        open_tools.iter().position(|(c, _, _)| c.is_empty())
                    } else {
                        None
                    }
                });
                let failed = data["ok"] == false
                    || data["is_error"] == true
                    || data["exit_code"].as_i64().is_some_and(|c| c != 0);
                let status = if failed { "error" } else { "ok" };
                if let Some(p) = pos {
                    let (_, _, entry_idx) = open_tools.remove(p);
                    timeline[entry_idx].3["tool"]["output"] = json!(output);
                    timeline[entry_idx].3["tool"]["status"] = json!(status);
                    timeline[entry_idx].3["tool"]["ended_at"] = json!(ts);
                    if failed {
                        if let Some(m) = timeline[entry_idx].3["tool"].as_object_mut() {
                            m.remove("files_changed");
                        }
                    }
                } else {
                    timeline.push((
                        at_ms,
                        0,
                        seq,
                        json!({
                            "id": format!("tool:{seq}"),
                            "kind": "tool",
                            "timestamp": ts,
                            "tool": {
                                "name": if name.is_empty() { "tool" } else { name },
                                "title": "",
                                "input": "",
                                "output": output,
                                "status": status,
                                "started_at": ts,
                                "ended_at": ts,
                            },
                        }),
                    ));
                }
            }
            "reasoning" => {
                let text = data["reasoning"].as_str().unwrap_or(content);
                let clipped = clip_text(text, THINKING_LIMIT);
                if !clipped.is_empty() {
                    timeline.push((
                        at_ms,
                        0,
                        seq,
                        json!({
                            "id": format!("think:{seq}"),
                            "kind": "thinking",
                            "text": clipped,
                            "timestamp": ts,
                        }),
                    ));
                }
            }
            "progress" | "message" | "message_to_parent" | "assistant_message" => {
                let text_src = payload["text"]
                    .as_str()
                    .filter(|s| !s.trim().is_empty())
                    .unwrap_or(content);
                let clipped = clip_text(text_src, ASSISTANT_LIMIT);
                if !clipped.is_empty() {
                    let msg_digest = norm_hash_str(text_src);
                    if final_digest.as_deref() != Some(msg_digest.as_str()) {
                        event_msgs.push(LegacyEventMsg {
                            full_msg_digest: msg_digest,
                            at_ms,
                            matched: false,
                        });
                        timeline.push((
                            at_ms,
                            0,
                            seq,
                            json!({
                                "id": format!("msg:{seq}"),
                                "kind": "assistant",
                                "text": clipped,
                                "timestamp": ts,
                            }),
                        ));
                    }
                }
            }
            "user_message" => {
                let clipped = clip_text(&strip_hub_task_suffixes(content), PROMPT_LIMIT);
                if !clipped.is_empty()
                    && task_norm.as_deref() != Some(norm_compare(&clipped).as_str())
                {
                    timeline.push((
                        at_ms,
                        0,
                        seq,
                        json!({
                            "id": format!("user:{seq}"),
                            "kind": "parent",
                            "origin": "user",
                            "text": clipped,
                            "timestamp": ts,
                        }),
                    ));
                }
            }
            "approval_request" | "question" => {
                let rid = payload["request_id"]
                    .as_str()
                    .filter(|s| !s.is_empty())
                    .map(str::to_owned)
                    .unwrap_or_else(|| format!("ask:{seq}"));
                let tool_name = data["tool"].as_str().unwrap_or_default();
                let cmd = data["input"]["command"]
                    .as_str()
                    .or_else(|| data["command"].as_str())
                    .filter(|s| !s.trim().is_empty())
                    .unwrap_or(content);
                let req = json!({
                    "request_id": rid,
                    "session_id": sid,
                    "tool": tool_name,
                    "command": clean(cmd),
                    "options": if kind == "question" { json!(["answer"]) } else { json!(["approve", "deny"]) },
                    "at_ms": at_ms,
                });
                let mut entry = json!({
                    "id": rid,
                    "kind": "interaction",
                    "timestamp": ts,
                    "pending": false,
                    "request": req,
                });
                if let Some(rev) = review_by_req.get(&rid) {
                    let dec = rev["decision"].as_str().unwrap_or_default();
                    let approved = dec.starts_with("approve");
                    if !dec.is_empty() {
                        entry["claim"] = json!({
                            "decision": if dec == "approve_once" { "approve" } else { dec },
                        });
                        entry["resolution_state"] = json!("resolved");
                        entry["approved"] = json!(approved);
                        entry["resolution_ts"] = rev["decided_at"].clone();
                    }
                }
                timeline.push((at_ms, 0, seq, entry));
            }
            "exited" | "session_exited" | "terminated" | "crashed" | "turn_aborted" | "error"
            | "resumed" | "delivery_failed" => {
                let (tone, label) = match kind {
                    "crashed" => ("error", "进程异常退出"),
                    "error" => ("error", "错误"),
                    "delivery_failed" => ("error", "消息投递失败"),
                    "terminated" => ("warn", "会话已终止"),
                    "turn_aborted" => ("warn", "本轮已中断"),
                    "resumed" => ("info", "会话已恢复"),
                    "session_exited" => ("info", "会话已结束"),
                    _ => ("info", "进程已结束"),
                };
                let extra = clip_text(content, 500);
                let text = if extra.is_empty() {
                    label.to_owned()
                } else {
                    format!("{label}：{extra}")
                };
                timeline.push((
                    at_ms,
                    0,
                    seq,
                    json!({
                        "id": format!("e{seq}"),
                        "kind": "notice",
                        "tone": tone,
                        "text": text,
                        "timestamp": ts,
                    }),
                ));
            }
            _ => {}
        }
    }

    // Merge imported `records.tool_calls` using one-to-one occurrence matching (R2-5):
    // match by call_id or exact normalized name+input (closest timestamp), backfill missing
    // result evidence into matched call-only worker events, and keep all unmatched records.
    for (idx, tc) in tool_calls.iter().enumerate() {
        let name = tc["tool_name"].as_str().unwrap_or("tool");
        let name_lc = name.to_ascii_lowercase();
        let raw_in = &tc["input_summary"];
        let input = pretty_tool_input(raw_in);
        let tc_input_digest = norm_hash_str(&raw_value_for_digest(raw_in));
        let tc_call_id = tc["call_id"].as_str().unwrap_or_default();
        let at_ms = parse_ts_ms(&tc["timestamp"]).unwrap_or(0);
        let ts = if at_ms > 0 {
            Some((at_ms as f64) / 1000.0)
        } else {
            None
        };
        if started_at.is_none() && ts.is_some() {
            started_at = ts;
        }
        let output = tool_output_text(&tc["output_summary"]);
        let status = match tc["status"].as_str().unwrap_or_default().to_ascii_lowercase().as_str() {
            "completed" | "ok" | "success" => "ok",
            "failed" | "error" | "denied" => "error",
            _ => "unknown",
        };
        let title = tool_title(raw_in, &input, "");
        let ev_info = extract_tool_evidence(name, Some(raw_in), Some(&tc["output_summary"]), None);

        // R3-3: Never fall back to name+input matching when both records have conflicting
        // non-empty native IDs; compare unclipped normalized input digests before presentation clip.
        let matched_idx = if !tc_call_id.is_empty() {
            event_tools
                .iter()
                .position(|et| !et.matched && et.call_id == tc_call_id)
        } else {
            None
        }
        .or_else(|| {
            event_tools
                .iter()
                .enumerate()
                .filter(|(_, et)| {
                    let id_conflict = !tc_call_id.is_empty()
                        && !et.call_id.is_empty()
                        && et.call_id != tc_call_id;
                    !et.matched
                        && !id_conflict
                        && et.name_lc == name_lc
                        && et.full_input_digest == tc_input_digest
                })
                .min_by_key(|(_, et)| (et.at_ms - at_ms).abs())
                .map(|(i, _)| i)
        });

        if let Some(ei) = matched_idx {
            event_tools[ei].matched = true;
            let t_idx = event_tools[ei].timeline_idx;
            if let Some(existing) = timeline[t_idx].3["tool"].as_object_mut() {
                if existing.get("status").and_then(Value::as_str) == Some("unknown")
                    && status != "unknown"
                {
                    existing.insert("status".into(), json!(status));
                    if status == "error" {
                        existing.remove("files_changed");
                    }
                }
                if existing
                    .get("output")
                    .and_then(Value::as_str)
                    .map_or(true, str::is_empty)
                    && !output.is_empty()
                {
                    existing.insert("output".into(), json!(output));
                }
                if existing.get("diff").is_none() {
                    if let Some(diff) = ev_info.diff {
                        existing.insert("diff".into(), diff);
                    }
                }
                if existing.get("ended_at").map_or(true, Value::is_null) && ts.is_some() {
                    existing.insert("ended_at".into(), json!(ts));
                }
                if existing.get("status").and_then(Value::as_str) != Some("error")
                    && !ev_info.files_changed.is_empty()
                {
                    let old_files: Vec<String> = existing
                        .get("files_changed")
                        .and_then(Value::as_array)
                        .into_iter()
                        .flatten()
                        .filter_map(Value::as_str)
                        .map(str::to_owned)
                        .collect();
                    let combined = dedup_paths(&[old_files, ev_info.files_changed]);
                    if !combined.is_empty() {
                        existing.insert("files_changed".into(), json!(combined));
                    }
                }
            }
            continue;
        }

        let mut tool = json!({
            "name": clean(name),
            "title": title,
            "input": input,
            "output": output,
            "status": status,
            "started_at": ts,
            "ended_at": ts,
        });
        if let Some(diff) = ev_info.diff {
            tool["diff"] = diff;
        }
        if status != "error" && !ev_info.files_changed.is_empty() {
            tool["files_changed"] = json!(ev_info.files_changed);
        }
        let row_id = tc["id"].as_i64().unwrap_or(idx as i64);
        timeline.push((
            at_ms,
            1,
            row_id,
            json!({
                "id": format!("ltc:{row_id}"),
                "kind": "tool",
                "timestamp": ts,
                "tool": tool,
            }),
        ));
    }

    // Merge imported `records.intermediate_messages` using one-to-one unclipped digest matching (R3-3).
    for (idx, msg) in intermediate_messages.iter().enumerate() {
        if msg["source"].as_str() == Some("parent_approval_proxy") {
            continue;
        }
        let raw_content = msg["content"].as_str().unwrap_or_default();
        let clipped = clip_text(raw_content, ASSISTANT_LIMIT);
        if clipped.is_empty() {
            continue;
        }
        let msg_digest = norm_hash_str(raw_content);
        if final_digest.as_deref() == Some(msg_digest.as_str()) {
            continue;
        }
        let at_ms = parse_ts_ms(&msg["timestamp"]).unwrap_or(0);
        if let Some(mi) = event_msgs
            .iter()
            .enumerate()
            .filter(|(_, em)| !em.matched && em.full_msg_digest == msg_digest)
            .min_by_key(|(_, em)| (em.at_ms - at_ms).abs())
            .map(|(i, _)| i)
        {
            event_msgs[mi].matched = true;
            continue;
        }
        let ts = if at_ms > 0 {
            Some((at_ms as f64) / 1000.0)
        } else {
            None
        };
        let row_id = msg["id"].as_i64().unwrap_or(idx as i64);
        timeline.push((
            at_ms,
            2,
            row_id,
            json!({
                "id": format!("lim:{row_id}"),
                "kind": "assistant",
                "text": clipped,
                "timestamp": ts,
            }),
        ));
    }

    timeline.sort_by_key(|&(at_ms, src, seq, _)| (at_ms, src, seq));
    let mut entries: Vec<Value> = timeline.into_iter().map(|(_, _, _, v)| v).collect();

    if let Some(task) = archive["task"].as_str().filter(|s| !s.trim().is_empty()) {
        entries.insert(
            0,
            json!({
                "id": "task",
                "kind": "task",
                "text": clip_text(&strip_hub_task_suffixes(task), PROMPT_LIMIT),
                "timestamp": started_at,
            }),
        );
    }
    if let Some(fin) = archive["final_response"]
        .as_str()
        .filter(|s| !s.trim().is_empty())
    {
        entries.push(json!({
            "id": "final",
            "kind": "final",
            "text": fin,
            "timestamp": ended_at,
        }));
    }

    let total = entries.len();
    let hidden_count = total.saturating_sub(limit);
    let page = if hidden_count > 0 {
        entries.split_off(hidden_count)
    } else {
        entries
    };

    json!({
        "v": 1,
        "session_id": sid,
        "session_instance": archive["session_instance"],
        "revision": archive["revision"],
        "engine": archive["engine"],
        "status": archive["status"],
        "error": archive["error"],
        "error_detail": archive["error_detail"],
        "archived": true,
        "read_only": true,
        "version": version,
        "context_window": archive["context_window"],
        "pending_request": null,
        "pending_waiting_on": null,
        "entries": page,
        "hidden_count": hidden_count,
        "has_more": hidden_count > 0,
        "limit": limit,
    })
}

fn raw_value_for_digest(v: &Value) -> String {
    if let Some(s) = v.as_str() {
        return s.to_owned();
    }
    if v.is_null() {
        return String::new();
    }
    serde_json::to_string(v).unwrap_or_default()
}

fn split_legacy(content: &str) -> (&str, &str) {
    if let Some((head, body)) = content.split_once(": ") {
        if !head.is_empty() && !head.contains(' ') && head.len() <= 120 {
            return (head, body);
        }
    }
    ("", content)
}
