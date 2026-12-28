//! Answers to open requests. A batch is one server command with one receipt.
use super::*;

const FIELDS: [&str; 8] = [
    "decision",
    "option_index",
    "answer",
    "custom_input",
    "deny_reason",
    "approval_principle",
    "principle_one_off",
    "principle_group_scope",
];
const MAX_REPLIES: usize = 50;

/// The server judges policy. Reject only what cannot name a single answer.
/// Mirrors `contract::Answer::choose`: a reason alone is a refusal, free text
/// beside a refusal is its reason, and both copies of that reason must agree.
/// What only the open request's options can settle is left to the server.
fn check(entry: &Value) -> ResultJson<()> {
    let entry = entry
        .as_object()
        .ok_or_else(|| usage("each response must be an object"))?;
    for name in ["session_id", "request_id"] {
        if !entry.get(name).and_then(Value::as_str).is_some_and(key) {
            return Err(usage(&format!("each response needs a valid {name}")));
        }
    }
    for (name, value) in entry {
        let valid = match name.as_str() {
            // Whether the open request offers it is for the server to say.
            "decision" => matches!(value.as_str(), Some("approve" | "approve_session" | "deny")),
            "option_index" => value.as_u64().is_some_and(|n| n > 0),
            "principle_one_off" | "principle_group_scope" => value.is_boolean(),
            "session_id" | "request_id" => true,
            name => FIELDS.contains(&name) && value.is_string(),
        };
        if !valid {
            return Err(usage(&format!("unknown or invalid response field {name}")));
        }
    }
    // Blank strings are absent, as the contract reads them.
    let said = |name: &str| {
        entry
            .get(name)
            .and_then(Value::as_str)
            .filter(|s| !s.trim().is_empty())
    };
    let decision = said("decision");
    let answer = said("answer");
    let free = said("custom_input");
    let reason = said("deny_reason");
    enum Chosen<'a> {
        Decision(&'a str),
        Option,
        Answer(&'a str),
        Deny,
        Free,
    }
    let chosen = match (decision, entry.contains_key("option_index"), answer) {
        (Some(d), false, None) => Chosen::Decision(d),
        (None, true, None) => Chosen::Option,
        (None, false, Some(said)) => Chosen::Answer(said),
        (None, false, None) if reason.is_some() => Chosen::Deny,
        (None, false, None) if free.is_some() => Chosen::Free,
        _ => {
            return Err(usage(
                "expected one of decision, option_index, answer and custom_input",
            ))
        }
    };
    if !matches!(chosen, Chosen::Free) {
        if let Some(free) = free {
            // Free text may only stand as the reason of a denial.
            let denial = match chosen {
                Chosen::Decision(d) => d == "deny",
                Chosen::Answer(said) => said == "deny",
                // Only the server knows which option the index names.
                Chosen::Option | Chosen::Deny => true,
                Chosen::Free => unreachable!(),
            };
            if !denial {
                return Err(usage("custom_input does not belong to this answer"));
            }
            if reason.is_some_and(|reason| reason != free) {
                return Err(usage("deny_reason and custom_input do not match"));
            }
        }
    }
    if reason.is_some() {
        let denial = match chosen {
            Chosen::Decision(d) => d == "deny",
            Chosen::Answer(said) => said == "deny",
            Chosen::Option | Chosen::Deny | Chosen::Free => true,
        };
        if !denial {
            return Err(usage("deny_reason does not belong to an approval"));
        }
    }
    Ok(())
}

/// Say what a refusal means. Another answer is the caller's decision.
fn explain(mut refusal: Value, answer: &Value) -> Value {
    let session = answer["decision"] == "approve_session";
    let meaning = match refusal["code"].as_str() {
        Some("invalid") if session => {
            "nothing was approved: this request does not offer approve_session, read its options"
        }
        Some("stale") => "nothing was sent: the request is no longer open, wait again and read it",
        Some("already_resolved") => "nothing was sent: the request has already been answered",
        _ => return refusal,
    };
    refusal["message"] = json!(meaning);
    refusal
}

/// An object, a list, or {"responses": [...]}.
fn entries(mut input: Value) -> ResultJson<Vec<Value>> {
    if input.get("responses").is_some() {
        if input.as_object().is_some_and(|o| o.len() > 1) {
            return Err(usage("unexpected field beside responses"));
        }
        input = input["responses"].take();
    }
    let entries = match input {
        Value::Array(entries) => entries,
        entry => vec![entry],
    };
    if !(1..=MAX_REPLIES).contains(&entries.len()) {
        return Err(usage("expected 1 to 50 responses"));
    }
    entries.iter().try_for_each(check)?;
    Ok(entries)
}

/// The command for the reply options, if any were given.
pub(super) fn parse(args: &mut Args) -> ResultJson<Option<Value>> {
    let single = args.take("--respond-session");
    let file = args.take("--respond-file");
    let inline = args.take("--respond-json");
    let input = match (single, file, inline) {
        (None, None, None) => return Ok(None),
        (Some(sid), None, None) => {
            let mut entry = json!({"session_id": sid});
            for (option, field) in [
                ("--request-id", "request_id"),
                ("--decision", "decision"),
                ("--answer", "answer"),
                ("--custom-input", "custom_input"),
                ("--deny-reason", "deny_reason"),
                ("--approval-principle", "approval_principle"),
            ] {
                if let Some(value) = args.take(option) {
                    entry[field] = json!(value);
                }
            }
            if let Some(raw) = args.take("--option-index") {
                let index = raw.parse::<u64>();
                entry["option_index"] = json!(index.map_err(|_| usage("invalid --option-index"))?);
            }
            for (option, field) in [
                ("--principle-one-off", "principle_one_off"),
                ("--principle-group-scope", "principle_group_scope"),
            ] {
                if args.flag(option) {
                    entry[field] = json!(true);
                }
            }
            entry
        }
        (None, Some(path), None) => read_json(path)?,
        (None, None, Some(text)) => parse_json(text.as_bytes())?,
        _ => {
            return Err(usage(
                "use one of --respond-session, --respond-file, --respond-json",
            ))
        }
    };
    let cid = args
        .take("--command-id")
        .ok_or_else(|| usage("missing --command-id"))?;
    let mut entries = entries(input)?;
    let mut command = json!({"v": 1, "command_id": id(cid)?});
    if single.is_some() {
        let mut payload = entries.remove(0);
        let fields = payload.as_object_mut().unwrap();
        command["action"] = json!("respond_to_subagent");
        command["target"] = json!({"session_id": fields.remove("session_id"),
            "request_id": fields.remove("request_id")});
        command["payload"] = payload;
    } else {
        command["action"] = json!("respond_to_subagents");
        command["payload"] = json!({"answers": entries});
    }
    Ok(Some(command))
}

/// Post once and return the handles named by the receipts. A failed entry
/// does not undo the others, but then nothing is waited on.
pub(super) async fn submit(hub: &Hub, command: &Value) -> ResultJson<Vec<String>> {
    let payload = &command["payload"];
    let sent = hub.submit(command).await;
    let mut body = sent.map_err(|e| explain(e, payload))?;
    let handles = |receipts: &[Value]| -> Vec<String> {
        let named = receipts.iter().filter_map(|r| r["wait_handle"].as_str());
        named.filter(|h| key(h)).map(str::to_owned).collect()
    };
    let Some(answers) = payload["answers"].as_array() else {
        return Ok(handles(&[body]));
    };
    let results = body["results"].as_array().cloned().unwrap_or_default();
    // Members carry the batch ID plus their position.
    let accepted = |(i, r): (usize, &Value)| {
        let cid = format!("{}.{i}", command["command_id"].as_str().unwrap());
        receipt(r, &cid) == Receipt::Accepted
    };
    if results.len() == answers.len() && results.iter().enumerate().all(accepted) {
        return Ok(handles(&results));
    }
    let told = results.into_iter().zip(answers);
    body["results"] = told.map(|(r, answer)| explain(r, answer)).collect();
    let mut e = error("respond_error", "a reply failed; no wait was started");
    e["state"] = json!("respond_error");
    e["receipt"] = body;
    Err(e)
}
