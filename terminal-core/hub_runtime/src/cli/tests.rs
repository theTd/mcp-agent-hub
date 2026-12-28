use super::*;

const BASE: &str = "http://127.0.0.1:8123";

fn action(line: &str) -> ResultJson<Action> {
    let args: Vec<_> = line.split_whitespace().map(str::to_owned).collect();
    parse(&args, Some(BASE)).map(|(_, action)| action)
}

fn wait_plan(args: &[String]) -> ResultJson<wait::Plan> {
    match parse(args, Some(BASE))?.1 {
        Action::Wait(plan) => Ok(plan),
        _ => panic!("expected a wait"),
    }
}

fn words(line: &str) -> Vec<String> {
    line.split_whitespace().map(str::to_owned).collect()
}

#[test]
fn accepts_only_the_configured_listener() {
    assert_eq!(origin(&format!("{BASE}/")).unwrap(), BASE);
    for base in [
        "http://localhost:8123",
        "http://127.0.0.1:0",
        "https://127.0.0.1:8123",
        "http://127.0.0.1:8123@other",
        "http://127.0.0.1:8123/api",
    ] {
        assert!(origin(base).is_err());
    }
    assert!(action("wait wh_1 --hub http://127.0.0.1:8124").is_err());
    for target in [
        "http://127.0.0.1:8124/api/wait/wh_1",
        "http://other/api/wait/wh_1",
        "http://127.0.0.1:8123/api/archive/s",
        "../commands",
        "..",
        "wh_%2f",
        "wh_1?x",
    ] {
        assert!(handle(BASE, target).is_err());
    }
    for target in ["wh_1", "http://127.0.0.1:8123/api/wait/wh_1"] {
        assert_eq!(handle(BASE, target).unwrap(), "wh_1");
    }
}

#[test]
fn builds_a_bound_reply_without_defaulting_optional_fields() {
    let args = "wait wh_1 --respond-session s --request-id r --command-id C2";
    let plan = wait_plan(&words(&format!("{args} --decision approve"))).unwrap();
    assert_eq!(plan.handles, ["wh_1"]);
    assert_eq!(
        plan.reply.unwrap(),
        json!({
            "v": 1, "action": "respond_to_subagent", "command_id": "C2",
            "target": {"session_id": "s", "request_id": "r"},
            "payload": {"decision": "approve"}
        })
    );
    let line = format!("{args} --decision deny --deny-reason 缺少范围 --approval-principle 只读");
    let plan = wait_plan(&words(&line)).unwrap();
    assert_eq!(
        plan.reply.unwrap()["payload"],
        json!({
            "decision": "deny", "deny_reason": "缺少范围", "approval_principle": "只读"
        })
    );
}

#[test]
fn rejects_partial_or_ambiguous_invocations_before_post() {
    for line in [
        "wait", "wait wh_1 --decision approve",
        "wait wh_1 --respond-session s --request-id r --decision approve",
        "wait wh_1 --respond-session s --request-id r --command-id C2 --decision always",
        "wait wh_1 --respond-session s --request-id r --command-id C2 --decision approve --decision deny",
        "archive ../s", "receipt c?x", "command --token value",
        "receipt .", "receipt ..", "receipt ~", "archive .", "wait ~",
        "wait w --respond-session .. --request-id r --command-id c --decision approve",
        "wait w --respond-session s --request-id . --command-id c --decision approve",
    ] {
        assert!(action(line).is_err(), "{line}");
    }
    assert!(matches!(action("command"), Ok(Action::Command)));
    assert!(
        matches!(action("receipt turn:1"), Ok(Action::Receipt(path)) if path == "commands/turn:1")
    );
    assert!(
        matches!(action("receipt -- --help"), Ok(Action::Receipt(path)) if path == "commands/--help")
    );
    assert!(id(&"a".repeat(128)).is_ok());
    assert!(id(&"a".repeat(129)).is_err());
    assert!(matches!(action("archive s"), Ok(Action::Get(path)) if path == "archive/s"));
}

#[test]
fn option_values_are_not_help_or_flags() {
    assert!(wants_help(&["wait".into(), "--help".into()]));
    for value in ["-h", "--help", "--force is unsafe"] {
        let args: Vec<_> =
            "wait wh_1 --respond-session s --request-id r --command-id turn:1 --decision deny"
                .split_whitespace()
                .chain(["--deny-reason", value, "--approval-principle", value])
                .map(str::to_owned)
                .collect();
        assert!(!wants_help(&args));
        let plan = wait_plan(&args).unwrap();
        let cmd = plan.reply.unwrap();
        assert_eq!(cmd["payload"]["deny_reason"], value);
        assert_eq!(cmd["payload"]["approval_principle"], value);
    }
}

#[test]
fn command_outcome_is_independent_of_session_status() {
    assert_eq!(receipt(&json!({"command_id":"C2"}), "C2"), Receipt::Invalid);
    let confirmed = json!({"command_id":"C2","state":"confirmed","delivery":"confirmed"});
    assert_eq!(receipt(&confirmed, "C3"), Receipt::Invalid);
    assert_eq!(receipt(&confirmed, "C2"), Receipt::Accepted);
    for state in [
        "queued",
        "starting",
        "restarting",
        "restarted",
        "replaced",
        "cleared",
        "deleted",
    ] {
        let body = json!({"command_id":"C2","state":state});
        assert_eq!(receipt(&body, "C2"), Receipt::Accepted);
    }
    for reason in ["terminated", "engine_exited"] {
        let closed = json!({"command_id":"C2","state":"closed","archived":true,
                            "status":"failed","error":reason});
        assert_eq!(receipt(&closed, "C2"), Receipt::Accepted);
    }
    for body in [
        json!({"command_id":"C2", "state":"unconfirmed"}),
        json!({"command_id":"C2", "state":"accepted", "delivery":"unconfirmed"}),
        json!({"command_id":"C2", "state":"accepted", "delivery":"failed"}),
        json!({"command_id":"C2", "state":"failed", "error":{"code":"deny_reason_required"}}),
        json!({"command_id":"C2", "accepted":false}),
        json!({"command_id":"C2", "state":"refused", "code":"busy"}),
        json!({"command_id":"C2", "state":"cancelled", "op":"replace"}),
    ] {
        assert_eq!(receipt(&body, "C2"), Receipt::Stopped);
    }
}

#[test]
fn unconfirmed_receipts_survive_nonzero_exit() {
    let body = json!({"v":1,"state":"unconfirmed","command_id":"C2","delivery":"unconfirmed"});
    for result in [Ok(body.clone()), Err(body.clone())] {
        let mut stdout = Vec::new();
        let err = output(result, &mut stdout).unwrap_err();
        assert_eq!(serde_json::from_slice::<Value>(&stdout).unwrap(), body);
        let error = serde_json::from_str::<Value>(&err).unwrap();
        assert_eq!(error["v"], 1);
        assert_eq!(error["code"], "unconfirmed");
        assert_eq!(error["code"], error["error"]);
    }
    assert!(output(Ok(json!({"state":"failed"})), io::sink()).is_ok());
}

#[test]
fn stdin_accepts_one_bounded_unambiguous_object() {
    let valid =
        br#"{"v":1,"command_id":"turn:1","action":"spawn_subagent","payload":{"task":"--help"}}"#;
    let mut input = valid.to_vec();
    input.resize(MAX_COMMAND, b' ');
    assert_eq!(
        read_command(&input[..]).unwrap()["payload"]["task"],
        "--help"
    );
    input.push(b' ');
    assert!(read_command(&input[..]).is_err());
    let escaped =
        br#"{"command_id":"turn:1","payload":{"reason":"\"key\": \\","items":[{"x":1},{"x":2}]}}"#;
    assert!(read_command(&escaped[..]).is_ok());
    for raw in [
        r#"{"command_id":"C1","command_id":"C2","payload":{}}"#,
        r#"{"command_id":"C2","payload":{"decision":"deny","\u0064ecision":"approve"}}"#,
        r#"{"command_id":"C2","payload":[{"a":1,"a":2}]}"#,
        r#"{"command_id":"C2"} {}"#,
        "[]",
        "",
    ] {
        assert_eq!(read_command(raw.as_bytes()).unwrap_err()["code"], "invalid");
    }
}

#[tokio::test]
async fn a_cut_post_is_followed_only_by_a_receipt_lookup() {
    for recovered in [false, true] {
        tokio::time::timeout(Duration::from_secs(5), disconnect_case(recovered))
            .await
            .unwrap();
    }
}

async fn disconnect_case(recovered: bool) {
    use std::io::{BufRead, BufReader};
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let base = format!("http://{}", listener.local_addr().unwrap());
    let hub = Hub::new(base, "synthetic".into()).unwrap();
    let command = json!({"v":1,"action":"respond_to_subagent","command_id":"C2"});
    let post_len = command.to_string().len();
    let confirmed = json!({"v":1,"command_id":"C2","state":"confirmed","delivery":"confirmed"});
    let server = async {
        for (expected, reply) in [
            ("POST /api/commands ", None),
            (
                "GET /api/commands/C2 ",
                recovered.then(|| confirmed.to_string()),
            ),
        ] {
            let (stream, _) = listener.accept().await.unwrap();
            let socket = stream.into_std().unwrap();
            tokio::task::spawn_blocking(move || {
                socket.set_nonblocking(false).unwrap();
                socket
                    .set_read_timeout(Some(Duration::from_secs(2)))
                    .unwrap();
                let mut reader = BufReader::new(socket);
                let mut lines = reader.by_ref().lines().map(Result::unwrap);
                assert!(lines.next().unwrap().starts_with(expected));
                while !lines.next().unwrap().is_empty() {}
                if expected.starts_with("POST") {
                    // Consume the complete POST before losing its response.
                    let mut bytes = vec![0; post_len];
                    reader.read_exact(&mut bytes).unwrap();
                    assert_eq!(
                        serde_json::from_slice::<Value>(&bytes).unwrap()["command_id"],
                        "C2"
                    );
                }
                if let Some(body) = reply {
                    write!(
                        reader.get_mut(),
                        "HTTP/1.1 200 OK\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                        body.len()
                    )
                    .unwrap();
                }
            })
            .await
            .unwrap();
        }
    };
    let (result, ()) = tokio::join!(hub.submit(&command), server);
    let err = result.unwrap_err();
    assert_eq!(err["code"], "unconfirmed");
    assert_eq!(err["command_id"], "C2");
    if recovered {
        assert_eq!(err["receipt"], confirmed);
    } else {
        assert!(err["lookup_error"].is_object());
    }
}

#[test]
fn waits_take_many_handles_and_conditions() {
    let plan = wait_plan(&words(
        "wait wh_1 http://127.0.0.1:8123/api/wait/wh_2 wh_1 --watch-absent a --watch-absent b",
    ))
    .unwrap();
    assert_eq!(plan.handles, ["wh_1", "wh_2"]);
    assert_eq!(plan.blockers.len(), 2);
    let (_, alone) = parse(&words("wait --watch-exists a"), None).unwrap();
    assert!(matches!(alone, Action::Wait(plan) if !plan.needs_hub()));
    for line in ["wait wh_1", "wait --respond-json {}"] {
        assert!(parse(&words(line), None).is_err());
    }
    for bad in ["-1", "NaN", "inf", "x", "1e9"] {
        assert!(action(&format!("wait wh_1 --stall-seconds {bad}")).is_err());
    }
}

#[test]
fn restart_options_are_checked_before_anything_is_sent() {
    let here = std::env::current_exe().unwrap();
    let here = here.to_str().unwrap();
    let run = |rest: &[&str]| {
        let line = [&["restart", "--command-id", "R"], rest].concat();
        let line: Vec<_> = line.into_iter().map(str::to_owned).collect();
        parse(&line, Some(BASE)).map(|_| ())
    };
    let hash = "A".repeat(64);
    for good in [
        &["--no-wait"][..],
        &["--no-auto-upgrade"],
        &["--staged", "--dry-run"],
        &["--no-auto-upgrade", "--dry-run"],
        &["--replace", here, "--sha256", &hash, "--dry-run"],
    ] {
        assert!(run(good).is_ok(), "{good:?}");
    }
    for bad in [
        &["--staged", "--replace", here][..],
        &["--staged", "--no-auto-upgrade"],
        &["--staged", "--sha256", &hash],
        &["--replace", here, "--sha256", "abc"],
        &["--replace", "no-such-program.exe"],
        &["--replace", r"\\host\share\AgentHub.exe"],
        &["--force"],
    ] {
        assert!(run(bad).is_err(), "{bad:?}");
    }
    assert!(action("restart").is_err());
    assert!(action(&format!(
        "restart --staged --command-id {}",
        "a".repeat(121)
    ))
    .is_err());
}

#[test]
fn a_session_approval_is_only_sent_when_it_is_named_alone() {
    let line = "wait wh_1 --respond-session s --request-id r --command-id c";
    let sent = |rest: &str| {
        let plan = wait_plan(&words(&format!("{line} {rest}")))?;
        Ok::<_, Value>(plan.reply.unwrap()["payload"].take())
    };
    for one in ["approve", "approve_session"] {
        let payload = sent(&format!("--decision {one}")).unwrap();
        assert_eq!(payload, json!({ "decision": one }));
    }
    // A reason alone is a refusal, exactly as the contract reads it.
    assert_eq!(
        sent("--deny-reason 缺少范围").unwrap(),
        json!({ "deny_reason": "缺少范围" })
    );
    // Free text beside a refusal is its reason; the same text twice agrees.
    assert_eq!(
        sent("--decision deny --custom-input 范围过大").unwrap(),
        json!({ "decision": "deny", "custom_input": "范围过大" })
    );
    assert_eq!(
        sent("--decision deny --deny-reason 范围过大 --custom-input 范围过大").unwrap(),
        json!({
            "decision": "deny", "deny_reason": "范围过大", "custom_input": "范围过大"
        })
    );
    assert_eq!(
        sent("--deny-reason 范围过大 --custom-input 范围过大").unwrap(),
        json!({ "deny_reason": "范围过大", "custom_input": "范围过大" })
    );
    // An index may name the deny option; only the server knows which one it is.
    assert!(sent("--option-index 3 --custom-input 范围过大").is_ok());
    assert_eq!(
        sent("--custom-input 范围过大").unwrap(),
        json!({ "custom_input": "范围过大" })
    );
    for bad in [
        "--decision approve_session --option-index 3",
        "--decision approve_session --answer yes",
        "--decision approve_session --custom-input yes",
        "--decision approve_session --deny-reason 范围过大",
        "--decision approve_always",
        "--option-index 1 --answer yes",
        "--decision deny --deny-reason 范围过大 --custom-input yes",
        "--deny-reason 范围过大 --custom-input yes",
        "--answer yes --custom-input 范围过大",
        "--answer yes --deny-reason 范围过大",
        "--decision approve --custom-input 范围过大",
    ] {
        assert!(sent(bad).is_err(), "{bad}");
    }
}

#[test]
fn a_restart_that_lost_sessions_is_no_success() {
    let kept = json!({"state":"replaced","result":{"sessions":{"kept":3,"lost":[]}}});
    assert!(restart::failure(&kept).is_none());
    let unknown = json!({"state":"replaced","result":{"sessions":null}});
    assert!(restart::failure(&unknown).is_none());
    for lost in [
        json!({"state":"replaced","result":{"sessions":{"kept":3,"lost":["s9"]}}}),
        json!({"state":"restarted","sessions":[{"session_id":"s1","state":"kept"},
            {"session_id":"s9","state":"lost"}]}),
    ] {
        let failure = restart::failure(&lost).unwrap();
        assert_eq!(failure["code"], "sessions_lost");
        assert_eq!(failure["lost"], json!(["s9"]));
        assert_eq!(failure["receipt"], lost);
    }
    let busy = restart::failure(&json!({"state":"refused","code":"busy","message":"m"})).unwrap();
    assert_eq!(
        (&busy["code"], &busy["message"]),
        (&json!("busy"), &json!("m"))
    );
}

#[test]
fn a_batch_is_one_command_with_checked_entries() {
    let parse = |text: &str| {
        let args = ["wait", "--command-id", "B", "--respond-json", text];
        wait_plan(&args.map(str::to_owned)).map(|plan| plan.reply.unwrap())
    };
    let one = r#"{"session_id":"s","request_id":"r","option_index":2}"#;
    let two = r#"{"session_id":"t","request_id":"q","answer":"是"}"#;
    for (text, count) in [
        (one.to_owned(), 1),
        (format!("[{one},{two}]"), 2),
        (format!("{{\"responses\":[{one},{two}]}}"), 2),
    ] {
        let command = parse(&text).unwrap();
        assert_eq!(command["command_id"], "B");
        assert_eq!(command["action"], "respond_to_subagents");
        let answers = command["payload"]["answers"].as_array().unwrap();
        assert_eq!(answers.len(), count);
        assert_eq!(answers[0], serde_json::from_str::<Value>(one).unwrap());
    }
    for good in [
        one.replace("option_index\":2", "deny_reason\":\"only a reason\""),
        one.replace(
            "option_index\":2",
            "decision\":\"deny\",\"deny_reason\":\"only a reason\",\"custom_input\":\"only a reason\"",
        ),
    ] {
        let command = parse(&good).unwrap();
        assert_eq!(command["payload"]["answers"][0]["deny_reason"], "only a reason");
    }
    for bad in [
        "[]".to_owned(),
        one.replace("\"request_id\":\"r\",", ""),
        one.replace("option_index\":2", "option_index\":0"),
        one.replace("option_index", "optoin_index"),
        one.replace("\"option_index\":2", "\"decision\":\"always\""),
        one.replace(
            "\"option_index\":2",
            "\"deny_reason\":\"only a reason\",\"custom_input\":\"another reason\"",
        ),
        one.replace("}", ",\"option_index\":3}"),
        format!("{{\"responses\":[{one}],\"extra\":1}}"),
    ] {
        assert!(parse(&bad).is_err(), "{bad}");
    }
    assert!(wait_plan(&["wait", "--respond-json", one].map(str::to_owned)).is_err());
}
