//! How a terminal ends: what its last screen may say, and what follows it.
use super::*;

/// The process prints one row and leaves by itself.
fn leave(r: &mut Rig, sid: &str, says: &str) {
    let instance = r.session(sid).binding.session_instance;
    let line = format!("echo {says}\rexit 7\r");
    r.rt.core
        .write(&instance, line.as_bytes(), Duration::from_secs(1))
        .unwrap();
    r.until("the exit", |r| !r.rt.workers.contains_key(&instance));
    assert!(matches!(r.rt.core.retire(&instance), Ok(false)));
}

#[test]
fn the_last_screen_names_an_error_and_proves_nothing_else() {
    rig(config(), |r| {
        let a = r.spawn("a", json!({}));
        r.running(&a);
        leave(
            r,
            &a,
            r#"FACTS {"error":"login_required","trace":{"message":"sign in"}}"#,
        );
        let s = r.session(&a);
        assert_eq!(
            (s.error.as_deref(), s.error_detail.as_deref(), s.exit_code),
            (Some("login_required"), Some("sign in"), Some(7))
        );
        assert_eq!(
            r.kinds(&a),
            ["spawn_accepted", "started", "turn_ended", "exit"]
        );
        // A row that was cut is no reason, and an answer needs a record.
        for says in [
            r#"FACTS {"error":"login_requi"#,
            r#"FACTS {"final_response":"guess","native_session":"x"}"#,
        ] {
            let b = r.spawn(&format!("b{}", says.len()), json!({}));
            r.running(&b);
            leave(r, &b, says);
            let s = r.session(&b);
            assert_eq!(s.error.as_deref(), Some("engine_exited"), "{says}");
            assert_eq!((s.final_response, s.native_session), (None, None));
        }
        // Neither does it confirm an approval that was on its way.
        let c = r.spawn("c", json!({}));
        r.running(&c);
        r.report(&c, json!({"native_session":"n"}));
        r.report(&c, card("c1", "one"));
        let rid = r.session(&c).request.unwrap().request_id;
        let command = Command {
            v: 1,
            command_id: "yes".into(),
            action: "respond_to_subagent".into(),
            target: json!({"session_id":c,"request_id":rid}),
            payload: json!({"decision":"approve"}),
        };
        assert_eq!(
            r.rt.command("parent", command).unwrap()["state"],
            "unconfirmed"
        );
        leave(
            r,
            &c,
            r#"FACTS {"resolved":{"call_id":"c1","approved":true}}"#,
        );
        assert_eq!(r.session(&c).error.as_deref(), Some("engine_exited"));
        assert_eq!(r.receipt("yes")["state"], "unconfirmed");
        assert_eq!(r.times(&c, "approval_resolved"), 0);
        assert_eq!(
            r.say("redo", "resume_subagent", &c, "more"),
            Err(Error(409, "transition_pending"))
        );
        assert_eq!(r.receipt("yes")["state"], "unconfirmed");
    });
}

/// End the terminal, but keep the news of its exit from the runtime.
fn archived(r: &mut Rig, sid: &str, cid: &str) -> (String, (u32, Option<i32>)) {
    let instance = r.session(sid).binding.session_instance;
    r.act(cid, "terminate_subagent", sid).unwrap();
    let end = Instant::now() + Duration::from_secs(20);
    let exit = loop {
        assert!(Instant::now() < end, "timeout: the exit record");
        let mut gone = r.rt.core.drain().into_iter().filter(|rec| !rec.alive);
        if let Some(rec) = gone.next() {
            break (rec.pid, rec.exit_code);
        }
        thread::sleep(Duration::from_millis(5));
    };
    r.until("the archive", |r| r.session(sid).archived);
    assert!(r.rt.workers.contains_key(&instance));
    (instance, exit)
}

#[test]
fn a_resume_waits_until_the_old_terminal_has_left() {
    let mut c = config();
    // It takes no place from others, so a full queue does not refuse it.
    c["concurrency"]["max_queue"] = json!(0);
    rig(c, |r| {
        let a = r.spawn("a", json!({}));
        r.running(&a);
        r.finish(&a, "A");
        let left = |r: &mut Rig, (instance, exit): &(String, (u32, Option<i32>))| {
            let w = r.rt.workers.get_mut(instance).unwrap();
            (w.exit, w.dirty) = (Some(*exit), true);
            r.until("the end", |r| !r.rt.workers.contains_key(instance));
            // Nothing of it stays in the terminal core.
            assert!(matches!(r.rt.core.retire(instance), Ok(false)));
        };
        let old = archived(r, &a, "close");
        assert_eq!(
            r.say("dead", "send_to_subagent", &a, "x"),
            Err(Error(409, "already_archived"))
        );
        // A cancelled one never starts.
        r.say("b", "resume_subagent", &a, "never").unwrap();
        for _ in 0..5 {
            r.rt.pump().unwrap();
        }
        assert_eq!(r.session(&a).status, Status::Queued);
        assert_eq!((r.rt.workers.len(), r.times(&a, "started")), (1, 1));
        r.act("stop", "cancel_queue", &a).unwrap();
        r.say("c", "resume_subagent", &a, "again").unwrap();
        r.rt.pump().unwrap();
        assert_eq!((r.rt.workers.len(), r.times(&a, "started")), (1, 1));
        left(r, &old);
        r.running(&a);
        assert_eq!(r.receipt("b")["state"], "cancelled");
        assert_eq!(r.times(&a, "started"), 2);
        r.finish(&a, "C");
        // The end of the first terminal is not the end of the second.
        let s = r.session(&a);
        assert!(!s.archived && s.binding.session_instance != old.0);
        assert_eq!(s.final_response.as_deref(), Some("C"));
    });
}

#[test]
fn an_early_interrupt_is_kept_until_the_engine_takes_it() {
    rig(config(), |r| {
        let a = r.spawn("a", json!({}));
        r.running(&a);
        // The engine has not submitted the prompt yet.
        let instance = r.session(&a).binding.session_instance;
        r.rt.workers.get_mut(&instance).unwrap().slot.engine = "agy".into();
        let early = r.dir.join("runs").join(instance).join("early");
        fs::write(early.with_file_name("check_panel"), "").unwrap();
        fs::write(&early, "").unwrap();
        let sent = |r: &Rig| r.session(&a).input_count;
        let before = sent(r);
        let out = r.act("stop", "interrupt_subagent", &a).unwrap();
        assert_eq!((out["state"].as_str(), sent(r)), (Some("accepted"), before));
        // On an open card the key would be an answer.
        r.report(&a, card("c1", "one"));
        fs::remove_file(&early).unwrap();
        let rest = |r: &mut Rig| {
            for _ in 0..60 {
                r.rt.pump().unwrap();
                thread::sleep(Duration::from_millis(5));
            }
        };
        rest(r);
        assert_eq!(sent(r), before);
        r.report(&a, json!({"resolved":{"call_id":"c1","approved":false}}));
        r.until("the key", |r| sent(r) > before);
        // It is pressed once, and never in a later turn.
        rest(r);
        assert_eq!(sent(r), before + 1);
        fs::write(&early, "").unwrap();
        r.act("again", "interrupt_subagent", &a).unwrap();
        r.finish(&a, "A");
        fs::remove_file(&early).unwrap();
        r.say("b", "send_to_subagent", &a, "next").unwrap();
        r.running(&a);
        rest(r);
        // The key and the new message.
        assert_eq!(sent(r), before + 2);
    });
}

#[test]
fn an_adapter_that_closes_slowly_holds_up_only_its_own_session() {
    let mut c = config();
    c["concurrency"]["default"] = json!(2);
    rig(c, |r| {
        let (a, b) = (r.spawn("a", json!({})), r.spawn("b", json!({})));
        r.running(&a);
        r.running(&b);
        r.finish(&a, "A");
        let old = r.session(&a).binding.session_instance;
        let hold = r.dir.join("runs").join(&old).join("hold");
        fs::write(&hold, "").unwrap();
        r.act("end", "terminate_subagent", &a).unwrap();
        r.until("the archive", |r| r.session(&a).archived);
        r.report(&b, json!({"trace":{"message":"working"}}));
        r.until("the other one", |r| r.session(&b).notice != Value::Null);
        assert!(hold.exists() && r.rt.workers.contains_key(&old));
        // What the old adapter still holds is not taken from it.
        let again = r.say("again", "resume_subagent", &a, "go on").unwrap();
        assert_eq!(again["state"], "starting");
        for _ in 0..20 {
            r.rt.pump().unwrap();
            thread::sleep(Duration::from_millis(5));
        }
        assert_eq!(r.session(&a).status, Status::Queued);
        assert!(r.rt.workers.contains_key(&old));
        fs::remove_file(&hold).unwrap();
        r.running(&a);
        assert_eq!(r.receipt("again")["state"], "accepted");
        assert!(!r.rt.workers.contains_key(&old));
    });
}

const LOST: &str =
    r#"FACTS {"error":"service_link_lost","trace":{"message":"gone","retryable":true}}"#;
/// What the engine was last started with.
fn started(r: &Rig, sid: &str) -> Value {
    let instance = r.session(sid).binding.session_instance;
    let raw = fs::read(r.dir.join("runs").join(instance).join("spawn.json")).unwrap();
    serde_json::from_slice(&raw).unwrap()
}
fn state(r: &Rig, sid: &str) -> Value {
    r.rt.store.show(&r.session(sid)).unwrap()["state"].clone()
}

#[test]
fn a_lost_link_is_taken_up_again_a_few_times_and_never_from_the_start() {
    rig(config(), |r| {
        let sid = r.spawn("a", json!({}));
        for n in 1..=4 {
            r.running(&sid);
            r.report(&sid, json!({"native_session":"n"}));
            let spawn = started(r, &sid);
            assert_eq!(spawn["task"] == "work", n == 1, "{n}");
            // The policy still judges by what the caller wanted.
            assert_eq!(r.session(&sid).intent.unwrap().text, "work");
            leave(r, &sid, LOST);
            let ends = if n < 4 { "waiting" } else { "failed" };
            assert_eq!(state(r, &sid), ends, "{n}");
        }
        let s = r.session(&sid);
        assert_eq!(s.error.as_deref(), Some("service_link_lost"));
        assert_eq!(r.times(&sid, "started"), 4);
        // The caller may go on, and that counts anew, though not without end.
        r.say("on", "resume_subagent", &sid, "try again").unwrap();
        for n in 1..=4 {
            r.running(&sid);
            assert_eq!(r.session(&sid).intent.unwrap().text, "try again");
            leave(r, &sid, LOST);
            let ends = if n < 4 { "waiting" } else { "failed" };
            assert_eq!(state(r, &sid), ends, "{n}");
        }
        r.say("more", "resume_subagent", &sid, "once more").unwrap();
        r.running(&sid);
        leave(r, &sid, LOST);
        assert_eq!(state(r, &sid), "failed");
    });
}

#[test]
fn a_lost_link_is_left_alone_where_that_could_do_harm() {
    let mut c = config();
    c["concurrency"]["default"] = json!(9);
    rig(c, |r| {
        let lose = |r: &mut Rig, cid: &str| {
            let sid = r.spawn(cid, json!({}));
            r.running(&sid);
            r.report(&sid, json!({"native_session":"n"}));
            leave(r, &sid, LOST);
            sid
        };
        let still = |r: &mut Rig, sid: &str| {
            let end = Instant::now() + Duration::from_millis(400);
            while Instant::now() < end {
                r.rt.pump().unwrap();
                thread::sleep(Duration::from_millis(5));
            }
            assert_eq!(r.times(sid, "started"), 1);
        };
        // The caller ends it meanwhile, or no longer wants it to go on.
        let a = lose(r, "a");
        assert_eq!(
            r.act("early", "collect_and_terminate", &a),
            Err(Error(409, "still_running"))
        );
        r.act("end", "terminate_subagent", &a).unwrap();
        let b = lose(r, "b");
        let stopped = r.act("stop", "interrupt_subagent", &b).unwrap();
        assert_eq!(stopped["state"], "accepted");
        assert_eq!(state(r, &b), "failed");
        still(r, &a);
        still(r, &b);
        // Without a conversation nothing can be taken up.
        let c = r.spawn("c", json!({}));
        r.running(&c);
        leave(r, &c, LOST);
        assert_eq!(state(r, &c), "failed");
        // What became of an approval has to be known first.
        let d = r.spawn("d", json!({}));
        r.running(&d);
        r.report(&d, card("c1", "one"));
        let rid = r.session(&d).request.unwrap().request_id;
        let command = Command {
            v: 1,
            command_id: "yes".into(),
            action: "respond_to_subagent".into(),
            target: json!({"session_id":d,"request_id":rid}),
            payload: json!({"decision":"approve"}),
        };
        r.rt.command("parent", command).unwrap();
        leave(r, &d, LOST);
        still(r, &d);
        assert_eq!(state(r, &d), "unconfirmed");
    });
}

/// The engine lost its service, and its process stays.
fn lose(r: &mut Rig, sid: &str, facts: Value) {
    let old = r.session(sid).binding.session_instance;
    let mut all = json!({"error":"service_link_lost","gone":true,"trace":{"message":"gone"}});
    merge(&mut all, &facts);
    r.report(sid, all);
    r.until("the end of the old process", |r| {
        !r.rt.workers.contains_key(&old)
    });
}

#[test]
fn what_was_never_sent_is_sent_by_the_next_process() {
    rig(config(), |r| {
        let unsent = || json!({"unsent":true});
        let sid = r.spawn("a", json!({}));
        r.running(&sid);
        // No conversation yet. What stands in the composer goes with its process.
        for n in 0..2 {
            let old = r.session(&sid).binding.session_instance;
            lose(r, &sid, json!({"unsent":true,"draft":n == 1}));
            assert_eq!(state(r, &sid), "waiting");
            r.running(&sid);
            let spawn = started(r, &sid);
            assert_eq!(
                (&spawn["task"], &spawn["relaunch_of"]),
                (&json!("work"), &json!(old))
            );
        }
        // The engine has it now, so the next process only is told to go on, even
        // if that itself was not sent.
        r.report(&sid, json!({"native_session":"n"}));
        lose(
            r,
            &sid,
            json!({"trace":{"message":"gone","retryable":true}}),
        );
        r.running(&sid);
        assert_ne!(started(r, &sid)["task"], "work");
        assert_eq!(started(r, &sid)["relaunch_of"], Value::Null);
        lose(r, &sid, unsent());
        assert_eq!(state(r, &sid), "failed");

        r.say("b", "resume_subagent", &sid, "more").unwrap();
        r.running(&sid);
        lose(
            r,
            &sid,
            json!({"trace":{"message":"gone","retryable":true}}),
        );
        r.running(&sid);
        lose(r, &sid, unsent());
        r.running(&sid);
        assert!(started(r, &sid)["task"]
            .as_str()
            .unwrap()
            .contains("断开处"));
        r.finish(&sid, "done");
        r.say("c", "send_to_subagent", &sid, "a third thing")
            .unwrap();
        r.running(&sid);
        lose(r, &sid, unsent());
        r.running(&sid);
        assert_eq!(started(r, &sid)["task"], "a third thing");
        r.finish(&sid, "done");
    });
}

#[test]
fn nothing_is_sent_again_once_the_caller_said_so() {
    let mut c = config();
    c["concurrency"]["default"] = json!(9);
    rig(c, |r| {
        for (cid, action) in [("x", "terminate_subagent"), ("y", "interrupt_subagent")] {
            let sid = r.spawn(cid, json!({}));
            r.running(&sid);
            lose(r, &sid, json!({"unsent":true}));
            r.act(&format!("{cid}-end"), action, &sid).unwrap();
            let end = Instant::now() + Duration::from_millis(400);
            while Instant::now() < end {
                r.rt.pump().unwrap();
                thread::sleep(Duration::from_millis(5));
            }
            assert_eq!(state(r, &sid), "failed");
            assert_eq!(r.times(&sid, "started"), 1);
            let other = r.say(&format!("{cid}-more"), "resume_subagent", &sid, "other");
            assert_eq!(other, Err(Error(409, "not_resumable")));
        }
    });
}

#[test]
fn the_same_words_are_a_new_turn_once_the_engine_has_had_them() {
    rig(config(), |r| {
        let sid = r.spawn("a", json!({}));
        r.running(&sid);
        lose(r, &sid, json!({"unsent":true}));
        r.running(&sid);
        r.report(&sid, json!({"native_session":"n"}));
        r.finish(&sid, "done");
        let old = r.session(&sid).binding.session_instance;
        r.act("end", "collect_and_terminate", &sid).unwrap();
        r.until("the exit", |r| !r.rt.workers.contains_key(&old));
        r.say("b", "resume_subagent", &sid, "work").unwrap();
        r.running(&sid);
        assert_eq!(started(r, &sid)["relaunch_of"], Value::Null);
        assert_eq!(r.session(&sid).relink.tries, 0);
    });
}

#[test]
fn a_process_that_still_works_is_told_to_go_on_itself() {
    rig(config(), |r| {
        let sid = r.spawn("a", json!({}));
        r.running(&sid);
        r.report(&sid, json!({"native_session":"n"}));
        let first = r.session(&sid).binding;
        r.report(
            &sid,
            json!({"error":"service_link_lost","trace":{"message":"gone","retryable":true}}),
        );
        r.until("the next turn", |r| {
            r.session(&sid).binding.turn_id != first.turn_id
        });
        assert_eq!(
            r.session(&sid).binding.session_instance,
            first.session_instance
        );
        assert_eq!(r.times(&sid, "started"), 1);
    });
}

#[test]
fn a_start_under_way_does_not_outlive_its_runtime() {
    within(|dir| {
        for n in 0..5 {
            let mut rt = start(&config(), &dir.join(n.to_string()));
            Rig { rt: &mut rt, dir }.spawn("a", json!({}));
            let core = rt.core.clone();
            drop(rt);
            // Whoever starts a process holds the core until that is done.
            assert_eq!(Arc::strong_count(&core), 1, "{n}");
        }
    });
}

#[test]
fn a_panel_only_reflows_for_a_propagated_resize() {
    use conpty_session::ResizeRequest;
    rig(config(), |r| {
        let sid = r.spawn("a", json!({}));
        r.running(&sid);
        let instance = r.session(&sid).binding.session_instance;
        let w = r.rt.workers.get_mut(&instance).unwrap();
        w.slot.engine = "kimi".into();
        let request = |propagate| ResizeRequest {
            cols: 150,
            rows: 40,
            propagate,
        };
        w.request_size(&[request(false)]);
        assert!(w.size.is_none());
        w.request_size(&[request(true)]);
        assert_eq!(w.size, Some((150, 40)));
        w.due = None;
        w.resize(&r.rt.core);
        assert!(w.due.is_some());
        assert_eq!(w.size, None);
    });
}
