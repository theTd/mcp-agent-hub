//! Settings, budgets, principles, reviews and the audit in the server's own
//! database. Every writing function runs inside a transaction the caller has
//! already opened, next to its own session, receipt and event rows, so an answer
//! and the budget it used are committed together or not at all.
//!
//! One row in `policy_decisions` is one attempt:
//! `reviewing → claimed → confirmed | failed | unconfirmed | refused`, or it ends
//! as `escalated` or `superseded`. The engine's evidence moves it, never a timer.
use super::{
    bound, evaluate,
    review::{self, FAILURES, MODES},
    rules, snapshot,
    subject::Subject,
    WINDOW_MS,
};
use crate::contract::{digest, id, key, Error, Result, INVALID, STALE, UNAVAILABLE};
use rusqlite::{params, Connection, OptionalExtension};
use serde_json::{json, Value};

/// Create with the server's own schema migration.
pub const SCHEMA: &str = "
CREATE TABLE policy_sessions(
    sid TEXT PRIMARY KEY,revision INTEGER NOT NULL,body TEXT NOT NULL);
CREATE TABLE policy_principles(
    principle_id TEXT PRIMARY KEY,sid TEXT NOT NULL,grp TEXT,body TEXT NOT NULL,remaining INTEGER,
    created_at INTEGER NOT NULL,expires_at INTEGER,revoked_at INTEGER,revoke_reason TEXT);
CREATE INDEX policy_principles_sid ON policy_principles(sid);
CREATE INDEX policy_principles_grp ON policy_principles(grp) WHERE grp IS NOT NULL;
CREATE TABLE policy_decisions(
    id TEXT PRIMARY KEY,sid TEXT NOT NULL,request_id TEXT NOT NULL,command_id TEXT,
    state TEXT NOT NULL,source TEXT NOT NULL,reason TEXT NOT NULL,subject_hash TEXT NOT NULL,
    digest TEXT NOT NULL,body TEXT NOT NULL,nonce TEXT,at_ms INTEGER NOT NULL,
    deadline INTEGER,verdict_at INTEGER,ended_at INTEGER);
CREATE INDEX policy_decisions_sid ON policy_decisions(sid,at_ms);
CREATE INDEX policy_decisions_verdict ON policy_decisions(verdict_at) WHERE verdict_at IS NOT NULL;
CREATE UNIQUE INDEX policy_one_answer ON policy_decisions(request_id)
    WHERE state IN ('claimed','confirmed','failed','unconfirmed');
CREATE UNIQUE INDEX policy_one_review ON policy_decisions(sid) WHERE state='reviewing';
";
const MAX_PREFIXES: usize = 32;
const COOLDOWN_MS: i64 = 60_000;

/// `session_id` and `now_ms`, inside an open transaction.
fn enter<'a>(db: &Connection, context: &'a Value) -> Result<(&'a str, i64)> {
    if db.is_autocommit() {
        return Err(Error(503, "transaction_required"));
    }
    scope(context)
}
fn scope(context: &Value) -> Result<(&str, i64)> {
    let sid = context["session_id"].as_str().filter(|s| key(s));
    Ok((
        sid.ok_or(INVALID)?,
        context["now_ms"].as_i64().ok_or(INVALID)?,
    ))
}
fn decode(raw: &str) -> Result<Value> {
    serde_json::from_str(raw).map_err(|_| UNAVAILABLE)
}
fn text<'a>(v: &'a Value, name: &str) -> &'a str {
    v[name].as_str().unwrap_or_default().trim()
}

pub(crate) fn session(db: &Connection, sid: &str) -> Result<(i64, Value)> {
    let row: Option<(i64, String)> = db
        .query_row(
            "SELECT revision,body FROM policy_sessions WHERE sid=?",
            [sid],
            |r| Ok((r.get(0)?, r.get(1)?)),
        )
        .optional()?;
    row.map_or(Ok((0, json!({}))), |(rev, raw)| Ok((rev, decode(&raw)?)))
}
/// Publishing a card only needs this session's switches. No audit scan.
pub(crate) fn needs_principle(
    db: &Connection,
    sid: &str,
    engine: &str,
    review: &Value,
) -> Result<bool> {
    let (_, mut settings) = session(db, sid)?;
    settings["review"] = review.clone();
    Ok(super::needs_principle(&settings, engine))
}
fn keep(db: &Connection, sid: &str, revision: i64, body: &Value) -> Result<()> {
    db.execute(
        "INSERT INTO policy_sessions VALUES(?1,?2,?3)
         ON CONFLICT(sid) DO UPDATE SET revision=?2,body=?3",
        params![sid, revision, body.to_string()],
    )?;
    Ok(())
}

/// Replace the named settings of one session. Used answers are never reset, so
/// writing the same prefixes again does not renew their cap.
pub fn configure(db: &Connection, context: &Value, change: &Value) -> Result<()> {
    let (sid, now) = enter(db, context)?;
    let (revision, mut body) = session(db, sid)?;
    for (name, value) in change.as_object().ok_or(INVALID)? {
        body[name] = match (name.as_str(), value) {
            ("approval_mode", Value::String(m))
                if ["ask", "auto", "bypass"].contains(&m.as_str()) =>
            {
                value.clone()
            }
            ("approval_reviewer", Value::Bool(_)) | ("gate_mode", Value::Null) => value.clone(),
            ("gate_mode", Value::String(m)) if MODES.contains(&m.as_str()) => value.clone(),
            ("rules", _) => {
                body["grant"] = json!(revision + 1);
                json!(rules::normalize(value, sid, now)?)
            }
            ("approve_once_prefixes", Value::Array(all)) => {
                let engine = matches!(context["engine"].as_str(), Some("omp" | "agy"));
                let valid = |p: &Value| p.as_str().is_some_and(rules::valid_prefix);
                if all.len() > MAX_PREFIXES || !all.is_empty() && !engine || !all.iter().all(valid)
                {
                    return Err(INVALID);
                }
                value.clone()
            }
            _ => return Err(INVALID),
        };
    }
    keep(db, sid, revision + 1, &body)
}

/// Everything `evaluate` needs. `review` is the global reviewer section of the
/// trusted configuration.
pub fn settings(db: &Connection, context: &Value, review: &Value) -> Result<Value> {
    load(db, context, review, "")
}
fn load(db: &Connection, context: &Value, review: &Value, except: &str) -> Result<Value> {
    let (sid, now) = scope(context)?;
    let (revision, mut out) = session(db, sid)?;
    out["v"] = json!(1);
    out["session_id"] = json!(sid);
    out["revision"] = json!(revision);
    out["review"] = review.clone();
    out["principles"] = json!(principles(db, context)?);
    let (low_risk, reviewed, prefix_uses): (i64, i64, i64) = db.query_row(
        "SELECT COALESCE(SUM(source='gate'),0),COALESCE(SUM(source='reviewer'),0),
            COALESCE(SUM(source='prefix'),0) FROM policy_decisions
         WHERE sid=? AND command_id IS NOT NULL AND state<>'refused'",
        [sid],
        |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
    )?;
    let mut recent = db.prepare(
        "SELECT subject_hash,state,at_ms FROM policy_decisions WHERE sid=?1 AND id<>?2 AND
            (state IN ('claimed','unconfirmed') OR at_ms>=?3
             AND source IN ('gate','reviewer') AND state NOT IN ('refused','superseded'))",
    )?;
    let recent = recent
        .query_map(params![sid, except, now - WINDOW_MS], |r| {
            Ok(
                json!({"subject_hash":r.get::<_, String>(0)?,"state":r.get::<_, String>(1)?,
                "at_ms":r.get::<_, i64>(2)?}),
            )
        })?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    out["history"] = json!({"low_risk":low_risk,"reviewed":reviewed,"prefix_uses":prefix_uses,
        "recent":recent,"degraded_until_ms":degraded(db, now)?});
    Ok(out)
}

/// The reviewer rests after three failures in a row or five in the window.
fn degraded(db: &Connection, now: i64) -> Result<Option<i64>> {
    let mut rows = db.prepare(
        "SELECT reason,verdict_at FROM policy_decisions WHERE verdict_at>=?
         ORDER BY verdict_at DESC,rowid DESC LIMIT 200",
    )?;
    let ends = rows
        .query_map([now - WINDOW_MS], |r| {
            Ok((r.get::<_, String>(0)?, r.get::<_, i64>(1)?))
        })?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    let failed = |(reason, _): &&(String, i64)| FAILURES.contains(&reason.as_str());
    let tired =
        ends.iter().take_while(failed).count() >= 3 || ends.iter().filter(failed).count() >= 5;
    let last = ends.iter().find(failed);
    Ok(last.filter(|_| tired).map(|(_, at)| at + COOLDOWN_MS))
}

/// Live principles of this session and of its group: every prohibition, then
/// the newest permits.
pub fn principles(db: &Connection, context: &Value) -> Result<Vec<Value>> {
    let (sid, now) = scope(context)?;
    let mut rows = db.prepare(
        "SELECT principle_id,sid,grp,body,remaining,expires_at FROM policy_principles
         WHERE (sid=?1 OR grp=?2) AND revoked_at IS NULL AND (expires_at IS NULL OR expires_at>?3)
            AND (remaining IS NULL OR remaining>0)
         ORDER BY json_extract(body,'$.decision')='forbid' DESC,created_at DESC,rowid DESC",
    )?;
    let mut rows = rows.query(params![sid, context["group"].as_str(), now])?;
    let mut out = vec![];
    let mut permits = 0;
    while let Some(r) = rows.next()? {
        let mut p = decode(&r.get::<_, String>(3)?)?;
        permits += usize::from(p["decision"] != "forbid");
        if permits > 64 {
            break;
        }
        let group: Option<String> = r.get(2)?;
        p["principle_id"] = json!(r.get::<_, String>(0)?);
        p["scope"] = json!(if group.is_some() { "group" } else { "session" });
        p["session_id"] = json!(r.get::<_, String>(1)?);
        p["group"] = json!(group);
        p["remaining"] = json!(r.get::<_, Option<i64>>(4)?);
        p["expires_at_ms"] = json!(r.get::<_, Option<i64>>(5)?);
        out.push(p);
    }
    Ok(out)
}

/// Withdraw one principle of this session, or one its group shares.
pub fn revoke(db: &Connection, context: &Value, principle_id: &str, reason: &str) -> Result<()> {
    let (sid, now) = enter(db, context)?;
    let changed = db.execute(
        "UPDATE policy_principles SET revoked_at=?1,revoke_reason=?2
         WHERE principle_id=?3 AND revoked_at IS NULL AND (sid=?4 OR grp=?5)",
        params![now, reason, principle_id, sid, context["group"].as_str()],
    )?;
    if changed == 1 {
        Ok(())
    } else {
        Err(STALE)
    }
}

/// Commit the unattended answer that `evaluate` advised with this digest. The
/// judgement is repeated on the committed settings, the only place where a
/// budget is taken. Returns the answer to store as the request's claim.
pub fn claim(
    db: &Connection,
    context: &Value,
    review: &Value,
    request: &Value,
    expected: &str,
    command_id: &str,
) -> Result<Value> {
    let (sid, now) = enter(db, context)?;
    let advice = evaluate(&load(db, context, review, "")?, context, request);
    if !matches!(advice["action"].as_str(), Some("approve" | "deny"))
        || advice["digest"] != expected
    {
        return Err(STALE);
    }
    let body = consume(db, sid, &advice)?;
    let row = Row {
        id: id("decision-"),
        command_id: Some(command_id),
        state: "claimed",
        source: text(&advice, "source"),
        reason: text(&advice, "reason"),
        subject_hash: text(&advice, "subject_hash"),
        digest: expected,
        body: &body,
        nonce: None,
        deadline: None,
    };
    row.insert(db, sid, request, now)?;
    supersede(db, sid, now)?;
    Ok(answer(&advice, command_id))
}
fn answer(advice: &Value, command_id: &str) -> Value {
    let decision = if advice["action"] == "deny" {
        "deny"
    } else {
        "approve"
    };
    json!({"action":decision,"decision":decision,"command_id":command_id,
        "actor":format!("policy:{}", text(advice, "source")),"deny_reason":advice["deny_reason"],
        "reason":advice["reason"],"rule_id":advice["rule_id"],"principle_id":advice["principle_id"]})
}

/// Take one use of the rule or principle an answer rests on.
fn consume(db: &Connection, sid: &str, advice: &Value) -> Result<Value> {
    let mut body = json!({"decision":advice["action"],"advice":advice});
    if advice["action"] == "review" {
        body["decision"] = json!("approve");
    }
    if let Some(rule_id) = advice["rule_id"].as_str() {
        body["grant"] = count(db, sid, rule_id, -1, None)?;
    }
    if let Some(principle_id) = advice["principle_id"].as_str() {
        let used = db.execute(
            "UPDATE policy_principles SET remaining=remaining-1 WHERE principle_id=?
             AND revoked_at IS NULL AND (remaining IS NULL OR remaining>0)",
            [principle_id],
        )?;
        if used != 1 {
            return Err(STALE);
        }
    }
    Ok(body)
}
/// Move a rule's balance. A refund names the grant it was taken from, so it can
/// never enlarge a rule the parent has written since.
fn count(
    db: &Connection,
    sid: &str,
    rule_id: &str,
    by: i64,
    grant: Option<&Value>,
) -> Result<Value> {
    let (revision, mut body) = session(db, sid)?;
    let current = body["grant"].clone();
    if grant.is_some_and(|g| *g != current) {
        return Ok(current);
    }
    let rule = body["rules"]
        .as_array_mut()
        .and_then(|all| all.iter_mut().find(|r| r["rule_id"] == rule_id))
        .ok_or(STALE)?;
    let left = rule["remaining"].as_i64().ok_or(STALE)? + by;
    if left < 0 {
        return Err(STALE);
    }
    rule["remaining"] = json!(left);
    keep(db, sid, revision + 1, &body)?;
    Ok(current)
}

struct Row<'a> {
    id: String,
    command_id: Option<&'a str>,
    state: &'a str,
    source: &'a str,
    reason: &'a str,
    subject_hash: &'a str,
    digest: &'a str,
    body: &'a Value,
    nonce: Option<&'a str>,
    deadline: Option<i64>,
}
impl Row<'_> {
    /// A second live answer for one request, or a second review in one session,
    /// breaks a unique index and is reported as stale.
    fn insert(&self, db: &Connection, sid: &str, request: &Value, now: i64) -> Result<()> {
        let added = db.execute(
            "INSERT INTO policy_decisions(id,sid,request_id,command_id,state,source,reason,
                subject_hash,digest,body,nonce,at_ms,deadline)
             VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT DO NOTHING",
            params![
                self.id,
                sid,
                request["request_id"].as_str().ok_or(INVALID)?,
                self.command_id,
                self.state,
                self.source,
                self.reason,
                self.subject_hash,
                self.digest,
                self.body.to_string(),
                self.nonce,
                now,
                self.deadline
            ],
        )?;
        if added == 1 {
            Ok(())
        } else {
            Err(STALE)
        }
    }
}

/// What the terminal and the engine proved about the claimed answer:
/// `refused` (certainly no input, the only refund), `confirmed`, `failed` (the
/// engine did something else) or `unconfirmed`. Repeating a result is harmless.
pub fn conclude(db: &Connection, context: &Value, request_id: &str, outcome: &str) -> Result<()> {
    let (sid, now) = enter(db, context)?;
    if !["refused", "confirmed", "failed", "unconfirmed"].contains(&outcome) {
        return Err(INVALID);
    }
    let live: Option<Open> = db
        .query_row(
            "SELECT sid,id,body,at_ms FROM policy_decisions WHERE sid=?1 AND request_id=?2 AND
                (state='claimed' OR state='unconfirmed' AND ?3 IN ('confirmed','failed'))",
            [sid, request_id, outcome],
            open,
        )
        .optional()?;
    let Some(live) = live else {
        let same: bool = db.query_row(
            "SELECT EXISTS(SELECT 1 FROM policy_decisions WHERE sid=? AND request_id=? AND state=?)",
            [sid, request_id, outcome],
            |r| r.get(0),
        )?;
        return if same { Ok(()) } else { Err(STALE) };
    };
    settle(db, live, now, outcome)
}

/// An answer whose outcome is open: `(sid, id, body, at_ms)`.
type Open = (String, String, String, i64);
fn open(r: &rusqlite::Row) -> rusqlite::Result<Open> {
    Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?))
}
/// Record the outcome of one answer together with all that depends on it.
fn settle(db: &Connection, (sid, row, raw, said): Open, now: i64, outcome: &str) -> Result<()> {
    db.execute(
        "UPDATE policy_decisions SET state=?,ended_at=? WHERE id=?",
        params![outcome, now, row],
    )?;
    let body = decode(&raw)?;
    if outcome != "refused" {
        return establish(db, &sid, &body["principle"], said, now, outcome);
    }
    if let Some(rule_id) = body["advice"]["rule_id"].as_str() {
        count(db, &sid, rule_id, 1, Some(&body["grant"]))?;
    }
    if let Some(principle_id) = body["advice"]["principle_id"].as_str() {
        db.execute(
            "UPDATE policy_principles SET remaining=remaining+1 WHERE principle_id=?",
            [principle_id],
        )?;
    }
    Ok(())
}

/// Let the standing word of an answer take effect. Only proof makes a permit or
/// lifts an older word. A refusal holds without it, because it only narrows.
fn establish(
    db: &Connection,
    sid: &str,
    principle: &Value,
    said: i64,
    now: i64,
    outcome: &str,
) -> Result<()> {
    let (body, group) = (&principle["body"], principle["group"].as_str());
    let opposite = match body["decision"].as_str() {
        Some("forbid") => "permit",
        Some("permit") if outcome == "confirmed" => "forbid",
        _ => return Ok(()),
    };
    // An unshared word never reaches beyond its own session.
    const OPPOSED: &str = "(sid=?1 AND grp IS NULL OR grp=?2)
        AND json_extract(body,'$.decision')=?3 AND json_extract(body,'$.subject_family')=?4";
    let family = body["subject_family"].as_str();
    // Late proof does not bring back what the parent has since taken back.
    let outdated: bool = db.query_row(
        &format!(
            "SELECT EXISTS(SELECT 1 FROM policy_principles WHERE {OPPOSED} AND created_at>?5)"
        ),
        params![sid, group, opposite, family, said],
        |r| r.get(0),
    )?;
    if outdated {
        return Ok(());
    }
    if outcome == "confirmed" {
        db.execute(
            &format!(
                "UPDATE policy_principles SET revoked_at=?5,revoke_reason='superseded'
                 WHERE {OPPOSED} AND revoked_at IS NULL"
            ),
            params![sid, group, opposite, family, now],
        )?;
    }
    db.execute(
        "INSERT INTO policy_principles(principle_id,sid,grp,body,remaining,created_at,expires_at)
         VALUES(?,?,?,?,?,?,?) ON CONFLICT(principle_id) DO NOTHING",
        params![
            principle["id"].as_str(),
            sid,
            group,
            body.to_string(),
            principle["uses"].as_i64(),
            said,
            principle["expires_at_ms"].as_i64()
        ],
    )?;
    Ok(())
}

/// A person or the parent answered: call this in the transaction that claims the
/// request, with the request as it was before. It retires a running review.
/// `answer` is `{actor,command_id,decision,deny_reason,approval_principle,one_off,
/// share,uses,expires_at_ms}`. Returns the id of the principle that takes effect
/// once `conclude` reports the outcome.
pub fn answered(
    db: &Connection,
    context: &Value,
    request: &Value,
    answer: &Value,
) -> Result<Option<String>> {
    let (sid, now) = enter(db, context)?;
    if !bound(&Value::Null, context, request) {
        return Err(STALE);
    }
    let subject = Subject::of(context, request);
    supersede(db, sid, now)?;
    let decision = answer["decision"].as_str().ok_or(INVALID)?;
    let shown = snapshot(&subject, context);
    let principle = principle(context, request, &subject, answer, &shown);
    let row = Row {
        id: id("decision-"),
        command_id: Some(answer["command_id"].as_str().ok_or(INVALID)?),
        state: "claimed",
        source: "answer",
        reason: "answered",
        subject_hash: &subject.hash,
        digest: "",
        body: &json!({"decision":decision,"actor":answer["actor"],"deny_reason":answer["deny_reason"],
            "advice":{"subject":shown},"principle":principle}),
        nonce: None,
        deadline: None,
    };
    row.insert(db, sid, request, now)?;
    Ok(principle["id"].as_str().map(Into::into))
}
/// The standing word in this answer, or null.
fn principle(
    context: &Value,
    request: &Value,
    subject: &Subject,
    answer: &Value,
    shown: &Value,
) -> Value {
    let words = text(answer, "approval_principle");
    let (effect, words) = match answer["decision"].as_str() {
        Some("approve") if !words.is_empty() => ("permit", words),
        Some("deny") if words.is_empty() => ("forbid", text(answer, "deny_reason")),
        Some("deny") => ("forbid", words),
        _ => return Value::Null,
    };
    // Nothing standing can be said about a subject without a name.
    if answer["one_off"] == true || subject.kind == "other" || subject.evidence == 0 {
        return Value::Null;
    }
    let outside = shown["targets"]
        .as_array()
        .into_iter()
        .flatten()
        .any(|t| t["scope"] == "outside")
        || context["facts"]["run_dir"]["scope"] == "outside";
    let permit = effect == "permit";
    let group = context["group"]
        .as_str()
        .filter(|_| answer["share"] == true);
    json!({"id":id("principle-"),"group":group,"uses":answer["uses"],
        "expires_at_ms":answer["expires_at_ms"],
        "body":{"decision":effect,"subject_kind":subject.kind,"subject_family":subject.family(),
            "match":shown["match"],"text":words,"actor":answer["actor"],
            "request_id":request["request_id"],"allow_sandbox_bypass":permit && subject.bypass,
            "allow_outside_roots":permit && outside}})
}

fn supersede(db: &Connection, sid: &str, now: i64) -> Result<()> {
    db.execute(
        "UPDATE policy_decisions SET state='superseded',reason='superseded',ended_at=?
         WHERE sid=? AND state='reviewing'",
        params![now, sid],
    )?;
    Ok(())
}
/// The card is gone without an answer of the Hub, or the turn is over.
pub fn withdraw(db: &Connection, context: &Value) -> Result<()> {
    let (sid, now) = enter(db, context)?;
    supersede(db, sid, now)
}

/// Whether a review still holds this card. The parent is not woken meanwhile.
#[cfg(test)]
pub fn held(db: &Connection, context: &Value, request_id: &str) -> Result<bool> {
    let (sid, now) = scope(context)?;
    Ok(db.query_row(
        "SELECT EXISTS(SELECT 1 FROM policy_decisions WHERE sid=?1 AND request_id=?2
            AND state='reviewing' AND deadline>?3)",
        params![sid, request_id, now],
        |r| r.get(0),
    )?)
}

/// Reserve a review and return its ticket for the server's dispatcher:
/// `{state:"open",review_id,deadline_ms,ticket}`. Otherwise `busy` (try again
/// before `retry_by_ms`) or `ask` with a reason.
pub fn open_review(
    db: &Connection,
    context: &Value,
    review: &Value,
    request: &Value,
) -> Result<Value> {
    let (sid, now) = enter(db, context)?;
    let ask = |reason: &str| Ok(json!({"state":"ask","reason":reason}));
    let open: Option<String> = db
        .query_row(
            "SELECT request_id FROM policy_decisions WHERE sid=? AND state='reviewing'",
            [sid],
            |r| r.get(0),
        )
        .optional()?;
    if let Some(open) = open {
        supersede(db, sid, now)?;
        // Whoever opened it has lost it, so its verdict can no longer arrive.
        if request["request_id"] == open {
            return ask("review_lost");
        }
    }
    let settings = load(db, context, review, "")?;
    let advice = evaluate(&settings, context, request);
    if advice["action"] != "review" {
        return Ok(json!({"state":"ask","reason":advice["reason"],"advice":advice}));
    }
    // Only the engine's own switch proves that a reviewer cannot use a tool. A
    // prompt that forbids it does not.
    if context["reviewer"]["toolless"] != true {
        return ask("reviewer_not_isolated");
    }
    // The reviewer weighs the request against what the parent wants in this turn.
    let told = &context["task"]["turn_id"];
    if !told.is_string() || *told != context["turn_id"] {
        return ask("intent_unknown");
    }
    let Some(limits) = review::limits(review) else {
        return ask("disabled");
    };
    let Some(since) = context["requested_at_ms"].as_i64() else {
        return ask("stale");
    };
    if now - since > limits.queue_ms {
        return ask("queue_timeout");
    }
    let inflight: i64 = db.query_row(
        "SELECT COUNT(*) FROM policy_decisions WHERE state='reviewing' AND deadline>?",
        [now],
        |r| r.get(0),
    )?;
    if inflight >= limits.inflight {
        return Ok(json!({"state":"busy","retry_by_ms":since + limits.queue_ms}));
    }
    let nonce = id("");
    let subject = Subject::of(context, request);
    let Some(ticket) = review::ticket(&settings, context, &subject, &advice, &nonce) else {
        return ask("insufficient_evidence");
    };
    let row = Row {
        id: id("review-"),
        command_id: None,
        state: "reviewing",
        source: "reviewer",
        reason: "needs_review",
        subject_hash: &subject.hash,
        digest: text(&advice, "digest"),
        body: &json!({"advice":advice}),
        nonce: Some(&nonce),
        deadline: Some(now + limits.timeout_ms),
    };
    row.insert(db, sid, request, now)?;
    Ok(json!({"state":"open","review_id":row.id,"deadline_ms":row.deadline,"ticket":ticket}))
}

/// Only an approving verdict needs a speculative claim. The commit still
/// checks all evidence and the deadline in the same transaction as the key.
pub(crate) fn approving(
    db: &Connection,
    now: i64,
    id: &str,
    reply: &str,
    review: &Value,
    digest: &Value,
) -> Result<bool> {
    let Some(limits) = review::limits(review) else {
        return Ok(false);
    };
    let row: Option<(String, String)> = db
        .query_row(
            "SELECT nonce,subject_hash FROM policy_decisions WHERE id=?1 AND state='reviewing'
        AND deadline>?2 AND digest=?3",
            params![id, now, digest.as_str()],
            |r| Ok((r.get(0)?, r.get(1)?)),
        )
        .optional()?;
    Ok(row.is_some_and(|(nonce, hash)| {
        review::verdict(reply, &nonce, &hash, limits.confidence).is_some_and(|v| v.approve)
    }))
}

/// The reviewer's reply, or why there is none (`backend_error`). An approval is
/// claimed in this same transaction, after the request, its files, the settings
/// and the budgets have been judged again. Returns the answer to store, or
/// `{action:"ask",reason,suggestion,summary}` to publish the card.
pub fn close_review(
    db: &Connection,
    context: &Value,
    review: &Value,
    request: &Value,
    review_id: &str,
    reply: Option<&str>,
    command_id: &str,
) -> Result<Value> {
    let (sid, now) = enter(db, context)?;
    let row: Option<(String, String, String, i64)> = db
        .query_row(
            "SELECT nonce,subject_hash,digest,deadline FROM policy_decisions
             WHERE id=? AND sid=? AND request_id=? AND state='reviewing'",
            params![review_id, sid, request["request_id"].as_str()],
            |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?)),
        )
        .optional()?;
    let (nonce, subject_hash, digest, deadline) = row.ok_or(STALE)?;
    let limits = review::limits(review);
    let escalate = |reason: &str, summary: &str, deny: bool| {
        db.execute(
            "UPDATE policy_decisions SET state='escalated',reason=?1,verdict_at=?2,ended_at=?2,
                body=json_set(body,'$.summary',?3) WHERE id=?4",
            params![reason, now, summary, review_id],
        )?;
        let required = review["require_parent_principle"] != false;
        Ok(json!({"action":"ask","reason":reason,"summary":summary,
            "suggestion":deny.then_some("deny"),"principle_required":required}))
    };
    if now >= deadline {
        return escalate("review_timeout", "", false);
    }
    let (Some(reply), Some(limits)) = (reply, limits) else {
        return escalate("backend_error", "", false);
    };
    let Some(verdict) = review::verdict(reply, &nonce, &subject_hash, limits.confidence) else {
        return escalate("invalid_output", "", false);
    };
    if !verdict.approve {
        return escalate(verdict.reason, &verdict.summary, verdict.deny);
    }
    let advice = evaluate(&load(db, context, review, review_id)?, context, request);
    if advice["action"] != "review" || advice["digest"] != digest {
        return escalate("screen_changed", &verdict.summary, false);
    }
    let mut body = consume(db, sid, &advice)?;
    body["summary"] = json!(verdict.summary);
    let claimed = db.execute(
        "UPDATE OR IGNORE policy_decisions SET state='claimed',reason='approved',command_id=?1,
            verdict_at=?2,body=?3 WHERE id=?4 AND state='reviewing'",
        params![command_id, now, body.to_string(), review_id],
    )?;
    if claimed != 1 {
        return Err(STALE);
    }
    let mut out = answer(&advice, command_id);
    out["reason"] = json!("approved");
    out["summary"] = body["summary"].clone();
    Ok(out)
}

/// End overdue reviews. Returns the `(session_id, request_id)` of every card
/// that now has to be published.
#[cfg(test)]
pub fn expire(db: &Connection, now_ms: i64) -> Result<Vec<(String, String)>> {
    end(db, now_ms, "review_timeout", now_ms, Some(now_ms))
}
/// After a restart: a review has lost its reviewer and a claim its proof.
/// Neither is ever sent again. Returns the cards to publish.
pub fn recover(db: &Connection, now_ms: i64) -> Result<Vec<(String, String)>> {
    let cards = end(db, now_ms, "hub_restarted", i64::MAX, None)?;
    let open: Vec<Open> = db
        .prepare("SELECT sid,id,body,at_ms FROM policy_decisions WHERE state='claimed'")?
        .query_map([], open)?
        .collect::<rusqlite::Result<_>>()?;
    for answer in open {
        settle(db, answer, now_ms, "unconfirmed")?;
    }
    Ok(cards)
}
fn end(
    db: &Connection,
    now: i64,
    reason: &str,
    due: i64,
    verdict_at: Option<i64>,
) -> Result<Vec<(String, String)>> {
    if db.is_autocommit() {
        return Err(Error(503, "transaction_required"));
    }
    let mut rows = db.prepare(
        "UPDATE policy_decisions SET state='escalated',reason=?,ended_at=?,verdict_at=?
         WHERE state='reviewing' AND deadline<=? RETURNING sid,request_id",
    )?;
    let cards = rows
        .query_map(params![reason, now, verdict_at, due], |r| {
            Ok((r.get(0)?, r.get(1)?))
        })?
        .collect::<rusqlite::Result<_>>()?;
    Ok(cards)
}

/// Keep advice that led to no key press, such as a shadow approval. The same
/// judgement of one card is kept once.
pub fn note(db: &Connection, context: &Value, request: &Value, advice: &Value) -> Result<()> {
    let (sid, now) = enter(db, context)?;
    let row = Row {
        id: format!("advice-{}", digest(&json!([sid, advice["digest"]]))),
        command_id: None,
        state: "advised",
        source: "advice",
        reason: text(advice, "reason"),
        subject_hash: text(advice, "subject_hash"),
        digest: text(advice, "digest"),
        body: &json!({"advice":advice}),
        nonce: None,
        deadline: None,
    };
    match row.insert(db, sid, request, now) {
        Err(STALE) => Ok(()),
        other => other,
    }
}

/// The newest decisions of one session, for the card, the console and exports.
/// Commands appear only as a redacted summary.
pub fn audit(db: &Connection, session_id: &str, limit: u32) -> Result<Vec<Value>> {
    let mut rows = db.prepare(
        "SELECT id,request_id,command_id,state,source,reason,body,at_ms,ended_at
         FROM policy_decisions WHERE sid=? ORDER BY at_ms DESC,rowid DESC LIMIT ?",
    )?;
    let mut rows = rows.query(params![session_id, limit])?;
    let mut out = vec![];
    while let Some(r) = rows.next()? {
        let body = decode(&r.get::<_, String>(6)?)?;
        let advice = &body["advice"];
        out.push(json!({"decision_id":r.get::<_, String>(0)?,"request_id":r.get::<_, String>(1)?,
            "command_id":r.get::<_, Option<String>>(2)?,"state":r.get::<_, String>(3)?,
            "source":r.get::<_, String>(4)?,"reason":r.get::<_, String>(5)?,
            "decision":body["decision"],"actor":body["actor"],
            "deny_reason":if body["deny_reason"].is_null() {&advice["deny_reason"]} else {&body["deny_reason"]},
            "summary":body["summary"],"rule_id":advice["rule_id"],"principle_id":advice["principle_id"],
            "stage":advice["stage"],"lane":advice["lane"],"shadow":advice["shadow"],
            "risk_tags":advice["risk_tags"],"subject":advice["subject"],
            "at_ms":r.get::<_, i64>(7)?,"ended_at_ms":r.get::<_, Option<i64>>(8)?}));
    }
    Ok(out)
}
