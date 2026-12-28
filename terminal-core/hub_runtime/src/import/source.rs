//! The frozen snapshot: `hub_state.db`, `wait_inbox.db`, `agent_profiles.json`, the optional
//! `engine_accounts.json`, `account_usage.db` and restart files, and the delivery receipts.
use super::{delivery::Delivery, inflate, io, sha, Object, Res, PREFIX};
use crate::contract::parse_object;
use rusqlite::{types::ValueRef, Connection, OpenFlags, Row};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::{
    fs::File,
    io::{Read, Seek},
    os::windows::fs::OpenOptionsExt,
    path::Path,
};

pub struct Table {
    pub name: &'static str,
    key: &'static str,
    /// SQL for the session a row belongs to.
    session: &'static str,
}

const fn table(name: &'static str, key: &'static str, session: &'static str) -> Table {
    Table { name, key, session }
}

const TARGET: &str = "coalesce(
    (SELECT o.session_id FROM hub_v2_objects o WHERE o.object_id=t.target_id),
    (SELECT s.session_id FROM sessions s WHERE s.session_id=t.target_id))";

pub const TABLES: [Table; 13] = [
    table("tool_calls", "id", "session_id"),
    table("intermediate_messages", "id", "session_id"),
    table("worker_events", "seq", "session_id"),
    table("approval_reviews", "review_id", "session_id"),
    table("approval_principles", "principle_id", "session_id"),
    table(
        "routing_reviews",
        "session_id,turn_id",
        "coalesce(launched_session_id,session_id)",
    ),
    table("hub_v2_objects", "object_id", "session_id"),
    table(
        "hub_v2_events",
        "seq",
        "(SELECT o.session_id FROM hub_v2_objects o WHERE o.object_id=t.object_id)",
    ),
    table("hub_v2_command_receipts", "actor,command_id", TARGET),
    table("hub_v2_command_events", "seq", TARGET),
    table(
        "hub_v2_command_audit",
        "event_seq",
        "(SELECT coalesce(
            (SELECT o.session_id FROM hub_v2_objects o WHERE o.object_id=e.target_id),
            (SELECT s.session_id FROM sessions s WHERE s.session_id=e.target_id))
            FROM hub_v2_command_events e WHERE e.seq=t.event_seq)",
    ),
    table("hub_v2_dispatch_pauses", "scope_kind,scope_id", "NULL"),
    table(
        "hub_v2_answer_claims",
        "session_id,instance,request_id",
        "session_id",
    ),
];

/// How an archived session ends. Any other status is a live or unknown one.
const ENDED: [&str; 6] = [
    "exited",
    "crashed",
    "terminated",
    "interrupted",
    "failed",
    "cancelled",
];

/// Everything that must have ended before the old Hub was stopped: table, session, filter.
const UNFINISHED: [(&str, &str, &str, &str); 7] = [
    (
        "hub_v2_objects",
        "session_id",
        "kind='task' AND state NOT IN ('completed','failed','cancelled')",
        "task is unfinished",
    ),
    (
        "hub_v2_objects",
        "session_id",
        "kind='request' AND state='open'",
        "approval or question is still open",
    ),
    (
        "hub_v2_command_pending",
        "session_id",
        "1",
        "command has no confirmed outcome",
    ),
    (
        "hub_v2_command_receipts",
        "coalesce((SELECT o.session_id FROM hub_v2_objects o WHERE o.object_id=target_id),target_id)",
        // Ending a session that had already exited stays unknown for good. The archive proves it.
        "state IN ('accepted','accepted_async','unknown_outcome') AND NOT (action='terminate_session'
            AND EXISTS(SELECT 1 FROM sessions s WHERE s.session_id=target_id))",
        "command has no confirmed outcome",
    ),
    (
        "approval_reviews",
        "session_id",
        // The answer of a parent is written once and stays sent.
        "state<>'answered' AND executed_state='sent'",
        "approval key was sent but never confirmed, start and stop the old Hub once more",
    ),
    (
        "approval_reviews",
        "session_id",
        "state IN ('queued','reviewing','approving')",
        "approval review is unfinished",
    ),
    (
        "routing_reviews",
        "session_id",
        "status='pending'",
        "routing review is unfinished",
    ),
];

/// Launch facts worth showing. Anything else (env, args, MCP headers, …) may hold a secret.
const LAUNCH: [&str; 14] = [
    "profile_id",
    "engine",
    "kind",
    "command",
    "model",
    "thinking_level",
    "cwd",
    "launch_source",
    "spawned_by",
    "approval_mode",
    "bypass_approvals",
    "routing_preset",
    "account_id",
    "initial_prompt",
];

/// The tables of `account_usage.db`.
const USAGE: [&str; 6] = [
    "session_usage_watermarks",
    "usage_events",
    "agy_usage_steps",
    "account_rate_limits",
    "account_cooldowns",
    "account_model_cooldowns",
];

pub enum Item<'a> {
    /// id, end time, summary, full image, zlib terminal text
    Session(&'a str, f64, &'a str, &'a str, Option<&'a [u8]>),
    /// kind, key, session id, image
    Record(&'a str, &'a str, Option<&'a str>, &'a str),
}

pub struct Source {
    pub files: Value,
    pub profiles: Object,
    pub accounts: Option<Object>,
    pub receipts: Vec<Value>,
    pub inbox: Connection,
    pub usage: Option<Connection>,
    state: Connection,
    restart: Vec<&'static str>,
    /// Open without write sharing: nobody can change the originals during the import.
    _held: Vec<File>,
}

impl Source {
    pub fn open(dir: &Path, receipts: &Path) -> Res<Self> {
        let (mut held, mut files) = (vec![], Object::new());
        let mut hold = |name: &str, path: &Path| -> Res<File> {
            // FILE_SHARE_READ
            let open = File::options().read(true).share_mode(1).open(path);
            let mut file = open.map_err(|e| format!("{name}: {e} (is the old Hub stopped?)"))?;
            let mut hash = Sha256::new();
            let size = io(name, std::io::copy(&mut file, &mut hash))?;
            io(name, file.rewind())?;
            files.insert(
                name.into(),
                json!({"sha256":format!("{:x}", hash.finalize()),"size":size}),
            );
            held.push(io(name, file.try_clone())?);
            Ok(file)
        };
        let mut database = |name: &str| -> Res<Connection> {
            let path = dir.join(name);
            hold(name, &path)?;
            for suffix in ["-wal", "-journal"] {
                let side = dir.join(format!("{name}{suffix}"));
                if side.metadata().is_ok_and(|m| m.len() > 0) {
                    return Err(format!(
                        "{name}{suffix} holds unsaved changes, stop the old Hub cleanly"
                    ));
                }
            }
            open_database(name, &path)
        };
        let state = database("hub_state.db")?;
        let inbox = database("wait_inbox.db")?;
        let known = |name: &str| TABLES.iter().any(|t| t.name == name);
        tables(&state, "hub_state.db", "sessions", |name| {
            known(name) || ["hub_v2_source", "hub_v2_command_pending"].contains(&name)
        })?;
        tables(&inbox, "wait_inbox.db", "wait_handles", |name| {
            name == "wait_inbox_events"
        })?;
        let name = "account_usage.db";
        let usage = match io(name, dir.join(name).try_exists())? {
            true => Some(database(name)?),
            false => None,
        };
        if let Some(db) = &usage {
            tables(db, name, "account_cooldowns", |name| USAGE.contains(&name))?;
        }
        let mut document = |name: &str, path: &Path| -> Res<Value> {
            let (mut raw, mut body) = (vec![], b"{\"root\":".to_vec());
            io(name, hold(name, path)?.read_to_end(&mut raw))?;
            body.extend(raw.strip_prefix(b"\xef\xbb\xbf").unwrap_or(&raw));
            body.push(b'}');
            let mut root = parse_object(&body).map_err(|_| format!("{name}: invalid JSON"))?;
            Ok(root["root"].take())
        };
        let object = |name: &str, value| match value {
            Value::Object(o) => Ok(o),
            _ => Err(format!("{name}: expected an object")),
        };
        let name = "agent_profiles.json";
        let profiles = object(name, document(name, &dir.join(name))?)?;
        let name = "engine_accounts.json";
        let path = dir.join(name);
        let accounts = match io(name, path.try_exists())? {
            true => Some(object(name, document(name, &path)?)?),
            false => None,
        };
        let Value::Array(receipts) = document("receipts", receipts)? else {
            return Err("receipts: expected a list".into());
        };
        let names = [
            "resume_on_start.json",
            "resume_on_start.taken.json",
            "resume_on_start.result.json",
        ];
        let mut found = [Value::Null, Value::Null, Value::Null];
        for (name, found) in names.into_iter().zip(&mut found) {
            let path = dir.join(name);
            if io(name, path.try_exists())? {
                *found = Value::Object(object(name, document(name, &path)?)?);
            }
        }
        let [request, taken, result] = found;
        // The next start would take a request, whatever it says. A taken one is answered by its
        // own flag or by the finished result of the same restart.
        let unfinished = result["completed"] == false;
        let id = |v: &Value| {
            v["restart_id"]
                .as_str()
                .filter(|id| !id.is_empty())
                .map(String::from)
        };
        let same = id(&taken).is_some() && id(&taken) == id(&result);
        let answered = taken.is_null() || taken["completed"] == true || same && !unfinished;
        let open = [!request.is_null(), !answered, unfinished];
        let restart = names.into_iter().zip(open).filter(|(_, open)| *open);
        let restart = restart.map(|(name, _)| name).collect();
        Ok(Self {
            files: Value::Object(files),
            profiles,
            accounts,
            receipts,
            inbox,
            usage,
            state,
            restart,
            _held: held,
        })
    }

    pub fn instance(&self) -> Res<Value> {
        let mut found = Value::Null;
        self.select("hub_v2_source", "instance", "1", |row| {
            found = row["instance"].clone();
        })?;
        Ok(found)
    }

    fn has(&self, table: &str) -> Res<bool> {
        let sql = "SELECT count(*)>0 FROM sqlite_schema WHERE type='table' AND name=?";
        io(table, self.state.query_row(sql, [table], |r| r.get(0)))
    }

    /// Reasons that forbid the import, except for missing deliveries.
    pub fn unfinished(&self) -> Res<Vec<String>> {
        let mut reasons: Vec<String> = self
            .restart
            .iter()
            .map(|name| format!("{name}: a restart still has sessions to resume"))
            .collect();
        self.sessions(|row, _| {
            let (id, status) = (text(&row, "session_id"), text(&row, "status"));
            let archived = row.get("archived_at").and_then(Value::as_f64);
            if !ENDED.contains(&status) || archived.is_none_or(|at| at <= 0.0) {
                reasons.push(format!("{id}: session is not archived (status {status:?})"));
            }
            Ok(())
        })?;
        for (table, session, filter, reason) in UNFINISHED {
            self.select(table, &format!("{session} AS session_id"), filter, |row| {
                reasons.push(format!("{}: {reason}", text(&row, "session_id")));
            })?;
        }
        Ok(reasons)
    }

    /// Rows of a table that an older database may not have.
    pub fn select(
        &self,
        table: &str,
        columns: &str,
        filter: &str,
        mut f: impl FnMut(Object),
    ) -> Res<()> {
        if !self.has(table)? {
            return Ok(());
        }
        let sql = format!("SELECT {columns} FROM {table} WHERE {filter}");
        each(&self.state, &sql, |row| {
            f(row);
            Ok(())
        })
    }

    /// Every session row as the old Hub showed it, with its terminal text apart.
    pub fn sessions(&self, mut f: impl FnMut(Object, Option<&[u8]>) -> Res<()>) -> Res<()> {
        let sql = "SELECT * FROM sessions ORDER BY session_id";
        let mut stmt = io("sessions", self.state.prepare(sql))?;
        let mut rows = io("sessions", stmt.query([]))?;
        while let Some(row) = io("sessions", rows.next())? {
            let (mut session, terminal) = object(row, Some("scrollback"))?;
            own_answer(&mut session);
            f(session, terminal)?;
        }
        Ok(())
    }

    pub fn counts(&self) -> Res<Vec<(&'static str, i64)>> {
        let names = std::iter::once("sessions").chain(TABLES.iter().map(|t| t.name));
        names
            .map(|name| {
                if !self.has(name)? {
                    return Ok((name, 0));
                }
                let sql = format!("SELECT count(*) FROM {name}");
                Ok((
                    name,
                    io(name, self.state.query_row(&sql, [], |r| r.get(0)))?,
                ))
            })
            .collect()
    }

    /// Everything to store, always in the same order.
    pub fn walk(&self, deliveries: &[Delivery], f: &mut dyn FnMut(Item) -> Res<()>) -> Res<()> {
        self.sessions(|row, terminal| {
            let id = text(&row, "session_id").to_owned();
            if id.is_empty() {
                return Err("sessions: a row has no session_id".into());
            }
            if let Some(blob) = terminal {
                inflate(blob).map_err(|e| format!("{id}: {e}"))?;
            }
            let (ended, summary, image) = session(row);
            f(Item::Session(
                &id,
                ended,
                &summary.to_string(),
                &image.to_string(),
                terminal,
            ))
        })?;
        for table in &TABLES {
            if !self.has(table.name)? {
                continue;
            }
            let sql = format!(
                "SELECT {} AS _session,t.* FROM {} t ORDER BY {}",
                table.session, table.name, table.key
            );
            each(&self.state, &sql, |mut row| {
                let session = row.remove("_session");
                let key: Vec<_> = table.key.split(',').map(|k| row[k].clone()).collect();
                f(Item::Record(
                    table.name,
                    &Value::Array(key).to_string(),
                    session.as_ref().and_then(Value::as_str),
                    &Value::Object(row).to_string(),
                ))
            })?;
        }
        for d in deliveries {
            f(Item::Record(
                "deliveries",
                &d.key,
                Some(&d.session),
                &d.image.to_string(),
            ))?;
        }
        Ok(())
    }
}

fn open_database(name: &str, path: &Path) -> Res<Connection> {
    let path = path.to_str().ok_or("--source: path is not Unicode")?;
    let mut uri = String::from("file:///");
    for ch in path.replace('\\', "/").chars() {
        match ch {
            '%' | '?' | '#' => uri += &format!("%{:02x}", ch as u32),
            _ => uri.push(ch),
        }
    }
    uri += "?mode=ro&immutable=1";
    let flags = OpenFlags::SQLITE_OPEN_READ_ONLY
        | OpenFlags::SQLITE_OPEN_URI
        | OpenFlags::SQLITE_OPEN_NO_MUTEX;
    let db = io(name, Connection::open_with_flags(uri, flags))?;
    let verdict: String = io(
        name,
        db.query_row("PRAGMA integrity_check(1)", [], |r| r.get(0)),
    )?;
    match verdict.as_str() {
        "ok" => Ok(db),
        _ => Err(format!("{name}: damaged database: {verdict}")),
    }
}

/// An unknown table or version means this importer would drop data without noticing.
fn tables(db: &Connection, file: &str, needed: &str, known: impl Fn(&str) -> bool) -> Res<()> {
    let version: i64 = io(file, db.query_row("PRAGMA user_version", [], |r| r.get(0)))?;
    let mut found = false;
    let sql = "SELECT name FROM sqlite_schema WHERE type='table' AND name NOT LIKE 'sqlite~_%' ESCAPE '~'";
    each(db, sql, |row| match text(&row, "name") {
        name if name == needed => {
            found = true;
            Ok(())
        }
        name if known(name) => Ok(()),
        name => Err(format!("{file}: unknown table {name}")),
    })?;
    if version != 0 || !found {
        return Err(format!("{file}: not a database of the old Hub"));
    }
    Ok(())
}

pub fn each(db: &Connection, sql: &str, mut f: impl FnMut(Object) -> Res<()>) -> Res<()> {
    let mut stmt = io("read", db.prepare(sql))?;
    let mut rows = io("read", stmt.query([]))?;
    while let Some(row) = io("read", rows.next())? {
        f(object(row, None)?.0)?;
    }
    Ok(())
}

/// A row as JSON. Only the column named `blob` may hold bytes.
fn object<'a>(row: &'a Row, blob: Option<&str>) -> Res<(Object, Option<&'a [u8]>)> {
    let (mut out, mut bytes) = (Object::new(), None);
    let names = row.as_ref().column_names();
    for (i, name) in names.into_iter().enumerate() {
        let value = match io(name, row.get_ref(i))? {
            ValueRef::Null => Value::Null,
            ValueRef::Integer(n) => json!(n),
            ValueRef::Real(n) if n.is_finite() => json!(n),
            ValueRef::Text(raw) => json!(io(name, std::str::from_utf8(raw))?),
            ValueRef::Blob(raw) if blob == Some(name) => {
                bytes = Some(raw);
                continue;
            }
            _ => return Err(format!("{name}: unexpected value type")),
        };
        out.insert(name.into(), value);
    }
    Ok((out, bytes))
}

pub fn text<'a>(row: &'a Object, name: &str) -> &'a str {
    row.get(name).and_then(Value::as_str).unwrap_or("")
}

/// Older builds kept the answer of an earlier turn on a session that then failed. The old Hub
/// corrected that on every read, see `get_session_record`.
fn own_answer(row: &mut Object) {
    let reported = row.get("completion_reported").and_then(Value::as_i64);
    let stale = match text(row, "status") {
        "crashed" | "terminated" | "interrupted" | "failed" | "cancelled" => {
            reported.unwrap_or(0) == 0
        }
        "exited" => reported == Some(0),
        _ => false,
    };
    if stale && !text(row, "final_response").is_empty() {
        let answer = row.insert("final_response".into(), Value::Null);
        let source = row.insert("final_response_source".into(), Value::Null);
        if text(row, "previous_turn_answer").is_empty() {
            row.insert("previous_turn_answer".into(), answer.unwrap_or_default());
            row.insert(
                "previous_turn_answer_source".into(),
                source.unwrap_or_default(),
            );
        }
        row.insert("previous_turn_id".into(), Value::Null);
    }
}

pub fn millis(seconds: &Value) -> Value {
    seconds
        .as_f64()
        .map_or(Value::Null, |s| json!((s * 1000.0).round() as i64))
}

pub fn engine(row: &Object, id: &str) -> String {
    let named = text(row, "engine").to_lowercase();
    if !named.is_empty() {
        return named;
    }
    let id = id.to_lowercase();
    let known = super::settings::ENGINES.iter().find(|e| id.starts_with(*e));
    known.map_or("generic", |e| e).into()
}

fn session(mut row: Object) -> (f64, Value, Value) {
    let first = |names: &[&str]| {
        let mut found = names.iter().filter_map(|n| row.get(*n)?.as_f64());
        found.find(|t| *t > 0.0)
    };
    let ended = first(&["ended_at", "archived_at", "updated_at", "created_at"]).unwrap_or(0.0);
    let (id, status) = (text(&row, "session_id"), text(&row, "status"));
    let answered = !text(&row, "final_response").is_empty();
    let broken = ["error", "aborted"].contains(&text(&row, "last_turn_outcome"));
    let get = |name: &str| row.get(name).cloned().unwrap_or_default();
    let summary = json!({
        "v":1,"session_id":format!("{PREFIX}{id}"),"legacy_session_id":id,
        "archived":true,"read_only":true,"resumable":false,"queue":null,
        "agent_type":get("profile_id"),"engine":engine(&row, text(&row, "profile_id")),
        "model":get("effective_model"),"thinking_level":get("effective_thinking_level"),
        "title":get("title"),"cwd":get("cwd"),"task":get("last_task"),"turn_id":get("turn_id"),
        "status":if !broken && (answered || status == "exited") {"done"} else {"failed"},
        "legacy_status":status,"exit_code":get("exit_code"),
        "created_at_ms":millis(&get("created_at")),"ended_at_ms":millis(&json!(ended)),
    });
    let mut withheld = vec![];
    for name in ["wait_handle", "conversation_ref"] {
        if row.remove(name).is_some_and(|v| !v.is_null() && v != "") {
            withheld.push(name.to_owned());
        }
    }
    if let Some(Value::String(raw)) = row.remove("profile_snapshot") {
        match serde_json::from_str(&raw) {
            Ok(Value::Object(mut launch)) => {
                launch.retain(|name, value| {
                    let keep = LAUNCH.contains(&name.as_str());
                    if !keep && !value.is_null() {
                        withheld.push(format!("launch.{name}"));
                    }
                    keep
                });
                row.insert("launch".into(), Value::Object(launch));
            }
            _ => withheld.push("launch".into()),
        }
    }
    row.insert("withheld".into(), json!(withheld));
    for (from, to) in [
        ("files_changed_json", "files_changed"),
        ("context_window_json", "context_window"),
        ("last_turn_error_json", "last_turn_error"),
        ("parent_messages", "parent_messages"),
    ] {
        if let Some(value) = row.remove(from) {
            let parsed = value
                .as_str()
                .and_then(|raw| serde_json::from_str(raw).ok());
            row.insert(to.into(), parsed.unwrap_or(value));
        }
    }
    (ended, summary, Value::Object(row))
}

/// Proof of a value that must not be stored itself.
pub fn digest(value: &str) -> Value {
    match value {
        "" => Value::Null,
        _ => json!(sha(value.as_bytes())),
    }
}
