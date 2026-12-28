//! Proves that every parent got every answer it was waiting for.
//!
//! The old Hub cannot tell a collected answer from one that only left the process, so the
//! receipts come from the parents: `[{sid,turn,handle,result,content}]`, one entry for each turn
//! of each session a wait handle followed. A handle serves many turns: a new one drops the stored
//! result, and the earlier ones are only left as events. `content` is null without an answer.
use super::{
    source::{digest, each, text, Source},
    Object, Res,
};
use serde_json::{json, Value};
use std::collections::{BTreeMap, BTreeSet};

pub struct Delivery {
    pub key: String,
    pub session: String,
    pub image: Value,
}

const NEEDED: [&str; 7] = [
    "session_id",
    "turn_id",
    "wait_handle",
    "final_response",
    "previous_turn_id",
    "previous_turn_answer",
    "completion_reported",
];

/// Handle, session, turn. Without a handle, any one that followed the session will do.
type Key = (String, String, String);

/// What the inbox knows about the answer of a turn. An empty text is a turn without one.
#[derive(Default)]
struct Expected {
    sent: Option<String>,
    /// The id of the result that the handle still stores.
    stored: Option<String>,
    /// The ids of its completion events.
    ended: Vec<String>,
}

/// The answer in a stored result or an event. None is an entry that has no such field.
fn said(entry: &Value) -> Option<String> {
    let fields = ["final_response", "content"].map(|name| entry.get(name));
    let mut texts = fields.iter().flatten().filter_map(|v| v.as_str());
    let known = fields.iter().any(Option::is_some);
    known.then(|| texts.find(|t| !t.is_empty()).unwrap_or("").into())
}

/// The answer the archive has for a turn.
fn archived<'a>(session: &'a Object, turn: &str) -> Option<&'a str> {
    if text(session, "turn_id") == turn {
        Some(text(session, "final_response"))
    } else if !turn.is_empty() && text(session, "previous_turn_id") == turn {
        Some(text(session, "previous_turn_answer"))
    } else {
        None
    }
}

/// The members of a handle, the turn each is bound to, and the entries of its stored result.
fn binding(row: &Object) -> Option<(Vec<String>, BTreeMap<String, String>, Vec<Value>)> {
    let members = serde_json::from_str(text(row, "session_ids_json")).ok()?;
    let turns = serde_json::from_str(text(row, "turn_ids_json")).ok()?;
    let entries = match text(row, "result_json") {
        "" => vec![],
        raw => match serde_json::from_str(raw).ok()? {
            Value::Object(mut result) => match result.remove("results") {
                Some(Value::Array(entries)) if !entries.is_empty() => entries,
                _ => vec![Value::Object(result)],
            },
            _ => return None,
        },
    };
    Some((members, turns, entries))
}

pub fn check(source: &Source, reasons: &mut Vec<String>) -> Res<Vec<Delivery>> {
    let mut sessions = BTreeMap::new();
    source.sessions(|mut row, _| {
        let id = text(&row, "session_id").to_owned();
        let launch = match text(&row, "profile_snapshot") {
            "" => Value::Null,
            raw => serde_json::from_str(raw).unwrap_or(Value::Bool(false)),
        };
        if !(launch.is_null() || launch.is_object()) {
            reasons.push(format!("{id}: damaged launch record"));
        }
        let by_parent = launch["launch_source"] == "agent" || launch["spawned_by"].is_object();
        row.retain(|name, _| NEEDED.contains(&name.as_str()));
        sessions.insert(id, (row, by_parent));
        Ok(())
    })?;

    let mut expected: BTreeMap<Key, Expected> = BTreeMap::new();
    let mut bound: BTreeMap<(String, String), String> = BTreeMap::new();
    // Turns that need a proof, whichever handle it came through.
    let mut any: Vec<(String, String)> = vec![];
    each(&source.inbox, "SELECT * FROM wait_handles", |row| {
        let handle = text(&row, "handle");
        let Some((members, turns, entries)) = binding(&row) else {
            reasons.push(format!("wait handle {}: damaged binding", short(handle)));
            return Ok(());
        };
        for sid in members {
            if text(&row, "state") == "ask" {
                reasons.push(format!("{sid}: the parent still has a question to answer"));
            }
            let current = sessions.get(&sid).map_or("", |(s, _)| text(s, "turn_id"));
            let turn = turns.get(&sid).filter(|t| !t.is_empty());
            let turn = turn.map_or(current, String::as_str).to_owned();
            let key = |turn: &str| (handle.to_owned(), sid.clone(), turn.to_owned());
            match entries.iter().find(|e| e["session_id"] == sid.as_str()) {
                Some(entry) => {
                    let named = entry["turn_id"].as_str().filter(|t| !t.is_empty());
                    let want = expected.entry(key(named.unwrap_or(&turn))).or_default();
                    want.sent = said(entry);
                    want.stored = Some(text(&row, "result_id").into());
                    any.push((sid.clone(), turn.clone()));
                }
                // Only the member that ended first is delivered here.
                None if text(&row, "mode") == "any_settled" => {
                    any.push((sid.clone(), turn.clone()))
                }
                None => {
                    expected.entry(key(&turn)).or_default();
                }
            }
            bound.insert((handle.to_owned(), sid), turn);
        }
        Ok(())
    })?;

    let mut uncollected = vec![];
    let sql = "SELECT handle,event_type,result_id,payload_json,consumed FROM wait_inbox_events
        WHERE event_type<>'hub_shutdown' ORDER BY id";
    if source
        .inbox
        .table_exists(None, "wait_inbox_events")
        .unwrap_or(false)
    {
        each(&source.inbox, sql, |row| {
            let (handle, kind) = (text(&row, "handle"), text(&row, "event_type"));
            let payload: Value =
                serde_json::from_str(text(&row, "payload_json")).unwrap_or_default();
            let Some(sid) = payload["session_id"].as_str().filter(|s| !s.is_empty()) else {
                reasons.push(format!("wait handle {}: damaged event", short(handle)));
                return Ok(());
            };
            let follows = bound.get(&(handle.to_owned(), sid.to_owned()));
            let named = payload["turn_id"].as_str().filter(|t| !t.is_empty());
            let turn = named
                .or(follows.map(String::as_str))
                .unwrap_or("")
                .to_owned();
            if kind == "turn_completed" {
                let key = (handle.to_owned(), sid.to_owned(), turn.clone());
                let want = expected.entry(key).or_default();
                want.ended.push(text(&row, "result_id").into());
                if want.stored.is_none() && want.sent.as_deref().unwrap_or("").is_empty() {
                    want.sent = said(&payload);
                }
            }
            if row["consumed"] != 1 {
                let message = ["approval_request", "question", "delivery_failed"].contains(&kind);
                uncollected.push((sid.to_owned(), turn, kind.to_owned(), message));
            }
            Ok(())
        })?;
    }

    // Also a session whose handle the inbox lost, or whose parent never waited.
    let waited: BTreeSet<&String> = bound.keys().map(|(_, sid)| sid).collect();
    for (sid, (row, by_parent)) in &sessions {
        if *by_parent || waited.contains(sid) || !text(row, "wait_handle").is_empty() {
            any.push((sid.clone(), text(row, "turn_id").into()));
            let previous = text(row, "previous_turn_id");
            if !previous.is_empty() && !text(row, "previous_turn_answer").is_empty() {
                any.push((sid.clone(), previous.into()));
            }
        }
    }
    let covered: BTreeSet<_> = expected
        .keys()
        .map(|(_, s, t)| (s.clone(), t.clone()))
        .collect();
    for (sid, turn) in any.into_iter().filter(|turn| !covered.contains(turn)) {
        expected.entry((String::new(), sid, turn)).or_default();
    }

    let (mut deliveries, mut proven) = (vec![], BTreeSet::new());
    for (i, receipt) in source.receipts.iter().enumerate() {
        if !receipt.is_object() {
            return Err(format!("receipt {i}: expected an object"));
        }
        let get = |name: &str| match &receipt[name] {
            Value::String(s) => Ok(s.as_str()),
            Value::Null => Ok(""),
            _ => Err(format!("receipt {i}: {name} is not text")),
        };
        let (sid, turn, handle) = (get("sid")?, get("turn")?, get("handle")?);
        let (result, content, request) = (get("result")?, get("content")?, get("request")?);
        let session = sessions.get(sid).map(|(row, _)| row);
        let follows = bound.contains_key(&(handle.to_owned(), sid.to_owned()))
            || session.is_some_and(|s| text(s, "wait_handle") == handle);
        let mut take = |handle: &str| expected.remove(&(handle.into(), sid.into(), turn.into()));
        let want = take(handle).or_else(|| follows.then(|| take("")).flatten());
        let Some(want) = want else {
            reasons.push(format!(
                "receipt {i}: repeated, or for a turn the old Hub does not know ({sid:?}, {turn:?})"
            ));
            continue;
        };
        let kept = session.and_then(|s| archived(s, turn));
        // The archive may have got a better text after the delivery. Either one is the answer.
        let known: Vec<&str> = want.sent.as_deref().into_iter().chain(kept).collect();
        let mut answers = known
            .iter()
            .map(|t| t.trim())
            .filter(|t| !t.is_empty())
            .peekable();
        let same = match answers.peek() {
            Some(_) => answers.any(|answer| answer == content.trim()),
            None => content.is_empty(),
        };
        let stored = want.stored.as_deref().filter(|id| !id.is_empty());
        let reported = session.is_some_and(|s| {
            text(s, "turn_id") == turn && s.get("completion_reported") == Some(&json!(1))
        });
        let id = match stored {
            Some(id) => result == id,
            // An answer read without a handle has no id. A turn that never ended has neither.
            None if result.is_empty() => !content.is_empty() || want.ended.is_empty() && !reported,
            None => {
                let named = format!(":{sid}:{}:", if turn.is_empty() { "current" } else { turn });
                want.ended.iter().any(|id| id == result) || format!("{result}:").contains(&named)
            }
        };
        let problem = if known.is_empty() {
            "the old Hub no longer has the answer"
        } else if !same {
            "the receipt has another answer"
        } else if !id {
            "the receipt has another result id"
        } else {
            if stored.is_some() || !content.is_empty() {
                proven.insert((sid.to_owned(), turn.to_owned()));
            }
            let handle = digest(handle);
            deliveries.push(Delivery {
                key: json!([handle, sid, turn]).to_string(),
                session: sid.into(),
                image: json!({"session_id":sid,"turn_id":turn,"handle_sha256":handle,
                    "result_id":result,"request_id":request,"content_sha256":digest(content)}),
            });
            continue;
        };
        reasons.push(format!("{sid}: {problem} of {turn}"));
    }
    for (_, sid, turn) in expected.keys() {
        reasons.push(format!(
            "{sid}: no receipt proves that the parent got the answer of {turn}"
        ));
    }
    // An exit after a collected answer is no news. Everything else could be an empty receipt
    // written without ever asking.
    for (sid, turn, kind, message) in uncollected {
        if message || !proven.contains(&(sid.clone(), turn)) {
            reasons.push(format!(
                "{sid}: the parent never collected this {kind}, ask its wait URL on the old Hub again"
            ));
        }
    }
    deliveries.sort_by(|a, b| a.key.cmp(&b.key));
    Ok(deliveries)
}

/// Enough to find a handle without repeating a working one in a log.
fn short(handle: &str) -> &str {
    handle.get(..7).unwrap_or("?")
}
