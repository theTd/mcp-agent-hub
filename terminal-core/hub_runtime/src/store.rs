//! The state, delivery intent, receipt and event share one commit boundary.
use crate::contract::*;
use rusqlite::{params, Connection, OptionalExtension};
use serde_json::{json, Value};
use std::{
    collections::HashMap,
    path::Path,
    sync::{Arc, Mutex},
    time::Duration,
};

/// A receiver is allocated only for live handles. Closing the sender also wakes
/// waiters, who always reread the committed state.
#[derive(Default, Clone)]
pub struct Signals(Arc<Mutex<HashMap<String, watch::Sender<i64>>>>);
impl Signals {
    pub fn listen(&self, handle: &str) -> Option<watch::Receiver<i64>> {
        self.0
            .lock()
            .unwrap()
            .get(handle)
            .map(watch::Sender::subscribe)
    }
    fn saved(&self, s: &Session, seq: i64) {
        let mut senders = self.0.lock().unwrap();
        if s.archived {
            senders.remove(&s.wait_handle);
        } else {
            senders
                .entry(s.wait_handle.clone())
                .or_insert_with(|| watch::channel(0).0)
                .send_replace(seq);
        }
    }
}
use tokio::sync::watch;

pub struct Store {
    db: Connection,
    changed: Signals,
    source: String,
}

pub struct Receipt<'a> {
    pub command: &'a Command,
    pub body: &'a Value,
}

impl Store {
    pub fn open(path: &Path, changed: Signals) -> Result<Self> {
        let db = Connection::open(path)?;
        db.busy_timeout(Duration::from_millis(500))?;
        db.execute_batch(
            "PRAGMA journal_mode=WAL; PRAGMA synchronous=FULL; PRAGMA foreign_keys=ON;",
        )?;
        let version: i64 = db.query_row("PRAGMA user_version", [], |row| row.get(0))?;
        match version {
            0 => {
                db.execute_batch("BEGIN IMMEDIATE;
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
                CREATE INDEX active ON sessions(archived);
                PRAGMA user_version=1;")?;
                db.execute("INSERT INTO source VALUES(?)", [id("db-")])?;
                db.execute_batch("COMMIT;")?;
            }
            1 => {}
            _ => return Err(Error(503, "unsupported_database")),
        }
        let source = db.query_row("SELECT id FROM source", [], |r| r.get(0))?;
        Ok(Self {
            db,
            changed,
            source,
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
        })
    }

    fn load(&self, sql: &str, owner: &str, key: &str) -> Result<Session> {
        let raw: String = self
            .db
            .query_row(sql, [owner, key], |r| r.get(0))
            .optional()?
            .ok_or(UNKNOWN)?;
        serde_json::from_str(&raw).map_err(|_| UNAVAILABLE)
    }
    pub fn session(&self, owner: &str, sid: &str) -> Result<Session> {
        self.load(
            "SELECT image FROM sessions WHERE owner=? AND sid=?",
            owner,
            sid,
        )
    }
    pub fn wait(&self, owner: &str, handle: &str) -> Result<Value> {
        Ok(self
            .load(
                "SELECT image FROM sessions WHERE owner=? AND handle=?",
                owner,
                handle,
            )?
            .wait())
    }
    pub fn archive(&self, owner: &str, sid: &str) -> Result<Value> {
        let s = self.session(owner, sid)?;
        if !s.archived {
            return Err(UNKNOWN);
        }
        let mut v = s.wait();
        v["task"] = json!(s.task);
        v["source_instance"] = json!(self.source);
        let mut stmt = self.db.prepare(
            "SELECT seq,revision,kind,binding,payload,at_ms FROM events WHERE sid=? ORDER BY seq",
        )?;
        let mut rows = stmt.query([sid])?;
        let mut events = vec![];
        while let Some(r) = rows.next()? {
            let decode = |i: usize| {
                serde_json::from_str::<Value>(&r.get::<_, String>(i)?).map_err(|_| UNAVAILABLE)
            };
            events.push(json!({"source_instance":self.source,"object_id":sid,"seq":r.get::<_,i64>(0)?,"revision":r.get::<_,i64>(1)?,"kind":r.get::<_,String>(2)?,
                "binding":decode(3)?,"payload":decode(4)?,"at_ms":r.get::<_,i64>(5)?}));
        }
        v["events"] = Value::Array(events);
        Ok(v)
    }
    pub fn active(&self) -> Result<Vec<Session>> {
        let mut stmt = self
            .db
            .prepare("SELECT image FROM sessions WHERE archived=0")?;
        let rows = stmt.query_map([], |r| r.get::<_, String>(0))?;
        rows.map(|raw| serde_json::from_str(&raw?).map_err(|_| UNAVAILABLE))
            .collect()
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
        Ok(Some(serde_json::from_str(&raw).map_err(|_| UNAVAILABLE)?))
    }

    // Private recovery evidence, not a client-visible transition. Pin it once
    // without advancing the revision, emitting an event or waking waiters.
    pub fn remember_logger(&self, s: &mut Session, pid: u64) -> Result<()> {
        let b = &s.binding;
        if self.db.execute(
            "UPDATE sessions SET image=json_set(image,'$.logger_pid',?)
             WHERE sid=? AND owner=? AND instance=? AND turn=? AND revision=? AND archived=0
             AND json_extract(image,'$.pid')=? AND json_extract(image,'$.logger_pid') IS NULL",
            params![
                u32::try_from(pid).map_err(|_| STALE)?,
                b.session_id,
                s.owner,
                b.session_instance,
                b.turn_id,
                s.revision,
                s.pid
            ],
        )? != 1
        {
            return Err(STALE);
        }
        s.logger_pid = Some(pid);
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
        confirm: Option<(&str, &str)>,
    ) -> Result<()> {
        let tx = self.db.transaction()?;
        let b = &s.binding;
        let old = s.revision;
        let mut image = serde_json::to_value(&*s).map_err(|_| UNAVAILABLE)?;
        image["revision"] = json!(old + 1);
        let started = s.status != Status::Starting && s.launching.is_some();
        let closed = s.archived && s.closing.is_some();
        if started {
            image["launching"] = Value::Null;
        }
        if closed {
            image["closing"] = Value::Null;
        }
        if old == 0 {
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
            "UPDATE sessions SET image=?,revision=revision+1,archived=?
                WHERE sid=? AND owner=? AND instance=? AND turn=? AND revision=? AND archived=0",
            params![
                image.to_string(),
                s.archived,
                b.session_id,
                s.owner,
                b.session_instance,
                b.turn_id,
                old
            ],
        )? != 1
        {
            return Err(STALE);
        }
        if let Some(Receipt { command, body }) = receipt {
            tx.execute(
                "INSERT INTO receipts VALUES(?,?,?,?)",
                params![
                    s.owner,
                    command.command_id,
                    command.fingerprint(),
                    body.to_string()
                ],
            )?;
        }
        // Finalize command results at the revision of the evidence, not the
        // revision of the earlier intent. Later session changes use wait().
        for (cid, state) in [
            s.launching.as_deref().filter(|_| started).map(|cid| {
                (
                    cid,
                    if s.status == Status::Running {
                        "accepted"
                    } else {
                        "failed"
                    },
                )
            }),
            s.closing
                .as_deref()
                .filter(|_| closed)
                .map(|cid| (cid, "closed")),
        ]
        .into_iter()
        .flatten()
        {
            let mut body = s.view();
            body["revision"] = json!(old + 1);
            body["command_id"] = json!(cid);
            body["state"] = json!(state);
            body["accepted"] = json!(state != "failed");
            if tx.execute("UPDATE receipts SET body=?1 WHERE actor=?2 AND cid=?3 AND json_extract(body,'$.session_id')=?4",
                params![body.to_string(),s.owner,cid,b.session_id])?!=1{return Err(STALE)}
        }
        let unresolved = s
            .request
            .as_ref()
            .and_then(|r| r.claim.as_ref())
            .filter(|_| s.settled() || s.archived)
            .map(|claim| (claim.command_id.as_str(), "unconfirmed"));
        if let Some((cid, state)) = confirm.or(unresolved) {
            let patch = json!({"state":state,"delivery":state,"revision":old+1,"status":s.status,
                "archived":s.archived,"error":s.error,"input_count":s.input_count});
            if tx.execute("UPDATE receipts SET body=json_patch(body,?1)
                WHERE actor=?2 AND cid=?3 AND json_extract(body,'$.session_id')=?4 AND json_extract(body,'$.state')='unconfirmed'",
                params![patch.to_string(),s.owner,cid,b.session_id])?!=1 {return Err(STALE)}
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
