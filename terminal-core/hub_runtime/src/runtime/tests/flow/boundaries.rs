use super::*;

#[test]
fn clear_is_rejected_without_a_live_idle_codex_draft() {
    rig(config(), |r| {
        let sid = r.spawn("start", json!({}));
        r.running(&sid);
        let s = r.session(&sid);
        let ask = json!({"expected_revision":s.revision});
        assert_eq!(
            r.call(
                "parent",
                "K",
                "clear_session_draft",
                Some(&sid),
                ask.clone()
            ),
            Err(Error(403, "owner_only"))
        );
        assert_eq!(
            r.call("desktop", "K", "clear_session_draft", Some(&sid), ask),
            Err(STALE)
        );
        assert_eq!(r.session(&sid).input_count, s.input_count);
        assert_eq!(r.times(&sid, "draft_claimed"), 0);
    });
}

#[test]
fn handoff_revokes_a_connected_viewer_and_an_unused_ticket() {
    use std::{
        io::{BufRead, BufReader, Write},
        net::TcpStream,
    };
    const ORIGIN: &str = "http://127.0.0.1";
    rig(config(), |r| {
        let sid = r.spawn("a", json!({}));
        r.running(&sid);
        let open = |ticket: Value, status: &str| {
            assert_eq!(ticket["input"], false);
            let (host, path) = ticket["url"]
                .as_str()
                .unwrap()
                .strip_prefix("ws://")
                .unwrap()
                .split_once('/')
                .unwrap();
            assert!(host.starts_with("127.0.0.1:"));
            let mut peer = TcpStream::connect(host).unwrap();
            peer.set_read_timeout(Some(Duration::from_secs(3))).unwrap();
            write!(peer,"GET /{path} HTTP/1.1\r\nHost: {host}\r\nUpgrade: websocket\r\nOrigin: {ORIGIN}\r\n\
                Connection: Upgrade\r\nSec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\nSec-WebSocket-Version: 13\r\n\r\n").unwrap();
            let mut peer = BufReader::new(peer);
            let mut line = String::new();
            peer.read_line(&mut line).unwrap();
            assert_eq!(line.split_whitespace().nth(1), Some(status));
            peer
        };
        let mut prior = open(r.rt.terminal("parent", &sid, ORIGIN).unwrap(), "101");
        let unused = r.rt.terminal("parent", &sid, ORIGIN).unwrap();
        let rev = r.session(&sid).revision;
        r.call(
            "desktop",
            "give",
            "handoff",
            Some(&sid),
            json!({"expected_revision":rev,"owner":"other"}),
        )
        .unwrap();
        assert_eq!(r.rt.terminal("parent", &sid, ORIGIN), Err(UNKNOWN));
        let ended = io::copy(&mut prior, &mut io::sink());
        if let Err(e) = ended {
            assert!(
                matches!(
                    e.kind(),
                    io::ErrorKind::ConnectionReset | io::ErrorKind::ConnectionAborted
                ),
                "{e}"
            );
        }
        drop(open(unused, "403"));
        drop(open(r.rt.terminal("other", &sid, ORIGIN).unwrap(), "101"));
    });
}

#[test]
fn unowned_card_requires_explicit_takeover_even_for_desktop() {
    rig(config(), |r| {
        let sid = r.spawn("start", json!({}));
        r.running(&sid);
        r.report(&sid, card("ask", "echo demo"));
        let old = r.session(&sid);
        r.call(
            "desktop",
            "release",
            "release_control",
            Some(&sid),
            json!({"expected_revision":old.revision}),
        )
        .unwrap();
        let s = r.rt.store.session("desktop", &sid).unwrap();
        let req = s.request.unwrap();
        assert_ne!(old.request.unwrap().request_id, req.request_id);
        let mut c = judge::command(
            "respond_to_subagent",
            json!({"session_id":sid,"request_id":req.request_id}),
            json!({"decision":"approve"}),
        );
        assert_eq!(
            r.rt.command("desktop", c.clone()),
            Err(Error(409, "needs_takeover"))
        );
        assert_eq!(r.times(&sid, "answer_claimed"), 0);
        assert_eq!(
            r.rt.store.session("desktop", &sid).unwrap().input_count,
            old.input_count
        );
        r.call(
            "desktop",
            "take",
            "handoff",
            Some(&sid),
            json!({"expected_revision":s.revision,"owner":"parent"}),
        )
        .unwrap();
        c.target["request_id"] = json!(r.session(&sid).request.unwrap().request_id);
        r.rt.command("parent", c).unwrap();
        assert_eq!(r.times(&sid, "answer_claimed"), 1);
    });
}

#[test]
fn unowned_card_cannot_use_a_surviving_deny_rule_or_repeat_a_claim() {
    for in_flight in [false, true] {
        rig(config(), |r| {
            let sid = r.spawn("start", json!({}));
            r.running(&sid);
            r.call("parent","rules","configure_approvals",Some(&sid),
                json!({"rules":[{"rule_id":"no","effect":"deny","argv":["echo","two"],"remaining":5}]})).unwrap();
            if in_flight {
                r.report(&sid, card("c1", "echo two"));
                r.until("automatic claim", |r| {
                    r.session(&sid).request.is_some_and(|q| q.claim.is_some())
                });
            }
            let s = r.session(&sid);
            let root = r.dir.join("runs").join(&s.binding.session_instance);
            r.call(
                "desktop",
                "release",
                "release_control",
                Some(&sid),
                json!({"expected_revision":s.revision}),
            )
            .unwrap();
            assert!(matches!(r.rt.store.session("parent", &sid), Err(UNKNOWN)));
            fs::write(root.join("facts.json"), card("c1", "echo two").to_string()).unwrap();
            r.until("repeated card", |_| !root.join("facts.json").exists());
            let current = r.rt.store.session("desktop", &sid).unwrap();
            assert_eq!(current.request.unwrap().claim.is_some(), in_flight);
            assert_eq!(current.input_count, s.input_count);
            assert_eq!(r.times(&sid, "answer_claimed"), usize::from(in_flight));
        });
    }
}

#[test]
fn malformed_members_do_not_suppress_an_answer() {
    rig(config(), |r| {
        let sid = r.spawn("start", json!({}));
        r.running(&sid);
        r.report(&sid, card("ask", "echo demo"));
        let req = r.session(&sid).request.unwrap();
        let mut batch = judge::command(
            "respond_to_subagents",
            Value::Null,
            json!({"answers":[
            {"request_id":"x","decision":"approve"},
            {"session_id":sid,"request_id":req.request_id,"decision":"approve"},42]}),
        );
        batch.command_id = "B".into();
        for _ in 0..2 {
            let commands = crate::api::answers(&batch).unwrap();
            let body = r.rt.respond_batch("parent", &batch, &commands).unwrap();
            let results = body["results"].as_array().unwrap();
            assert_eq!(results.len(), 3);
            assert_eq!(results[0]["error"], "invalid");
            assert_eq!(results[1]["command_id"], "B.1");
            assert_eq!(results[2]["error"], "invalid");
            assert_eq!(body, r.receipt("B"));
            assert_eq!(r.receipt("B.2")["state"], "rejected");
        }
        assert_eq!(r.times(&sid, "answer_claimed"), 1);
    });
}

#[test]
fn rejection_is_a_receipt_even_after_restart() {
    use crate::critic::tests::{decision, provider};
    within(|dir| {
        let cfg = config();
        let mut c = judge::command("spawn_subagent", Value::Null, task(json!({})));
        c.command_id = "blocked".into();
        let mut rt = start(&cfg, dir);
        let (backend, server) = provider("chat_completions", vec![decision("HIGH_RISK")]);
        rt.gate = rt.store.open_gate(Some(backend)).unwrap();
        let Admission::Review(plans, batch) = rt.prepare("parent", c.clone()).unwrap() else {
            panic!()
        };
        let mut collision =
            judge::command("respond_to_subagents", Value::Null, json!({"answers":[42]}));
        collision.command_id = c.command_id.clone();
        let members = crate::api::answers(&collision).unwrap();
        assert_eq!(
            rt.respond_batch("parent", &collision, &members),
            Err(Error(409, "key_reuse"))
        );
        assert!(rt
            .store
            .receipt("parent", "blocked.0", None)
            .unwrap()
            .is_none());
        let checked = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .unwrap()
            .block_on(batch.review());
        let rejected = rt.finish(*plans, checked).unwrap();
        assert_eq!(server.join().unwrap().len(), 1);
        assert_eq!(rejected["error"], "routing_audit_rejected");
        assert!(rejected["rejected_specs"][0]["review_token"].is_string());
        assert_eq!(rejected["rejected_specs"][0]["override_allowed"], true);
        assert_eq!(rejected["next_actions"], crate::critic::NEXT_ACTIONS_SINGLE);
        assert!(rt.store.active().unwrap().is_empty());
        drop(rt);
        let mut rt = start(&cfg, dir);
        let replay = rt.command("parent", c.clone()).unwrap();
        assert_eq!(replay["state"], "rejected");
        assert_eq!(replay["command_id"], "blocked");
        assert_eq!(replay["retryable"], false);
        assert_eq!(replay["code"], "routing_audit_rejected");
        assert_eq!(replay["next_actions"], crate::critic::NEXT_ACTIONS_REPLAY);
        assert_eq!(replay["rejected_specs"][0]["override_allowed"], true);
        assert_eq!(
            replay,
            rt.store
                .receipt("parent", "blocked", None)
                .unwrap()
                .unwrap()
        );
        assert!(replay["rejected_specs"][0].get("review_token").is_none());
        assert!(rt.store.active().unwrap().is_empty());
        c.payload["task"] = json!("different");
        assert_eq!(rt.command("parent", c), Err(Error(409, "key_reuse")));
    });
}

#[test]
fn a_rejection_seals_the_remaining_members_of_an_incomplete_batch() {
    use crate::critic::tests::{decision, provider};
    rig(config(), |r| {
        r.call(
            "desktop",
            "limits",
            "configure",
            None,
            json!({"concurrency":{"max_queue":1}}),
        )
        .unwrap();
        let mut c = judge::command(
            "spawn_subagents",
            Value::Null,
            json!({"tasks":vec![task(json!({}));3]}),
        );
        c.command_id = "partial".into();
        assert_eq!(
            r.rt.command("parent", c.clone()),
            Err(Error(503, "queue_full"))
        );
        let before = r.receipt("partial");
        assert_eq!(before["state"], "incomplete");
        let (backend, server) = provider("chat_completions", vec![decision("HIGH_RISK")]);
        r.rt.gate = r.rt.store.open_gate(Some(backend)).unwrap();
        let Admission::Review(plans, batch) = r.rt.prepare("parent", c.clone()).unwrap() else {
            panic!()
        };
        let checked = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .unwrap()
            .block_on(batch.review());
        let rejected = r.rt.finish(*plans, checked).unwrap();
        assert_eq!(server.join().unwrap().len(), 1);
        assert_eq!(rejected["rejected_specs"][0]["index"], 2);
        assert_eq!(rejected["rejected_specs"][0]["override_allowed"], true);
        assert_eq!(rejected["next_actions"], crate::critic::NEXT_ACTIONS_BATCH);
        let replay = r.rt.command("parent", c).unwrap();
        assert_eq!(replay["state"], "rejected");
        assert_eq!(replay["next_actions"], crate::critic::NEXT_ACTIONS_REPLAY);
        assert!(replay["rejected_specs"][0].get("review_token").is_none());
        assert_eq!(replay["results"], before["results"]);
        assert_eq!(r.rt.store.active().unwrap().len(), 2);
    });
}

#[test]
fn equivalent_defaults_have_one_fingerprint() {
    for (action, explicit) in [
        (
            "spawn_subagent",
            json!({"strict_mcp_config":false,"brief_markdown":""}),
        ),
        ("spawn_subagents", json!({"mode":"all"})),
        (
            "respond_to_subagent",
            json!({"principle_one_off":false,"principle_group_scope":false}),
        ),
    ] {
        let mut c = judge::command(action, Value::Null, json!({}));
        let hash = c.fingerprint();
        c.payload = explicit;
        assert_eq!(c.fingerprint(), hash, "{action}");
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 1)]
async fn invalid_http_approval_goes_to_the_caller_without_an_input() {
    let mut cfg = config();
    cfg["approval"] = json!({"review":{"enabled":true}});
    rig(cfg, |r| {
        // Keep the fixture adapter and its harmless terminal. Only the
        // recorded policy subject uses the real engine's classification.
        let sid = r.spawn("A", json!({"approval_reviewer":true}));
        r.running(&sid);
        let mut s = r.session(&sid);
        s.engine = "omp".into();
        s.spawn["cwd"] = json!(env::temp_dir());
        r.rt.store
            .save(&mut s, "fixture", json!({}), None, None)
            .unwrap();
        let (backend, server) =
            crate::critic::tests::provider("chat_completions", vec![(503, String::new())]);
        r.rt.review_backend = Some(backend);
        r.report(&sid, card("r", "echo one"));
        r.until("manual decision", |r| {
            r.session(&sid).request.is_some_and(|q| !q.held)
        });
        let session = r.session(&sid);
        let req = session.request.unwrap();
        assert!(server.is_finished(), "{}", req.advice);
        assert_eq!(server.join().unwrap().len(), 1);
        assert!(req.claim.is_none());
        assert_eq!(session.input_count, 0);
        assert_eq!(req.advice["action"], "ask");
        assert!(req.advice["replay"]["lane"].is_string(), "{}", req.advice);
        assert!(req.principle_required);
        let mut c = judge::command(
            "respond_to_subagent",
            json!({"session_id":sid,"request_id":req.request_id}),
            json!({"decision":"approve"}),
        );
        assert_eq!(
            r.rt.command("parent", c.clone()),
            Err(Error(403, "principle_required"))
        );
        c.command_id = "console".into();
        assert_eq!(r.rt.command("desktop", c).unwrap()["state"], "unconfirmed");
    });
}

#[test]
fn prefix_is_rejected_during_preflight() {
    rig(config(), |r| {
        let c = judge::command(
            "spawn_subagent",
            Value::Null,
            task(json!({"auto_approve_once_prefixes":["C:/tools/"]})),
        );
        assert_eq!(
            r.rt.command("parent", c),
            Err(Error(400, "setting_unsupported"))
        );
    });
}

#[test]
fn list_filter_requires_exact_id_and_current_owner() {
    rig(config(), |r| {
        let sid = r.spawn("one", json!({}));
        r.spawn("two", json!({}));
        let list = |who: &str, id: &str| {
            let filter = serde_json::from_value(json!({"session_id":id})).unwrap();
            r.rt.store.sessions(who, &filter).unwrap()
        };
        let found = list("parent", &sid);
        assert_eq!(found["total"], 1);
        assert_eq!(found["sessions"][0]["session_id"], sid);
        assert_eq!(list("parent", &sid[..sid.len() - 1])["total"], 0);
        assert_eq!(list("other", &sid)["total"], 0);
        assert_eq!(list("desktop", &sid)["total"], 1);
    });
}

#[test]
fn closing_a_terminal_ends_draft_observation_without_claiming_success() {
    rig(config(), |r| {
        let sid = r.spawn("a", json!({}));
        r.running(&sid);
        r.finish(&sid, "ok");
        let mut s = r.session(&sid);
        let mut c = judge::command("clear_draft", json!({"session_id":sid}), json!({}));
        c.command_id = "draft".into();
        let mut body = reply(&s, &c, "unconfirmed");
        body["checking_draft"] = json!(true);
        s.clear_pending = true;
        r.rt.store
            .save(
                &mut s,
                "draft_claimed",
                json!({}),
                Some(Receipt {
                    actor: "parent",
                    command: &c,
                    body: &body,
                }),
                None,
            )
            .unwrap();
        r.act("close", "terminate_subagent", &sid).unwrap();
        r.until("terminal retired", |r| r.rt.workers.is_empty());
        assert!(!r.session(&sid).clear_pending);
        assert_eq!(r.receipt("draft")["state"], "unconfirmed");
        assert_eq!(r.receipt("draft")["checking_draft"], false);
        r.say("continue", "resume_subagent", &sid, "next").unwrap();
    });
}

#[test]
fn a_reserved_answer_cannot_be_reinterpreted_or_retried_after_takeover() {
    rig(config(), |r| {
        let sid = r.spawn("a", json!({}));
        r.running(&sid);
        r.report(&sid, card("c", "echo one"));
        let mut c = judge::command(
            "respond_to_subagents",
            Value::Null,
            json!({"answers":[{
            "session_id":sid,"request_id":r.session(&sid).request.unwrap().request_id,"decision":"approve"}]}),
        );
        c.command_id = "batch".into();
        let members = crate::api::answers(&c).unwrap();
        let denied = r.rt.respond_batch("other", &c, &members).unwrap();
        assert_eq!(denied["results"][0]["code"], "unknown");
        r.call(
            "desktop",
            "give",
            "handoff",
            Some(&sid),
            json!({"expected_revision":r.session(&sid).revision,"owner":"other"}),
        )
        .unwrap();
        assert_eq!(r.rt.respond_batch("other", &c, &members).unwrap(), denied);
        assert_eq!(r.times(&sid, "answer_claimed"), 0);
        assert_eq!(
            r.rt.store.receipt("other", "batch", None).unwrap().unwrap(),
            denied
        );
    });
}

#[test]
fn answer_reservations_survive_restart_even_between_members() {
    within(|dir| {
        let cfg = config();
        let mut batch = judge::command(
            "respond_to_subagents",
            Value::Null,
            json!({"answers":[42,42]}),
        );
        batch.command_id = "hold".into();
        let members = crate::api::answers(&batch).unwrap();
        {
            let mut rt = start(&cfg, dir);
            rt.batch("parent", &batch, &members, "accepted").unwrap();
        }
        let mut rt = start(&cfg, dir);
        let saved = rt.respond_batch("parent", &batch, &members).unwrap();
        assert_eq!(saved["results"][1]["state"], "not_accepted");
        let mut unrelated = judge::command("spawn_subagent", Value::Null, task(json!({})));
        unrelated.command_id = "hold.1".into();
        assert_eq!(
            rt.command("parent", unrelated),
            Err(Error(409, "key_reuse"))
        );
        assert!(rt.store.active().unwrap().is_empty());
        assert_eq!(
            saved,
            rt.store.receipt("parent", "hold", None).unwrap().unwrap()
        );
        let other = rt.respond_batch("other", &batch, &members).unwrap();
        assert_eq!(other["results"][1]["state"], "rejected");
        drop(rt);
        let mut rt = start(&cfg, dir);
        assert_eq!(rt.respond_batch("other", &batch, &members).unwrap(), other);
    });
}
