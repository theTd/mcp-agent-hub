//! The state, delivery intent, receipt and event share one commit boundary.
#[path = "control.rs"]
mod control;

use crate::{
    contract::*,
    desktop::{self, Report, Summary},
    engines::Refusal,
    policy::ledger,
    routing::Quota,
};
use rusqlite::{params, Connection, OptionalExtension, Transaction};
use serde::Deserialize;
use serde_json::{json, Value};
use std::{
    collections::HashMap,
    path::Path,
    sync::{Arc, Mutex},
    time::Duration,
};
use tokio::sync::watch;

/// A receiver is allocated only for live handles. Closing the sender also wakes
/// waiters, who always reread the committed state.
#[derive(Clone)]
pub struct Signals {
    handles: Arc<Mutex<HashMap<String, watch::Sender<i64>>>>,
    /// The latest event of any session.
    pub seq: watch::Sender<i64>,
}
impl Default for Signals {
    fn default() -> Self {
        Self {
            handles: Arc::default(),
            seq: watch::channel(0).0,
        }
    }
}
impl Signals {
    pub fn listen(&self, handle: &str) -> Option<watch::Receiver<i64>> {
        self.handles
            .lock()
            .unwrap()
            .get(handle)
            .map(watch::Sender::subscribe)
    }
    fn saved(&self, s: &Session, seq: i64) {
        let mut senders = self.handles.lock().unwrap();
        if s.archived {
            senders.remove(&s.wait_handle);
        } else {
            senders
                .entry(s.wait_handle.clone())
                .or_insert_with(|| watch::channel(0).0)
                .send_replace(seq);
        }
        self.seq.send_replace(seq);
    }
}

#[derive(Default)]
struct DisplaySettings {
    cwd: String,
    review: Value,
    reviewer_available: bool,
    catalogs: HashMap<String, String>,
}
pub struct Store {
    db: Connection,
    changed: Signals,
    source: String,
    /// The desktop may read and operate every session. Others see their own.
    admin: String,
    pub(crate) review: Value,
    display: Arc<Mutex<DisplaySettings>>,
}

pub struct Receipt<'a> {
    pub actor: &'a str,
    pub command: &'a Command,
    pub body: &'a Value,
}

const V1: &str = "
    CREATE TABLE source(id TEXT PRIMARY KEY);
    CREATE TABLE sessions(
        sid TEXT PRIMARY KEY,owner TEXT NOT NULL,handle TEXT UNIQUE NOT NULL,
        instance TEXT NOT NULL,turn TEXT NOT NULL,revision INTEGER NOT NULL,
        archived INTEGER NOT NULL,image TEXT NOT NULL);
    CREATE TABLE receipts(
        actor TEXT NOT NULL,cid TEXT NOT NULL,digest TEXT NOT NULL,body TEXT NOT NULL,
        PRIMARY KEY(actor,cid));
    CREATE TABLE events(
        seq INTEGER PRIMARY KEY AUTOINCREMENT,sid TEXT NOT NULL REFERENCES sessions(sid),
        revision INTEGER NOT NULL,kind TEXT NOT NULL,binding TEXT NOT NULL,payload TEXT NOT NULL,
        at_ms INTEGER DEFAULT (CAST(unixepoch('subsec')*1000 AS INTEGER)), UNIQUE(sid,revision));
    CREATE INDEX active ON sessions(archived);";
// Version 1 named only the command of a pending transition. Its actor was always the owner.
const V2: &str = "
    CREATE TABLE groups(handle TEXT PRIMARY KEY,actor TEXT NOT NULL,mode TEXT NOT NULL,members TEXT NOT NULL);
    CREATE TABLE settings(id INTEGER PRIMARY KEY CHECK(id=1),body TEXT NOT NULL);
    UPDATE sessions SET image=json_set(image,'$.launching',
        json_object('actor',owner,'command_id',json_extract(image,'$.launching')))
        WHERE json_type(image,'$.launching')='text';
    UPDATE sessions SET image=json_set(image,'$.closing',
        json_object('actor',owner,'command_id',json_extract(image,'$.closing')))
        WHERE json_type(image,'$.closing')='text';
    PRAGMA user_version=2;";
const V3: &str = "PRAGMA user_version=3;";
const V4: &str = "
    CREATE TABLE usage(at_ms INTEGER NOT NULL,kind TEXT NOT NULL,engine TEXT NOT NULL,model TEXT,
        account TEXT NOT NULL,preset TEXT,revision INTEGER NOT NULL);
    PRAGMA user_version=4;";
/// No login rests longer, and no spare guide lasts longer.
const WEEK_MS: i64 = 7 * 24 * 3600 * 1000;

/// Which sessions or decisions a reader wants.
#[derive(Clone, Default, PartialEq, Deserialize)]
#[serde(deny_unknown_fields, default)]
pub struct Filter {
    pub limit: Option<usize>,
    pub offset: Option<usize>,
    pub archived: Option<bool>,
    pub agent_type: Option<String>,
    /// Part of the title or the task.
    pub q: Option<String>,
    pub since: Option<i64>,
    pub until: Option<i64>,
    pub session_id: Option<String>,
}
impl Filter {
    pub fn page(&self) -> Result<(usize, usize)> {
        let limit = self.limit.unwrap_or(200);
        match (1..=1000).contains(&limit) {
            true => Ok((limit, self.offset.unwrap_or(0))),
            false => Err(INVALID),
        }
    }
}

impl Store {
    pub fn open(path: &Path, admin: &str, changed: Signals) -> Result<Self> {
        let mut db = Connection::open(path)?;
        db.busy_timeout(Duration::from_millis(500))?;
        db.execute_batch(
            "PRAGMA journal_mode=WAL; PRAGMA synchronous=FULL; PRAGMA foreign_keys=ON;",
        )?;
        let tx = db.transaction_with_behavior(rusqlite::TransactionBehavior::Immediate)?;
        let version: i64 = tx.query_row("PRAGMA user_version", [], |row| row.get(0))?;
        if version == 0 {
            tx.execute_batch(V1)?;
            tx.execute("INSERT INTO source VALUES(?)", [id("db-")])?;
        }
        match version {
            0..=4 => {}
            _ => return Err(Error(503, "unsupported_database")),
        }
        if version < 2 {
            tx.execute_batch(V2)?;
        }
        if version < 3 {
            tx.execute_batch(ledger::SCHEMA)?;
            tx.execute_batch(V3)?;
        }
        if version < 4 {
            tx.execute_batch(V4)?;
        }
        tx.execute_batch(control::SCHEMA)?;
        crate::insights::feed::init_schema(&tx)?;
        crate::critic::init(&tx)?;
        tx.execute_batch(
            "CREATE TABLE IF NOT EXISTS undelivered(
            handle TEXT NOT NULL, sid TEXT NOT NULL, actor TEXT NOT NULL, cid TEXT NOT NULL,
            reason TEXT NOT NULL, PRIMARY KEY(handle,actor,cid))",
        )?;
        if !tx
            .prepare("SELECT * FROM undelivered LIMIT 0")?
            .column_names()
            .contains(&"at_ms")
        {
            tx.execute_batch("ALTER TABLE undelivered ADD COLUMN at_ms INTEGER; UPDATE undelivered SET at_ms=CAST(unixepoch('subsec')*1000 AS INTEGER);
                UPDATE sessions AS s SET image=json_set(image,
                  '$.last_output_at_ms',coalesce((SELECT max(updated_at_ms) FROM transcript_items WHERE sid=s.sid),json_extract(image,'$.updated_at_ms')),
                  '$.step_count',(SELECT count(*) FROM transcript_items WHERE sid=s.sid AND kind='tool'),
                  '$.files_changed',json((SELECT json_group_array(DISTINCT j.value)
                    FROM transcript_items t,json_each(t.payload,'$.files_changed') j
                    WHERE t.sid=s.sid AND j.type='text' AND j.value<>'')));")?;
        }
        tx.execute_batch("CREATE INDEX IF NOT EXISTS undelivered_sid ON undelivered(sid);
            CREATE TABLE IF NOT EXISTS restart_result(id INTEGER PRIMARY KEY CHECK(id=1),body TEXT NOT NULL);")?;
        tx.execute("CREATE INDEX IF NOT EXISTS unconfirmed_by_session ON receipts(json_extract(body,'$.session_id'))
            WHERE json_extract(body,'$.state')='unconfirmed'",[])?;
        tx.execute("DELETE FROM usage WHERE at_ms<?", [now_ms() - WEEK_MS])?;
        // An answer that the last process gave has lost its proof.
        ledger::recover(&tx, now_ms())?;
        tx.commit()?;
        let source = db.query_row("SELECT id FROM source", [], |r| r.get(0))?;
        // Whoever knows less than this has missed something.
        changed.seq.send_replace(latest(&db)?);
        Ok(Self {
            db,
            changed,
            source,
            admin: admin.into(),
            review: Value::Null,
            display: Arc::default(),
        })
    }

    pub fn reader(&self) -> Result<Self> {
        let path = self.db.path().ok_or(UNAVAILABLE)?;
        let db = Connection::open_with_flags(path, rusqlite::OpenFlags::SQLITE_OPEN_READ_ONLY)?;
        db.busy_timeout(Duration::from_millis(500))?;
        Ok(Self {
            db,
            changed: self.changed.clone(),
            source: self.source.clone(),
            admin: self.admin.clone(),
            review: self.review.clone(),
            display: self.display.clone(),
        })
    }
    pub fn open_gate(
        &self,
        backend: Option<crate::critic::Backend>,
    ) -> Result<crate::critic::Gate> {
        crate::critic::Gate::open(&self.db, &self.admin, backend)
    }
    pub fn enable(
        &self,
        gate: &mut crate::critic::Gate,
        actor: &str,
        enabled: bool,
    ) -> Result<Value> {
        gate.enable(&self.db, actor, enabled)
    }
    pub fn begin_review(
        &self,
        gate: &crate::critic::Gate,
        actor: &str,
        specs: Vec<crate::critic::Spec>,
    ) -> Result<crate::critic::Batch> {
        gate.begin(&self.db, actor, specs)
    }
    pub fn finish_review(
        &mut self,
        gate: &mut crate::critic::Gate,
        actor: &str,
        specs: Vec<crate::critic::Spec>,
        checked: crate::critic::Checked,
        command: &Command,
        pending: &[(usize, Session)],
    ) -> Result<crate::critic::Outcome> {
        // A retried batch may already have started some members. Its
        // reservation owns this key and must retain their live receipts.
        let prior = if command.action == "spawn_subagents" {
            self.receipt(actor, &command.command_id, Some(command))?
        } else {
            None
        };
        gate.finish_with(&mut self.db, actor, specs, checked, |tx, body| {
            body["command_id"] = json!(command.command_id);
            if command.action == "spawn_subagents" {
                body["next_actions"] = json!(crate::critic::NEXT_ACTIONS_BATCH);
            }
            for entry in body["rejected_specs"].as_array_mut().ok_or(STALE)? {
                let i = entry["index"].as_u64().ok_or(STALE)? as usize;
                entry["index"] = json!(pending.get(i).ok_or(STALE)?.0);
            }
            // An override is a one-use credential. Persist only the decision;
            // the credential hash is already in the same transaction.
            let mut saved = body.clone();
            for item in saved["rejected_specs"].as_array_mut().ok_or(STALE)? {
                item.as_object_mut().ok_or(STALE)?.remove("review_token");
            }
            saved["next_actions"] = json!(crate::critic::NEXT_ACTIONS_REPLAY);
            if let Some(old) = prior {
                saved["commands"] = old["commands"].clone();
                body["commands"] = old["commands"].clone();
                body["results"] = old["results"].clone();
                let updated = tx.execute(
                    "UPDATE receipts SET body=? WHERE actor=? AND cid=?
                    AND json_extract(body,'$.state')='incomplete'",
                    params![saved.to_string(), actor, command.command_id],
                )?;
                if updated != 1 {
                    return Err(STALE);
                }
                return Ok(());
            }
            Receipt {
                actor,
                command,
                body: &saved,
            }
            .insert(tx)
        })
    }
    pub fn recent_reviews(&self, actor: &str, limit: usize, hours: i64) -> Result<Value> {
        if !self.admin(actor) {
            return Err(Error(403, "owner_only"));
        }
        crate::critic::recent(&self.db, limit, hours)
    }
    pub fn review(&self, actor: &str, sid: &str, turn: &str) -> Result<Option<Value>> {
        let prelaunch = sid.starts_with("prelaunch-") && turn == "gate";
        if !prelaunch {
            self.session(actor, sid)?;
        }
        let result = crate::critic::lookup(&self.db, actor, &self.admin, sid, turn)?;
        if let Some(sid) = result
            .as_ref()
            .and_then(|v| v["launched_session_id"].as_str())
        {
            if !self.admin(actor) {
                self.session(actor, sid)?;
            }
        }
        Ok(result)
    }
    pub fn admin(&self, actor: &str) -> bool {
        actor == self.admin
    }

    // A session of somebody else is as unknown as one that never existed.
    fn load(&self, sql: &str, actor: &str, key: &str) -> Result<Session> {
        let raw: String = self
            .db
            .query_row(sql, [key], |r| r.get(0))
            .optional()?
            .ok_or(UNKNOWN)?;
        let s: Session = serde_json::from_str(&raw).map_err(|_| UNAVAILABLE)?;
        if s.owner != actor && !self.admin(actor) {
            return Err(UNKNOWN);
        }
        Ok(s)
    }
    pub fn session(&self, actor: &str, sid: &str) -> Result<Session> {
        self.load("SELECT image FROM sessions WHERE sid=?", actor, sid)
    }
    pub fn by_handle(&self, actor: &str, handle: &str) -> Result<Session> {
        self.load("SELECT image FROM sessions WHERE handle=?", actor, handle)
    }
    /// Publish the projection inputs to WAL readers without locking the writer.
    pub fn update_display(&self, set: &crate::config::Switches, api: bool) {
        let cwd = set
            .profiles
            .values()
            .find(|p| p.enabled)
            .or_else(|| set.profiles.values().next())
            .map(|p| p.cwd.display().to_string())
            .unwrap_or_default();
        let catalogs = set
            .profiles
            .iter()
            .filter(|(_, p)| !crate::discovery::levels(&p.engine).is_empty())
            .map(|(id, p)| (id.clone(), crate::discovery::key(p)))
            .collect();
        *self.display.lock().unwrap() = DisplaySettings {
            cwd,
            review: set.approval.review.clone(),
            reviewer_available: api || set.approval.agent.is_some(),
            catalogs,
        };
    }
    pub fn default_cwd(&self) -> String {
        self.display.lock().unwrap().cwd.clone()
    }
    fn principles(&self, s: &Session) -> Result<Value> {
        let context = json!({"session_id":s.binding.session_id,"group":s.group,"now_ms":now_ms()});
        let mut items = ledger::principles(&self.db, &context)?;
        for p in &mut items {
            p.as_object_mut().ok_or(UNAVAILABLE)?.retain(|k, _| {
                matches!(
                    k.as_str(),
                    "principle_id" | "decision" | "subject_kind" | "subject_family" | "text"
                )
            });
        }
        Ok(json!({"count":items.len(),"items":items}))
    }
    pub fn show(&self, s: &Session) -> Result<Value> {
        let mut v = s.wait();
        if let Some(requests) = v.get_mut("requests").and_then(Value::as_array_mut) {
            for r in requests {
                r["active_principles"] = self.principles(s)?;
            }
        }
        v["needs_takeover"] = json!(s.owner.is_empty());
        v["paused"] = json!(self.stopped(s)?);
        if let Some(ticket) = v["queue"]["ticket"].as_i64() {
            v["queue"]["position"] = json!(self.db.query_row(
                "SELECT 1+count(*) FROM sessions WHERE archived=0 AND
                 coalesce(json_extract(image,'$.ticket'),json_extract(image,'$.messages[0].ticket'))<?",
                [ticket],
                |r| r.get::<_, i64>(0),
            )?);
        }
        if s.status == Status::Queued {
            let total:i64=self.db.query_row("SELECT count(*) FROM sessions WHERE archived=0 AND (json_extract(image,'$.ticket') IS NOT NULL OR json_extract(image,'$.messages[0].ticket') IS NOT NULL)",[],|r|r.get(0))?;
            v["current_activity"] = json!(format!(
                "排队中（第 {} 位，共 {} 个）",
                v["queue"]["position"], total
            ));
        }
        Ok(v)
    }
    /// The session handles behind a wait handle. A group belongs to its creator.
    pub fn members(&self, actor: &str, handle: &str) -> Result<Vec<String>> {
        if !handle.starts_with(GROUP) {
            return Ok(vec![handle.into()]);
        }
        Ok(self.group(actor, handle)?.1)
    }
    fn group(&self, actor: &str, handle: &str) -> Result<(String, Vec<String>)> {
        let (owner, mode, members): (String, String, String) = self
            .db
            .query_row(
                "SELECT actor,mode,members FROM groups WHERE handle=?",
                [handle],
                |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
            )
            .optional()?
            .ok_or(UNKNOWN)?;
        if owner != actor && !self.admin(actor) {
            return Err(UNKNOWN);
        }
        Ok((
            mode,
            serde_json::from_str(&members).map_err(|_| UNAVAILABLE)?,
        ))
    }
    /// The wake belongs to a handle, not to all readers of a session. A
    /// second read on the writer rechecks ownership and pending questions.
    pub fn waiting(&self, actor: &str, handle: &str) -> Result<Value> {
        let body = self.wait(actor, handle)?;
        if matches!(body["state"].as_str(), Some("ask" | "unconfirmed")) {
            return Ok(body);
        }
        let mut q = self.db.prepare(
            "SELECT sid,cid,reason FROM undelivered WHERE handle=? AND actor=? ORDER BY rowid",
        )?;
        let rows = q.query_map([handle, actor], |r| {
            Ok(json!({"session_id":r.get::<_,String>(0)?,
            "message_id":r.get::<_,String>(1)?,"reason":r.get::<_,String>(2)?}))
        })?;
        let messages = rows.collect::<rusqlite::Result<Vec<_>>>()?;
        if messages.is_empty() {
            return Ok(body);
        }
        Ok(json!({"v":1,"wait_handle":handle,"state":"undelivered","messages":messages}))
    }
    pub fn take_wake(&mut self, actor: &str, handle: &str) -> Result<Value> {
        let body = self.waiting(actor, handle)?;
        if body["state"] == "undelivered" {
            self.db.execute(
                "DELETE FROM undelivered WHERE handle=? AND actor=?",
                [handle, actor],
            )?;
        }
        Ok(body)
    }
    // Feed retries can update these projections without a new revision. Keep
    // that evidence on session rows and archives, not on repeatable wait replies.
    fn wait_member(&self, actor: &str, handle: &str) -> Result<Value> {
        let mut body = self.show(&self.by_handle(actor, handle)?)?;
        let fields = body.as_object_mut().ok_or(UNAVAILABLE)?;
        for key in ["step_count", "files_changed", "current_activity"] {
            fields.remove(key);
        }
        Ok(body)
    }
    pub fn wait(&self, actor: &str, handle: &str) -> Result<Value> {
        if !handle.starts_with(GROUP) {
            return self.wait_member(actor, handle);
        }
        let (mode, handles) = self.group(actor, handle)?;
        let mut members = vec![];
        let mut requests = vec![];
        let mut ended = 0;
        for handle in &handles {
            let v = self.wait_member(actor, handle)?;
            requests.extend(v["requests"].as_array().into_iter().flatten().cloned());
            // An answer on its way is not an end, unless nothing can confirm it any more.
            ended += usize::from(match v["state"].as_str() {
                Some("done" | "failed") => true,
                Some("unconfirmed") => v["archived"] == true || v["status"] == "failed",
                _ => false,
            });
            members.push(v);
        }
        // An open approval always comes first, however many others have finished.
        let state = if !requests.is_empty() {
            "ask"
        } else if ended == handles.len() || mode == "any" && ended > 0 {
            "done"
        } else {
            "waiting"
        };
        Ok(
            json!({"v":1,"wait_handle":handle,"mode":mode,"state":state,"requests":requests,"members":members}),
        )
    }
    /// Where a session came from and when, for lists. Its owner and its login
    /// are for the desktop alone.
    fn row(&self, s: &Session, admin: bool) -> Result<Value> {
        let mut v = self.show(s)?;
        v["task"] = json!(s.task);
        v["last_output_at_ms"] = json!(s.last_output_at_ms);
        for name in ["cwd", "thinking_level", "approval_mode"] {
            v[name] = s.spawn[name].clone();
        }
        crate::insights::git_identity::attach(&mut v);
        let sid = &s.binding.session_id;
        let (n, since): (i64, Option<i64>) = self.db.query_row(
            "SELECT count(DISTINCT cid),min(at_ms) FROM undelivered WHERE sid=?",
            [sid],
            |r| Ok((r.get(0)?, r.get(1)?)),
        )?;
        v["undelivered_count"] = json!(n);
        v["undelivered_since_ms"] = json!(since);
        let (_, mut policy) = ledger::session(&self.db, sid)?;
        let display = self.display.lock().unwrap();
        let available = display.reviewer_available;
        policy["review"] = display.review.clone();
        if let (Some(key), Some(id)) = (display.catalogs.get(&s.agent_type), s.model.as_deref()) {
            if let Some(label) = crate::discovery::display(key, id) {
                v["effective_model_label"] = json!(label);
            }
        }
        drop(display);
        let requested = policy["approval_reviewer"] == true;
        let reason = crate::policy::reviewer(&policy, &s.engine)
            .err()
            .or_else(|| (!available).then_some("reviewer_unavailable"));
        v["approval_reviewer"] = json!({"enabled":requested});
        v["approval_reviewer_status"] =
            json!({"requested":requested,"active":reason.is_none(),"reason":reason});
        v["created_at_ms"] = json!(s.created_at_ms);
        v["updated_at_ms"] = json!(s.updated_at_ms);
        v["ended_at_ms"] = json!(s.ended_at_ms);
        if admin {
            v["owner"] = json!(s.owner);
            v["account"] = json!(s.account);
            v["can_clear_draft"] = json!(
                s.draft_rev.is_some()
                    && s.status == Status::Done
                    && !s.archived
                    && !s.clear_pending
                    && !s.owner.is_empty()
            );
        }
        Ok(v)
    }
    pub fn sessions(&self, actor: &str, f: &Filter) -> Result<Value> {
        let seq = latest(&self.db)?;
        let (limit, offset) = f.page()?;
        let admin = self.admin(actor);
        let part = f.q.as_deref().map(str::to_lowercase);
        let wanted = "FROM sessions WHERE (owner=?1 OR ?2) AND (?3 IS NULL OR archived=?3)
            AND (?4 IS NULL OR json_extract(image,'$.agent_type')=?4)
            AND (?5 IS NULL OR instr(lower(json_extract(image,'$.task')),?5)
                OR instr(lower(coalesce(json_extract(image,'$.spawn.title'),'')),?5))
            AND (?6 IS NULL OR json_extract(image,'$.updated_at_ms')>=?6)
            AND (?7 IS NULL OR json_extract(image,'$.created_at_ms')<=?7)
            AND (?8 IS NULL OR sid=?8)";
        let who = params![
            actor,
            admin,
            f.archived,
            f.agent_type,
            part,
            f.since,
            f.until,
            f.session_id
        ];
        let count = format!("SELECT count(*) {wanted}");
        let total: i64 = self.db.query_row(&count, who, |r| r.get(0))?;
        let mut stmt = self.db.prepare(&format!(
            "SELECT image {wanted} ORDER BY archived,rowid DESC LIMIT {limit} OFFSET {offset}"
        ))?;
        let rows = stmt.query_map(who, |r| r.get::<_, String>(0))?;
        let mut sessions = vec![];
        for raw in rows {
            let s: Session = serde_json::from_str(&raw?).map_err(|_| UNAVAILABLE)?;
            sessions.push(self.row(&s, admin)?);
        }
        let mut q=self.db.prepare("SELECT e.seq,e.sid,e.kind,substr(coalesce(json_extract(e.payload,'$.text'),json_extract(e.payload,'$.message'),json_extract(e.payload,'$.reason'),e.kind),1,256),e.at_ms FROM events e JOIN sessions s ON e.sid=s.sid WHERE s.owner=? OR ? ORDER BY e.seq DESC LIMIT 30")?;
        let mut events=q.query_map(params![actor,admin],|r|Ok(json!({"seq":r.get::<_,i64>(0)?,"session_id":r.get::<_,String>(1)?,"type":r.get::<_,String>(2)?,"content":crate::policy::scan::redact(&r.get::<_,String>(3)?),"timestamp":r.get::<_,i64>(4)? as f64/1000.})))?.collect::<rusqlite::Result<Vec<_>>>()?;
        events.reverse();
        let restart: Option<String> = if admin {
            self.db
                .query_row("SELECT body FROM restart_result", [], |r| r.get(0))
                .optional()?
        } else {
            None
        };
        let restart = restart.and_then(|raw| serde_json::from_str::<Value>(&raw).ok());
        let mut q=self.db.prepare("SELECT sid,json_extract(image,'$.dispatch.stage'),json_extract(image,'$.dispatch.at_ms'),datetime(json_extract(image,'$.dispatch.at_ms')/1000,'unixepoch','localtime') FROM sessions WHERE archived=0 AND (owner=? OR ?) AND json_extract(image,'$.engine')='doubao' AND json_extract(image,'$.dispatch.stage') IS NOT NULL AND json_extract(image,'$.pid') IS NOT NULL AND json_extract(image,'$.exit_code') IS NULL ORDER BY 3 DESC")?;
        let affected = q
            .query_map(params![actor, admin], |r| {
                Ok((
                    r.get::<_, String>(0)?,
                    r.get::<_, String>(1)?,
                    r.get::<_, i64>(2)?,
                    r.get::<_, String>(3)?,
                ))
            })?
            .collect::<rusqlite::Result<Vec<_>>>()?;
        let degraded=affected.first().map(|(_,stage,at,date)|json!({"degraded":true,"source":"dispatch_lifecycle","detected_at":*at as f64/1000.,"detected_at_text":date,"stage":stage,"reason":stage,"worker":"doubao","affected_sessions":affected.len(),"affected_session_ids":affected.iter().map(|a|&a.0).collect::<Vec<_>>(),"recovery_command":"doubao service restart"}));
        Ok(
            json!({"v":1,"seq":seq,"total":total,"sessions":sessions,"recent_events":events,"default_cwd":if admin {self.default_cwd()} else {String::new()},"restart_result":restart,"doubao_dispatch_degraded":degraded}),
        )
    }
    /// Counts for the desktop. The position is read first, so a change in
    /// between is told twice and never missed.
    pub fn summary(&self) -> Result<Summary> {
        let mut summary = Summary::new(latest(&self.db)?);
        for s in self.active()? {
            summary.add(self.admin(&s.owner), &s.wait());
        }
        Ok(summary)
    }
    /// What happened in one session, in order.
    pub fn events(&self, actor: &str, sid: &str, after: i64, limit: usize) -> Result<Vec<Value>> {
        self.session(actor, sid)?;
        let mut stmt = self.db.prepare(
            "SELECT seq,revision,kind,binding,payload,at_ms FROM events
             WHERE sid=?1 AND seq>?2 ORDER BY seq LIMIT ?3",
        )?;
        let mut rows = stmt.query(params![sid, after, limit as i64])?;
        let mut events = vec![];
        while let Some(r) = rows.next()? {
            let decode = |i: usize| {
                serde_json::from_str::<Value>(&r.get::<_, String>(i)?).map_err(|_| UNAVAILABLE)
            };
            events.push(json!({"source_instance":self.source,"object_id":sid,"seq":r.get::<_,i64>(0)?,"revision":r.get::<_,i64>(1)?,"kind":r.get::<_,String>(2)?,
                "binding":decode(3)?,"payload":decode(4)?,"at_ms":r.get::<_,i64>(5)?}));
        }
        Ok(events)
    }
    /// Who answered what, over all sessions of the caller. The text of a card and
    /// of its answer stay with its session.
    pub fn decisions(&self, actor: &str, f: &Filter) -> Result<Value> {
        let (limit, offset) = f.page()?;
        let wanted = "FROM policy_decisions d JOIN sessions s ON s.sid=d.sid
            WHERE (s.owner=?1 OR ?2) AND (?3 IS NULL OR d.at_ms>=?3) AND (?4 IS NULL OR d.at_ms<=?4)
            AND (?5 IS NULL OR json_extract(s.image,'$.agent_type')=?5) AND (?6 IS NULL OR d.sid=?6)";
        let who = params![
            actor,
            self.admin(actor),
            f.since,
            f.until,
            f.agent_type,
            f.session_id
        ];
        let mut stmt = self.db.prepare(&format!(
            "SELECT json_object('source',d.source,'state',d.state,
                'decision',json_extract(d.body,'$.decision'),'count',count(*)) {wanted}
             GROUP BY d.source,d.state,json_extract(d.body,'$.decision') ORDER BY count(*) DESC"
        ))?;
        let read = |stmt: &mut rusqlite::Statement| -> Result<Vec<Value>> {
            let rows = stmt.query_map(who, |r| r.get::<_, String>(0))?;
            rows.map(|raw| serde_json::from_str(&raw?).map_err(|_| UNAVAILABLE))
                .collect()
        };
        let totals = read(&mut stmt)?;
        let mut stmt = self.db.prepare(&format!(
            "SELECT json_object('decision_id',d.id,'session_id',d.sid,'request_id',d.request_id,
                'agent_type',json_extract(s.image,'$.agent_type'),'command_id',d.command_id,
                'state',d.state,'source',d.source,'reason',d.reason,
                'decision',json_extract(d.body,'$.decision'),'actor',json_extract(d.body,'$.actor'),
                'at_ms',d.at_ms,'ended_at_ms',d.ended_at) {wanted}
             ORDER BY d.at_ms DESC,d.rowid DESC LIMIT {limit} OFFSET {offset}"
        ))?;
        let total = totals
            .iter()
            .filter_map(|t| t["count"].as_i64())
            .sum::<i64>();
        Ok(json!({"v":1,"total":total,"totals":totals,"decisions":read(&mut stmt)?}))
    }
    /// Every time an engine said that a login had run out.
    pub fn quotas(&self) -> Result<Vec<Quota>> {
        let mut stmt = self.db.prepare(
            "SELECT at_ms,engine,model,account,preset,revision FROM usage WHERE kind='quota'",
        )?;
        let rows = stmt.query_map([], |r| {
            Ok(Quota {
                at_ms: r.get(0)?,
                engine: r.get(1)?,
                model: r.get(2)?,
                account: r.get(3)?,
                preset: r.get(4)?,
                revision: r.get(5)?,
                until_ms: None,
            })
        })?;
        Ok(rows.collect::<rusqlite::Result<_>>()?)
    }
    /// The login that the pool of an engine gave out last.
    pub fn picked(&self, engine: &str) -> Result<Option<String>> {
        let sql = "SELECT account FROM usage WHERE kind='pick' AND engine=? ORDER BY rowid DESC";
        Ok(self.db.query_row(sql, [engine], |r| r.get(0)).optional()?)
    }
    pub fn archive(&self, actor: &str, sid: &str) -> Result<Value> {
        let s = self.session(actor, sid)?;
        if !s.archived {
            return Err(UNKNOWN);
        }
        let mut v = self.row(&s, self.admin(actor))?;
        v["source_instance"] = json!(self.source);
        let mut events = self.events(actor, sid, 0, i64::MAX as usize)?;
        let last = events.iter_mut().rev().find(|e| {
            e["binding"]["session_instance"] == s.binding.session_instance
                && e["payload"]["terminal"].is_object()
        });
        v["terminal"] = last
            .map(|e| e["payload"]["terminal"].take())
            .unwrap_or_default();
        v["transcript"] = s.transcript();
        v["events"] = Value::Array(events);
        Ok(v)
    }
    /// Structured real-time transcript feed for the console's 「记录」 view.
    /// Caller owns the snapshot transaction (e.g. `api::read` wraps calls in `Store::snapshot`).
    pub fn feed(
        &self,
        actor: &str,
        sid: &str,
        limit: usize,
        since: Option<&str>,
    ) -> Result<Value> {
        use crate::insights::feed::{build_feed, version_token, FeedVersionInput, StoredItem};
        let s = self.session(actor, sid)?;
        let view = s.view();
        let (mut pending_req, pending_waiting_on): (Option<Value>, Option<&'static str>) =
            if s.archived {
                (None, None)
            } else {
                let w = s.wait();
                match w["state"].as_str() {
                    Some("ask") => (
                        w["requests"].as_array().and_then(|a| a.first()).cloned(),
                        Some("parent"),
                    ),
                    Some("unconfirmed") => {
                        let req = s
                            .request
                            .as_ref()
                            .filter(|r| r.claim.is_some())
                            .and_then(|r| serde_json::to_value(r).ok())
                            .or_else(|| {
                                s.replaced.first().map(|old| {
                                    json!({
                                        "request_id": old.request_id,
                                        "session_id": s.binding.session_id,
                                    })
                                })
                            });
                        (req, Some("confirmation"))
                    }
                    _ => (None, None),
                }
            };
        if let Some(r) = &mut pending_req {
            r["active_principles"] = self.principles(&s)?;
        }
        let max_event_seq: i64 = self.db.query_row(
            "SELECT coalesce(max(seq), 0) FROM events WHERE sid=?",
            [sid],
            |r| r.get(0),
        )?;
        let feed_gen: i64 = self.db.query_row(
            "SELECT coalesce((SELECT gen FROM transcript_meta WHERE sid=?), 0)",
            [sid],
            |r| r.get(0),
        )?;
        let status_str = view["status"].as_str().unwrap_or_default();
        let version = version_token(&FeedVersionInput {
            instance: &s.binding.session_instance,
            turn: &s.binding.turn_id,
            revision: s.revision,
            status: status_str,
            archived: s.archived,
            pending_request_id: pending_req
                .as_ref()
                .and_then(|r| r["request_id"].as_str()),
            pending_waiting_on,
            max_event_seq,
            feed_gen,
            insights: &s.insights,
            limit,
        });
        let version = if pending_req.is_some() {
            digest(&(&version, &pending_req))
        } else {
            version
        };
        if since == Some(version.as_str()) {
            return Ok(json!({
                "v": 1,
                "session_id": sid,
                "unchanged": true,
                "version": version,
            }));
        }
        let events = self.events(actor, sid, 0, i64::MAX as usize)?;
        let total_items: i64 = self.db.query_row(
            "SELECT count(*) FROM transcript_items WHERE sid=?",
            [sid],
            |r| r.get(0),
        )?;
        // NB-1: Order by `(at_ms, seq)` matching `build_feed`'s chronological timeline.
        // For normal sessions (<= 2000 items), load all items so visible `hidden_count`
        // excludes deduplicated entries accurately; bound runaway >2000-item sessions.
        const EXACT_ITEM_CAP: i64 = 2000;
        let fetch_cap: i64 = if total_items <= EXACT_ITEM_CAP {
            total_items.max(1)
        } else {
            (limit.max(crate::insights::feed::FEED_MAX_LIMIT) + 256) as i64
        };
        let mut stmt = self.db.prepare(
            "SELECT seq, instance, turn, item_key, kind, payload, at_ms
             FROM transcript_items WHERE sid=?1 ORDER BY at_ms DESC, seq DESC LIMIT ?2",
        )?;
        let mut rows = stmt.query(params![sid, fetch_cap])?;
        let mut items = Vec::new();
        while let Some(r) = rows.next()? {
            let raw: String = r.get(5)?;
            let payload = serde_json::from_str::<Value>(&raw).unwrap_or(Value::Null);
            items.push(StoredItem {
                seq: r.get(0)?,
                instance: r.get(1)?,
                turn: r.get(2)?,
                item_key: r.get(3)?,
                kind: r.get(4)?,
                payload,
                at_ms: r.get(6)?,
            });
        }
        items.reverse();
        let skipped_items = (total_items as usize).saturating_sub(items.len());
        Ok(build_feed(
            &view,
            &s.task,
            &s.insights,
            pending_req.as_ref(),
            pending_waiting_on,
            &events,
            &items,
            skipped_items,
            limit,
            version,
        ))
    }
    /// Upsert bounded structured transcript items without bumping `sessions.revision` or
    /// spamming `events`. Idempotent on `(sid, instance, turn, item_key)` across replays.
    pub(crate) fn save_feed(
        &mut self,
        sid: &str,
        instance: &str,
        turn: &str,
        items: &[Value],
    ) -> Result<()> {
        if items.is_empty() {
            return Ok(());
        }
        let tx = self.db.transaction()?;
        let exists: bool = tx.query_row(
            "SELECT EXISTS(SELECT 1 FROM sessions WHERE sid=?)",
            [sid],
            |r| r.get(0),
        )?;
        if !exists {
            return Ok(());
        }
        let now = now_ms();
        let mut read_old = tx.prepare(
            "SELECT payload FROM transcript_items
             WHERE sid=?1 AND instance=?2 AND turn=?3 AND item_key=?4",
        )?;
        let mut upsert = tx.prepare(
            "INSERT INTO transcript_items(sid,instance,turn,item_key,kind,payload,at_ms,updated_at_ms)
             VALUES(?1,?2,?3,?4,?5,?6,?7,?8)
             ON CONFLICT(sid,instance,turn,item_key)
             DO UPDATE SET payload=excluded.payload, updated_at_ms=excluded.updated_at_ms",
        )?;
        let mut wrote = false;
        let mut tool_changed = false;
        for item in items {
            let (Some(item_key), Some(kind)) =
                (item["key"].as_str(), item["kind"].as_str())
            else {
                continue;
            };
            let op = item["op"].as_str().unwrap_or("set");
            let at_ms = item["at_ms"].as_i64().unwrap_or(now);
            let incoming = &item["payload"];
            tool_changed |= kind == "tool" || incoming.get("files_changed").is_some();
            let payload = if matches!(op, "tool_call" | "tool_result") {
                let existing: Option<String> = read_old
                    .query_row(params![sid, instance, turn, item_key], |r| r.get(0))
                    .optional()?;
                let existing_val = existing
                    .as_deref()
                    .and_then(|s| serde_json::from_str::<Value>(s).ok());
                crate::insights::feed::merge_item_payload(existing_val.as_ref(), incoming, op)
            } else {
                incoming.clone()
            };
            upsert.execute(params![
                sid,
                instance,
                turn,
                item_key,
                kind,
                payload.to_string(),
                at_ms,
                now,
            ])?;
            wrote = true;
        }
        drop(read_old);
        drop(upsert);
        if wrote {
            Self::record_output(&tx, sid, instance, turn, now)?;
            if tool_changed {
                tx.execute("UPDATE sessions SET image=json_set(image,
                '$.step_count',max(coalesce(json_extract(image,'$.step_count'),0),(SELECT count(*) FROM transcript_items WHERE sid=?1 AND kind='tool')),
                '$.files_changed',json((SELECT json_group_array(DISTINCT j.value) FROM transcript_items t,json_each(t.payload,'$.files_changed') j WHERE t.sid=?1 AND j.type='text' AND j.value<>'')),
                '$.current_activity',CASE WHEN json_extract(image,'$.status')='running' AND turn=?2 THEN coalesce((SELECT substr(coalesce(nullif(json_extract(payload,'$.title'),''),json_extract(payload,'$.name')),1,128) FROM transcript_items WHERE sid=?1 AND turn=?2 AND kind='tool' AND json_extract(payload,'$.status')='running' ORDER BY seq DESC LIMIT 1),'运行中') ELSE json_extract(image,'$.current_activity') END)
                WHERE sid=?1",params![sid,turn])?;
            }
            tx.execute(
                "INSERT INTO transcript_meta(sid, gen) VALUES(?1, 1)
                 ON CONFLICT(sid) DO UPDATE SET gen = gen + 1",
                [sid],
            )?;
        }
        tx.commit()?;
        Ok(())
    }
    /// Persist `s.insights` (context window & rolling recent_actions) into `sessions.image`
    /// without bumping `revision` or inserting empty `insights` events.
    pub(crate) fn save_insights(&mut self, s: &Session) -> Result<()> {
        let b = &s.binding;
        let tx = self.db.transaction()?;
        let changed = tx.execute(
            "UPDATE sessions SET image=json_set(image,'$.insights',json(?1))
             WHERE sid=?2 AND instance=?3 AND turn=?4 AND revision=?5 AND archived=0",
            params![
                s.insights.to_string(),
                b.session_id,
                b.session_instance,
                b.turn_id,
                s.revision,
            ],
        )?;
        if changed == 1 {
            tx.execute(
                "INSERT INTO transcript_meta(sid, gen) VALUES(?1, 1)
                 ON CONFLICT(sid) DO UPDATE SET gen = gen + 1",
                [&b.session_id],
            )?;
        }
        tx.commit()?;
        Ok(())
    }
    /// What the policy says about one card now. Its answer is judged again when it is committed.
    pub(crate) fn needs_principle(&self, s: &Session) -> Result<bool> {
        if !s.judged || self.review["enabled"] != true {
            return Ok(false);
        }
        ledger::needs_principle(&self.db, &s.binding.session_id, &s.engine, &self.review)
    }
    pub fn advise(&self, context: &Value, review: &Value, request: &Value) -> Result<Value> {
        let settings = ledger::settings(&self.db, context, review)?;
        let mut advice = crate::policy::evaluate(&settings, context, request);
        if let Some(proof) = crate::policy::replay_basis(&settings, context, request, &advice) {
            advice["replay"] = proof;
        }
        Ok(advice)
    }
    /// The approval settings of a session, its principles and what was decided.
    pub fn approvals(&self, actor: &str, sid: &str) -> Result<Value> {
        let s = self.session(actor, sid)?;
        let context = json!({"session_id":sid,"group":s.group,"now_ms":now_ms()});
        let set = ledger::settings(&self.db, &context, &Value::Null)?;
        Ok(
            json!({"v":1,"session_id":sid,"agent_type":s.agent_type,"approval_mode":set["approval_mode"],
            "approval_reviewer":set["approval_reviewer"],"gate_mode":set["gate_mode"],"rules":set["rules"],
            "approve_once_prefixes":set["approve_once_prefixes"],"principles":set["principles"],
            "audit":ledger::audit(&self.db, sid, 200)?}),
        )
    }
    /// How a review ended: `None` while it runs, or its reply if there is one.
    /// A reviewer that has asked for anything is not heard, whatever it said later.
    pub fn reviewed(&self, sid: Option<&str>, late: bool) -> Result<Option<Option<String>>> {
        let Some(sid) = sid else {
            return Ok(Some(None));
        };
        let s = self.session(REVIEWER, sid)?;
        let asked = "SELECT EXISTS(SELECT 1 FROM events WHERE sid=? AND kind='approval_requested')";
        Ok(match s.status {
            _ if self.db.query_row(asked, [sid], |r| r.get(0))? => Some(None),
            Status::Done => Some(s.final_response),
            _ if late || s.settled() || s.archived => Some(None),
            _ => None,
        })
    }
    /// A step of the policy that changes no session.
    pub(crate) fn approving(&self, id: &str, reply: &str, digest: &Value) -> Result<bool> {
        ledger::approving(&self.db, now_ms(), id, reply, &self.review, digest)
    }
    pub fn rule(&mut self, context: &Value, audit: &Audit) -> Result<Value> {
        let tx = self.db.transaction()?;
        let out = audit.apply(&tx, context)?;
        tx.commit()?;
        Ok(out)
    }
    pub(crate) fn idle(&self) -> Result<bool> {
        Ok(self.db.query_row(
            "SELECT NOT EXISTS(SELECT 1 FROM sessions WHERE archived=0)",
            [],
            |r| r.get(0),
        )?)
    }
    pub(crate) fn restore_accounts(&self, meter: &crate::config::accounts::Usage) -> Result<()> {
        Ok(meter.restore(&self.db)?)
    }
    pub(crate) fn record_account(
        &self,
        meter: &crate::config::accounts::Usage,
        s: &Session,
        facts: &Value,
    ) -> Result<()> {
        Ok(meter.record(&self.db, s, facts)?)
    }
    pub fn active(&self) -> Result<Vec<Session>> {
        let mut stmt = self
            .db
            .prepare("SELECT image FROM sessions WHERE archived=0 ORDER BY rowid")?;
        let rows = stmt.query_map([], |r| r.get::<_, String>(0))?;
        rows.map(|raw| serde_json::from_str(&raw?).map_err(|_| UNAVAILABLE))
            .collect()
    }
    /// Terminal output is sampled separately from state changes.
    pub fn printed(&self, b: &Binding, at: i64) -> Result<()> {
        Self::record_output(&self.db, &b.session_id, &b.session_instance, &b.turn_id, at)
    }
    // Terminal samples and transcript retries can arrive after a turn closes,
    // or after a new turn has begun in the same process.
    fn record_output(
        db: &Connection,
        sid: &str,
        instance: &str,
        turn: &str,
        at: i64,
    ) -> Result<()> {
        db.execute(
            "UPDATE sessions SET image=json_set(image,'$.last_output_at_ms',?1)
             WHERE sid=?2 AND instance=?3 AND turn=?4 AND archived=0
             AND json_extract(image,'$.status') NOT IN ('done','failed')
             AND coalesce(json_extract(image,'$.last_output_at_ms'),0)<?1",
            params![at, sid, instance, turn],
        )?;
        Ok(())
    }
    /// Waiters of a session that survived a restart need a sender again.
    pub fn announce(&self, s: &Session) {
        let seq = *self.changed.seq.borrow();
        self.changed.saved(s, seq);
    }
    pub fn settings(&self) -> Result<Value> {
        let raw: Option<String> = self
            .db
            .query_row("SELECT body FROM settings", [], |r| r.get(0))
            .optional()?;
        raw.map_or(Ok(json!({})), |raw| {
            serde_json::from_str(&raw).map_err(|_| UNAVAILABLE)
        })
    }
    pub fn configure(
        &mut self,
        settings: &Value,
        receipt: Receipt,
        before_commit: impl FnOnce() -> Result<()>,
    ) -> Result<()> {
        let tx = self.db.transaction()?;
        tx.execute(
            "INSERT OR REPLACE INTO settings VALUES(1,?)",
            [settings.to_string()],
        )?;
        receipt.insert(&tx)?;
        before_commit()?;
        Ok(tx.commit()?)
    }
    pub fn create_group(
        &mut self,
        handle: &str,
        mode: &str,
        members: &[String],
        receipt: Receipt,
    ) -> Result<()> {
        let tx = self.db.transaction()?;
        tx.execute(
            "INSERT INTO groups VALUES(?,?,?,?)",
            params![handle, receipt.actor, mode, json!(members).to_string()],
        )?;
        // A batch has had its receipt since before its first member.
        let began = "UPDATE receipts SET body=? WHERE actor=? AND cid=? AND json_extract(body,'$.state')='incomplete'";
        let body = receipt.body.to_string();
        if tx.execute(
            began,
            params![body, receipt.actor, receipt.command.command_id],
        )? == 0
        {
            receipt.insert(&tx)?;
        }
        Ok(tx.commit()?)
    }
    /// Reserve every answer in the same transaction as its parent. A crash
    /// leaves an explicit non-delivery, never a vacant key for a later command.
    pub(crate) fn reserve_answers(&mut self, parent: Receipt, members: &[Command]) -> Result<()> {
        let tx = self.db.transaction()?;
        for c in members {
            if tx.query_row(
                "SELECT EXISTS(SELECT 1 FROM receipts WHERE actor=? AND cid=?)",
                params![parent.actor, c.command_id],
                |r| r.get::<_, bool>(0),
            )? {
                return Err(Error(409, "key_reuse"));
            }
        }
        parent.insert(&tx)?;
        for c in members {
            Receipt {
                actor: parent.actor,
                command: c,
                body: &json!({"v":1,"command_id":c.command_id,
                "accepted":false,"state":"not_accepted"}),
            }
            .insert(&tx)?;
        }
        Ok(tx.commit()?)
    }

    /// A command without a session, such as a restart.
    pub fn record(&mut self, receipt: Receipt) -> Result<()> {
        let tx = self.db.transaction()?;
        receipt.insert(&tx)?;
        Ok(tx.commit()?)
    }
    /// Settle what the last process left open. Its restart has happened, and how
    /// far the desktop got with a request only the desktop knows.
    pub fn ack_restart(&mut self, actor: &str, id: &str) -> Result<()> {
        if !self.admin(actor) {
            return Err(Error(403, "owner_only"));
        }
        if self.db.execute(
            "DELETE FROM restart_result WHERE json_extract(body,'$.restart_id')=?",
            [id],
        )? != 1
        {
            return Err(Error(409, "stale_restart_id"));
        }
        Ok(())
    }
    pub fn restarted(&mut self) -> Result<()> {
        let tx = self.db.transaction()?;
        let open = {
            let mut stmt = tx.prepare(
                "SELECT rowid,body FROM receipts WHERE json_extract(body,'$.state')='restarting'",
            )?;
            let rows = stmt.query_map([], |r| Ok((r.get(0)?, r.get(1)?)))?;
            rows.collect::<rusqlite::Result<Vec<(i64, String)>>>()?
        };
        for (row, raw) in open {
            let mut body: Value = serde_json::from_str(&raw).map_err(|_| UNAVAILABLE)?;
            let mut now = HashMap::new();
            for s in body["sessions"].as_array().into_iter().flatten() {
                let sid = s["session_id"].as_str().unwrap_or_default();
                let image: Option<String> = tx
                    .query_row("SELECT image FROM sessions WHERE sid=?", [sid], |r| {
                        r.get(0)
                    })
                    .optional()?;
                if let Some(image) = image {
                    let s: Session = serde_json::from_str(&image).map_err(|_| UNAVAILABLE)?;
                    now.insert(sid.to_owned(), s.standing());
                }
            }
            desktop::settle(&mut body, |sid| now.get(sid).cloned());
            body["state"] = json!("restarted");
            if let Some((kept, lost)) = desktop::lost(&body) {
                let date: String =
                    tx.query_row("SELECT strftime('%Y-%m-%dT%H:%M:%SZ','now')", [], |r| {
                        r.get(0)
                    })?;
                let summary = json!({"restart_id":body["command_id"],"finished_at":date,"target_count":kept+lost.len(),"restored_count":kept,"failed_count":lost.len(),"skipped_count":0,"failed_sessions":lost.iter().map(|sid|json!({"session_id":sid,"code":"lost"})).collect::<Vec<_>>()});
                tx.execute(
                    "INSERT OR REPLACE INTO restart_result VALUES(1,?)",
                    [summary.to_string()],
                )?;
            }
            tx.execute(
                "UPDATE receipts SET body=? WHERE rowid=?",
                params![body.to_string(), row],
            )?;
        }
        tx.execute(
            "UPDATE receipts SET body=json_set(body,'$.state','unconfirmed')
             WHERE json_type(body,'$.op')='text'
             AND json_extract(body,'$.state') IN ('accepted','confirming','working')",
            [],
        )?;
        Ok(tx.commit()?)
    }
    /// What the desktop says about a request that the owner sent it. No other
    /// receipt can be changed that way.
    pub fn report(&mut self, report: &Report) -> Result<()> {
        let Some(mut body) = self.receipt(&self.admin, &report.id, None)? else {
            return Ok(());
        };
        if body["op"].is_string() && report.apply(&mut body) {
            self.db.execute(
                "UPDATE receipts SET body=? WHERE actor=? AND cid=?",
                [&body.to_string(), &self.admin, &report.id],
            )?;
        }
        Ok(())
    }
    pub fn receipt(&self, owner: &str, cid: &str, cmd: Option<&Command>) -> Result<Option<Value>> {
        if !key(cid) {
            return Err(INVALID);
        }
        let row: Option<(String, String)> = self
            .db
            .query_row(
                "SELECT digest,body FROM receipts WHERE actor=? AND cid=?",
                [owner, cid],
                |r| Ok((r.get(0)?, r.get(1)?)),
            )
            .optional()?;
        let Some((old, raw)) = row else {
            return Ok(None);
        };
        if cmd.is_some_and(|c| c.fingerprint() != old && digest(c) != old) {
            return Err(Error(409, "key_reuse"));
        }
        let mut body: Value = serde_json::from_str(&raw).map_err(|_| UNAVAILABLE)?;
        self.check_receipt(owner, &body)?;
        if let Some(members) = body["commands"].as_array().cloned() {
            // One that left no receipt was refused or has not run. It changed nothing.
            let each = members.iter().map(|id| {
                let one = self.receipt(owner, id.as_str().unwrap_or_default(), None)?;
                Ok(one.unwrap_or(json!({"command_id":id,"state":"not_accepted"})))
            });
            body["results"] = each.collect::<Result<_>>()?;
        }
        Ok(Some(body))
    }

    /// Private recovery evidence, not a client-visible transition. Pin it once
    /// without advancing the revision, emitting an event or waking waiters.
    pub fn pin(&self, s: &Session, name: &str, value: &Value) -> Result<()> {
        let b = &s.binding;
        if self.db.execute(
            "UPDATE sessions SET image=json_set(image,'$.'||?1,json(?2))
             WHERE sid=?3 AND instance=?4 AND turn=?5 AND revision=?6 AND archived=0
             AND json_extract(image,'$.pid') IS ?7 AND json_extract(image,'$.'||?1) IS NULL",
            params![
                name,
                value.to_string(),
                b.session_id,
                b.session_instance,
                b.turn_id,
                s.revision,
                s.pid
            ],
        )? != 1
        {
            return Err(STALE);
        }
        Ok(())
    }

    // Compare both terminal incarnation and business turn. A delayed observation
    // cannot advance a replacement even if a client recycles its revision.
    pub fn save(
        &mut self,
        s: &mut Session,
        kind: &str,
        payload: Value,
        receipt: Option<Receipt>,
        confirm: Option<(&Claim, &str)>,
    ) -> Result<()> {
        let from = (s.binding.clone(), false);
        self.commit(s, kind, payload, receipt, confirm, from)
    }
    /// Commit the first state of another turn or incarnation. `from` is the
    /// identity it replaces, and whether that one had been archived.
    pub fn advance(
        &mut self,
        s: &mut Session,
        kind: &str,
        payload: Value,
        receipt: Option<Receipt>,
        from: (Binding, bool),
    ) -> Result<()> {
        self.commit(s, kind, payload, receipt, None, from)
    }

    fn commit(
        &mut self,
        s: &mut Session,
        kind: &str,
        mut payload: Value,
        receipt: Option<Receipt>,
        confirm: Option<(&Claim, &str)>,
        (from, was_archived): (Binding, bool),
    ) -> Result<()> {
        s.conclude_feedback();
        if !s.told.is_empty() {
            let told = s.told.iter();
            let told = told.map(|(of, state)| json!({"command_id":of.command_id,"state":state}));
            payload["feedback"] = told.collect();
        }
        s.updated_at_ms = now_ms();
        // The settling event is the last activity. Later bookkeeping (including
        // archive) must not move the timestamp forward.
        if !s.archived && (!s.settled() || s.ended_at_ms.is_none()) {
            s.last_output_at_ms = Some(s.updated_at_ms);
        } else if s.last_output_at_ms.is_none() {
            s.last_output_at_ms = Some(s.ended_at_ms.unwrap_or(s.updated_at_ms));
        }
        if s.settled() || s.archived || s.status == Status::Idle {
            s.current_activity = None;
        } else if let Some(r) = &s.request {
            s.current_activity = Some(r.tool.chars().take(128).collect());
        } else if kind == "started" {
            s.current_activity = Some("运行中".into());
        }
        s.ended_at_ms = s
            .settled()
            .then(|| s.ended_at_ms.unwrap_or(s.updated_at_ms));
        let tx = self.db.transaction()?;
        let b = &s.binding;
        let old = s.revision;
        if s.archived || kind == "exit" {
            s.clear_pending = false;
            s.draft_rev = None;
            tx.execute("UPDATE receipts SET body=json_set(body,'$.checking_draft',json('false'),
              '$.ended_draft',json('true')) WHERE json_extract(body,'$.session_id')=?1
              AND json_extract(body,'$.state')='unconfirmed'
              AND (json_extract(body,'$.checking_draft')=1 OR json_extract(body,'$.draft_clear')=1)",
              [&s.binding.session_id])?;
        }
        let mut image = serde_json::to_value(&*s).map_err(|_| UNAVAILABLE)?;
        image["revision"] = json!(old + 1);
        let started = !s.opening() && s.launching.is_some();
        let closed = s.archived && s.closing.is_some();
        if started {
            image["launching"] = Value::Null;
        }
        if closed {
            image["closing"] = Value::Null;
        }
        if old == 0 {
            if let Some(permit) = &s.routing_audit {
                permit.record(&tx, s)?;
            }
            tx.execute(
                "INSERT INTO sessions VALUES(?,?,?,?,?,1,?,?)",
                params![
                    b.session_id,
                    s.owner,
                    s.wait_handle,
                    b.session_instance,
                    b.turn_id,
                    s.archived,
                    image.to_string()
                ],
            )?;
        } else if tx.execute(
            "UPDATE sessions SET image=json_set(?1,'$.step_count',max(coalesce(json_extract(image,'$.step_count'),0),json_extract(?1,'$.step_count')),
            '$.files_changed',coalesce(json_extract(image,'$.files_changed'),json_extract(?1,'$.files_changed'))),revision=revision+1,archived=?,instance=?,turn=?
                WHERE sid=? AND owner=? AND instance=? AND turn=? AND revision=? AND archived=?",
            params![
                image.to_string(),
                s.archived,
                b.session_instance,
                b.turn_id,
                b.session_id,
                s.owner,
                from.session_instance,
                from.turn_id,
                old,
                was_archived
            ],
        )? != 1
        {
            return Err(STALE);
        }
        if let Some(receipt) = receipt {
            receipt.insert(&tx)?;
        }
        // A queued start never reached the engine. A failed preparation
        // precedes Core::spawn. Do not refund an ambiguous spawn or a message.
        if s.launching.is_some()
            && s.pid.is_none()
            && s.archived
            && (matches!(kind, "queue_ended" | "queue_cancelled" | "archived")
                || kind == "launch_failed"
                    && payload["reason"]
                        .as_str()
                        .is_some_and(|r| r.starts_with("prepare: ") || r == "profile unavailable"))
        {
            crate::critic::refund(&tx, b)?;
        }
        for (context, audit) in &s.audit {
            audit.apply(&tx, context)?;
        }
        if let Some(kind) = s.usage {
            // The spare guide has no spare of its own.
            let preset = Some(&s.route["id"]).filter(|_| s.route["source"] != "fallback");
            tx.execute(
                "INSERT INTO usage VALUES(?,?,?,?,?,?,?)",
                params![
                    now_ms(),
                    kind,
                    s.engine,
                    s.model.as_deref(),
                    s.account.as_deref().unwrap_or(crate::routing::DEFAULT),
                    preset.and_then(Value::as_str),
                    s.route["revision"].as_i64().unwrap_or(0)
                ],
            )?;
        }
        // Only definite message loss creates a wake. A possibly received
        // answer is never turned into a retryable message.
        let lost = s
            .finish
            .iter()
            .filter(|(_, state)| {
                matches!(*state, "failed" | "cancelled")
                    && !matches!(kind, "queue_cancelled" | "input_ended" | "draft_refused")
            })
            .map(|(o, _)| o);
        let failed = s.message_origin.iter().filter(|_| {
            matches!(kind, "turn_ended" | "follow_up_failed")
                && s.error.as_deref() == Some("follow_up_failed")
        });
        for origin in lost.chain(failed) {
            let reason = payload["reason"]
                .as_str()
                .or(s.error.as_deref())
                .unwrap_or("session_closed");
            tx.execute(
                "INSERT OR IGNORE INTO undelivered(handle,sid,actor,cid,reason,at_ms)
                SELECT ?1,?2,?3,?4,?5,?6 UNION ALL
                SELECT handle,?2,?3,?4,?5,?6 FROM groups WHERE EXISTS(
                    SELECT 1 FROM json_each(groups.members) WHERE value=?1)",
                params![
                    s.wait_handle,
                    b.session_id,
                    origin.actor,
                    origin.command_id,
                    reason,
                    now_ms()
                ],
            )?;
        }
        // Finalize command results at the revision of the evidence, not the
        // revision of the earlier intent. Later session changes use wait().
        let launched = match s.status {
            _ if s.error.as_deref() == Some("cancelled") => "cancelled",
            Status::Failed => "failed",
            _ => "accepted",
        };
        let launching = s.launching.iter().filter(|_| started);
        let closing = s.closing.iter().filter(|_| closed);
        for (origin, state) in s
            .finish
            .iter()
            .map(|(origin, state)| (origin, *state))
            .chain(launching.map(|origin| (origin, launched)))
            .chain(closing.map(|origin| (origin, "closed")))
        {
            let mut body = s.view();
            body["revision"] = json!(old + 1);
            body["command_id"] = json!(origin.command_id);
            body["state"] = json!(state);
            if kind == "interject_sent" {
                body["mode"] = json!("interject");
            }
            if kind == "message_queued" {
                body["fallback_reason"] = json!("queued_until_turn_end");
            }
            body["accepted"] = json!(!matches!(state, "failed" | "cancelled"));
            if kind == "message_dropped" {
                body["reason"] = payload["reason"].clone();
            }
            if kind == "draft_checked" {
                body["draft_clear"] = json!(true);
                body["checking_draft"] = json!(false);
            }
            if tx.execute("UPDATE receipts SET body=?1 WHERE actor=?2 AND cid=?3 AND json_extract(body,'$.session_id')=?4",
                params![body.to_string(),origin.actor,origin.command_id,b.session_id])?!=1{return Err(STALE)}
        }
        // Beside the outcome of the answer, which it does not change.
        for (origin, state) in &s.told {
            tx.execute(
                "UPDATE receipts SET body=json_set(body,'$.feedback',?1)
                 WHERE actor=?2 AND cid=?3 AND json_extract(body,'$.session_id')=?4",
                params![state, origin.actor, origin.command_id, b.session_id],
            )?;
        }
        let unresolved = s
            .request
            .as_ref()
            .and_then(|r| r.claim.as_ref())
            .filter(|_| s.settled() || s.archived)
            .map(|claim| (claim, "unconfirmed"));
        if let Some((claim, state)) = confirm.or(unresolved) {
            let mut patch = json!({"state":state,"delivery":state,"revision":old+1,"status":s.status,
                "archived":s.archived,"error":s.error,"input_count":s.input_count});
            // Fixed guidance only when the refusal named a known static reason.
            if kind == "input_refused" {
                if let Some(refusal) = payload["reason"].as_str().and_then(Refusal::by_code) {
                    patch["error_detail"] = json!(refusal.detail());
                }
            }
            // Version 1 claims carry no actor. Only the owner could make them.
            let actor = if claim.actor.is_empty() {
                &s.owner
            } else {
                &claim.actor
            };
            if tx.execute("UPDATE receipts SET body=json_patch(body,?1)
                WHERE actor=?2 AND cid=?3 AND json_extract(body,'$.session_id')=?4 AND json_extract(body,'$.state')='unconfirmed'",
                params![patch.to_string(),actor,claim.command_id,b.session_id])?!=1 {return Err(STALE)}
            // Proof names its card, because another one may be open by now.
            let open = s.request.as_ref().map(|r| r.request_id.as_str());
            let named = payload["request_id"].as_str().filter(|_| confirm.is_some());
            if let Some(rid) = named.or(open) {
                let context = json!({"session_id":b.session_id,"now_ms":now_ms()});
                // Only the explicit refusal of the input gives a used permit back.
                let outcome = if kind == "input_refused" {
                    "refused"
                } else {
                    state
                };
                match ledger::conclude(&tx, &context, rid, outcome) {
                    // Answers of an earlier version are not in the ledger.
                    Ok(()) | Err(STALE) => {}
                    Err(e) => return Err(e),
                }
            }
        }
        tx.execute(
            "INSERT INTO events(sid,revision,kind,binding,payload) VALUES(?,?,?,?,?)",
            params![
                b.session_id,
                old + 1,
                kind,
                json!(b).to_string(),
                payload.to_string()
            ],
        )?;
        let seq = tx.last_insert_rowid();
        tx.commit()?;
        s.revision = old + 1;
        s.finish.clear();
        s.told.clear();
        s.audit.clear();
        s.routing_audit = None;
        s.usage = None;
        if started {
            s.launching = None;
        }
        if closed {
            s.closing = None;
        }
        self.changed.saved(s, seq);
        Ok(())
    }
}
impl Audit {
    fn apply(&self, tx: &Transaction, context: &Value) -> Result<Value> {
        let done = match self {
            Self::Configure(change) => ledger::configure(tx, context, change),
            Self::Revoke(id) => ledger::revoke(tx, context, id, "revoked"),
            Self::Withdraw => ledger::withdraw(tx, context),
            Self::Open { request, review } => {
                return ledger::open_review(tx, context, review, request)
            }
            Self::Close {
                request,
                review,
                review_id,
                reply,
                command_id,
                approve,
            } => {
                let reply = reply.as_deref();
                let end = ledger::close_review(
                    tx, context, review, request, review_id, reply, command_id,
                )?;
                return if (end["action"] == "approve") == *approve {
                    Ok(end)
                } else {
                    Err(STALE)
                };
            }
            Self::Claim {
                request,
                review,
                digest,
                command_id,
            } => ledger::claim(tx, context, review, request, digest, command_id).map(drop),
            Self::Answered { request, answer } => {
                ledger::answered(tx, context, request, answer).map(drop)
            }
            Self::Note { request, advice } => ledger::note(tx, context, request, advice),
        };
        done.map(|()| Value::Null)
    }
}
fn latest(db: &Connection) -> Result<i64> {
    Ok(db.query_row(
        "SELECT coalesce((SELECT seq FROM sqlite_sequence WHERE name='events'),0)",
        [],
        |r| r.get(0),
    )?)
}
impl Receipt<'_> {
    fn insert(&self, tx: &Transaction) -> Result<()> {
        let count=tx.execute(
            "INSERT INTO receipts VALUES(?,?,?,?)
                ON CONFLICT(actor,cid) DO UPDATE SET body=excluded.body
                WHERE receipts.digest=excluded.digest AND json_extract(receipts.body,'$.state')='not_accepted'",
            params![
                self.actor,
                self.command.command_id,
                self.command.fingerprint(),
                self.body.to_string()
            ],
        )?;
        if count != 1 {
            // Key conflicts are reported at preflight. Losing a write here
            // aborts the entire transition, with no wake or terminal input.
            return Err(UNAVAILABLE);
        }
        Ok(())
    }
}
