//! Only a digest of the random credential is stored. Claim and admit commit
//! together. A rollback, rejected batch or dropped permit spends nothing.
use super::{launch, Spec, BAD_TOKEN};
use crate::contract::{
    digest, id, now_ms, parse_object, Binding, Result, Session, STALE, UNAVAILABLE,
};
use rusqlite::{params, Connection, OptionalExtension, Transaction};
use serde_json::{json, Value};

pub(crate) fn init(db: &Connection) -> Result<()> {
    db.execute_batch(
        "CREATE TABLE IF NOT EXISTS critic_switch(
            singleton INTEGER PRIMARY KEY CHECK(singleton=1),
            config TEXT NOT NULL, enabled INTEGER NOT NULL, epoch TEXT NOT NULL);
         CREATE TABLE IF NOT EXISTS routing_reviews(
            sid TEXT NOT NULL, turn TEXT NOT NULL, actor TEXT NOT NULL,
            body TEXT NOT NULL, credential TEXT UNIQUE, spec TEXT, expires INTEGER,
            claimed_sid TEXT, claimed_turn TEXT, claimed_binding TEXT, PRIMARY KEY(sid,turn));
         CREATE UNIQUE INDEX IF NOT EXISTS routing_claim
            ON routing_reviews(claimed_sid,claimed_turn) WHERE claimed_sid IS NOT NULL;",
    )?;
    Ok(())
}

pub(super) fn prelaunch(
    tx: &Transaction<'_>,
    s: &Spec,
    body: &Value,
    denied: bool,
) -> Result<Value> {
    let token = denied.then(|| id("rtok_"));
    let mut row = body.clone();
    let review_id = id("prelaunch-");
    row["session_id"] = json!(review_id);
    row["turn_id"] = json!("gate");
    row["review_id"] = json!(review_id);
    tx.execute(
        "INSERT INTO routing_reviews(sid,turn,actor,body,credential,spec,expires)
        VALUES(?1,'gate',?2,?3,?4,?5,?6)",
        params![
            review_id,
            s.actor,
            row.to_string(),
            token.as_ref().map(digest),
            s.key,
            now_ms() + 900_000
        ],
    )?;
    if let Some(token) = token {
        row["review_token"] = json!(token);
    }
    Ok(row)
}

pub(super) fn granted(db: &Connection, s: &Spec) -> Result<Value> {
    let proof = s.proof.as_ref().ok_or(BAD_TOKEN)?;
    let body: String = db
        .query_row(
            "SELECT body FROM routing_reviews WHERE actor=? AND credential=? AND spec=?
         AND expires>? AND claimed_sid IS NULL",
            params![s.actor, proof.hash, s.key, now_ms()],
            |r| r.get(0),
        )
        .optional()?
        .ok_or(BAD_TOKEN)?;
    let mut v = parse_object(body.as_bytes()).map_err(|_| UNAVAILABLE)?;
    v["overridden"] = json!(true);
    v["disposition"] =
        json!({"value":"kept_with_reason","reason":proof.reason,"recorded_at_ms":now_ms()});
    Ok(v)
}

#[derive(Clone, Debug)]
pub(crate) struct Permit {
    binding: Binding,
    actor: String,
    launch: String,
    spec: String,
    epoch: String,
    claim: Option<String>,
    body: Value,
}
impl Permit {
    pub(super) fn new(s: Spec, epoch: &str, mut body: Value) -> Self {
        body["review_id"] = json!(id("review-"));
        body["session_id"] = json!(s.binding.session_id);
        body["turn_id"] = json!(s.binding.turn_id);
        Self {
            binding: s.binding,
            actor: s.actor,
            launch: s.launch,
            spec: s.key,
            epoch: epoch.to_owned(),
            claim: s.proof.map(|p| p.hash),
            body,
        }
    }
    pub fn record(&self, tx: &Transaction<'_>, s: &Session) -> Result<()> {
        let b = &s.binding;
        if b != &self.binding || s.owner != self.actor || launch(s) != self.launch {
            return Err(STALE);
        }
        let n = tx.execute(
            "INSERT INTO routing_reviews(sid,turn,actor,body)
            SELECT ?,?,?,? FROM critic_switch WHERE singleton=1 AND epoch=?",
            params![
                b.session_id,
                b.turn_id,
                s.owner,
                self.body.to_string(),
                self.epoch
            ],
        )?;
        if n != 1 {
            return Err(STALE);
        }
        if let Some(hash) = &self.claim {
            let n = tx.execute(
                "UPDATE routing_reviews SET claimed_sid=?,claimed_turn=?,claimed_binding=?
                WHERE credential=? AND actor=? AND spec=? AND claimed_sid IS NULL AND expires>?",
                params![
                    b.session_id,
                    b.turn_id,
                    digest(b),
                    hash,
                    s.owner,
                    self.spec,
                    now_ms()
                ],
            )?;
            if n != 1 {
                return Err(BAD_TOKEN);
            }
        }
        Ok(())
    }
}

/// Only after certain non-launch, in the transaction which commits that fact.
pub(crate) fn refund(tx: &Transaction<'_>, b: &Binding) -> Result<()> {
    tx.execute(
        "UPDATE routing_reviews SET claimed_sid=NULL,claimed_turn=NULL,claimed_binding=NULL
                WHERE claimed_sid=? AND claimed_turn=? AND claimed_binding=?",
        params![b.session_id, b.turn_id, digest(b)],
    )?;
    Ok(())
}

pub(crate) fn lookup(
    db: &Connection,
    actor: &str,
    owner: &str,
    sid: &str,
    turn: &str,
) -> Result<Option<Value>> {
    let raw:Option<String>=db.query_row(
        "SELECT CASE WHEN r.claimed_sid IS NULL THEN r.body ELSE
            json_set(r.body,'$.launched_session_id',r.claimed_sid,'$.launched_turn_id',r.claimed_turn,
                     '$.disposition',json_extract(c.body,'$.disposition')) END
         FROM routing_reviews r LEFT JOIN routing_reviews c
         ON c.sid=r.claimed_sid AND c.turn=r.claimed_turn
         WHERE r.sid=?1 AND r.turn=?2 AND (r.actor=?3 OR ?3=?4)",
        params![sid,turn,actor,owner], |r|r.get(0)).optional()?;
    raw.map(|s| parse_object(s.as_bytes()).map_err(|_| UNAVAILABLE))
        .transpose()
}

pub(crate) fn recent(db: &Connection, limit: usize, hours: i64) -> Result<Value> {
    if !(1..=500).contains(&limit) || !(1..=87600).contains(&hours) {
        return Err(crate::contract::INVALID);
    }
    let mut q=db.prepare("SELECT sid,turn,body FROM routing_reviews WHERE claimed_sid IS NULL AND json_extract(body,'$.reviewed_at_ms')>=? ORDER BY json_extract(body,'$.reviewed_at_ms') DESC,rowid DESC")?;
    let mut rows = q.query([now_ms() - hours * 3600000])?;
    let (mut pass, mut warning, mut high, mut error, mut overridden) = (0usize, 0, 0, 0, 0);
    let mut items = vec![];
    while let Some(row) = rows.next()? {
        let raw: String = row.get(2)?;
        let v = parse_object(raw.as_bytes())?;
        let verdict = match v["verdict"].as_str() {
            Some("WARNING") => {
                warning += 1;
                "WARNING"
            }
            Some("HIGH_RISK") => {
                high += 1;
                "HIGH_RISK"
            }
            Some("MATCH" | "UNCERTAIN" | "OVERRIDE") => {
                pass += 1;
                "PASS"
            }
            _ => {
                error += 1;
                "ERROR"
            }
        };
        overridden += usize::from(v["overridden"] == true);
        if items.len() >= limit {
            continue;
        }
        let selected = &v["selected"];
        let safe = |v: &Value| {
            v.as_str()
                .filter(|s| !super::backend::sensitive(s))
                .map(|s| s.chars().take(512).collect::<String>())
        };
        let reason = safe(&v["reason"]);
        let sid: String = row.get(0)?;
        let turn: String = row.get(1)?;
        items.push(json!({"review_id":safe(&v["review_id"]).unwrap_or_else(||format!("{sid}/{turn}")),
            "session_id":sid,"turn_id":turn,"created_at":v["reviewed_at_ms"].as_f64().unwrap_or_default()/1000.,
            "verdict":verdict,"agent_type":safe(&selected["agent_type"]),"model":safe(&selected["effective_model"]),
            "thinking_level":safe(&selected["effective_thinking_level"]),"overridden":v["overridden"]==true,
            "override_reason":safe(&v["disposition"]["reason"]),"summary":reason.as_deref().unwrap_or_default(),
            "reasons":reason.iter().collect::<Vec<_>>(),"latency_ms":v["latency_ms"].as_u64(),"error_code":safe(&v["reason_code"])}));
    }
    let blocked = warning + high;
    let total = blocked + pass + error;
    Ok(
        json!({"v":1,"window_hours":hours,"limit":limit,"total":total,"items":items,
        "summary":{"total":total,"pass":pass,"warning":warning,"high_risk":high,"overridden":overridden,"error":error,
        "block_rate":blocked as f64/total.max(1) as f64,"override_rate":overridden as f64/blocked.max(1) as f64}}),
    )
}
