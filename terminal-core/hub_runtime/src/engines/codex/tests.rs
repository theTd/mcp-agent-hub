use super::*;
use crate::engines::Adapter;

fn thread() -> Thread {
    let mut t = Thread::new("T");
    t.begin("turn-1");
    t
}
fn event(method: &str, turn: &str, rest: Value) -> Value {
    let mut params = json!({"threadId":"T","turnId":turn});
    params
        .as_object_mut()
        .unwrap()
        .extend(rest.as_object().unwrap().clone());
    json!({"method":method,"params":params})
}
fn user(client: &str, text: &str) -> Value {
    json!({"item":{"type":"userMessage","id":"u","clientId":client,"content":[{"type":"text","text":text}]}})
}
fn command(status: &str, process: Value) -> Value {
    json!({"item":{"type":"commandExecution","id":"call_1","status":status,"processId":process,"exitCode":null}})
}
fn ask(rpc: u64, turn: &str) -> Value {
    let mut v = event(
        "item/commandExecution/requestApproval",
        turn,
        json!({"itemId":"call_1","kind":"command","cwd":"W:\\a",
            "command":"\"C:\\\\Program Files\\\\PowerShell\\\\7\\\\pwsh.exe\" -Command 'echo HUB_OK > x'"}),
    );
    v["id"] = json!(rpc);
    v
}
fn resolved(rpc: u64) -> Value {
    json!({"method":"serverRequest/resolved","params":{"threadId":"T","requestId":rpc}})
}
/// `turn/started`, here or in a subagent. `root` is the turn that led to it.
fn started(thread: &str, turn: &str, root: &str) -> Value {
    json!({"method":"turn/started","params":{"threadId":thread,"turn":{"id":turn,"rootTurnId":root}}})
}
/// The same message in the conversation of a subagent.
fn within_kid(mut message: Value) -> Value {
    message["params"]["threadId"] = json!("KID");
    message
}
fn completed(turn: &str, status: &str, items: Value) -> Value {
    json!({"method":"turn/completed","params":{"threadId":"T","turn":{"id":turn,"status":status,"items":items,"error":null}}})
}
/// A bound turn `N` whose command waits for an answer.
fn waiting(at: Instant) -> (Thread, Value) {
    let mut t = thread();
    for m in [
        started("T", "N", "N"),
        event("item/started", "N", user("turn-1", "do it")),
        event("item/started", "N", command("inProgress", Value::Null)),
        ask(0, "N"),
    ] {
        t.apply(&m, at);
    }
    let card = Value::from(t.report(7, at));
    assert_eq!(card["native_session"], "T");
    (t, card["request"].clone())
}
/// Longer than anything here waits for.
const LATER: Duration = Duration::from_secs(60);
fn give(t: &mut Thread, card: &Value, decision: &str) -> Value {
    let Act::Reply(reply) = t.answer(card, decision).unwrap() else {
        panic!("no reply")
    };
    t.answered(card, Some(decision));
    reply["result"].clone()
}
/// Nothing is confirmed, now or ever.
fn undecided(t: &mut Thread, at: Instant) {
    for (pid, at) in [(7, at), (7, at + LATER), (0, at + LATER)] {
        let seen = t.report(pid, at);
        assert!(!seen.contains_key("resolved"), "{seen:?}");
    }
}

#[test]
fn card_carries_the_script_and_repeats_unchanged_until_native_resolution() {
    let at = Instant::now();
    let (mut t, card) = waiting(at);
    assert_eq!(card["command"], "echo HUB_OK > x");
    assert_eq!(card["call_id"], "call_1");
    assert_eq!(
        (&card["native_pid"], &card["incomplete_command"]),
        (&json!(7), &json!(false))
    );
    assert_eq!(t.report(7, at)["request"], card);
    assert!(t.report(0, at).is_empty());

    let mut other = card.clone();
    other["option_digest"] = json!("another");
    assert!(t.answer(&other, "approve").is_err());
    assert!(t.answer(&card, "answer").is_err());
    let reply = give(&mut t, &card, "approve");
    assert_eq!(reply, json!({"decision":"accept"}));
    assert!(t.answer(&card, "deny").is_err(), "one answer only");
    // Sending is not a confirmation, and the card may not vanish meanwhile.
    assert_eq!(t.report(7, at + LATER)["request"], card);
    // It did not leave after all.
    t.answered(&card, None);
    assert!(t.answer(&card, "deny").is_ok());
}

#[test]
fn verdict_is_the_native_effect_and_not_the_answer() {
    let at = Instant::now();
    let end = |status: &str, process: Value| {
        let (mut t, card) = waiting(at);
        give(&mut t, &card, "approve");
        t.apply(&resolved(0), at);
        assert!(!t.report(7, at).contains_key("resolved"));
        t.apply(&event("item/completed", "N", command(status, process)), at);
        t.report(7, at)["resolved"].clone()
    };
    // Refused, although "approve" was sent: another client was first.
    assert_eq!(
        end("declined", Value::Null),
        json!({"call_id":"call_1","approved":false})
    );
    assert_eq!(end("failed", Value::Null)["approved"], false, "never ran");
    assert_eq!(end("failed", json!("9"))["approved"], true);

    // Neither time nor the end of the request tells how it was answered.
    let (mut t, card) = waiting(at);
    give(&mut t, &card, "approve");
    t.apply(&resolved(0), at);
    undecided(&mut t, at);
    // The process of this very item does.
    let (mut t, card) = waiting(at);
    give(&mut t, &card, "approve");
    assert_eq!(t.unproven(at + LATER), None);
    t.apply(&resolved(0), at);
    assert_eq!(t.unproven(at + LATER).as_deref(), Some("T"));
    assert_eq!(t.unproven(at + LATER), None, "not all the time");
    t.executing("T", &json!([{"itemId":"call_2"}]));
    assert!(!t.report(7, at).contains_key("resolved"));
    t.executing("T", &json!([{"itemId":"call_1"}]));
    assert_eq!(t.report(7, at)["resolved"]["approved"], true);
}

#[test]
fn late_events_of_another_turn_change_nothing() {
    let at = Instant::now();
    let (mut t, card) = waiting(at);
    t.apply(&completed("Z", "completed", json!([])), at);
    assert_eq!(t.open_turn().as_deref(), Some("N"));
    let foreign = event("item/completed", "Z", command("declined", Value::Null));
    t.apply(&foreign, at);
    assert_eq!(t.report(7, at)["request"], card);
    // A turn that ended does not come back from an older list.
    t.apply(&completed("N", "completed", json!([])), at);
    t.apply(&started("T", "N", "N"), at);
    assert!(!t.busy() && t.quiet());
}

#[test]
fn only_what_this_session_began_may_be_stopped() {
    let at = Instant::now();
    let list = json!([
        {"id":"B","status":"inProgress","items":[user("theirs", "x")["item"]]},
        {"id":"A","status":"completed","items":[user("turn-1", "do it")["item"],
            {"type":"agentMessage","id":"m","text":"HUB_OK"}]}
    ]);
    let mut t = thread();
    t.reconcile("T", &list, at);
    assert!(t.busy() && t.quiet() && t.stoppable(true).is_empty());
    assert_eq!(t.report(0, at)["final_response"], "HUB_OK");
    // Ours joined a turn that another client had begun.
    let mut t = thread();
    t.apply(&started("T", "B", "B"), at);
    for who in ["theirs", "turn-1"] {
        t.apply(&event("item/started", "B", user(who, "x")), at);
    }
    assert_eq!((t.turn.as_deref(), t.stoppable(true).len()), (Some("B"), 0));
    // Input that may still become a turn is not at rest.
    let mut t = thread();
    assert!(!t.quiet());
    for m in [
        started("T", "N", "N"),
        event("item/started", "N", user("turn-1", "x")),
    ] {
        t.apply(&m, at);
    }
    assert_eq!(t.stoppable(false), [json!({"threadId":"T","turnId":"N"})]);
    t.stopped("T", "M");
    assert!(!t.quiet());
    t.stopped("T", "N");
    assert!(t.quiet());
}

#[test]
fn only_the_bound_turn_of_this_conversation_can_ask_or_finish() {
    let at = Instant::now();
    let mut t = thread();
    t.apply(&event("item/started", "Z", user("x", "something else")), at);
    t.apply(&ask(4, "Z"), at);
    t.apply(
        &completed(
            "Z",
            "completed",
            json!([{"type":"agentMessage","id":"m","text":"late"}]),
        ),
        at,
    );
    let mut foreign = event("item/started", "N", user("turn-1", "do it"));
    foreign["params"]["threadId"] = json!("OTHER");
    t.apply(&foreign, at);
    assert_eq!(Value::from(t.report(7, at)), json!({"native_session":"T"}));

    let (mut t, _) = waiting(at);
    t.apply(&completed("Z", "completed", json!([])), at);
    assert!(!t.report(7, at).contains_key("final_response"));
    t.apply(
        &event("item/completed", "N", command("completed", json!("9"))),
        at,
    );
    let asked =
        json!({"item":{"type":"agentMessage","id":"2","text":"On port 80.","delivery":"async"}});
    t.apply(&event("item/completed", "N", asked.clone()), at);
    t.apply(&event("item/completed", "N", asked), at);
    let items = json!([
        {"type":"agentMessage","id":"1","text":"HUB_OK"},
        {"type":"agentMessage","id":"2","text":"?","delivery":"async"},
        {"type":"agentMessage","id":"3","text":"working","phase":"commentary"}
    ]);
    t.apply(&completed("N", "completed", items), at);
    let first = t.report(7, at);
    assert_eq!(first["resolved"]["approved"], true);
    assert!(
        !first.contains_key("final_response"),
        "the resolution goes first"
    );
    assert_eq!(t.report(0, at)["final_response"], "On port 80.\n\nHUB_OK");
    assert!(t.report(0, at + LATER).is_empty(), "reported once");
}

#[test]
fn follow_up_forgets_the_last_turn_and_binds_by_message_id() {
    let at = Instant::now();
    let (mut t, _) = waiting(at);
    t.apply(&completed("N", "interrupted", json!([])), at);
    let end = Value::from(t.report(7, at));
    assert_eq!(
        (&end["error"], &end["request"]),
        (&json!("interrupted"), &Value::Null)
    );
    assert!(end.get("request").is_some() && !t.busy());
    t.begin("turn-2");
    t.apply(&event("item/started", "N", user("turn-1", "do it")), at);
    assert_eq!(t.turn, None);
    t.apply(&event("item/started", "M", user("turn-2", "next")), at);
    assert_eq!(t.turn.as_deref(), Some("M"));
    let mut failed = completed("M", "failed", json!([]));
    failed["params"]["turn"]["error"] =
        json!({"message":"limit reached","codexErrorInfo":"usageLimitExceeded"});
    t.apply(&failed, at);
    assert_eq!(
        t.report(7, at)["error"],
        "usageLimitExceeded: limit reached"
    );
}

#[test]
fn gap_is_closed_by_replay_or_by_the_daemons_own_record() {
    let at = Instant::now();
    let running =
        json!([{"id":"N","status":"inProgress","items":[user("turn-1", "do it")["item"]]}]);
    let back = |t: &mut Thread, list: &Value| {
        t.reconcile("T", list, at);
        t.attached = true;
    };
    // Replayed: the same card stays open and can be answered.
    let (mut t, card) = waiting(at);
    t.lost();
    assert!(t.answer(&card, "approve").is_err());
    t.apply(&ask(0, "N"), at);
    back(&mut t, &running);
    assert_eq!(t.report(7, at + LATER)["request"], card);
    assert!(t.answer(&card, "approve").is_ok());
    // Not replayed, and nothing shows what became of it.
    let (mut t, _) = waiting(at);
    t.lost();
    back(&mut t, &running);
    assert_eq!(t.report(7, at)["request"], Value::Null);
    undecided(&mut t, at);
    let (mut t, card) = waiting(at);
    give(&mut t, &card, "approve");
    t.lost();
    back(&mut t, &running);
    undecided(&mut t, at);
    t.apply(
        &event("item/completed", "N", command("declined", Value::Null)),
        at,
    );
    assert_eq!(t.report(7, at)["resolved"]["approved"], false);
    // The same number for other content, or for what was answered already, is
    // another request.
    for (answered, script, method) in [
        (false, "Remove-Item W:/b", None),
        (
            false,
            "echo HUB_OK > x",
            Some("item/permissions/requestApproval"),
        ),
        (true, "echo HUB_OK > x", None),
    ] {
        let (mut t, card) = waiting(at);
        if answered {
            give(&mut t, &card, "approve");
        }
        t.lost();
        let mut other = ask(0, "N");
        if script != "echo HUB_OK > x" {
            other["params"]["command"] = json!(script);
        }
        if let Some(method) = method {
            other["method"] = json!(method);
        }
        t.apply(&other, at);
        assert!(t.answer(&card, "approve").is_err());
        let fresh = t.report(7, at)["request"].clone();
        assert_ne!(fresh["call_id"], card["call_id"]);
        undecided(&mut t, at);
    }
    // Finished meanwhile.
    let (mut t, _) = waiting(at);
    t.lost();
    let mut done = running.clone();
    done[0]["status"] = json!("completed");
    done[0]["items"].as_array_mut().unwrap().extend([
        command("completed", json!("9"))["item"].clone(),
        json!({"type":"agentMessage","id":"m","text":"HUB_OK"}),
    ]);
    back(&mut t, &done);
    assert_eq!(t.report(7, at)["resolved"]["approved"], true);
    assert_eq!(t.report(7, at)["final_response"], "HUB_OK");
    // A restarted daemon lost the turn. An unconfirmed answer stays uncertain.
    let (mut t, card) = waiting(at);
    give(&mut t, &card, "approve");
    t.lost();
    back(&mut t, &json!([]));
    let end = t.report(7, at + LATER);
    assert_eq!(end["error"], "interrupted");
    assert!(!end.contains_key("resolved") && !end.contains_key("request"));
    // A daemon that never comes back retires the card with the turn.
    let (mut t, _) = waiting(at);
    t.lost();
    t.fail("codex_daemon_lost");
    let end = t.report(7, at);
    assert_eq!(
        (&end["request"], &end["error"]),
        (&Value::Null, &json!("codex_daemon_lost"))
    );
    // Input that a broken connection swallowed counts as lost only then.
    let mut t = thread();
    back(&mut t, &json!([]));
    assert!(!t.report(7, at).contains_key("error"));
    t.lost();
    back(&mut t, &json!([]));
    assert_eq!(t.report(7, at)["error"], "interrupted");
}

#[test]
fn recovered_claim_is_resolved_only_by_a_finished_item() {
    for (status, process, proof) in [
        ("inProgress", json!("9"), None),
        ("unheard", json!("9"), None),
        ("declined", Value::Null, Some(false)),
        ("completed", json!("9"), Some(true)),
    ] {
        let mut t = thread();
        t.claimed = Some("call_1#3".into());
        let items = json!([
            user("turn-1", "do it")["item"],
            command(status, process)["item"]
        ]);
        let turns = json!([{"id":"N","status":"interrupted","items":items}]);
        t.reconcile("T", &turns, Instant::now());
        let seen = t.report(0, Instant::now());
        let approved = seen.get("resolved").map(|r| r["approved"] == true);
        assert_eq!(approved, proof, "{status}");
    }
}

#[test]
fn reason_for_a_refusal_follows_the_confirmed_refusal() {
    let at = Instant::now();
    let refused = |fed: Option<bool>| {
        let (mut t, mut card) = waiting(at);
        card["claim"] = json!({"deny_reason":"use a copy"});
        give(&mut t, &card, "deny");
        assert!(t.notes.is_empty());
        t.apply(
            &event("item/completed", "N", command("declined", Value::Null)),
            at,
        );
        let (call, note) = t.notes.pop().unwrap();
        assert_eq!(
            (&note["threadId"], &note["expectedTurnId"]),
            (&json!("T"), &json!("N"))
        );
        assert!(note["input"][0]["text"]
            .as_str()
            .unwrap()
            .ends_with("use a copy"));
        if let Some(arrived) = fed {
            assert!(!t.report(7, at).contains_key("resolved"));
            t.fed(&call, arrived);
        }
        t.report(7, if fed.is_some() { at } else { at + LATER })["resolved"].clone()
    };
    for (fed, feedback) in [
        (Some(true), "delivered"),
        (Some(false), "failed"),
        (None, "unconfirmed"),
    ] {
        assert_eq!(
            refused(fed),
            json!({"call_id":"call_1","approved":false,"feedback":feedback})
        );
    }
    // Our refusal came too late, so its reason would be wrong.
    let (mut t, mut card) = waiting(at);
    card["claim"] = json!({"deny_reason":"use a copy"});
    give(&mut t, &card, "deny");
    t.apply(
        &event("item/completed", "N", command("completed", json!("9"))),
        at,
    );
    assert!(t.notes.is_empty());
    assert_eq!(t.report(7, at)["resolved"]["approved"], true);
}

#[test]
fn question_that_codex_does_not_wait_for_is_answered_once_and_in_its_turn() {
    let at = Instant::now();
    let asked = json!({"item":{"type":"agentMessage","id":"q","delivery":"async","phase":"final_answer",
        "text":"Which port?\n- 80","questions":[{"title":"Which port?","options":["80","81"]}]}});
    let open = || {
        let mut t = thread();
        for m in [
            started("T", "N", "N"),
            event("item/started", "N", user("turn-1", "do it")),
            event("item/completed", "N", asked.clone()),
            completed(
                "N",
                "completed",
                json!([{"type":"agentMessage","id":"1","text":"FIRST"}]),
            ),
        ] {
            t.apply(&m, at);
        }
        let card = t.report(7, at)["request"].clone();
        assert_eq!(card["options"], json!(["80", "81", "answer", "deny"]));
        assert!(!t.report(7, at + LATER).contains_key("final_response"));
        (t, card)
    };
    let (mut t, card) = open();
    let Ok(Act::Say { client, text }) = t.answer(&card, "81") else {
        panic!("no message")
    };
    assert_eq!(text, "Question: Which port?\nAnswer: 81");
    t.answered(&card, Some("81"));
    assert!(t.answer(&card, "80").is_err(), "one answer only");
    // Its own message proves it, and its turn belongs to the result.
    for m in [
        started("T", "M", "N"),
        event("item/started", "M", user(&client, &text)),
    ] {
        t.apply(&m, at);
    }
    assert_eq!(t.report(7, at)["resolved"]["approved"], true);
    t.taken(&card, &json!({"id":"M"}));
    assert!(t.report(7, at).is_empty());
    let more = json!([{"type":"agentMessage","id":"2","text":"SECOND"}]);
    t.apply(&completed("M", "completed", more), at);
    assert_eq!(t.report(7, at)["final_response"], "FIRST\n\nSECOND");

    // The message was lost, or its turn went wrong.
    let (mut t, card) = open();
    t.answered(&card, Some("81"));
    assert_eq!(t.report(7, at + LATER)["final_response"], "FIRST");
    let (mut t, card) = open();
    t.answered(&card, Some("81"));
    t.taken(&card, &json!({"id":"M"}));
    t.apply(&completed("M", "interrupted", json!([])), at);
    assert_eq!(t.report(7, at)["resolved"]["approved"], true);
    assert_eq!(t.report(7, at)["error"], "interrupted");

    // Nobody answers: skipped, forgotten by the next turn, or left to the end.
    let (mut t, card) = open();
    assert!(matches!(t.answer(&card, "deny"), Ok(Act::Nothing)));
    t.answered(&card, Some("deny"));
    t.taken(&card, &Value::Null);
    assert_eq!(t.report(7, at)["resolved"]["approved"], false);
    assert_eq!(t.report(7, at)["final_response"], "FIRST");
    let (mut t, card) = open();
    t.begin("turn-2");
    assert!(t.answer(&card, "80").is_err() && t.report(7, at).is_empty());
    assert_eq!(open().0.report(0, at)["final_response"], "FIRST");
}

#[test]
fn every_kind_of_request_has_its_own_card_and_reply() {
    let at = Instant::now();
    let open = |method: &str, item: Value, params: Value| {
        let mut t = thread();
        t.apply(&event("item/started", "N", user("turn-1", "do it")), at);
        t.apply(&event("item/started", "N", json!({"item":item})), at);
        let mut m = event(method, "N", params);
        m["id"] = json!(3);
        t.apply(&m, at);
        let card = t.report(7, at)["request"].clone();
        (t, card)
    };
    let result = |t: &Thread, card: &Value, decision: &str| {
        t.answer(card, decision).map(|act| match act {
            Act::Reply(reply) => reply["result"].clone(),
            _ => panic!("no reply"),
        })
    };
    let patch = "item/fileChange/requestApproval";
    let change = json!({"path":"W:\\a\\x","kind":{"type":"add"},"diff":"HUB\n"});
    let (t, card) = open(
        patch,
        json!({"type":"fileChange","id":"p","changes":[change]}),
        json!({"itemId":"p"}),
    );
    assert_eq!(card["command"], "apply_patch\nadd W:\\a\\x\nHUB\n");
    assert_eq!(card["details"]["path"], "W:\\a\\x");
    assert_eq!(
        result(&t, &card, "deny").unwrap(),
        json!({"decision":"decline"})
    );
    // Unknown contents, and several files that one path cannot stand for.
    let (_, card) = open(
        patch,
        json!({"type":"plan","id":"p"}),
        json!({"itemId":"p"}),
    );
    assert_eq!(card["incomplete_command"], true);
    let two = json!({"type":"fileChange","id":"p","changes":[change, change]});
    let (_, card) = open(patch, two, json!({"itemId":"p"}));
    assert!(card["details"].get("path").is_none());

    let (t, card) = open(
        "mcpServer/elicitation/request",
        json!({"type":"mcpToolCall","id":"m","server":"s","tool":"ping","arguments":{"x":1}}),
        json!({"serverName":"s","_meta":{"codex_approval_kind":"mcp_tool_call","tool_name":"ping","tool_params":{"x":1}}}),
    );
    assert_eq!(
        (&card["tool"], &card["call_id"]),
        (&json!("mcp__s__ping"), &json!("m"))
    );
    assert_eq!(result(&t, &card, "approve").unwrap()["action"], "accept");
    let (t, card) = open(
        "mcpServer/elicitation/request",
        json!({}),
        json!({"serverName":"s","message":"Your name?","requestedSchema":{}}),
    );
    assert_eq!(
        (&card["options"], &card["incomplete_command"]),
        (&json!(["deny"]), &json!(true))
    );
    assert!(result(&t, &card, "approve").is_err());

    let grant = json!({"network":{"enabled":true}});
    let (t, card) = open(
        "item/permissions/requestApproval",
        json!({}),
        json!({"itemId":"g","permissions":grant}),
    );
    assert_eq!(result(&t, &card, "approve").unwrap()["permissions"], grant);
    assert_eq!(result(&t, &card, "deny").unwrap()["permissions"], json!({}));

    let question = |id: &str| json!({"id":id,"question":"Which?","options":[{"label":"Blue"},{"label":"deny"}]});
    let ask = "item/tool/requestUserInput";
    let (t, mut plain) = open(
        ask,
        json!({}),
        json!({"itemId":"q","questions":[{"id":"p","question":"Which file?"}]}),
    );
    assert_eq!(plain["details"]["question"], true);
    assert_eq!(plain["options"], json!(["answer", "deny"]));
    plain["claim"] = json!({"text":"readme.txt"});
    assert_eq!(
        result(&t, &plain, "answer").unwrap()["answers"]["p"]["answers"][0],
        "readme.txt"
    );
    let (t, mut card) = open(
        ask,
        json!({}),
        json!({"itemId":"q","questions":[question("c")]}),
    );
    assert_eq!(card["options"], json!(["Blue", "answer", "deny"]));
    assert_eq!(
        result(&t, &card, "Blue").unwrap(),
        json!({"answers":{"c":{"answers":["Blue"]}}})
    );
    assert!(result(&t, &card, "Green").is_err() && result(&t, &card, "answer").is_err());
    card["claim"] = json!({"text":"Teal"});
    assert_eq!(
        result(&t, &card, "answer").unwrap()["answers"]["c"]["answers"][0],
        "Teal"
    );
    let both = json!({"itemId":"q","questions":[question("c"), question("d")]});
    let (t, mut card) = open(ask, json!({}), both);
    card["claim"] = json!({"text":"{\"c\":\"Blue\",\"d\":[\"1\",\"2\"]}"});
    assert_eq!(
        result(&t, &card, "answer").unwrap()["answers"]["d"]["answers"],
        json!(["1", "2"])
    );
    card["claim"] = json!({"text":"{\"z\":\"Blue\"}"});
    assert!(result(&t, &card, "answer").is_err());
}

#[test]
fn only_a_complete_request_can_be_approved() {
    let at = Instant::now();
    let open = |method: &str, item: &Value, params: &Value| {
        let mut t = thread();
        t.apply(&event("item/started", "N", user("turn-1", "do it")), at);
        t.apply(&event("item/started", "N", json!({"item":item})), at);
        let mut m = event(method, "N", params.clone());
        m["id"] = json!(3);
        t.apply(&m, at);
        let card = t.report(7, at)["request"].clone();
        let approve = |decision: &str| t.answer(&card, decision).is_ok();
        assert!(approve("deny"), "{card}");
        (approve("approve"), approve("approve_session"))
    };
    let patch = |change: Value, grant: Value| {
        let item = json!({"type":"fileChange","id":"p","changes":[change]});
        let params = json!({"itemId":"p","grantRoot":grant});
        open("item/fileChange/requestApproval", &item, &params)
    };
    let change = json!({"path":"x","kind":{"type":"add"},"diff":""});
    assert_eq!(patch(change.clone(), Value::Null), (true, true));
    assert_eq!(patch(change.clone(), json!("W:/")), (false, false));
    for (key, value) in [
        ("path", Value::Null),
        ("diff", Value::Null),
        ("kind", json!({})),
    ] {
        let mut broken = change.clone();
        broken[key] = value;
        assert_eq!(patch(broken, Value::Null), (false, false), "{key}");
    }

    let tool = |arguments: Value, meta: Value| {
        let item =
            json!({"type":"mcpToolCall","id":"m","server":"s","tool":"ping","arguments":arguments});
        let mut params = json!({"serverName":"s","_meta":{"codex_approval_kind":"mcp_tool_call","tool_name":"ping"}});
        let all = params["_meta"].as_object_mut().unwrap();
        all.extend(meta.as_object().unwrap().clone());
        open("mcpServer/elicitation/request", &item, &params)
    };
    let given = json!({"tool_params":{"x":1},"persist":["session","always"]});
    assert_eq!(tool(json!({"x":1}), given), (true, true));
    assert_eq!(tool(json!({}), json!({"tool_params":{}})), (true, false));
    assert_eq!(tool(json!({}), json!({"persist":"always"})), (true, false));
    assert_eq!(tool(json!({"x":1}), json!({})), (false, false));
    assert_eq!(
        tool(json!({"x":1}), json!({"tool_params":"x"})),
        (false, false)
    );

    let grant = |permissions: Value| {
        let params = json!({"itemId":"g","permissions":permissions});
        open("item/permissions/requestApproval", &json!({}), &params)
    };
    assert_eq!(grant(json!({"network":{"enabled":true}})), (true, true));
    for bad in [
        Value::Null,
        json!({}),
        json!({"network":null}),
        json!({"other":{}}),
    ] {
        assert_eq!(grant(bad), (false, false));
    }

    let run = |key: &str, value: Value| {
        let mut params = json!({"itemId":"c","kind":"command","cwd":"W:/a","command":"x"});
        params[key] = value;
        open("item/commandExecution/requestApproval", &json!({}), &params)
    };
    assert_eq!(run("reason", Value::Null), (true, false));
    let offers = |all: &[&str]| run("availableDecisions", json!(all));
    assert_eq!(offers(&["accept", "acceptForSession"]), (true, true));
    assert_eq!(offers(&["accept", "cancel"]), (true, false));
    assert_eq!(offers(&["cancel"]), (false, false));
    for (key, value) in [
        ("command", Value::Null),
        ("cwd", Value::Null),
        ("kind", json!("humanCommand")),
        ("command", json!("x".repeat(70 << 10))),
        ("networkApprovalContext", json!({"host":"a.example"})),
    ] {
        assert_eq!(run(key, value), (false, false), "{key}");
    }
}

#[test]
fn a_grant_for_the_session_keeps_its_native_scope() {
    let at = Instant::now();
    let mut request = ask(0, "N");
    request["params"]["availableDecisions"] = json!(["accept", "acceptForSession", "cancel"]);
    let (mut t, _) = waiting(at);
    t.apply(&request, at);
    let card = t.report(7, at)["request"].clone();
    assert_eq!(card["details"]["session_scope"], "this command");
    assert_eq!(
        card["options"],
        json!(["approve", "deny", "approve_session"])
    );
    assert_eq!(
        give(&mut t, &card, "approve_session"),
        json!({"decision":"acceptForSession"})
    );
    let (mut t, _) = waiting(at);
    let mut tool = event(
        "mcpServer/elicitation/request",
        "N",
        json!({"serverName":"s","_meta":{
        "codex_approval_kind":"mcp_tool_call","tool_name":"p","tool_params":{},"persist":["session","always"]}}),
    );
    tool["id"] = json!(0);
    t.apply(&tool, at);
    let card = t.report(7, at)["request"].clone();
    assert_eq!(
        give(&mut t, &card, "approve_session"),
        json!({"action":"accept","content":{},"_meta":{"persist":"session"}})
    );
}

#[test]
fn a_patch_that_changes_while_it_waits_is_another_request() {
    let at = Instant::now();
    let (mut t, _) = waiting(at);
    let change = |diff: &str| json!([{"path":"x","kind":{"type":"add"},"diff":diff}]);
    let item =
        json!({"item":{"type":"fileChange","id":"p","status":"inProgress","changes":change("A")}});
    let mut request = event(
        "item/fileChange/requestApproval",
        "N",
        json!({"itemId":"p"}),
    );
    request["id"] = json!(0);
    t.apply(&event("item/started", "N", item), at);
    t.apply(&request, at);
    let card = t.report(7, at)["request"].clone();
    let update = |diff: &str| {
        let new = json!({"itemId":"p","changes":change(diff)});
        event("item/fileChange/patchUpdated", "N", new)
    };
    t.apply(&update("A"), at);
    assert_eq!(t.report(7, at)["request"], card);
    t.apply(&update("B"), at);
    assert!(t.answer(&card, "approve").is_err());
    let card = t.report(7, at)["request"].clone();
    assert!(card["command"].as_str().unwrap().ends_with("\nB"));
    assert!(t.answer(&card, "approve").is_ok());
}

#[test]
fn native_subagents_ask_through_their_parent() {
    let at = Instant::now();
    let (mut t, _) = waiting(at);
    t.apply(
        &event("item/completed", "N", command("completed", json!("9"))),
        at,
    );
    t.report(7, at);
    // Being named by our turn proves nothing about the turn that asks.
    let spawn = json!({"item":{"type":"collabAgentToolCall","id":"s","receiverThreadIds":["KID"]}});
    t.apply(&event("item/completed", "N", spawn), at);
    let request = within_kid(ask(9, "K"));
    t.apply(&request, at);
    t.apply(&started("KID", "K", "THEIRS"), at);
    t.apply(&request, at);
    assert!(!t.report(7, at).contains_key("request"));
    t.apply(&started("KID", "K", "N"), at);
    t.apply(&request, at);
    let card = t.report(7, at)["request"].clone();
    assert_eq!(
        (&card["native_session"], &card["details"]["native_agent"]),
        (&json!("T"), &json!("KID"))
    );
    // The result waits for it, and an interrupt reaches it.
    t.apply(&completed("N", "completed", json!([])), at);
    assert_eq!(t.report(7, at)["request"], card);
    assert_eq!(t.stoppable(false), [json!({"threadId":"KID","turnId":"K"})]);
    // The next turn neither sees nor answers it, but can still stop it.
    t.begin("turn-2");
    t.apply(&event("item/started", "M", user("turn-2", "next")), at);
    t.apply(&within_kid(ask(10, "K")), at);
    assert!(t.report(7, at).is_empty() && t.answer(&card, "approve").is_err());
    assert_eq!((t.stoppable(false).len(), t.stoppable(true).len()), (0, 1));
    // Its next turn, from our new one, is ours again.
    t.apply(&within_kid(completed("K", "completed", json!([]))), at);
    t.apply(&started("KID", "K2", "M"), at);
    t.apply(&within_kid(ask(11, "K2")), at);
    assert_ne!(t.report(7, at)["request"]["call_id"], Value::Null);
}

#[test]
fn options_keep_modes_and_mcp_rules() {
    let profile = json!({"cwd":"W:/a","model":"m"});
    let old = json!({"base":{"url":"http://127.0.0.1:1"},"tool":{"command":"x"}});
    let get = |spawn: Value| options(&profile, &spawn, &old);
    let default_opts = get(json!({})).unwrap();
    assert_eq!(
        (&default_opts["approvalPolicy"], &default_opts["approvalsReviewer"]),
        (&json!("on-request"), &json!("auto_review"))
    );
    let ask = get(json!({"approval_mode":"ask"})).unwrap();
    assert_eq!(
        (&ask["approvalPolicy"], &ask["approvalsReviewer"]),
        (&json!("on-request"), &json!("user"))
    );
    assert_eq!(
        get(json!({"approval_mode":"auto"})).unwrap()["approvalsReviewer"],
        "auto_review"
    );
    let bypass = get(json!({"approval_mode":"bypass","model":"n","extra_roots":["W:/b"]})).unwrap();
    assert_eq!(
        (&bypass["sandbox"], &bypass["model"]),
        (&json!("danger-full-access"), &json!("n"))
    );
    assert_eq!(bypass["runtimeWorkspaceRoots"], json!(["W:/a", "W:/b"]));
    assert!(get(json!({"approval_mode":"yes"})).is_err());

    let set = get(json!({"compaction_threshold":200000,"thinking_level":"low",
        "mcp_servers":{"new":{"url":"http://127.0.0.1:2","headers":{"A":"b"}}},
        "disabled_mcp_servers":["base","absent"]}))
    .unwrap();
    assert_eq!(
        set["config"],
        json!({"model_reasoning_effort":"low","model_auto_compact_token_limit":200000,"mcp_servers":{
            "new":{"enabled":true,"url":"http://127.0.0.1:2","http_headers":{"A":"b"}},"base":{"enabled":false}}})
    );
    for bad in [
        json!({"mcp_servers":{"tool":{"url":"http://127.0.0.1:2"}}}),
        json!({"mcp_servers":{"base":{"url":"http://127.0.0.1:2"}}}),
        json!({"mcp_servers":{"new":{}}}),
        json!({"strict_mcp_config":true}),
        json!({"compaction_threshold":{"unit":"percent","value":70}}),
    ] {
        assert!(get(bad).is_err());
    }
}

#[test]
fn same_mcp_server_keeps_its_settings_and_another_one_never_gets_them() {
    let old = json!({"base":{"url":"http://127.0.0.1:1","env_http_headers":{"X":"FAKE_NAME"}}});
    let get = |url: &str| mcp(&json!({"mcp_servers":{"base":{"url":url}}}), &old);
    let same = json!({"enabled":true,"url":"http://127.0.0.1:1"});
    assert_eq!(get("http://127.0.0.1:1").unwrap()["base"], same);
    let why = get("http://127.0.0.1:2").unwrap_err().to_string();
    assert!(why.contains("base") && !why.contains("127.0.0.1") && !why.contains("FAKE"));
}

#[test]
fn options_must_have_been_applied() {
    let mut asked = json!({"cwd":"W:/a","runtimeWorkspaceRoots":["W:/a","W:/b"],"approvalPolicy":"on-request",
        "approvalsReviewer":"user","sandbox":"workspace-write"});
    let good = json!({"cwd":"W:/a","runtimeWorkspaceRoots":["W:/b","W:/a"],"approvalPolicy":"on-request",
        "approvalsReviewer":"user","sandbox":{"type":"workspaceWrite","networkAccess":false,"writableRoots":["W:/b","W:/own"]}});
    let own = json!({"writable_roots":["W:/own"]});
    assert!(applied(&asked, &own, &good));
    assert!(!applied(&asked, &Value::Null, &good), "one root too many");
    let narrow = json!({"type":"readOnly","networkAccess":false});
    for (key, value, fine) in [
        ("sandbox", narrow, true),
        ("cwd", json!("W:/b"), false),
        ("cwd", Value::Null, false),
        ("runtimeWorkspaceRoots", json!(["W:/a"]), false),
        (
            "runtimeWorkspaceRoots",
            json!(["W:/a", "W:/b", "W:/"]),
            false,
        ),
        ("approvalPolicy", json!("never"), false),
        ("approvalsReviewer", json!("auto_review"), false),
        ("sandbox", json!({"type":"dangerFullAccess"}), false),
        (
            "sandbox",
            json!({"type":"readOnly","networkAccess":true}),
            false,
        ),
        ("sandbox", json!({"type":"unheard"}), false),
        ("sandbox", json!("read-only"), false),
    ] {
        let mut got = good.clone();
        got[key] = value.clone();
        assert_eq!(applied(&asked, &own, &got), fine, "{key} {value}");
    }
    asked["sandbox"] = json!("danger-full-access");
    let mut got = good;
    got["sandbox"] = json!({"type":"dangerFullAccess"});
    assert!(applied(&asked, &own, &got));
}

#[test]
fn a_server_is_joined_as_the_profile_names_it() {
    let get = |args: &[&str]| {
        let profile = json!({"args":args, "env":{"T":"FAKE"}});
        remote(&profile).map(|(place, rest)| {
            let rest = rest.join(" ");
            match place {
                Some(Place::Server(address, token)) => {
                    (address.to_string(), token.map(|a| a.value), rest)
                }
                _ => (String::new(), None, rest),
            }
        })
    };
    assert_eq!(get(&["--search"]).unwrap().2, "--search");
    let near = "--remote=ws://127.0.0.1:4500/";
    let (address, token, rest) = get(&[near, "--search", TOKEN, "T"]).unwrap();
    assert_eq!(
        (&*address, token.as_deref()),
        ("ws://127.0.0.1:4500/", Some("FAKE"))
    );
    assert_eq!(rest, format!("--search {TOKEN} T"));
    assert!(get(&[REMOTE, "ws://far.example:1"]).is_ok());
    assert!(get(&[REMOTE, "wss://far.example:443/path", TOKEN, "T"]).is_ok());
    assert!(get(&[REMOTE, "ws://[::1]:333", TOKEN, "T"]).is_ok());
    for bad in [
        &[REMOTE][..],
        &[REMOTE, "ws://far.example@localhost", TOKEN, "T"],
        &[REMOTE, "wss://anything/?auth=secret"],
        &[REMOTE, "wss://anything/#secret"],
        &[near, near],
        &[near, TOKEN, "T", TOKEN, "T"],
        &[REMOTE, "unix://W:/x"],
        &[near, TOKEN, "ABSENT"],
        &[REMOTE, "ws://far.example:1", TOKEN, "T"],
        &[TOKEN, "T"],
    ] {
        assert!(get(bad).is_err(), "{bad:?}");
    }
}

#[test]
fn recovery_binds_the_target_and_authentication_but_allows_rotation() {
    let home = Path::new("W:/synthetic");
    let mut profile =
        json!({"env":{"T":"ROTATED"},"args":[REMOTE,"wss://server.example/a",TOKEN,"T"]});
    let place = remote(&profile).unwrap().0.unwrap();
    let record =
        json!({"server":"wss://server.example/a","token":true,"token_env":"T","client_home":home});
    assert!(place.matches(home, &record));
    assert!(!place.matches(Path::new("W:/someone"), &record));
    for (key, value) in [
        ("token", json!(false)),
        ("token_env", json!("OTHER")),
        ("server", json!("ws://server.example/a")),
        ("server", json!("wss://server.example/b")),
        ("server", json!("wss://other.example/a")),
        ("socket", json!("W:/socket")),
    ] {
        let mut changed = record.clone();
        changed[key] = value;
        assert!(!place.matches(home, &changed));
    }
    profile["env"]["t"] = json!("different-case");
    assert!(remote(&profile).is_err());
    for invalid in ["", "two words", "x\r\nhost: other"] {
        profile["env"] = json!({"T":invalid});
        assert!(remote(&profile).is_err());
    }
    let socket = Place::Socket(control(home));
    assert!(socket.matches(home, &json!({"home":home,"socket":control(home)})));
    assert!(!socket.matches(home, &json!({"home":home,"socket":"W:/other"})));
}

/// One adapter on a real pseudo console, as the runtime would host it.
struct Host {
    adapter: Box<dyn Adapter>,
    core: Arc<conpty_session::Core>,
    binding: Binding,
    pid: u32,
}
impl Host {
    fn start(core: &Arc<conpty_session::Core>, fx: &Value, spawn: Value) -> io::Result<Self> {
        let binding = Binding::new("codex");
        let mut adapter = create();
        let runs = Path::new(fx["runs"].as_str().unwrap());
        let request = adapter.launch(&fx["profile"], &spawn, runs, &binding)?;
        if let Some(value) = fx["profile"]["env"]["STUB_TOKEN"].as_str() {
            assert!(request.argv.iter().all(|arg| !arg.contains(value)));
            assert!(request.env.get("STUB_TOKEN").is_some_and(|s| s == value));
        }
        let pid = core
            .spawn(request)
            .map_err(|e| fail(Other, e.to_string()))?
            .pid;
        Ok(Self {
            adapter,
            core: core.clone(),
            binding,
            pid,
        })
    }
    /// Collect reports until one holds `key`.
    fn until(&mut self, key: &str) -> Map<String, Value> {
        let end = Instant::now() + Duration::from_secs(25);
        let mut all = Map::new();
        while Instant::now() < end {
            let delta = self.adapter.observe(&self.binding, self.pid, "").unwrap();
            let delta = delta.as_object().unwrap().clone();
            if !delta.is_empty() {
                assert_eq!(delta["turn_id"], self.binding.turn_id.as_str());
            }
            let found = delta.get(key).is_some_and(|v| !v.is_null());
            all.extend(delta);
            if found {
                return all;
            }
            std::thread::sleep(self.adapter.poll().unwrap());
        }
        let id = &self.binding.session_instance;
        let screen = self.core.screen(id, 48, Duration::from_secs(1));
        panic!(
            "no {key} in {all:?}\n{}",
            screen.map_or(String::new(), |s| s.text)
        );
    }
    /// The terminal follows the same conversation.
    fn shows(&self, text: &str) {
        let id = &self.binding.session_instance;
        let end = Instant::now() + Duration::from_secs(10);
        loop {
            let screen = self
                .core
                .screen(id, 48, Duration::from_secs(1))
                .unwrap()
                .text;
            if screen.contains(text) {
                return;
            }
            assert!(Instant::now() < end, "no {text} on\n{screen}");
            std::thread::sleep(Duration::from_millis(100));
        }
    }
    fn answer(&mut self, decision: &str) -> Value {
        let card = self.until("request")["request"].clone();
        let bytes = self
            .adapter
            .respond(&self.binding, &card, decision, "")
            .unwrap();
        assert!(bytes.is_empty());
        assert!(self
            .adapter
            .respond(&self.binding, &card, decision, "")
            .is_err());
        card
    }
    fn next(&mut self, text: &str) {
        self.binding.turn_id = crate::contract::id("turn-");
        assert!(self
            .adapter
            .follow_up(&self.binding, text)
            .unwrap()
            .is_empty());
    }
    fn stop(&mut self) {
        // It holds up every other session.
        let began = Instant::now();
        self.adapter.close();
        let took = began.elapsed();
        assert!(took < Duration::from_millis(300), "{took:?}");
        let _ = self
            .core
            .kill(&self.binding.session_instance, Duration::from_secs(2));
    }
}

fn record(fx: &Value, host: &Host) -> Value {
    let runs = Path::new(fx["runs"].as_str().unwrap());
    let record = runs.join(&host.binding.session_instance).join(RECORD);
    serde_json::from_slice(&fs::read(record).unwrap()).unwrap()
}
/// The connection and the conversation of a session, to act as another client.
fn shared(fx: &Value, host: &Host) -> (Arc<Link>, String) {
    let record = record(fx, host);
    let text = |key: &str| record[key].as_str().unwrap().to_owned();
    let place = Place::Socket(text("socket").into());
    let link = Link::attach(Path::new(&text("home")), &place).unwrap();
    (link, text("thread"))
}
fn latest(link: &Link, id: &str) -> Value {
    let list = json!({"threadId":id,"limit":1,"sortDirection":"desc","itemsView":"summary"});
    link.call("thread/turns/list", list, SETUP).unwrap()["data"][0].take()
}

/// Needs the isolated daemon and stub model of `tools/rust_codex_test.py`,
/// which describes them in `HUB_CODEX_FIXTURE` and names the case.
#[test]
#[ignore = "run by tools/rust_codex_test.py"]
fn live() {
    let fx: Value = serde_json::from_str(&std::env::var("HUB_CODEX_FIXTURE").unwrap()).unwrap();
    for (key, value) in fx["expected_env"].as_object().unwrap() {
        assert!(
            std::env::var(key).ok().as_deref() == value.as_str(),
            "wrong fixture variable {key}"
        );
    }
    let core = conpty_session::Core::new(
        Box::new(|| true),
        Box::new(|_| {}),
        conpty_session::CoreOptions::default(),
    )
    .unwrap();
    let file = |name: &str| Path::new(fx["profile"]["cwd"].as_str().unwrap()).join(name);
    let spawn = |task: &str| json!({"task":task,"leaf_worker":true,"approval_mode":"ask"});
    let start = |spawn: Value| Host::start(&core, &fx, spawn).unwrap();
    match fx["case"].as_str().unwrap() {
        "approvals" => {
            let mut a = start(spawn("RUN approved.txt"));
            let card = a.answer("approve");
            assert_eq!(card["command"], "echo HUB_OK > approved.txt");
            assert_eq!(a.until("resolved")["resolved"]["approved"], true);
            assert!(a.until("final_response")["final_response"]
                .as_str()
                .unwrap()
                .contains("code 0"));
            assert!(file("approved.txt").is_file());
            // The next turn of the same process is refused and leaves no file.
            // The model learns why.
            a.next("RUN denied.txt");
            let mut card = a.until("request")["request"].clone();
            card["claim"] = json!({"deny_reason":"use a copy"});
            a.adapter.respond(&a.binding, &card, "deny", "").unwrap();
            let end = a.until("resolved")["resolved"].clone();
            assert_eq!(
                (&end["approved"], &end["feedback"]),
                (&json!(false), &json!("delivered"))
            );
            assert_eq!(
                a.until("final_response")["final_response"],
                "ECHO Tool request denied. Reason: use a copy"
            );
            assert!(!file("denied.txt").exists());
            // A command proves that it was approved while it still runs.
            a.next("SLOW slow.txt");
            a.answer("approve");
            let sent = Instant::now();
            assert_eq!(a.until("resolved")["resolved"]["approved"], true);
            assert!(sent.elapsed() < Duration::from_secs(5));
            a.until("final_response");
            assert!(sent.elapsed() > Duration::from_secs(5));
            a.next("PATCH");
            let card = a.answer("approve");
            assert_eq!(card["tool"], "apply_patch");
            assert_eq!(a.until("resolved")["resolved"]["approved"], true);
            a.until("final_response");
            assert!(file("patched.txt").is_file());
            a.next("ASK");
            let card = a.answer("Blue");
            assert_eq!(card["options"], json!(["Red", "Blue", "answer", "deny"]));
            assert!(a.until("final_response")["final_response"]
                .as_str()
                .unwrap()
                .contains("Blue"));
            // A message on the way reaches the parent.
            a.next("TELL");
            let end = a.until("final_response")["final_response"].clone();
            assert!(
                end.as_str().unwrap().starts_with("On port 80.\n\nRESULT "),
                "{end}"
            );
            a.stop();
        }
        "questions" => {
            let mut a = start(spawn("LATER"));
            let card = a.answer("81");
            assert_eq!(card["options"], json!(["80", "81", "answer", "deny"]));
            assert_eq!(a.until("resolved")["resolved"]["approved"], true);
            let end = a.until("final_response")["final_response"].clone();
            let end = end.as_str().unwrap();
            assert!(
                end.starts_with("RESULT ") && end.ends_with("ECHO Answer: 81"),
                "{end}"
            );
            // Skipped: Codex hears nothing, and the next turn neither.
            a.next("LATER");
            a.answer("deny");
            assert_eq!(a.until("resolved")["resolved"]["approved"], false);
            let end = a.until("final_response");
            assert!(end["final_response"]
                .as_str()
                .unwrap()
                .starts_with("RESULT "));
            a.next("HELLO");
            assert_eq!(a.until("final_response")["final_response"], "ECHO HELLO");
            a.stop();
        }
        "subagents" => {
            let mut a = start(spawn("KID kid.txt"));
            let card = a.until("request")["request"].clone();
            assert!(card["details"]["native_agent"].is_string(), "{card}");
            assert_eq!(card["command"], "echo HUB_OK > kid.txt");
            // A gap does not lose it either.
            daemon::cut();
            let end = Instant::now() + Duration::from_secs(10);
            loop {
                let card = a.until("request")["request"].clone();
                if a.adapter.respond(&a.binding, &card, "approve", "").is_ok() {
                    break;
                }
                assert!(Instant::now() < end, "never reconnected");
                std::thread::sleep(Duration::from_millis(50));
            }
            assert_eq!(a.until("resolved")["resolved"]["approved"], true);
            a.until("final_response");
            assert!(file("kid.txt").is_file(), "the result waits for it");
            // The end of the session is the end of its subagents.
            a.next("KID orphan.txt");
            let card = a.until("request")["request"].clone();
            let (link, _) = shared(&fx, &a);
            a.stop();
            let kid = card["details"]["native_agent"].as_str().unwrap();
            assert_eq!(latest(&link, kid)["status"], "interrupted");
            assert!(!file("orphan.txt").exists());
        }
        "sessions" => {
            // Two conversations at once on one daemon, then an interrupt of one.
            let mut a = start(spawn("RUN one.txt"));
            let mut b = start(spawn("RUN two.txt"));
            let (one, two) = (a.until("request"), b.until("request"));
            assert_ne!(one["native_session"], two["native_session"]);
            assert_eq!(one["request"]["command"], "echo HUB_OK > one.txt");
            assert_eq!(two["request"]["command"], "echo HUB_OK > two.txt");
            assert!(b
                .adapter
                .respond(&b.binding, &one["request"], "approve", "")
                .is_err());
            assert!(a
                .adapter
                .extra(&b.binding, &json!({"action":"interrupt"}))
                .is_err());
            a.adapter
                .extra(&a.binding, &json!({"action":"interrupt"}))
                .unwrap();
            assert_eq!(a.until("error")["error"], "interrupted");
            b.answer("approve");
            b.until("final_response");
            assert!(file("two.txt").is_file() && !file("one.txt").exists());
            // A closed window neither stops the daemon nor the other session,
            // and its conversation can be continued, but only by its owner.
            let native = one["native_session"].clone();
            let mut again = json!({"task":"HELLO again","native_session":native,"native_instance":a.binding.session_instance});
            assert_eq!(
                Host::start(&core, &fx, again.clone()).err().unwrap().kind(),
                AlreadyExists
            );
            a.stop();
            b.next("HELLO");
            assert_eq!(b.until("final_response")["final_response"], "ECHO HELLO");
            let mut c = start(again.clone());
            let end = c.until("final_response");
            assert_eq!(end["final_response"], "ECHO HELLO again");
            c.shows("ECHO HELLO again");
            again["native_instance"] = json!(b.binding.session_instance);
            assert_eq!(
                Host::start(&core, &fx, again).err().unwrap().kind(),
                InvalidInput
            );
            // The process is gone, the record still tells how the turn ended.
            let runs = Path::new(fx["runs"].as_str().unwrap());
            let binding = c.binding.clone();
            c.stop();
            let mut later = for_recovery(&fx["profile"]);
            later
                .recover(runs, &binding, &json!({"request":null}))
                .unwrap();
            let end = later.observe(&binding, 0, "").unwrap();
            assert_eq!(end["final_response"], "ECHO HELLO again");
            drop(later);
            // Another client goes on in the conversation. Its turn is not ours
            // to stop, neither when the session ends nor after a restart.
            let (link, id) = shared(&fx, &b);
            let theirs = json!({"threadId":id,"clientUserMessageId":"theirs","input":input("RUN theirs.txt")});
            link.call("turn/start", theirs, SETUP).unwrap();
            let began = Instant::now();
            while latest(&link, &id)["status"] != "inProgress" {
                assert!(began.elapsed() < SETUP);
                std::thread::sleep(Duration::from_millis(50));
            }
            b.stop();
            let mut later = for_recovery(&fx["profile"]);
            let saved = json!({"request":null,"native_session":id});
            later.recover(runs, &b.binding, &saved).unwrap();
            let end = later.observe(&b.binding, 0, "").unwrap();
            assert_eq!(end["final_response"], "ECHO HELLO");
            drop(later);
            let turn = latest(&link, &id);
            assert_eq!(turn["status"], "inProgress");
            let resume = json!({"task":"HELLO","native_session":id,"native_instance":b.binding.session_instance});
            assert_eq!(
                Host::start(&core, &fx, resume).err().unwrap().kind(),
                ResourceBusy
            );
            let stop = json!({"threadId":id,"turnId":turn["id"]});
            link.call("turn/interrupt", stop, SETUP).unwrap();
            // A record of another conversation proves nothing about this one.
            let saved = json!({"request":null,"native_session":"another"});
            let wrong = for_recovery(&fx["profile"]).recover(runs, &b.binding, &saved);
            assert_eq!(wrong.unwrap_err().kind(), InvalidData);
        }
        "options" => {
            let url = fx["mcp"].as_str().unwrap();
            let mut a = start(
                json!({"task":"TOOLS","approval_mode":"ask","mcp_servers":{"extra":{"url":url}},"disabled_mcp_servers":["base"]}),
            );
            let mut b = start(spawn("TOOLS"));
            let tools = |h: &mut Host| {
                h.until("final_response")["final_response"]
                    .as_str()
                    .unwrap()
                    .to_owned()
            };
            assert_eq!(
                (tools(&mut a), tools(&mut b)),
                ("mcp__extra".into(), "mcp__base".into())
            );
            a.next("MCP");
            let card = a.answer("approve");
            assert_eq!(
                (&card["tool"], &card["command"]),
                (&json!("mcp__extra__ping"), &json!("{\"x\":\"1\"}"))
            );
            assert_eq!(a.until("resolved")["resolved"]["approved"], true);
            assert!(a.until("final_response")["final_response"]
                .as_str()
                .unwrap()
                .contains("PONG"));
            // Allowed for the rest of the session: the next call does not ask.
            a.next("MCP");
            a.answer("approve_session");
            a.until("final_response");
            a.next("MCP");
            let end = a.until("final_response");
            assert!(!end.contains_key("request"));
            assert!(end["final_response"].as_str().unwrap().contains("PONG"));
            let moved = json!({"task":"TOOLS","mcp_servers":{"base":{"url":url}}});
            let why = Host::start(&core, &fx, moved).err().unwrap().to_string();
            assert!(why.contains("another address"), "{why}");
            b.next("FAIL");
            assert!(b.until("error")["error"].as_str().unwrap().contains("400"));
            let mut c = start(json!({"task":"RUN bypassed.txt","approval_mode":"bypass"}));
            assert!(!c.until("final_response").contains_key("request"));
            assert!(file("bypassed.txt").is_file());
            let (link, id) = shared(&fx, &a);
            for h in [&mut a, &mut b, &mut c] {
                h.stop();
            }
            // Codex keeps the options of a conversation that another client
            // holds open, so it cannot continue elsewhere.
            let other = file("other");
            fs::create_dir(&other).unwrap();
            let hold = json!({"threadId":id,"excludeTurns":true});
            link.call("thread/resume", hold, SETUP).unwrap();
            let moved = json!({"task":"HELLO","cwd":other,"native_session":id,"native_instance":a.binding.session_instance});
            let why = Host::start(&core, &fx, moved.clone()).err().unwrap();
            assert_eq!(why.kind(), InvalidData, "{why}");
            let _ = link.call("thread/unsubscribe", json!({"threadId":id}), SETUP);
            let mut a = start(moved);
            assert_eq!(a.until("final_response")["final_response"], "ECHO HELLO");
            a.stop();
        }
        "restart" => {
            // The answer to an open request survives a lost connection.
            let mut a = start(spawn("RUN kept.txt"));
            let card = a.until("request")["request"].clone();
            daemon::cut();
            let end = Instant::now() + Duration::from_secs(10);
            while a.adapter.respond(&a.binding, &card, "approve", "").is_err() {
                assert!(Instant::now() < end, "never reconnected");
                a.until("request");
                std::thread::sleep(Duration::from_millis(50));
            }
            assert_eq!(a.until("resolved")["resolved"]["approved"], true);
            a.until("final_response");
            assert!(file("kept.txt").is_file());
            // The Hub ends after an answer, before it heard what came of it.
            a.next("RUN claimed.txt");
            let card = a.answer("approve");
            let (link, id) = shared(&fx, &a);
            let began = Instant::now();
            while latest(&link, &id)["status"] != "completed" {
                assert!(began.elapsed() < SETUP);
                std::thread::sleep(Duration::from_millis(50));
            }
            let (binding, runs) = (a.binding.clone(), Path::new(fx["runs"].as_str().unwrap()));
            a.stop();
            let mut later = for_recovery(&fx["profile"]);
            let saved = json!({"request":card,"native_session":id});
            later.recover(runs, &binding, &saved).unwrap();
            let end = later.observe(&binding, 0, "").unwrap();
            assert_eq!(end["resolved"]["approved"], true);
            let end = later.observe(&binding, 0, "").unwrap();
            assert!(end["final_response"].as_str().unwrap().contains("code 0"));
            drop(later);
            let again = json!({"task":"HELLO","approval_mode":"ask","native_session":id,"native_instance":binding.session_instance});
            let mut a = start(again);
            a.until("final_response");
            // A window that closes while the agent waits must not leave it running.
            a.next("RUN orphan.txt");
            a.until("request");
            let binding = a.binding.clone();
            a.stop();
            let mut later = for_recovery(&fx["profile"]);
            later.recover(runs, &binding, &Value::Null).unwrap();
            assert_eq!(
                later.observe(&binding, 0, "").unwrap()["error"],
                "interrupted"
            );
            assert!(!file("orphan.txt").exists());
        }
        "remote" => {
            if !fx["tls"].is_null() {
                socket::check_tls(&fx["tls"]);
            }
            let mut payload = spawn("RUN remote.txt");
            // Only trusted profile args select the server, even if the caller
            // supplied fields a higher layer normally rejects.
            payload["args"] = json!([REMOTE, "ws://127.0.0.1:1"]);
            payload["env"] = json!({"STUB_TOKEN":"not-the-token"});
            let mut a = start(payload);
            a.answer("approve");
            assert_eq!(a.until("resolved")["resolved"]["approved"], true);
            a.until("final_response");
            assert!(file("remote.txt").is_file());
            a.next("HELLO");
            assert_eq!(a.until("final_response")["final_response"], "ECHO HELLO");
            a.shows("ECHO HELLO");
            a.stop();
            let saved = json!({"native_session":record(&fx, &a)["thread"]});
            let record = record(&fx, &a).to_string();
            let token = fx["profile"]["env"]["STUB_TOKEN"].as_str().unwrap();
            assert!(record.contains("ws://") && !record.contains(token));
            // A server that is gone or silent only costs its own session.
            let runs = Path::new(fx["runs"].as_str().unwrap());
            let mut later = for_recovery(&fx["profile"]);
            later.recover(runs, &a.binding, &saved).unwrap();
            assert_eq!(
                later.observe(&a.binding, 0, "").unwrap()["final_response"],
                "ECHO HELLO"
            );
            let mut revoked = fx["profile"].clone();
            revoked["env"]["STUB_TOKEN"] = json!("revoked");
            let unavailable = |profile: &Value| {
                let why = for_recovery(profile)
                    .recover(runs, &a.binding, &saved)
                    .unwrap_err();
                assert_eq!(why.kind(), NotFound);
                assert!(!format!("{why:?}").contains(token));
            };
            // A different credential cannot reuse the live authenticated wire.
            unavailable(&revoked);
            drop(later);
            unavailable(&revoked);
            revoked["env"]["STUB_TOKEN"] = Value::Null;
            unavailable(&revoked);
            unavailable(&Value::Null);
            let silent = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
            let url = format!("ws://{}", silent.local_addr().unwrap());
            let mut changed = fx["profile"].clone();
            changed["args"][1] = json!(url);
            unavailable(&changed);
            let mut foreign = fx.clone();
            foreign["profile"] = changed;
            let resume = json!({"task":"HELLO", "native_session":saved["native_session"],"native_instance":a.binding.session_instance});
            assert_eq!(
                Host::start(&core, &foreign, resume).err().unwrap().kind(),
                InvalidInput
            );
            silent.set_nonblocking(true).unwrap();
            assert_eq!(silent.accept().unwrap_err().kind(), WouldBlock);
            let left =
                fs::read_to_string(runs.join(&a.binding.session_instance).join(RECORD)).unwrap();
            assert!(left.contains(&a.binding.turn_id) && !left.contains(token));
            fs::create_dir(runs.join("gone")).unwrap();
            let mut binding = Binding::new("codex");
            binding.session_instance = "gone".into();
            let mut profile = json!({"engine":"codex","home":fx["profile"]["home"]});
            for scheme in ["ws", "wss"] {
                let url = format!("{scheme}://{}", silent.local_addr().unwrap());
                profile["args"] = json!([REMOTE, url]);
                let gone = json!({"thread":"T","server":url,"token":false});
                fs::write(runs.join("gone").join(RECORD), gone.to_string()).unwrap();
                let began = Instant::now();
                let why = for_recovery(&profile)
                    .recover(runs, &binding, &Value::Null)
                    .unwrap_err();
                assert_eq!(why.kind(), NotFound);
                assert!((Duration::from_secs(4)..Duration::from_secs(8)).contains(&began.elapsed()));
            }
            // Its turn may go on, which whoever continues has to look into.
            let left = fs::read_to_string(runs.join("gone").join(RECORD)).unwrap();
            assert!(left.contains(&binding.turn_id), "{left}");
            drop(silent);
            let why = for_recovery(&profile)
                .recover(runs, &binding, &Value::Null)
                .unwrap_err();
            assert_eq!(why.kind(), NotFound);
        }
        "crash" => {
            let mut a = start(spawn("HELLO one"));
            assert_eq!(
                a.until("final_response")["final_response"],
                "ECHO HELLO one"
            );
            let first = a.binding.clone();
            a.next("RUN lost.txt");
            a.until("request");
            let mut c = start(spawn("RUN also-lost.txt"));
            c.until("request");
            let home = Path::new(fx["profile"]["env"]["CODEX_HOME"].as_str().unwrap());
            let pid = fs::read(home.join("app-server-daemon/daemon.pid")).unwrap();
            let pid: Value = serde_json::from_slice(&pid).unwrap();
            let kill = std::process::Command::new("taskkill")
                .args(["/F", "/PID", &pid["pid"].to_string()])
                .status();
            assert!(kill.unwrap().success());
            // Nobody took the interrupt, so the record keeps it for later.
            c.stop();
            let id = record(&fx, &c)["thread"].clone();
            assert_eq!(record(&fx, &c)["stop"], c.binding.turn_id.as_str());
            let end = a.until("error");
            assert_eq!(
                (&end["request"], &end["error"]),
                (&Value::Null, &json!("codex_daemon_lost"))
            );
            // The next launch starts a new daemon, the old session joins it.
            let mut b = start(spawn("HELLO two"));
            assert_eq!(
                b.until("final_response")["final_response"],
                "ECHO HELLO two"
            );
            let again = json!({"task":"HELLO on","native_session":id,"native_instance":c.binding.session_instance});
            let mut c = start(again);
            assert_eq!(c.until("final_response")["final_response"], "ECHO HELLO on");
            c.stop();
            assert!(!file("also-lost.txt").exists());
            a.next("HELLO three");
            assert_eq!(
                a.until("final_response")["final_response"],
                "ECHO HELLO three"
            );
            assert!(!file("lost.txt").exists());
            // Message ids survive on disk, so even the first turn is still known.
            a.stop();
            let mut later = for_recovery(&fx["profile"]);
            let runs = Path::new(fx["runs"].as_str().unwrap());
            later
                .recover(runs, &first, &json!({"request":null}))
                .unwrap();
            assert_eq!(
                later.observe(&first, 0, "").unwrap()["final_response"],
                "ECHO HELLO one"
            );
            b.stop();
        }
        case => panic!("unknown case {case}"),
    }
}

// The adapter sees a real WebSocket and normal app-server RPCs. Keep one
// connection across the launches. No terminal or CLI process is started.
#[derive(Default)]
struct Peer {
    active: Value,
    disconnected: bool,
    events: Vec<Value>,
    interrupts: Vec<Value>,
    inputs: Vec<Value>,
}

struct Loopback {
    root: PathBuf,
    profile: Value,
    peer: Arc<std::sync::Mutex<Peer>>,
    link: Arc<Link>,
}

impl Loopback {
    fn new() -> Self {
        let root = std::env::temp_dir().join(crate::contract::id("codex-test-"));
        fs::create_dir(&root).unwrap();
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let url = format!("ws://{}", listener.local_addr().unwrap());
        let profile = json!({"engine":"codex","args":[REMOTE,url],"home":root,"cwd":root,
                             "executable":root.join("not-launched.exe")});
        let peer = Arc::new(std::sync::Mutex::new(Peer::default()));
        let state = peer.clone();
        std::thread::spawn(move || {
            let stream = listener.accept().unwrap().0;
            stream.set_read_timeout(Some(SETUP)).unwrap();
            let mut ws = tungstenite::accept(stream).unwrap();
            while let Ok(tungstenite::Message::Text(body)) = ws.read() {
                let call: Value = serde_json::from_str(&body).unwrap();
                let mut p = call["params"].clone();
                let mut peer = lock(&state);
                let result = match call["method"].as_str().unwrap() {
                    "initialized" => continue,
                    "initialize" | "thread/name/set" | "thread/unsubscribe" => json!({}),
                    "config/read" => json!({"config":{}}),
                    "thread/start" | "thread/resume" => {
                        let status = if peer.active.is_null() {
                            "idle"
                        } else {
                            "active"
                        };
                        p["thread"] = json!({"id":"T","status":{"type":status}});
                        p["sandbox"] = json!({"type":"readOnly"});
                        p
                    }
                    "thread/turns/list" => {
                        peer.disconnected = false;
                        json!({"data":[peer.active]})
                    }
                    "turn/interrupt" => {
                        if peer.disconnected {
                            continue;
                        }
                        if p["threadId"] == "T" && p["turnId"] == peer.active["id"] {
                            peer.active = Value::Null;
                        }
                        peer.interrupts.push(p);
                        json!({})
                    }
                    "turn/start" => {
                        peer.inputs.push(p);
                        json!({"turn":{"id":format!("N{}",peer.inputs.len())}})
                    }
                    "turn/steer" => {
                        peer.inputs.push(p);
                        json!({"turnId":"N1"})
                    }
                    "fixture/drain" => {
                        for event in peer.events.drain(..) {
                            ws.send(tungstenite::Message::text(event.to_string()))
                                .unwrap();
                        }
                        json!({})
                    }
                    method => panic!("unexpected method {method}"),
                };
                let response = json!({"id":call["id"],"result":result});
                if ws
                    .send(tungstenite::Message::text(response.to_string()))
                    .is_err()
                {
                    break;
                }
            }
        });
        let place = remote(&profile).unwrap().0.unwrap();
        let link = Link::attach(&root, &place).unwrap();
        Self {
            root,
            profile,
            peer,
            link,
        }
    }
    fn emit(&self, events: Vec<Value>) {
        lock(&self.peer).events = events;
        self.link.call("fixture/drain", json!({}), SETUP).unwrap();
    }
    fn record(&self, instance: &str) -> Value {
        serde_json::from_slice(&fs::read(self.root.join(instance).join(RECORD)).unwrap()).unwrap()
    }
}
impl Drop for Loopback {
    fn drop(&mut self) {
        fs::remove_dir_all(&self.root).unwrap();
    }
}

#[test]
fn r2_resume_clears_the_last_instance_only_on_the_same_native_turn() {
    let fx = Loopback::new();
    let mut b = Binding::new("codex");
    let first = b.session_instance.clone();
    let resume = json!({"task":"again","native_instance":first,"native_session":"T"});
    let launch = |b: &Binding, spawn: &Value| {
        let mut a = create();
        a.launch(&fx.profile, spawn, &fx.root, b)?;
        Ok::<_, io::Error>(a)
    };
    let mut initial = launch(&b, &json!({"task":"first"})).unwrap();
    initial.observe(&b, 7, "").unwrap();
    fx.emit(vec![
        started("T", "N1", "N1"),
        event("item/started", "N1", user(&b.turn_id, "first")),
        completed("N1", "completed", json!([])),
    ]);
    assert!(initial.observe(&b, 7, "").unwrap()["final_response"].is_string());
    drop(initial);
    b.session_instance = "I2".into();
    b.turn_id = "turn-two".into();
    let mut second = launch(&b, &resume).unwrap();
    second.observe(&b, 7, "").unwrap();
    assert_eq!(
        lock(&fx.peer).inputs[1]["clientUserMessageId"],
        b.turn_id.as_str()
    );
    fx.emit(vec![
        started("T", "N2", "N2"),
        event("item/started", "N2", user(&b.turn_id, "again")),
    ]);
    // The daemon still runs this turn but none of the close RPCs get through.
    lock(&fx.peer).disconnected = true;
    second.close();
    assert_eq!(fx.record(&first)["stop"], b.turn_id.as_str());
    let old = b.clone();
    lock(&fx.peer).active = json!({"id":"N2","status":"inProgress",
        "items":[user(&b.turn_id,"again")["item"]]});
    b.session_instance = "other".into();
    let mut wrong = resume.clone();
    wrong["native_session"] = json!("unrelated");
    assert_eq!(launch(&b, &wrong).err().unwrap().kind(), InvalidInput);
    assert_eq!(fx.record(&first)["stop"], old.turn_id);
    b.session_instance = "I3".into();
    b.turn_id = "turn-three".into();
    let third = launch(&b, &resume).unwrap();
    assert_eq!(
        lock(&fx.peer).interrupts,
        [json!({"threadId":"T","turnId":"N2"})]
    );
    assert!(fx.record(&first)["stop"].is_null());
    drop(third);
    // No trusted profile at restart. Only the current generation can mark T.
    assert_eq!(
        create()
            .recover(&fx.root, &old, &resume)
            .unwrap_err()
            .kind(),
        InvalidData
    );
    assert!(fx.record(&first)["stop"].is_null());
    assert_eq!(
        create().recover(&fx.root, &b, &resume).unwrap_err().kind(),
        NotFound
    );
    assert_eq!(fx.record(&first)["stop"], b.turn_id.as_str());
    lock(&fx.peer).active = json!({"id":"foreign","status":"inProgress",
        "items":[user("another","their input")["item"],user(&b.turn_id,"steer")["item"]]});
    b.session_instance = "I4".into();
    assert_eq!(launch(&b, &resume).err().unwrap().kind(), ResourceBusy);
    assert_eq!(lock(&fx.peer).interrupts.len(), 1);
    assert_eq!(fx.record(&first)["stop"], b.turn_id.as_str());
    lock(&fx.peer).active =
        json!({"id":"N3","status":"inProgress","items":[user(&b.turn_id,"third")["item"]]});
    b.session_instance = "I5".into();
    b.turn_id = "turn-five".into();
    drop(launch(&b, &resume).unwrap());
    assert_eq!(
        lock(&fx.peer).interrupts[1],
        json!({"threadId":"T","turnId":"N3"})
    );
    assert!(fx.record(&first)["stop"].is_null());
}

#[test]
fn r2_later_main_turn_with_the_same_root_is_not_the_abandoned_turn() {
    let mut t = thread();
    let turns = json!([
        {"id":"B","rootTurnId":"A","status":"inProgress","items":[user("theirs","x")["item"]]},
        {"id":"A","status":"completed","items":[user("turn-1","x")["item"]]}
    ]);
    t.reconcile("T", &turns, Instant::now());
    assert!(t.busy() && t.stoppable(true).is_empty());
    t.begin("");
    t.apply(
        &event("item/started", "B", user("", "anonymous")),
        Instant::now(),
    );
    assert!(t.stoppable(true).is_empty());
}

#[test]
fn r2_question_after_done_belongs_to_that_turn_and_resolves_once() {
    use crate::contract::{Request, Session, Status};
    use std::sync::atomic::{AtomicUsize, Ordering::SeqCst};
    let fx = Loopback::new();
    let mut s = Session::new("parent", "codex", "codex", "first");
    let wakes = Arc::<AtomicUsize>::default();
    let signal = wakes.clone();
    let mut adapter = with_wake(Arc::new(move || {
        signal.fetch_add(1, SeqCst);
    }));
    let b = s.binding.clone();
    adapter
        .launch(&fx.profile, &json!({"task":"first"}), &fx.root, &b)
        .unwrap();
    let intro = adapter.observe(&b, 7, "").unwrap();
    s.native_session = Some(intro["native_session"].as_str().unwrap().into());
    fx.emit(vec![
        started("T", "N1", "N1"),
        event("item/started", "N1", user(&b.turn_id, "first")),
        completed(
            "N1",
            "completed",
            json!([{"id":"result","type":"agentMessage","text":"FIRST"}]),
        ),
    ]);
    let result = adapter.observe(&b, 7, "").unwrap();
    assert_eq!(result["final_response"], "FIRST");
    assert_eq!(adapter.poll(), None);
    // Exercise the contract across a persisted image. The service owns
    // the Store transaction and publishing the returned facts.
    s.pid = Some(7);
    s.status = Status::Done;
    s.ended_at_ms = Some(42);
    s.final_response = result["final_response"].as_str().map(String::from);
    let image = fx.root.join("done.json");
    fs::write(&image, serde_json::to_vec(&s).unwrap()).unwrap();
    let mut s: Session = serde_json::from_slice(&fs::read(image).unwrap()).unwrap();
    assert_eq!(s.wait()["state"], "done");
    let q = event(
        "item/completed",
        "N1",
        json!({"item":{"id":"q","type":"agentMessage",
        "phase":"final_answer","text":"Which port?\n- 80","delivery":"async",
        "questions":[{"title":"Which port?","options":["80","81"]}]}}),
    );
    let mut invalid = q.clone();
    invalid["params"]["item"]["questions"][0]["title"] = json!("");
    fx.emit(vec![
        ask(9, "N1"),
        invalid,
        within_kid(q.clone()),
        event(
            "item/completed",
            "N1",
            json!({"item":{"type":"agentMessage","delivery":"async","id":"notice","text":"Here"}}),
        ),
    ]);
    assert!(adapter.observe(&b, 7, "").unwrap().get("request").is_none());
    assert_eq!(wakes.load(SeqCst), 0);
    fx.emit(vec![q.clone(), q.clone()]);
    assert_eq!(wakes.swap(0, SeqCst), 1);
    let facts = adapter.observe(&b, 7, "").unwrap();
    assert_eq!(facts["turn_id"], b.turn_id.as_str());
    assert_eq!(facts["late_question"], true);
    let card = &facts["request"];
    assert_eq!(facts["session_instance"], b.session_instance);
    assert_eq!(card["native_session"], "T");
    assert_eq!(card["root_pid"], 7);
    assert_eq!(card["details"]["async"], true);
    let mut req: Request = serde_json::from_value(card.clone()).unwrap();
    req.narrow();
    s.request = Some(req);
    assert_eq!(s.wait()["state"], "ask");
    assert_eq!(adapter.poll(), None);
    assert!(adapter.respond(&b, card, "approve", "").is_err());
    fx.emit(vec![started("T", "busy", "N1")]);
    assert!(adapter.respond(&b, card, "81", "").is_err());
    fx.emit(vec![completed("busy", "completed", json!([]))]);
    adapter.respond(&b, card, "81", "").unwrap();
    assert_eq!(wakes.swap(0, SeqCst), 1);
    assert!(adapter.respond(&b, card, "80", "").is_err());
    let answered = adapter.observe(&b, 7, "").unwrap();
    assert_eq!(answered["late_question"], true);
    assert_eq!(answered["resolved"]["approved"], true);
    assert_eq!(answered["resolved"]["call_id"], card["call_id"]);
    s.request = None;
    fx.emit(vec![
        q.clone(),
        completed(
            "N2",
            "completed",
            json!([{"id":"2","type":"agentMessage","text":"SECOND"}]),
        ),
    ]);
    let end = adapter.observe(&b, 7, "").unwrap();
    for key in ["request", "resolved", "final_response", "error"] {
        assert!(end.get(key).is_none());
    }
    assert_eq!(s.wait()["state"], "done");
    assert_eq!(s.final_response.as_deref(), Some("FIRST"));
    assert_eq!(s.ended_at_ms, Some(42));
    assert_eq!(wakes.load(SeqCst), 0);
    assert_eq!(adapter.poll(), None);
    {
        let peer = lock(&fx.peer);
        assert_eq!(peer.inputs.len(), 2);
        assert_eq!(peer.inputs[1]["rootTurnId"], "N1");
        assert_eq!(
            peer.inputs[1]["input"],
            input("Question: Which port?\nAnswer: 81")
        );
    }
    // An unanswered second question must expire with the old binding.
    let mut other = q.clone();
    other["params"]["item"]["id"] = json!("q2");
    fx.emit(vec![other]);
    let leftover = adapter.observe(&b, 7, "").unwrap()["request"].take();
    assert_eq!(leftover["call_id"], "q2");
    s.request = Some(serde_json::from_value(leftover.clone()).unwrap());
    s.next_turn(None, "new".into());
    assert!(s.request.is_none());
    adapter.follow_up(&s.binding, "new").unwrap();
    assert!(adapter.respond(&b, &leftover, "81", "").is_err());
    fx.emit(vec![
        started("T", "N3", "N3"),
        event("item/started", "N3", user(&s.binding.turn_id, "new")),
        q.clone(),
    ]);
    assert!(adapter
        .observe(&s.binding, 7, "")
        .unwrap()
        .get("request")
        .is_none());
    assert!(adapter.respond(&s.binding, card, "81", "").is_err());
    fx.emit(vec![completed("N3", "completed", json!([]))]);
    assert!(adapter.observe(&s.binding, 7, "").unwrap()["final_response"].is_string());
    let mut repeated = q.clone();
    repeated["params"]["turnId"] = json!("N3");
    wakes.store(0, SeqCst);
    fx.emit(vec![q, repeated.clone()]);
    assert_eq!(wakes.swap(0, SeqCst), 1);
    let fresh = adapter.observe(&s.binding, 7, "").unwrap()["request"].take();
    assert_eq!(fresh["call_id"], card["call_id"]);
    assert_ne!(fresh["option_digest"], card["option_digest"]);
    assert!(adapter.respond(&s.binding, card, "81", "").is_err());
    adapter.close();
    repeated["params"]["item"]["id"] = json!("after-close");
    fx.emit(vec![repeated]);
    assert_eq!(wakes.load(SeqCst), 0);
    assert!(adapter.respond(&s.binding, &fresh, "81", "").is_err());
    assert_eq!(lock(&fx.peer).inputs.len(), 3);
}

#[test]
fn r2_replaying_a_question_does_not_reopen_an_answer_or_a_failed_turn() {
    let now = Instant::now();
    let question = json!({"type":"agentMessage","id":"q","delivery":"async",
        "questions":[{"title":"Which port?","options":["81"]}]});
    let history =
        json!([{"id":"N","status":"completed","items":[user("turn-1","x")["item"], question]}]);
    let ended = |status: &str, pid| {
        let mut t = thread();
        t.apply(&started("T", "N", "N"), now);
        t.apply(&event("item/started", "N", user("turn-1", "x")), now);
        t.apply(&completed("N", status, json!([])), now);
        t.report(pid, now);
        t
    };
    for mut t in [ended("failed", 7), ended("completed", 0)] {
        t.reconcile("T", &history, now);
        assert!(t.report(7, now).is_empty());
    }
    let mut t = ended("completed", 7);
    t.lost();
    t.reconcile("T", &history, now);
    t.attached = true;
    let card = t.report(7, now)["request"].clone();
    let Ok(Act::Say { client, .. }) = t.answer(&card, "81") else {
        panic!()
    };
    t.answered(&card, Some("81"));
    // An identical echo on an unrelated turn is not proof of delivery.
    t.apply(&event("item/started", "B", user(&client, "81")), now);
    assert!(!t.report(7, now).contains_key("resolved"));
    t.apply(&started("T", "M", "N"), now);
    t.apply(&event("item/started", "M", user(&client, "81")), now);
    assert_eq!(t.report(7, now)["resolved"]["call_id"], "q");
    t.lost();
    t.reconcile("T", &history, now);
    t.attached = true;
    assert!(t.report(7, now).is_empty() && t.answer(&card, "81").is_err());

    let mut t = ended("completed", 7);
    t.reconcile("T", &history, now);
    let old = t.report(7, now)["request"].clone();
    t.fail("codex_daemon_lost");
    assert_eq!(Value::from(t.report(7, now)), json!({"request":null}));
    assert!(t.answer(&old, "81").is_err());
}

#[test]
fn control_socket_matches_across_windows_directory_junction() {
    let root = std::env::temp_dir().join(crate::contract::id("codex-junc-"));
    let real_home = root.join("real-codex");
    let other_home = root.join("other-codex");
    let junction_home = root.join("junction-codex");
    fs::create_dir_all(real_home.join("app-server-control")).unwrap();
    fs::create_dir_all(other_home.join("app-server-control")).unwrap();
    let mk = std::process::Command::new("cmd")
        .args(["/C", "mklink", "/J"])
        .arg(&junction_home)
        .arg(&real_home)
        .output()
        .unwrap();
    assert!(
        mk.status.success(),
        "mklink /J failed: {}",
        String::from_utf8_lossy(&mk.stderr)
    );

    let via_junction = control(&junction_home);
    let via_real = control(&real_home);
    let verbatim_real = PathBuf::from(format!(r"\\?\{}", via_real.display()));
    let other_sock = control(&other_home);
    let wrong_name = real_home
        .join("app-server-control")
        .join("other-control.sock");

    assert!(daemon::same_socket(&via_real, &via_junction));
    assert!(daemon::same_socket(&verbatim_real, &via_junction));
    assert!(daemon::same_socket(&via_junction, &via_real));
    assert!(!daemon::same_socket(&other_sock, &via_junction));
    assert!(!daemon::same_socket(&wrong_name, &via_junction));
    assert!(!daemon::same_socket(
        Path::new("app-server-control/app-server-control.sock"),
        &via_junction
    ));

    let place_junc = Place::Socket(via_junction.clone());
    let saved_real = json!({"home": real_home, "socket": via_real});
    let saved_other = json!({"home": other_home, "socket": other_sock});
    assert!(place_junc.matches(&junction_home, &saved_real));
    assert!(!place_junc.matches(&junction_home, &saved_other));

    let _ = fs::remove_dir(&junction_home);
    let _ = fs::remove_dir_all(&root);
}

#[test]
fn r1_steer_keeps_native_completion_and_evidence() {
    let fx = Loopback::new();
    let b = Binding::new("codex");
    let mut adapter = with_wake(Arc::new(|| {}));
    adapter
        .launch(&fx.profile, &json!({"task":"first"}), &fx.root, &b)
        .unwrap();
    adapter.observe(&b, 7, "").unwrap();
    fx.emit(vec![
        started("T", "N1", "N1"),
        event("item/started", "N1", user(&b.turn_id, "first")),
    ]);
    adapter.observe(&b, 7, "").unwrap();
    assert!(adapter
        .steer(&b, "note", "mid-turn note", "")
        .unwrap()
        .is_empty());
    let sent = lock(&fx.peer).inputs.last().unwrap().clone();
    assert_eq!(sent["expectedTurnId"], "N1");
    assert_eq!(sent["clientUserMessageId"], "note");
    assert_eq!(sent["input"][0]["text"], "mid-turn note");
    let mut echo = user("note", "mid-turn note");
    echo["item"]["id"] = json!("steer");
    let answer = json!({"id":"a","type":"agentMessage","text":"after note"});
    fx.emit(vec![
        event("item/started", "N1", echo),
        event("item/completed", "N1", json!({"item":answer})),
        completed("N1", "completed", json!([answer])),
    ]);
    let result = adapter.observe(&b, 7, "").unwrap();
    crate::engines::assert_steered(&mut *adapter, &result);
}
