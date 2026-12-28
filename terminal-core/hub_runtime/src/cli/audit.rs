//! Read-only export of recorded approvals, over the archive API. A replay asks
//! the policy itself again, on the recorded evidence alone: no file is looked
//! at, no model is called and nothing is stored.
use super::*;
use hub_runtime::replay::{evaluate, replay_recorded};
use std::collections::BTreeMap;

const PAGE: usize = 200;
const COLUMNS: [&str; 28] = [
    "session_id",
    "agent_type",
    "task_id",
    "turn_id",
    "request_id",
    "tool",
    "command",
    "requested_at_ms",
    "principle_required",
    "command_id",
    "actor",
    "decision",
    "deny_reason",
    "approval_principle",
    "policy_action",
    "policy_reason",
    "decided_at_ms",
    "approved",
    "input_count",
    "resolved_at_ms",
    "outcome",
    "missing",
    "replay_lane",
    "replay_stage",
    "replay_reason",
    "replay_tags",
    "replay_missing",
    "source_instance",
];

pub(super) struct Plan {
    sids: Vec<String>,
    csv: Option<String>,
    replay: bool,
}

impl Plan {
    pub fn parse(sids: &[&str], args: &mut Args) -> ResultJson<Self> {
        Ok(Self {
            replay: args.flag("--replay"),
            sids: sids
                .iter()
                .map(|s| id(s).map(str::to_owned))
                .collect::<ResultJson<_>>()?,
            csv: args.take("--csv").map(str::to_owned),
        })
    }

    pub async fn run(self, hub: Hub) -> ResultJson<Value> {
        let mut sids = self.sids;
        if sids.is_empty() {
            sids = archived(&hub).await?;
        }
        let (mut records, mut skipped) = (Vec::new(), Vec::new());
        for sid in &sids {
            match hub.get(&format!("archive/{sid}")).await {
                Ok(archive) => records.extend(rows(&archive, self.replay)),
                Err(e) if e["http_status"] == 404 => {
                    skipped.push(json!({"session_id":sid,"reason":"not_archived_or_unknown"}))
                }
                Err(e) => return Err(e),
            }
        }
        let count = |name: &str| {
            let mut found = BTreeMap::new();
            for value in records.iter().filter_map(|row| row[name].as_str()) {
                *found.entry(value).or_insert(0) += 1;
            }
            found
        };
        let mut body = json!({"v":1,"sessions":sids.len(),"approvals":records.len(),
            "outcomes":count("outcome"),"skipped":skipped});
        if self.replay {
            body["replay"] = json!({"lanes":count("replay_lane"),"assumed":ASSUMED});
        }
        match self.csv {
            None => body["records"] = json!(records),
            Some(path) => {
                // Never replace an earlier export.
                fs::File::create_new(&path)
                    .and_then(|mut f| f.write_all(csv(&records).as_bytes()))
                    .map_err(|e| error("output_error", &format!("cannot create {path}: {e}")))?;
                body["csv"] = json!(path);
            }
        }
        Ok(body)
    }
}

async fn archived(hub: &Hub) -> ResultJson<Vec<String>> {
    let (mut sids, mut offset) = (Vec::new(), 0);
    loop {
        let path = format!("sessions?limit={PAGE}&offset={offset}");
        let list = hub.get(&path).await?;
        let page = list["sessions"]
            .as_array()
            .ok_or_else(|| error("invalid_response", "missing sessions"))?;
        for session in page {
            if session["archived"] == true || session["read_only"] == true {
                let sid = id(session["session_id"].as_str().unwrap_or_default())?;
                // Pages shift when a session closes meanwhile.
                if !sids.iter().any(|s| s == sid) {
                    sids.push(sid.to_owned());
                }
            }
        }
        if page.len() < PAGE {
            return Ok(sids);
        }
        offset += page.len();
    }
}

/// One row per request, in the order they were first seen. A handoff that
/// rotates an open card's request id keeps the same row under the new id.
fn rows(archive: &Value, again: bool) -> Vec<Value> {
    if let Some(old) = archive["records"]["approval_reviews"].as_array() {
        return old.iter().map(|r| imported(archive, r)).collect();
    }
    let mut cards: BTreeMap<String, Value> = BTreeMap::new();
    let mut found: Vec<Value> = Vec::new();
    for event in archive["events"].as_array().into_iter().flatten() {
        let (kind, data) = (event["kind"].as_str().unwrap_or(""), &event["payload"]);
        if matches!(kind, "handoff" | "needs_takeover") {
            carry(&mut found, archive, event, again, &mut cards);
            continue;
        }
        // Only an explicit refusal of this card proves its active claim never
        // landed: clear its answer fields so a retry or handoff stays one row.
        if kind == "input_refused" {
            let at = data["request_id"].as_str().and_then(|rid| {
                found
                    .iter()
                    .position(|row| row["request_id"].as_str() == Some(rid))
            });
            if let Some(row) = at.map(|at| &mut found[at]) {
                let active = ["approved", "resolved_at_ms"]
                    .iter()
                    .all(|name| row[*name].is_null())
                    && !row["decision"].is_null();
                if active {
                    for name in [
                        "decision",
                        "decided_at_ms",
                        "command_id",
                        "actor",
                        "deny_reason",
                        "approval_principle",
                    ] {
                        row[name] = Value::Null;
                    }
                }
            }
            continue;
        }
        let stamp = match kind {
            "approval_requested" => "requested_at_ms",
            "answer_claimed" => "decided_at_ms",
            "approval_resolved" => "resolved_at_ms",
            "approval_published" => "published_at_ms",
            _ => continue,
        };
        let rid = &data["request_id"];
        let at = found.iter().position(|r| r["request_id"] == *rid);
        let at = at.unwrap_or_else(|| {
            found.push(json!({"request_id":rid,"session_id":archive["session_id"],
                "agent_type":archive["agent_type"],"source_instance":archive["source_instance"],
                "task_id":event["binding"]["task_id"],"turn_id":event["binding"]["turn_id"]}));
            found.len() - 1
        });
        let row = &mut found[at];
        row[stamp] = event["at_ms"].clone();
        // What the policy said is on the published card, or on its own answer.
        // A new opinion replays on its own proof and request, never the old row.
        let advice = &data["advice"];
        if advice.is_object() {
            row["policy_action"] = advice["action"].clone();
            row["policy_reason"] = advice["reason"].clone();
        }
        if again {
            match kind {
                "approval_requested" => {
                    if let Some(id) = rid.as_str() {
                        cards.insert(id.to_owned(), data.clone());
                    }
                    replay(row, archive, data, None);
                }
                "approval_published" if advice.is_object() => {
                    if let Some(card) = rid.as_str().and_then(|id| cards.get(id)) {
                        let proof = advice["replay"].is_object().then_some(&advice["replay"]);
                        replay(row, archive, card, proof);
                    }
                }
                "answer_claimed" if advice.is_object() => {
                    let proof = advice["replay"].is_object().then_some(&advice["replay"]);
                    replay(row, archive, data, proof);
                }
                _ => {}
            }
        }
        let copy: (&Value, &[&str]) = match kind {
            "approval_published" => (data, &["principle_required"]),
            "approval_requested" => (data, &["tool", "command", "principle_required"]),
            "answer_claimed" => (
                &data["claim"],
                &[
                    "command_id",
                    "actor",
                    "decision",
                    "deny_reason",
                    "approval_principle",
                ],
            ),
            _ => (data, &["approved", "input_count"]),
        };
        for name in copy.1 {
            row[*name] = copy.0[*name].clone();
        }
        // The answer carries its own updated card; keep its recorded requirement.
        if kind == "answer_claimed" && data["principle_required"].is_boolean() {
            row["principle_required"] = data["principle_required"].clone();
        }
        if data["incomplete_command"] == true {
            row["incomplete"] = json!(true);
        }
    }
    found
        .into_iter()
        .map(|mut row| {
            if again && row["replay_lane"].is_null() {
                row["replay_lane"] = json!("undetermined");
                row["replay_missing"] = json!(["request"]);
            }
            classify(row)
        })
        .collect()
}

/// A transfer rotates the request id of an unclaimed card and records the
/// updated card. The card, and only that card, continues under the new id:
/// match its exact previous id, require it to be open, and leave every other
/// row alone.
fn carry(
    rows: &mut Vec<Value>,
    archive: &Value,
    event: &Value,
    again: bool,
    cards: &mut BTreeMap<String, Value>,
) {
    let data = &event["payload"];
    let Some(previous) = data["previous_request_id"]
        .as_str()
        .filter(|id| !id.is_empty())
    else {
        return;
    };
    let Some(next) = data["request_id"].as_str().filter(|id| !id.is_empty()) else {
        return;
    };
    if previous == next
        || rows
            .iter()
            .any(|row| row["request_id"].as_str() == Some(next))
    {
        return;
    }
    let card = &data["request"];
    let Some(at) = rows
        .iter()
        .position(|row| row["request_id"].as_str() == Some(previous))
    else {
        // The open card's earlier events are not on record; the transfer still
        // records the card itself, which can be audited under its new id.
        if card.is_object() && card["request_id"].as_str() == Some(next) {
            let mut row = json!({"request_id":next,"session_id":archive["session_id"],
                "agent_type":archive["agent_type"],"source_instance":archive["source_instance"],
                "task_id":event["binding"]["task_id"],"turn_id":event["binding"]["turn_id"],
                "requested_at_ms":card["at_ms"]});
            copy_card(&mut row, card);
            if again {
                let snapshot = merge_card(None, card);
                replay(&mut row, archive, &snapshot, None);
                cards.insert(next.to_owned(), snapshot);
            }
            rows.push(row);
        }
        return;
    };
    // An answered, unconfirmed or resolved card is closed evidence. It must
    // never be adopted by the card that follows it.
    let open = ["decision", "decided_at_ms", "approved", "resolved_at_ms"]
        .iter()
        .all(|name| rows[at][*name].is_null());
    if !open {
        return;
    }
    let row = &mut rows[at];
    row["request_id"] = json!(next);
    // The transfer can raise principle_required; the new card is authoritative.
    if card.is_object() {
        copy_card(row, card);
    } else if data["principle_required"].is_boolean() {
        row["principle_required"] = data["principle_required"].clone();
    }
    if again {
        let snapshot = if card.is_object() {
            merge_card(cards.remove(previous), card)
        } else {
            cards.remove(previous).unwrap_or(Value::Null)
        };
        if snapshot.is_object() {
            cards.insert(next.to_owned(), snapshot);
        }
    }
    if again && row["replay_lane"].is_null() {
        if let Some(card) = cards.get(next) {
            replay(row, archive, card, None);
        }
    }
}

/// The card recorded by a transfer is the latest request context. A partial
/// record keeps the fields it does not repeat.
fn merge_card(previous: Option<Value>, card: &Value) -> Value {
    let Some(card) = card.as_object() else {
        return previous.unwrap_or(Value::Null);
    };
    let mut merged = previous
        .filter(|value| value.is_object())
        .unwrap_or_else(|| json!({}));
    if let Some(dst) = merged.as_object_mut() {
        for (name, value) in card {
            dst.insert(name.clone(), value.clone());
        }
    }
    merged
}

/// Copies the audit fields of a card that the transfer recorded.
fn copy_card(row: &mut Value, card: &Value) {
    for name in ["tool", "command"] {
        if card[name].is_string() {
            row[name] = card[name].clone();
        }
    }
    if card["principle_required"].is_boolean() {
        row["principle_required"] = card["principle_required"].clone();
    }
    if card["incomplete_command"] == true {
        row["incomplete"] = json!(true);
    }
}

/// The old Hub kept the subject of a review, not the request. Nothing here can
/// be judged again.
fn imported(archive: &Value, review: &Value) -> Value {
    let content = &review["subject"]["content"];
    let millis = |name: &str| review[name].as_f64().map(|s| (s * 1000.0) as i64);
    let decision = match review["decision"].as_str() {
        Some("approve_once" | "approve_session") => json!("approve"),
        Some("deny" | "deny_feedback") => json!("deny"),
        _ => Value::Null,
    };
    // A row of the parent's answer has no judgement of its own.
    let judged = |name: &str| match review["actor"].as_str() {
        Some("parent") => Value::Null,
        _ => review[name].clone(),
    };
    let approved = (review["executed_state"] == "confirmed").then(|| decision == "approve");
    let mut row = classify(json!({
        "session_id":archive["session_id"],"agent_type":archive["agent_type"],
        "source_instance":archive["source_instance"],"turn_id":review["turn_id"],
        "request_id":review["request_id"],"tool":review["subject"]["tool"],
        "command":content["raw"],"actor":review["actor"],"decision":decision,
        "policy_action":judged("decision"),"policy_reason":judged("reason_code"),
        "requested_at_ms":millis("created_at"),"decided_at_ms":millis("decided_at"),
        "approved":approved}));
    row["replay_lane"] = json!("undetermined");
    row["replay_missing"] = json!(["request"]);
    row
}

/// Assumptions only for cards lacking a verifiable gate record.
const ASSUMED: &str =
    "when evidence is missing: reviewer on, layered gate, no rules, principles or used budgets";

/// The gate's word on one recorded request. What is not on record stays unknown
/// to the policy too, which never approves on that.
fn replay(row: &mut Value, archive: &Value, request: &Value, proof: Option<&Value>) {
    let settings = json!({"approval_mode":"ask","approval_reviewer":true,"gate_mode":"layered",
        "review":{"enabled":true},"history":{"low_risk":0,"reviewed":0,"prefix_uses":0,"recent":[]}});
    let context = json!({"session_id":request["session_id"],"engine":archive["engine"],
        "cwd":archive["cwd"],"now_ms":request["at_ms"],"requested_at_ms":request["at_ms"],
        "screen_matched":request["incomplete_command"] == false});
    let mut request = request.clone();
    if let Some(card) = request.as_object_mut() {
        // Added by the Hub after the engine had asked.
        for name in ["advice", "claim", "held"] {
            card.remove(name);
        }
    }
    let recorded = proof.and_then(|p| replay_recorded(p, archive, &request));
    let verified = recorded.is_some();
    let said = recorded.unwrap_or_else(|| evaluate(&settings, &context, &request));
    let unknown = said["lane"].is_null() || said["reason"] == "insufficient_evidence";
    row["replay_lane"] = if unknown {
        json!("undetermined")
    } else {
        said["lane"].clone()
    };
    row["replay_stage"] = said["stage"].clone();
    row["replay_reason"] = said["reason"].clone();
    row["replay_tags"] = said["risk_tags"].clone();
    if verified {
        row["replay_missing"] = json!([]);
        return;
    }
    // Neither the disk nor the roots of that time are recorded.
    let absent = ["engine", "cwd"]
        .into_iter()
        .filter(|name| archive[*name].as_str().is_none_or(str::is_empty));
    row["replay_missing"] = json!(["path_facts", "session_roots", "settings"]
        .into_iter()
        .chain(absent)
        .collect::<Vec<_>>());
}

fn classify(mut row: Value) -> Value {
    let wanted = match row["decision"].as_str() {
        Some("deny") => Some(false),
        Some(_) => Some(true),
        None => None,
    };
    let outcome = match (wanted, row["approved"].as_bool()) {
        (Some(a), Some(b)) if a != b => "mismatch",
        (_, Some(true)) => "approved",
        (_, Some(false)) => "denied",
        (Some(_), None) => "unconfirmed",
        (None, None) => "unanswered",
    };
    let empty = |name: &str| row[name].as_str().is_none_or(str::is_empty);
    let missing: Vec<_> = [
        ("request", row["requested_at_ms"].is_null()),
        ("command", empty("command") || row["incomplete"] == true),
        ("answer", wanted.is_none()),
        ("deny_reason", wanted == Some(false) && empty("deny_reason")),
        (
            "approval_principle",
            row["principle_required"] == true && wanted.is_some() && empty("approval_principle"),
        ),
        ("engine_result", row["approved"].is_null()),
    ]
    .into_iter()
    .filter_map(|(name, absent)| absent.then_some(name))
    .collect();
    row["missing"] = json!(missing);
    row["outcome"] = json!(outcome);
    row
}

fn csv(records: &[Value]) -> String {
    let cell = |value: &Value| {
        let mut text = match value {
            Value::Null => String::new(),
            Value::String(s) => s.clone(),
            Value::Array(items) => items
                .iter()
                .filter_map(Value::as_str)
                .collect::<Vec<_>>()
                .join(" "),
            other => other.to_string(),
        };
        // Recorded commands must stay text when a spreadsheet opens the file.
        if value.is_string() && text.starts_with(['=', '+', '-', '@', '\t', '\r']) {
            text.insert(0, '\'');
        }
        if text.contains(['"', ',', '\r', '\n']) {
            text = format!("\"{}\"", text.replace('"', "\"\""));
        }
        text
    };
    let mut out = COLUMNS.join(",") + "\r\n";
    for row in records {
        let cells: Vec<_> = COLUMNS.iter().map(|name| cell(&row[*name])).collect();
        out += &(cells.join(",") + "\r\n");
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn rows_join_evidence_and_name_what_is_missing() {
        let event = |kind: &str, at: i64, payload: Value| json!({"kind":kind,"at_ms":at,"payload":payload,"binding":{"task_id":"T","turn_id":"U"}});
        let archive = json!({"session_id":"S","agent_type":"omp","source_instance":"DB","events":[
            event("approval_requested",1,json!({"request_id":"A","tool":"bash","command":"=1,\"x\"","principle_required":true})),
            event("answer_claimed",2,json!({"request_id":"A","claim":{"command_id":"C","decision":"deny","deny_reason":"范围过大"}})),
            event("approval_resolved",3,json!({"request_id":"A","approved":false,"input_count":1})),
            event("approval_requested",4,json!({"request_id":"B","tool":"bash","command":"cut","incomplete_command":true})),
            event("answer_claimed",5,json!({"request_id":"C","claim":{"command_id":"D","decision":"approve"}})),
            event("approval_resolved",6,json!({"request_id":"E","approved":true})),
            event("archived",7,json!({}))]});
        let rows = rows(&archive, false);
        let seen: Vec<_> = rows
            .iter()
            .map(|r| (r["outcome"].as_str().unwrap(), r["missing"].clone()))
            .collect();
        assert_eq!(
            seen,
            [
                ("denied", json!(["approval_principle"])),
                ("unanswered", json!(["command", "answer", "engine_result"])),
                (
                    "unconfirmed",
                    json!(["request", "command", "engine_result"])
                ),
                ("approved", json!(["request", "command", "answer"])),
            ]
        );
        let table = csv(&rows[..1]);
        assert!(table.contains("\"'=1,\"\"x\"\"\"") && table.contains("范围过大"));
        assert_eq!(table.lines().count(), 2);
        let crossed = classify(json!({"decision":"deny","approved":true}));
        assert_eq!(crossed["outcome"], "mismatch");
    }

    fn card(command: &str) -> Value {
        json!({"session_id":"S","agent_type":"omp","engine":"omp","cwd":"W:\\synthetic","events":[
            {"kind":"approval_requested","at_ms":5,"payload":{"request_id":"R","session_id":"S",
                "call_id":"c","native_session":"n","tool":"bash","command":command,"at_ms":5,
                "incomplete_command":false,"options":["approve","deny"],"held":true,"claim":null}},
            {"kind":"approval_published","at_ms":6,"payload":{"request_id":"R",
                "advice":{"action":"ask","reason":"high_risk"},"principle_required":true}}]})
    }

    fn proof(archive: &Value, req: &Value, quota: bool, at: i64) -> Value {
        let mut set = json!({"approval_mode":"ask","approval_reviewer":true,"review":{"enabled":true},
            "history":{"low_risk":0,"reviewed":0,"recent":[]}});
        if quota {
            set["review"]["max_auto_approvals_per_session"] = json!(0);
        }
        let mut ctx = json!({"engine":archive["engine"],"cwd":archive["cwd"],"session_id":"S","now_ms":at,"screen_matched":true});
        let hash = evaluate(&set, &ctx, req)["subject_hash"].clone();
        ctx["facts"] = json!({"at_ms":at,"subject_hash":hash,"roots_ok":true,"targets":[],"scans":[],
            "run_dir":{"scope":"workspace","asset":"work","real":archive["cwd"]}});
        let said = evaluate(&set, &ctx, req);
        json!({"v":1,"now_ms":at,"at_ms":at,
            "subject_hash":hash,"screen_matched":true,"approval_mode":"ask","review":set["review"],"history":set["history"],
            "lane":said["lane"],"stage":said["stage"],"reason":said["reason"]})
    }

    #[test]
    fn republished_cards_use_only_the_current_opinion_for_replay() {
        let mut a = card("echo hi");
        let mut req = a["events"][0]["payload"].clone();
        a["events"][1]["payload"]["advice"]["replay"] = proof(&a, &req, false, 6);
        for (prev, id, at, verified) in [("R", "R2", 7, false), ("R2", "R3", 9, true)] {
            req["request_id"] = json!(id);
            let mut opinion = json!({"action":"ask","reason":"quota"});
            if verified {
                opinion["replay"] = proof(&a, &req, true, at + 1);
            }
            a["events"].as_array_mut().unwrap().extend([
                json!({"kind":"handoff","at_ms":at,"payload":{
                    "previous_request_id":prev,"request_id":id,"request":req}}),
                json!({"kind":"approval_published","at_ms":at+1,"payload":{
                    "request_id":id,"advice":opinion,"principle_required":false}}),
            ]);
            let result = rows(&a, true);
            assert_eq!(result.len(), 1);
            let row = &result[0];
            assert_eq!(row["requested_at_ms"], 5);
            assert_eq!(row["request_id"], id);
            assert_eq!(row["policy_reason"], "quota");
            assert_eq!(row["replay_missing"] == json!([]), verified);
            assert_eq!(
                row["replay_lane"],
                if verified { "parent" } else { "undetermined" }
            );
            if verified {
                assert_eq!(row["replay_reason"], "quota");
            }
        }
        req["principle_required"] = json!(true);
        req["advice"] = json!({"action":"deny","reason":"rule_denied"});
        req["claim"] = json!({"decision":"deny","command_id":"C","actor":"policy:rule"});
        a["events"]
            .as_array_mut()
            .unwrap()
            .push(json!({"kind":"answer_claimed","at_ms":11,"payload":req}));
        let row = rows(&a, true).remove(0);
        assert_eq!(row["policy_reason"], "rule_denied");
        assert_eq!(row["principle_required"], true);
        assert_eq!(row["replay_lane"], "undetermined");
        assert_ne!(row["replay_missing"], json!([]));
        assert!(rows(&a, false)[0]["replay_lane"].is_null());
    }

    #[test]
    fn a_recorded_gate_is_recomputed_only_for_the_matching_request() {
        let mut archive = card("echo hi");
        let basis = proof(&archive, &archive["events"][0]["payload"], false, 6);
        archive["events"][1]["payload"]["advice"]["replay"] = basis.clone();
        let row = rows(&archive, true).remove(0);
        assert_eq!(row["replay_missing"], json!([]));
        assert_eq!(row["replay_lane"], basis["lane"]);
        archive["events"][0]["payload"]["command"] = json!("echo other");
        assert_eq!(rows(&archive, true)[0]["replay_lane"], "undetermined");
    }

    #[test]
    fn a_replay_asks_the_policy_and_names_what_is_not_recorded() {
        let row = rows(&card("echo hi"), true).remove(0);
        assert_eq!(row["replay_lane"], "undetermined");
        assert_eq!(
            row["replay_missing"],
            json!(["path_facts", "session_roots", "settings"])
        );
        assert_eq!(
            (&row["policy_action"], &row["policy_reason"]),
            (&json!("ask"), &json!("high_risk"))
        );
        assert_eq!(row["principle_required"], true);
        let row = rows(&card("git push --force origin main"), true).remove(0);
        assert_eq!(row["replay_lane"], "deny_suggest");
        // Without the flag nothing is judged.
        let row = rows(&card("echo hi"), false).remove(0);
        assert!(row["replay_lane"].is_null() && row["replay_missing"].is_null());
    }

    #[test]
    fn a_handoff_carries_the_open_card_and_its_replay_baseline() {
        let mut archive = card("echo hi");
        let basis = proof(&archive, &archive["events"][0]["payload"], false, 6);
        archive["events"][1]["payload"]["advice"]["replay"] = basis.clone();
        // A handoff rotates the unclaimed card's request id before it is answered.
        // The service records the updated card and the id it replaced.
        archive["events"].as_array_mut().unwrap().extend([
            json!({"kind":"handoff","at_ms":7,"binding":{"task_id":"T","turn_id":"U"},
                "payload":{"request_id":"R2","previous_request_id":"R","owner":"other",
                    "request":{"request_id":"R2","tool":"bash","command":"echo hi",
                        "principle_required":true,"claim":null,"advice":null}}}),
            json!({"kind":"answer_claimed","at_ms":8,"binding":{"task_id":"T","turn_id":"U"},
                "payload":{"request_id":"R2","claim":{"command_id":"C","actor":"other",
                    "decision":"approve","approval_principle":"只读操作"}}}),
            json!({"kind":"approval_resolved","at_ms":9,"binding":{"task_id":"T","turn_id":"U"},
                "payload":{"request_id":"R2","approved":true,"input_count":1}}),
        ]);
        let records = rows(&archive, true);
        assert_eq!(records.len(), 1);
        let row = &records[0];
        assert_eq!(row["request_id"], "R2");
        assert_eq!(
            (&row["requested_at_ms"], &row["tool"], &row["command"]),
            (&json!(5), &json!("bash"), &json!("echo hi"))
        );
        assert_eq!(
            (&row["policy_action"], &row["policy_reason"]),
            (&json!("ask"), &json!("high_risk"))
        );
        assert_eq!(row["principle_required"], true);
        assert_eq!(row["replay_missing"], json!([]));
        assert_eq!(row["replay_lane"], basis["lane"]);
        assert_eq!(row["outcome"], "approved");
        assert_eq!(row["missing"], json!([]));
        // Without --replay the same evidence still makes one carried row.
        let plain = rows(&archive, false).remove(0);
        assert_eq!(
            (&plain["request_id"], &plain["command"]),
            (&json!("R2"), &json!("echo hi"))
        );
        assert!(plain["replay_lane"].is_null());
    }

    #[test]
    fn a_handoff_never_adopts_a_closed_or_another_card() {
        let event = |kind: &str, at: i64, payload: Value| json!({"kind":kind,"at_ms":at,"payload":payload,"binding":{"task_id":"T","turn_id":"U"}});
        let archive = json!({"session_id":"S","agent_type":"omp","source_instance":"DB","events":[
            event("approval_requested",1,json!({"request_id":"A","tool":"bash","command":"echo a"})),
            event("approval_resolved",2,json!({"request_id":"A","approved":true,"input_count":1})),
            event("approval_requested",3,json!({"request_id":"B","tool":"bash","command":"echo b"})),
            event("handoff",4,json!({"request_id":"B2","previous_request_id":"B","owner":"other"})),
            event("needs_takeover",5,json!({"request_id":"B3","previous_request_id":"B2","owner":""})),
            event("handoff",6,json!({"request_id":"A2","previous_request_id":"A","owner":"other"})),
            event("answer_claimed",7,json!({"request_id":"C","claim":{"command_id":"D","decision":"deny","deny_reason":"范围过大"}})),
            event("handoff",8,json!({"request_id":"C2","previous_request_id":"C","owner":"other"})),
            event("handoff",9,json!({"request_id":"D2","previous_request_id":"D","owner":"other"})),
            event("handoff",10,json!({"request_id":"B4","previous_request_id":"B4","owner":"other"})),
            event("handoff",11,json!({"request_id":"B5","owner":"other"}))]});
        let records = rows(&archive, false);
        let ids: Vec<_> = records
            .iter()
            .map(|r| r["request_id"].as_str().unwrap())
            .collect();
        assert_eq!(ids, ["A", "B3", "C"]);
        assert_eq!(records[0]["outcome"], "approved");
        assert_eq!(
            (
                &records[1]["requested_at_ms"],
                &records[1]["command"],
                &records[1]["outcome"]
            ),
            (&json!(3), &json!("echo b"), &json!("unanswered"))
        );
        assert_eq!(records[2]["decision"], "deny");
    }

    #[test]
    fn a_recorded_handoff_card_is_audited_and_replayed_without_earlier_events() {
        let card = json!({"request_id":"R2","session_id":"S","at_ms":5,"tool":"bash","command":"echo hi",
            "incomplete_command":false,"options":["approve","deny"],"principle_required":false});
        let archive = json!({"session_id":"S","agent_type":"omp","source_instance":"DB","engine":"omp","cwd":"W:\\synthetic","events":[
            {"kind":"handoff","at_ms":7,"binding":{"task_id":"T","turn_id":"U"},
             "payload":{"request_id":"R2","previous_request_id":"R1","owner":"other","request":card}},
            {"kind":"answer_claimed","at_ms":8,"binding":{"task_id":"T","turn_id":"U"},
             "payload":{"request_id":"R2","claim":{"command_id":"C","decision":"approve","actor":"other"}}},
            {"kind":"approval_resolved","at_ms":9,"binding":{"task_id":"T","turn_id":"U"},
             "payload":{"request_id":"R2","approved":true,"input_count":1}}]});
        let records = rows(&archive, true);
        assert_eq!(records.len(), 1);
        let row = &records[0];
        assert_eq!(
            (
                &row["request_id"],
                &row["requested_at_ms"],
                &row["tool"],
                &row["command"]
            ),
            (&json!("R2"), &json!(5), &json!("bash"), &json!("echo hi"))
        );
        assert_eq!(row["outcome"], "approved");
        assert!(!row["replay_lane"].is_null());
        assert!(!row["replay_missing"]
            .as_array()
            .unwrap()
            .iter()
            .any(|m| m == "request"));
    }

    #[test]
    fn imported_reviews_are_listed_and_never_judged_again() {
        let archive = json!({"session_id":"legacy_s","events":[],"records":{"approval_reviews":[
            {"request_id":"R","actor":"approval_reviewer","decision":"approve_once","reason_code":"approved",
             "executed_state":"confirmed","created_at":1.5,"subject":{"tool":"bash","content":{"raw":"ls"}}},
            {"request_id":"Q","actor":"parent","decision":"deny","reason_code":"x","executed_state":"decided"}]}});
        let rows = rows(&archive, true);
        assert_eq!(
            (
                &rows[0]["outcome"],
                &rows[0]["requested_at_ms"],
                &rows[0]["command"]
            ),
            (&json!("approved"), &json!(1500), &json!("ls"))
        );
        assert_eq!(rows[1]["outcome"], "unconfirmed");
        assert!(rows[1]["policy_reason"].is_null());
        assert!(rows.iter().all(|r| r["replay_lane"] == "undetermined"));
    }

    #[test]
    fn only_an_explicit_refusal_reopens_a_claimed_card() {
        for next in ["R", "B"] {
            let mut a = card("echo hi");
            let mut req = a["events"][0]["payload"].clone();
            req["principle_required"] = json!(true);
            let mut failed = req.clone();
            failed["advice"] = a["events"][1]["payload"]["advice"].clone();
            failed["claim"] = json!({"command_id":"C1","actor":"old","decision":"deny",
                "deny_reason":"old reason","approval_principle":"old rule"});
            a["events"].as_array_mut().unwrap().extend([
                json!({"kind":"answer_claimed","at_ms":7,"payload":failed}),
                json!({"kind":"input_refused","at_ms":8,"payload":{"request_id":"R","reason":"helper_hidden"}}),
            ]);
            let interim = rows(&a, true);
            assert_eq!(interim.len(), 1);
            assert_eq!(interim[0]["outcome"], "unanswered");
            for name in [
                "decision",
                "decided_at_ms",
                "command_id",
                "actor",
                "deny_reason",
                "approval_principle",
            ] {
                assert!(interim[0][name].is_null(), "{name}");
            }

            // Retry directly, or transfer the same card and answer under its new id.
            if next != "R" {
                req["request_id"] = json!(next);
                a["events"]
                    .as_array_mut()
                    .unwrap()
                    .push(json!({"kind":"handoff","at_ms":9,
                    "payload":{"previous_request_id":"R","request_id":next,"request":req}}));
            }
            let basis = proof(&a, &req, true, 10);
            let advice = json!({"action":"ask","reason":"quota","replay":basis});
            req["advice"] = advice.clone();
            req["claim"] = json!({"command_id":"C2","actor":"new","decision":"approve","approval_principle":"new rule"});
            a["events"].as_array_mut().unwrap().extend([
                json!({"kind":"approval_published","at_ms":10,"payload":{"request_id":next,"advice":advice,"principle_required":true}}),
                json!({"kind":"answer_claimed","at_ms":11,"payload":req}),
                json!({"kind":"approval_resolved","at_ms":12,"payload":{"request_id":next,"approved":true,"input_count":1}}),
                // Late or unrelated refusals never undo a confirmed decision.
                json!({"kind":"input_refused","at_ms":13,"payload":{"request_id":next}}),
                json!({"kind":"input_refused","at_ms":14,"payload":{"request_id":"unknown"}}),
            ]);
            let result = rows(&a, true);
            assert_eq!(result.len(), 1);
            let row = &result[0];
            let expected = json!({"request_id":next,"requested_at_ms":5,"command":"echo hi",
                "policy_action":"ask","policy_reason":"quota","replay_missing":[],"replay_lane":basis["lane"],
                "replay_reason":"quota","command_id":"C2","actor":"new","decision":"approve",
                "approval_principle":"new rule","deny_reason":null,"decided_at_ms":11,
                "resolved_at_ms":12,"approved":true,"outcome":"approved","missing":[]});
            for (key, value) in expected.as_object().unwrap() {
                assert_eq!(&row[key.as_str()], value, "{key}");
            }

            if next != "R" {
                a["events"].as_array_mut().unwrap().remove(3);
                let control = rows(&a, false);
                assert_eq!(control.len(), 2);
                assert_eq!(control[0]["request_id"], "R");
                assert_eq!(control[0]["outcome"], "unconfirmed");
                assert_eq!(control[0]["command_id"], "C1");
                assert_eq!(control[0]["decided_at_ms"], 7);
                assert_eq!(control[0]["decision"], "deny");
                assert_eq!(control[1]["request_id"], next);
            }
        }
    }
}
