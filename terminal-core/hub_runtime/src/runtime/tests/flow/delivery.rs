//! What becomes of a key, a reason or a remark on its way between the Hub and an engine.
use super::*;

fn respond(r: &mut Rig, cid: &str, sid: &str, payload: Value) -> Result<Value> {
    let rid = r.session(sid).request.unwrap().request_id;
    let target = json!({"session_id":sid,"request_id":rid});
    let command = Command {
        v: 1,
        command_id: cid.into(),
        action: "respond_to_subagent".into(),
        target,
        payload,
    };
    r.rt.command("parent", command)
}
fn run(r: &Rig, sid: &str) -> PathBuf {
    r.dir
        .join("runs")
        .join(&r.session(sid).binding.session_instance)
}

#[test]
fn a_key_that_was_not_typed_is_never_typed_later() {
    rig(config(), |r| {
        let sid = r.spawn("a", json!({}));
        r.running(&sid);
        let db = rusqlite::Connection::open(r.dir.join("runtime.db")).unwrap();
        db.execute_batch(
            "CREATE TRIGGER full BEFORE INSERT ON events WHEN NEW.kind='engine_input'
             BEGIN SELECT RAISE(ABORT,'full'); END;",
        )
        .unwrap();
        r.report(&sid, json!({"native_session":"n","input":"rem old\r"}));
        // Before the Hub can write again, the engine shows an approval.
        let path = run(r, &sid);
        fs::write(path.join("facts.json"), card("c1", "echo one").to_string()).unwrap();
        db.execute_batch("DROP TRIGGER full;").unwrap();
        r.until("the card", |r| r.session(&sid).request.is_some());
        assert_eq!(r.session(&sid).input_count, 0);
        assert_eq!(r.times(&sid, "engine_input"), 0);
        // The adapter knows, and it alone may propose the key again.
        let told: Value =
            serde_json::from_slice(&fs::read(path.join("refused.json")).unwrap()).unwrap();
        assert_eq!(told["input"], "rem old\r");
        assert_eq!(r.times(&sid, "engine_input_refused"), 1);
        // What the same look proved is not lost with it.
        assert_eq!(r.session(&sid).native_session.as_deref(), Some("n"));
        respond(r, "1", &sid, json!({"decision":"approve"})).unwrap();
        r.report(&sid, json!({"resolved":{"call_id":"c1","approved":true}}));
        for _ in 0..2 {
            r.report(&sid, json!({"input":"rem old\r"}));
            let instance = r.session(&sid).binding.session_instance;
            assert_eq!(r.rt.workers[&instance].input_count, 2);
        }
        assert_eq!(r.times(&sid, "engine_input"), 1);
    });
}

#[test]
fn a_key_that_the_terminal_refuses_is_given_back() {
    rig(config(), |r| {
        let sid = r.spawn("a", json!({}));
        r.running(&sid);
        let (mut s, path) = (r.session(&sid), run(r, &sid));
        let worker = r.rt.workers.get_mut(&s.binding.session_instance).unwrap();
        let facts = json!({"turn_id":s.binding.turn_id,"input":"rem old\r",
            "session_instance":s.binding.session_instance});
        worker.facts = Some(facts);
        // This host has no such terminal, so it takes no byte.
        let none = Core::new(Box::new(|| true), Box::new(|_| {}), CoreOptions::default()).unwrap();
        let store = &mut r.rt.store;
        assert_eq!(
            observe(store, &mut s, worker, Some(&none)),
            Err(UNAVAILABLE)
        );
        assert_eq!(worker.facts.as_ref().unwrap()["input"], Value::Null);
        let told: Value =
            serde_json::from_slice(&fs::read(path.join("refused.json")).unwrap()).unwrap();
        assert_eq!(told["input"], "rem old\r");
        // A direct response, follow-up or interrupt does not pass through observe.
        assert!(!worker.direct(&none, b"rem denied\r"));
        assert!(worker.direct(&none, b""));
        let direct: Value =
            serde_json::from_slice(&fs::read(path.join("refused.json")).unwrap()).unwrap();
        assert_eq!(
            direct,
            json!({"action":"input_refused","input":"rem denied\r"})
        );
        r.until("the note", |r| r.times(&sid, "engine_input_refused") == 1);
        assert_eq!(r.session(&sid).input_count, 0);
    });
}

#[test]
fn a_reason_reaches_the_engine_once_and_before_anything_else() {
    rig(config(), |r| {
        let sid = r.spawn("a", json!({}));
        r.running(&sid);
        r.report(&sid, card("c1", "echo one"));
        let no = json!({"decision":"deny","deny_reason":"wrong folder"});
        respond(r, "no", &sid, no).unwrap();
        r.say("m", "send_to_subagent", &sid, "next task").unwrap();
        let first = r.session(&sid).binding.turn_id;
        let said = "Tool request denied. Reason: wrong folder";
        let resolved = json!({"call_id":"c1","approved":false,"feedback_text":said});
        r.report(
            &sid,
            json!({"native_session":"n","resolved":resolved,"final_response":"denied"}),
        );
        r.until("the turn of the reason", |r| {
            let s = r.session(&sid);
            s.binding.turn_id != first && s.status == Status::Running
        });
        let v = r.receipt("no");
        assert_eq!(
            (&v["state"], &v["feedback"]),
            (&json!("confirmed"), &json!("unconfirmed"))
        );
        // Whoever waits is not told of an end between the two.
        assert_eq!(r.receipt("m")["state"], "queued");
        assert_eq!(
            r.rt.store.show(&r.session(&sid)).unwrap()["state"],
            "waiting"
        );
        let second = r.session(&sid).binding.turn_id;
        r.report(&sid, json!({"final_response":"understood"}));
        r.until("the message", |r| r.receipt("m")["state"] == "accepted");
        assert_eq!(r.receipt("no")["feedback"], "delivered");
        assert_ne!(r.session(&sid).binding.turn_id, second);
        r.finish(&sid, "done");
        assert_eq!(r.times(&sid, "feedback_started"), 1);
        assert_eq!(r.receipt("no")["state"], "confirmed");
    });
}

#[test]
fn a_reason_that_cannot_be_told_says_so_and_is_not_repeated() {
    rig(config(), |r| {
        let sid = r.spawn("a", json!({}));
        r.running(&sid);
        // An engine that tells its model by itself reports how that went.
        r.report(&sid, card("c1", "echo one"));
        let no = |why: &str| json!({"decision":"deny","deny_reason":why});
        respond(r, "1", &sid, no("wrong folder")).unwrap();
        let resolved = json!({"call_id":"c1","approved":false,"feedback":"failed"});
        r.report(&sid, json!({"resolved":resolved}));
        let v = r.receipt("1");
        assert_eq!(
            (&v["state"], &v["feedback"]),
            (&json!("confirmed"), &json!("failed"))
        );
        // An error ends the turn, and with it the chance to tell.
        r.report(&sid, card("c2", "echo two"));
        respond(r, "2", &sid, no("not this one")).unwrap();
        let resolved = json!({"call_id":"c2","approved":false,"feedback_text":"why not"});
        r.report(&sid, json!({"resolved":resolved,"error":"api_error"}));
        for _ in 0..5 {
            r.rt.pump().unwrap();
        }
        let v = r.receipt("2");
        assert_eq!(
            (&v["state"], &v["feedback"]),
            (&json!("confirmed"), &json!("failed"))
        );
        assert_eq!(r.times(&sid, "feedback_started"), 0);
        assert_eq!(r.session(&sid).error.as_deref(), Some("api_error"));
        // An approval has no reason to tell, whatever its record says.
        r.say("again", "send_to_subagent", &sid, "go on").unwrap();
        r.running(&sid);
        r.report(&sid, card("c3", "echo three"));
        respond(r, "3", &sid, json!({"decision":"approve"})).unwrap();
        let resolved = json!({"call_id":"c3","approved":true,"feedback_text":"why not"});
        r.report(
            &sid,
            json!({"native_session":"n","resolved":resolved,"final_response":"ok"}),
        );
        for _ in 0..5 {
            r.rt.pump().unwrap();
        }
        assert!(r.receipt("3")["feedback"].is_null());
        assert_eq!(r.session(&sid).status, Status::Done);
    });
}

#[test]
fn a_remark_of_the_engine_is_shown_once_and_ends_nothing() {
    rig(config(), |r| {
        let sid = r.spawn("a", json!({}));
        r.running(&sid);
        let remark = json!({"source":"screen","message":"degraded"});
        for _ in 0..3 {
            r.report(&sid, json!({"trace":remark}));
        }
        let s = r.session(&sid);
        let view = r.rt.store.show(&s).unwrap();
        assert_eq!(
            (s.status, &view["state"]),
            (Status::Running, &json!("waiting"))
        );
        assert_eq!(view["notice"], remark);
        assert_eq!(r.times(&sid, "engine_notice"), 1);
        r.report(&sid, json!({"trace":{"message":"x".repeat(100_000)}}));
        assert!(r.session(&sid).view().to_string().len() < 8000);
        r.finish(&sid, "ok");
    });
}

#[test]
fn one_unreadable_record_does_not_keep_the_hub_from_starting() {
    within(|dir| {
        let mut c = config();
        c["concurrency"]["default"] = json!(2);
        let (a, b) = {
            let mut rt = start(&c, dir);
            let mut r = Rig { rt: &mut rt, dir };
            let (a, b) = (r.spawn("a", json!({})), r.spawn("b", json!({})));
            r.running(&a);
            r.running(&b);
            fs::write(run(&r, &a).join("locked"), "").unwrap();
            let facts = json!({"native_session":"n","final_response":"kept"});
            fs::write(run(&r, &b).join("facts.json"), facts.to_string()).unwrap();
            (a, b)
        };
        let mut rt = start(&c, dir);
        let r = Rig { rt: &mut rt, dir };
        let s = r.session(&a);
        assert_eq!(
            (s.error.as_deref(), s.error_detail.as_deref()),
            (Some("interrupted"), Some("engine_record_unavailable"))
        );
        assert_eq!(r.session(&b).final_response.as_deref(), Some("kept"));
    });
}

#[test]
fn batched_feedback_and_over_sixteen_claims_settle_cleanly() {
    rig(config(), |r| {
        let sid = r.spawn("a", json!({}));
        r.running(&sid);
        let mut batch = Vec::new();
        for i in 1..=257 {
            let call = format!("c{i}");
            let cid = format!("deny-{i}");
            r.report(&sid, card(&call, &format!("echo {i}")));
            let no = json!({"decision":"deny","deny_reason":format!("reason {i}")});
            respond(r, &cid, &sid, no).unwrap();
            r.report(
                &sid,
                json!({"resolved":{"call_id":call,"approved":false,"feedback":"unconfirmed"}}),
            );
            assert_eq!(r.receipt(&cid)["delivery"], "confirmed");
            assert_eq!(r.receipt(&cid)["feedback"], "unconfirmed");
            batch.push(json!({
                "actor": "parent",
                "command_id": cid,
                "call_id": call,
                "state": "delivered"
            }));
        }
        // Single batched feedback array settles all 257 receipts cleanly with positive delivery.
        r.report(&sid, json!({"feedback": batch}));
        for i in 1..=257 {
            let cid = format!("deny-{i}");
            assert_eq!(
                r.receipt(&cid)["feedback"],
                "delivered",
                "claim {cid} stayed unconfirmed"
            );
        }
        assert_eq!(r.times(&sid, "feedback_observed"), 257);
        r.finish(&sid, "done");
    });
}
