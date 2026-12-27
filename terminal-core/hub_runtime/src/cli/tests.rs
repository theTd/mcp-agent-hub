use super::*;

const BASE: &str = "http://127.0.0.1:8123";

fn action(line: &str) -> ResultJson<Action> {
    let args: Vec<_> = line.split_whitespace().map(str::to_owned).collect();
    parse(&args, Some(BASE)).map(|(_, action)| action)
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
    let Action::Wait(Some(key), Some(cmd)) = action(&format!("{args} --decision approve")).unwrap()
    else {
        panic!()
    };
    assert_eq!(key, "wh_1");
    assert_eq!(
        cmd,
        json!({
            "v": 1, "action": "respond_to_subagent", "command_id": "C2",
            "target": {"session_id": "s", "request_id": "r"},
            "payload": {"decision": "approve"}
        })
    );
    let Action::Wait(_, Some(deny)) = action(&format!(
        "{args} --decision deny --deny-reason 缺少范围 --approval-principle 只读"
    ))
    .unwrap() else {
        panic!()
    };
    assert_eq!(
        deny["payload"],
        json!({
            "decision": "deny", "deny_reason": "缺少范围", "approval_principle": "只读"
        })
    );
}

#[test]
fn rejects_partial_or_ambiguous_invocations_before_post() {
    for line in [
        "wait", "wait wh_1 wh_2", "wait wh_1 --decision approve",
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
    assert!(matches!(action("receipt turn:1"), Ok(Action::Get(path)) if path == "commands/turn:1"));
    assert!(
        matches!(action("receipt -- --help"), Ok(Action::Get(path)) if path == "commands/--help")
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
        let (_, Action::Wait(_, Some(cmd))) = parse(&args, Some(BASE)).unwrap() else {
            panic!()
        };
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
