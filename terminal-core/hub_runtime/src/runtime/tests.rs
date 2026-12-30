use super::*;
use std::{env, io::Write, process};
pub mod flow;

#[test]
fn documented_commands_parse() {
    let guide = include_str!("../../../../docs/rust-runtime.md");
    let mut count = 0;
    for line in guide
        .lines()
        .filter(|l| l.starts_with('{') && l.contains(r#""action""#))
    {
        let cmd: Command = serde_json::from_str(line).unwrap();
        cmd.validate().unwrap();
        count += 1;
    }
    assert!(count >= 9);
}

fn pending() -> Session {
    let mut s = Session::new("parent", "omp", "omp", "task");
    s.status = Status::Running;
    s.pid = Some(37);
    s.request = Some(Request {
        request_id: "R1".into(),
        session_id: s.binding.session_id.clone(),
        call_id: "C".into(),
        command: "echo HUB_OK".into(),
        tool: "bash".into(),
        native_session: "N".into(),
        native_pid: 37,
        root_pid: 37,
        option_digest: "D".into(),
        incomplete_command: false,
        principle_required: false,
        question: false,
        options: vec!["approve".into(), "deny".into()],
        details: Value::Null,
        at_ms: 0,
        held: false,
        advice: Value::Null,
        claim: None,
    });
    s
}
fn command(s: &Session) -> Command {
    Command {
        v: 1,
        command_id: "answer".into(),
        action: "respond_to_subagent".into(),
        target: json!({"session_id":s.binding.session_id,"request_id":"R1"}),
        payload: json!({"decision":"approve"}),
    }
}
/// What the engine's own record says about the card.
fn seen(approved: bool) -> Value {
    json!({"call_id":"C","approved":approved})
}
fn answer(c: &Command) -> Answer {
    serde_json::from_value(c.payload.clone()).unwrap()
}
fn memory() -> (Store, Signals) {
    let signals = Signals::default();
    (
        Store::open(Path::new(":memory:"), "desktop", signals.clone()).unwrap(),
        signals,
    )
}

#[test]
fn late_turn_and_terminal_cannot_settle_current_work() {
    let (mut store, _) = memory();
    let mut current = Session::new("parent", "omp", "omp", "current");
    let binding = current.binding.clone();
    store
        .save(&mut current, "started", json!({}), None, None)
        .unwrap();
    for old in [
        Binding {
            turn_id: id("old"),
            ..binding.clone()
        },
        Binding {
            session_instance: id("prior"),
            ..binding.clone()
        },
    ] {
        assert_eq!(
            settle(&mut store, &mut current, &old, Ok("late".into())),
            Err(STALE)
        );
        // A delayed writer may hold a matching old image. The database also
        // fences it even when its revision happens to match the current one.
        let mut stale = Session {
            binding: old.clone(),
            ..current.clone()
        };
        assert_eq!(
            settle(&mut store, &mut stale, &old, Ok("late".into())),
            Err(STALE)
        );
        assert_eq!(
            store.wait("parent", &current.wait_handle).unwrap()["state"],
            "waiting"
        );
    }
    settle(&mut store, &mut current, &binding, Ok("current".into())).unwrap();
    assert_eq!(
        settle(
            &mut store,
            &mut current,
            &binding,
            Err(("late".into(), None))
        ),
        Err(STALE)
    );
    assert_eq!(
        store.wait("parent", &current.wait_handle).unwrap()["final_response"],
        "current"
    );
}

#[test]
fn uncommitted_state_never_wakes_or_enqueues() {
    let (mut store, signals) = memory();
    let mut s = pending();
    let c = command(&s);
    store
        .save(
            &mut s,
            "started",
            json!({}),
            Some(Receipt {
                actor: "parent",
                command: &c,
                body: &json!({"state":"existing"}),
            }),
            None,
        )
        .unwrap();
    let mut rx = signals.listen(&s.wait_handle).unwrap();
    assert_eq!(*rx.borrow_and_update(), 1);
    // Fail the receipt insert after UPDATE sessions, before the event insert.
    let result = handoff(
        &mut store,
        &mut s,
        "parent",
        &c,
        answer(&c),
        Caller::Agent,
        |_| panic!("uncommitted write"),
    );
    assert_eq!(result, Err(UNAVAILABLE));
    assert!(!rx.has_changed().unwrap());
    assert_eq!(
        store.wait("parent", &s.wait_handle).unwrap()["state"],
        "ask"
    );
    assert!(store.receipt("other", "answer", None).unwrap().is_none());
    assert_eq!(store.wait("other", &s.wait_handle), Err(UNKNOWN));
}

#[test]
fn no_input_proof_releases_the_card_and_conflicting_evidence_fails() {
    let (mut store, _) = memory();
    let mut s = pending();
    let mut c = command(&s);
    store
        .save(&mut s, "started", json!({}), None, None)
        .unwrap();
    let failed = handoff(
        &mut store,
        &mut s,
        "parent",
        &c,
        answer(&c),
        Caller::Agent,
        |_| Delivery::Refused(None),
    )
    .unwrap();
    assert_eq!(failed["delivery"], "failed");
    assert!(failed["error_detail"].is_null());
    let events = store
        .events("parent", &s.binding.session_id, 0, 100)
        .unwrap();
    let refused: Vec<_> = events
        .iter()
        .filter(|event| event["kind"] == "input_refused")
        .collect();
    assert_eq!(refused.len(), 1);
    assert_eq!(refused[0]["payload"], json!({"request_id":"R1"}));
    assert_eq!(
        store.wait("parent", &s.wait_handle).unwrap()["state"],
        "ask"
    );
    c.command_id = "retry".into();
    let mut attempts = 0;
    handoff(
        &mut store,
        &mut s,
        "parent",
        &c,
        answer(&c),
        Caller::Agent,
        |req| {
            assert_eq!(req.claim.as_ref().unwrap().command_id, "retry");
            attempts += 1;
            Delivery::Taken
        },
    )
    .unwrap();
    assert_eq!(
        handoff(
            &mut store,
            &mut s,
            "parent",
            &c,
            answer(&c),
            Caller::Agent,
            |_| {
                attempts += 1;
                Delivery::Taken
            }
        ),
        Err(Error(409, "already_resolved"))
    );
    assert_eq!(attempts, 1);
    let b = s.binding.clone();
    resolve(&mut store, &mut s, &b, &seen(false)).unwrap();
    assert_eq!(
        store.receipt("parent", "retry", Some(&c)).unwrap().unwrap()["state"],
        "failed"
    );
}

#[test]
fn approval_policy_is_checked_before_claiming() {
    let mut req = pending().request.unwrap();
    let mut a: Answer = serde_json::from_value(json!({"decision":"deny"})).unwrap();
    for bad in [
        "",
        "  ",
        "a!",
        "拒绝。",
        "不 允许",
        " NO! ",
        "DENIED",
        "cancel",
    ] {
        a.deny_reason = Some(bad.into());
        assert_eq!(
            a.validate(&req, Caller::Agent),
            Err(Error(403, "deny_reason_required"))
        );
    }
    req.principle_required = true;
    assert_eq!(
        a.validate(&req, Caller::Agent),
        Err(Error(403, "principle_required"))
    );
    a.deny_reason = Some("先别推".into());
    a.approval_principle = Some("Read only".into());
    assert_eq!(a.validate(&req, Caller::Agent), Ok(()));
    a.decision = "approve".into();
    assert_eq!(a.validate(&req, Caller::Agent), Err(INVALID));
    a.deny_reason = None;
    assert_eq!(a.validate(&req, Caller::Agent), Ok(()));
    req.incomplete_command = true;
    assert_eq!(
        a.validate(&req, Caller::Agent),
        Err(Error(403, "incomplete_command_cannot_approve"))
    );
    a.decision = "deny".into();
    a.deny_reason = Some("缺少正文".into());
    assert_eq!(a.validate(&req, Caller::Agent), Ok(()));
}

#[test]
fn an_answer_names_one_offered_option() {
    let mut req = pending().request.unwrap();
    req.options = ["Alpha", "answer", "deny"].map(String::from).to_vec();
    let choose = |v: Value| {
        let a: Answer = serde_json::from_value(v).map_err(|_| INVALID)?;
        a.choose(&req).map(|a| (a.decision, a.text, a.deny_reason))
    };
    let yes = |decision: &str, text: Option<&str>, reason: Option<&str>| {
        Ok((
            decision.into(),
            text.map(String::from),
            reason.map(String::from),
        ))
    };
    for (given, expected) in [
        (json!({"option_index":1}), yes("Alpha", None, None)),
        (
            json!({"option_index":3,"deny_reason":"no need"}),
            yes("deny", None, Some("no need")),
        ),
        (json!({"answer":"Alpha"}), yes("Alpha", None, None)),
        (
            json!({"answer":"other"}),
            yes("answer", Some("other"), None),
        ),
        (
            json!({"custom_input":"other"}),
            yes("answer", Some("other"), None),
        ),
        (
            json!({"decision":"deny","custom_input":"no need"}),
            yes("deny", None, Some("no need")),
        ),
        (json!({"option_index":0}), Err(INVALID)),
        (json!({"option_index":4}), Err(INVALID)),
        (json!({"decision":"Alpha","option_index":3}), Err(INVALID)),
        (json!({"answer":"Alpha","custom_input":"x"}), Err(INVALID)),
        (json!({}), Err(INVALID)),
        (json!({"decision":"deny","actor":"desktop"}), Err(INVALID)),
    ] {
        assert_eq!(choose(given.clone()), expected, "{given}");
    }
}

fn open(dir: &Path) -> Store {
    Store::open(&dir.join("runtime.db"), "desktop", Signals::default()).unwrap()
}
fn scratch() -> PathBuf {
    env::temp_dir().join("hub-service-test")
}

const SESSION: &str = r#"{"type":"session","id":"N"}
{"type":"message","message":{"role":"assistant","content":[{"type":"toolCall","name":"bash","id":"C","arguments":{"command":"echo HUB_OK"}}]}}
"#;
const ASK: &str = r#"{"event":"extension_loaded","pid":37}
{"event":"tool_approval_requested","pid":37,"omp_session_id":"N","call_id":"C","tool_name":"bash","approval_mode":"write"}
"#;
const RESOLUTION: &str = r#"{"event":"tool_approval_resolved","pid":37,"omp_session_id":"N","call_id":"C","tool_name":"bash","approved":true}
"#;
const DONE: &str = r#"{"type":"message","message":{"role":"toolResult","toolName":"bash","toolCallId":"C"}}
{"type":"message","message":{"role":"assistant","content":[{"type":"text","text":"HUB_OK"}],"stopReason":"stop"}}
"#;

/// `SESSION` as recovery needs it: OMP's adapter noted what it typed, and the
/// conversation holds that very message.
fn prompted(run: &Path, s: &Session) -> String {
    let turn =
        json!({"turn_id":s.binding.turn_id,"native":0,"events":0,"expected":digest(&s.task)});
    fs::write(run.join("turn.json"), turn.to_string()).unwrap();
    let user = json!({"type":"message","message":{"role":"user","content":s.task}});
    SESSION.replacen('\n', &format!("\n{user}\n"), 1)
}

// In the child, skip *all* destructors (SQLite WAL checkpoint included).
fn interrupted(dir: &Path, point: &str) {
    assert_eq!(dir, env::temp_dir());
    assert_eq!(
        dir.parent()
            .and_then(Path::file_name)
            .and_then(|n| n.to_str()),
        Some("hub-service-test")
    );
    assert!(dir
        .file_name()
        .unwrap()
        .to_string_lossy()
        .starts_with("crash-"));
    let mut store = open(dir);
    let mut s = pending();
    // On Windows the logger is an OMP child, not the launcher's PID.
    s.pid = Some(30);
    s.request.as_mut().unwrap().root_pid = 30;
    let c = command(&s);
    let run = dir.join(&s.binding.session_instance);
    fs::create_dir(&run).unwrap();
    fs::create_dir(run.join("sessions")).unwrap();
    let transcript = run.join("sessions/omp.jsonl");
    let events = run.join("approval.jsonl");
    let session = prompted(&run, &s);
    fs::write(&transcript, &session).unwrap();
    fs::write(&events, ASK).unwrap();
    store
        .save(&mut s, "approval_requested", json!({}), None, None)
        .unwrap();
    handoff(
        &mut store,
        &mut s,
        "parent",
        &c,
        answer(&c),
        Caller::Agent,
        |_| {
            if point == "before" {
                process::exit(71)
            }
            let mut terminal = fs::File::create_new(dir.join("terminal")).unwrap();
            terminal.write_all(b"\x11").unwrap();
            terminal.sync_all().unwrap();
            if point == "after" {
                process::exit(72)
            }
            let records = format!("{ASK}{RESOLUTION}");
            fs::write(
                events,
                if point == "wrong_pid" {
                    records.replace("37", "38")
                } else {
                    records
                },
            )
            .unwrap();
            fs::write(transcript, format!("{session}{DONE}")).unwrap();
            if point == "confirmed" {
                return Delivery::Taken;
            }
            process::exit(73)
        },
    )
    .unwrap();
    // The runtime pins the proven logger before it reads anything else.
    store.pin(&s, "logger_pid", &json!(37)).unwrap();
    s.logger_pid = Some(37);
    let binding = s.binding.clone();
    resolve(&mut store, &mut s, &binding, &seen(true)).unwrap();
    process::exit(74)
}

#[test]
fn crash_at_handoff() {
    const VAR: &str = "HUB_TEST_INTERRUPTION";
    if let Ok(point) = env::var(VAR) {
        interrupted(&env::current_dir().unwrap(), &point);
        return;
    }
    for (point, code) in [
        ("before", 71),
        ("after", 72),
        ("wrong_pid", 73),
        ("resolved", 73),
        ("confirmed", 74),
    ] {
        fs::create_dir_all(scratch()).unwrap();
        let dir = scratch().join(id("crash-"));
        fs::create_dir(&dir).unwrap();
        let status = process::Command::new(env::current_exe().unwrap())
            .args(["--exact", "runtime::tests::crash_at_handoff"])
            .current_dir(&dir)
            .env_clear()
            .env("SystemRoot", env::var_os("SystemRoot").unwrap())
            .env("TEMP", &dir)
            .env("TMP", &dir)
            .env(VAR, point)
            .status()
            .unwrap();
        assert_eq!(status.code(), Some(code));
        let mut store = open(&dir);
        let old = store.active().unwrap().pop().unwrap();
        let c = command(&old);
        assert_eq!(
            store
                .receipt("parent", "answer", Some(&c))
                .unwrap()
                .unwrap()["state"],
            if point == "confirmed" {
                "confirmed"
            } else {
                "unconfirmed"
            }
        );
        recover(&mut store, &dir, |_| Value::Null, &mut Vec::new()).unwrap();
        recover(&mut store, &dir, |_| Value::Null, &mut Vec::new()).unwrap();
        assert!(store.active().unwrap().is_empty());
        let receipt = store
            .receipt("parent", "answer", Some(&c))
            .unwrap()
            .unwrap();
        let history = store.archive("parent", &old.binding.session_id).unwrap();
        assert_eq!(
            history["events"]
                .as_array()
                .unwrap()
                .iter()
                .filter(|e| e["kind"] == "answer_claimed")
                .count(),
            1
        );
        if matches!(point, "resolved" | "confirmed") {
            assert_eq!(receipt["state"], "confirmed");
            assert_eq!(history["state"], "done");
            assert_eq!(history["final_response"], "HUB_OK");
        } else {
            assert_eq!(receipt["state"], "unconfirmed");
            assert_eq!(receipt["archived"], true);
            assert_eq!(receipt["status"], "failed");
            assert_eq!(history["state"], "unconfirmed");
            assert!(history["final_response"].is_null());
        }
        drop(store);
        let terminal = fs::read(dir.join("terminal"));
        assert_eq!(terminal.ok(), (point != "before").then(|| vec![0x11]));
        fs::remove_dir_all(&dir).unwrap();
    }
}

#[test]
fn replacement_rejects_old_request_and_late_resolution() {
    let (mut store, _) = memory();
    let mut s = pending();
    let old = command(&s);
    store
        .save(&mut s, "approval_requested", json!({}), None, None)
        .unwrap();
    let mut new = s.request.clone().unwrap();
    new.request_id = "R2".into();
    new.option_digest = "D2".into();
    publish_card(&mut store, &mut s, Some(new)).unwrap();
    assert_eq!(s.revision, 3);
    assert_eq!(request(&s, &old.target).unwrap_err(), STALE);
    let late = Binding {
        turn_id: "old".into(),
        ..s.binding.clone()
    };
    assert_eq!(resolve(&mut store, &mut s, &late, &seen(true)), Err(STALE));
    assert_eq!(s.request.unwrap().request_id, "R2");
}

#[test]
fn a_lost_byte_counts_once() {
    let mut drops = Drops::default();
    let total = drops.total.clone();
    let read = || total.load(Ordering::Relaxed);
    drops.note("a", &[]);
    assert_eq!(read(), 0);
    // A socket repeats its own total. Its number says nothing about another
    // terminal's socket.
    for (id, sockets, all) in [
        ("a", vec![(1, 10), (2, 5)], 15),
        ("a", vec![(1, 10), (2, 5)], 15),
        ("a", vec![(1, 30)], 35),
        ("b", vec![(1, 7)], 42),
        ("a", vec![(1, 30)], 42),
    ] {
        drops.note(id, &sockets);
        assert_eq!(read(), all);
    }
}

fn isolated(test: impl FnOnce(&mut Runtime, &rusqlite::Connection)) {
    let dir = env!("CARGO_MANIFEST_DIR");
    let config = json!({"v":1,"actor":"desktop","token":"0123456789abcdef","profiles":{
        "omp":{"engine":"omp","executable":format!("{dir}/none.exe"),"cwd":dir,"home":dir}}});
    within(|dir| {
        let mut rt = start(&config, dir);
        rt.watcher = None;
        let db = rusqlite::Connection::open(dir.join("runtime.db")).unwrap();
        test(&mut rt, &db);
    });
}
/// A data directory of this test alone, removed at its end.
fn within(test: impl FnOnce(&Path)) {
    fs::create_dir_all(scratch()).unwrap();
    let dir = scratch().join(id("data-"));
    fs::create_dir(&dir).unwrap();
    test(&dir);
    fs::remove_dir_all(&dir).unwrap();
}
fn start(config: &Value, dir: &Path) -> Runtime {
    let config = Config::parse(config.to_string().as_bytes()).unwrap();
    Runtime::open(config, dir, Arc::new(Notify::new()), Signals::default()).unwrap()
}

/// An adapter that is attached as the runtime's launch would leave it.
fn attached(rt: &Runtime, s: &Session) -> Worker {
    fs::create_dir_all(rt.runs.join(&s.binding.session_instance).join("sessions")).unwrap();
    let mut engine = crate::omp::Omp::default();
    engine.bind(&rt.runs, &s.binding, None);
    Worker::new(s, Box::new(engine))
}

fn track(rt: &mut Runtime) -> Session {
    let mut s = pending();
    s.request = None;
    rt.store
        .save(&mut s, "started", json!({}), None, None)
        .unwrap();
    let w = attached(rt, &s);
    rt.workers.insert(s.binding.session_instance.clone(), w);
    s
}

fn loaded(pid: u32) -> String {
    format!("{}\n", json!({"event":"extension_loaded", "pid":pid}))
}

#[test]
fn logger_before_card_is_durable_and_fenced_to_the_instance() {
    isolated(|rt, _| {
        let current = track(rt);
        let mut stale = track(rt);
        for s in [&current, &stale] {
            fs::write(
                rt.runs
                    .join(&s.binding.session_instance)
                    .join("approval.jsonl"),
                loaded(37),
            )
            .unwrap();
        }
        rt.workers
            .get_mut(&stale.binding.session_instance)
            .unwrap()
            .binding
            .session_instance = id("old-");
        rt.pump().unwrap();
        let saved = |s: &Session| rt.store.session(&s.owner, &s.binding.session_id).unwrap();
        let live = saved(&current);
        assert!(live.request.is_none());
        assert_eq!(live.revision, current.revision);
        assert_eq!(saved(&stale).logger_pid, None);
        assert_eq!(live.logger_pid, Some(37));
        stale.binding.session_instance = id("old-");
        assert_eq!(rt.store.pin(&stale, "logger_pid", &json!(37)), Err(STALE));
        assert_eq!(rt.store.pin(&current, "logger_pid", &json!(38)), Err(STALE));
    });
}

#[test]
fn logger_recovery_never_guesses_the_root_or_rebinds_a_child() {
    isolated(|rt, _| {
        for (known, logged, error) in [
            (None, 37, Some("interrupted")),
            (None, 38, Some("interrupted")),
            (Some(38), 37, Some("invalid_engine_record")),
            (Some(38), 38, None),
        ] {
            let s = track(rt);
            if let Some(pid) = known {
                rt.store.pin(&s, "logger_pid", &json!(pid)).unwrap();
            }
            let root = rt.runs.join(&s.binding.session_instance);
            let session = prompted(&root, &s);
            fs::write(root.join("approval.jsonl"), loaded(logged)).unwrap();
            let mut rows: Vec<_> = session.lines().take(2).collect();
            rows.extend(DONE.lines().last());
            fs::write(root.join("sessions/test.jsonl"), rows.join("\n") + "\n").unwrap();
            recover(&mut rt.store, &rt.runs, |_| Value::Null, &mut Vec::new()).unwrap();
            let v = rt.store.archive(&s.owner, &s.binding.session_id).unwrap();
            assert_eq!(v["error"], json!(error));
            assert_eq!(
                v["final_response"],
                json!(error.is_none().then_some("HUB_OK"))
            );
        }
    });
}

#[test]
fn disconnected_launch_does_not_skip_other_sessions_on_shutdown() {
    isolated(|rt, _| {
        let other = track(rt);
        let mut s = Session::new("parent", "omp", "omp", "launch");
        rt.store
            .save(&mut s, "spawn_accepted", json!({}), None, None)
            .unwrap();
        let mut w = attached(rt, &s);
        w.pending = Some(Effect::Running(mpsc::channel().1));
        rt.workers.insert(s.binding.session_instance.clone(), w);
        rt.shutdown().unwrap();
        let read = |s: &Session| rt.store.wait(&s.owner, &s.wait_handle).unwrap();
        assert_eq!(read(&s)["error"], "launch_failed");
        assert_eq!(read(&other)["error"], "interrupted");
        assert_eq!(read(&other)["archived"], true);
    });
}

#[test]
fn drained_exits_survive_sqlite_abort_and_transient_log_failure() {
    isolated(|rt, db| {
        let a = track(rt);
        let b = track(rt);
        let c = track(rt);
        let d = track(rt);
        let runs = rt.runs.join(&c.binding.session_instance);
        // Only C has proven its logger before exit.
        fs::write(runs.join("approval.jsonl"), loaded(37)).unwrap();
        rt.pump().unwrap();
        fs::write(
            rt.runs
                .join(&b.binding.session_instance)
                .join("sessions/test.jsonl"),
            format!("{SESSION}{DONE}"),
        )
        .unwrap();
        // Prevent one final observation. An exit must remain queued until the
        // native transcript becomes readable, even after the drain is empty.
        fs::remove_dir(runs.join("sessions")).unwrap();
        db.execute_batch(&format!(
            "CREATE TRIGGER fail_exit BEFORE INSERT ON events
            WHEN NEW.kind='exit' AND NEW.sid='{}'
            BEGIN SELECT RAISE(ABORT,'busy'); END;",
            a.binding.session_id
        ))
        .unwrap();
        for worker in rt.workers.values_mut() {
            worker.exit = Some((37, Some(0)));
            worker.dirty = true;
        }
        rt.workers
            .get_mut(&d.binding.session_instance)
            .unwrap()
            .binding
            .turn_id = "prior".into();
        assert!(rt.pump().unwrap().is_some());
        let view = |rt: &Runtime, s: &Session| rt.store.wait(&s.owner, &s.wait_handle).unwrap();
        assert_eq!(view(rt, &b)["error"], "engine_exited");
        for s in [&a, &c, &d] {
            assert_eq!(view(rt, s)["state"], "waiting");
        }
        // The two others only wait for their adapters to let go.
        let leave = |rt: &mut Runtime, stay: usize| {
            let end = Instant::now() + Duration::from_secs(10);
            while rt.workers.len() > stay {
                assert!(
                    Instant::now() < end
                        && rt.workers.values().filter(|w| !w.leaving()).count() == stay
                );
                std::thread::sleep(Duration::from_millis(5));
                rt.pump().unwrap();
            }
            assert_eq!(rt.workers.len(), stay);
        };
        leave(rt, 2);
        for worker in rt.workers.values_mut() {
            worker.dirty = true;
            worker.due = Some(Instant::now() + Duration::from_secs(10));
        }
        rt.pump().unwrap();
        assert!(rt.workers.values().all(|worker| worker.failures == 1));
        db.execute_batch("DROP TRIGGER fail_exit;").unwrap();
        fs::create_dir(runs.join("sessions")).unwrap();
        fs::write(runs.join("sessions/test.jsonl"), format!("{SESSION}{DONE}")).unwrap();
        for worker in rt.workers.values_mut() {
            worker.due = Some(Instant::now());
        }
        rt.pump().unwrap();
        assert_eq!(view(rt, &a)["error"], "engine_exited");
        assert_eq!(view(rt, &c)["final_response"], "HUB_OK");
        leave(rt, 0);
        assert_eq!(rt.pump().unwrap(), None);
    });
}

#[test]
fn unavailable_watcher_and_invalid_json_are_bounded() {
    isolated(|rt, _| {
        let s = track(rt);
        let run = rt.runs.join(&s.binding.session_instance);
        assert!(rt.pump().unwrap().is_some());
        fs::write(run.join("sessions/test.jsonl"), format!("{SESSION}{DONE}")).unwrap();
        rt.pump().unwrap();
        // A transcript arriving before extension_loaded cannot settle even
        // on the final pump immediately preceding shutdown.
        assert_eq!(
            rt.store.wait(&s.owner, &s.wait_handle).unwrap()["state"],
            "waiting"
        );
        fs::write(run.join("approval.jsonl"), loaded(37)).unwrap();
        rt.pump().unwrap();
        assert_eq!(
            rt.store.wait(&s.owner, &s.wait_handle).unwrap()["state"],
            "done"
        );
        for raw in [
            "{\"event\":\"tool_approval_resolved\"\n",
            "{\"event\":\"extension_loaded\",\"pid\":99999999}\n",
        ] {
            let bad = track(rt);
            fs::write(
                rt.runs
                    .join(&bad.binding.session_instance)
                    .join("approval.jsonl"),
                raw,
            )
            .unwrap();
            assert_eq!(rt.pump().unwrap(), None);
            assert_eq!(
                rt.store.wait(&bad.owner, &bad.wait_handle).unwrap()["error"],
                "invalid_engine_record"
            );
        }
    });
}

#[test]
fn committed_process_effects_retry_only_the_database() {
    isolated(|rt, db| {
        for kind in ["started", "launch_failed", "archived"] {
            let mut s = pending();
            s.request = None;
            let mut c = command(&s);
            c.command_id = kind.into();
            c.action = if kind == "archived" {
                "terminate_subagent"
            } else {
                "spawn_subagent"
            }
            .into();
            if kind == "archived" {
                s.closing = Some(Origin::new("parent", &c));
            } else {
                s.launching = Some(Origin::new("parent", &c));
                s.status = Status::Starting;
                s.pid = None;
            }
            let body = s.view();
            rt.store
                .save(
                    &mut s,
                    "intent",
                    json!({}),
                    Some(Receipt {
                        actor: "parent",
                        command: &c,
                        body: &body,
                    }),
                    None,
                )
                .unwrap();
            let mut w = attached(rt, &s);
            w.pending = Some(match kind {
                "started" => Effect::Launch(Ok(37)),
                "launch_failed" => Effect::Launch(Err("test".into())),
                _ => Effect::Stop(true),
            });
            rt.workers.insert(s.binding.session_instance.clone(), w);
            db.execute_batch(&format!(
                "CREATE TRIGGER fail_effect BEFORE INSERT ON events WHEN NEW.kind='{kind}'
                BEGIN SELECT RAISE(ABORT,'busy'); END;"
            ))
            .unwrap();
            rt.pump().unwrap();
            let worker = rt.workers.get_mut(&s.binding.session_instance).unwrap();
            assert!(worker.pending.is_some());
            worker.due = Some(Instant::now());
            db.execute_batch("DROP TRIGGER fail_effect;").unwrap();
            rt.pump().unwrap();
            let reply = rt.command("parent", c).unwrap();
            assert_eq!(
                reply["state"],
                match kind {
                    "started" => "accepted",
                    "launch_failed" => "failed",
                    _ => "closed",
                }
            );
            assert_eq!(reply["revision"], 2);
            assert_eq!(reply["archived"], kind != "started");
        }
    });
}

/// A typed refusal, an unrelated error, then an answer taken without keystrokes.
/// Replaying a command must not advance the adapter.
struct Replies(std::vec::IntoIter<io::Result<Vec<u8>>>);
impl engines::Adapter for Replies {
    fn launch(
        &mut self,
        _: &Value,
        _: &Value,
        _: &Path,
        _: &Binding,
    ) -> io::Result<conpty_session::SpawnRequest> {
        Err(io::ErrorKind::Unsupported.into())
    }
    fn observe(&mut self, _: &Binding, _: u32, _: &str) -> io::Result<Value> {
        Ok(json!({}))
    }
    fn respond(&mut self, _: &Binding, _: &Value, _: &str, _: &str) -> io::Result<Vec<u8>> {
        self.0.next().expect("unexpected extra delivery")
    }
}

#[test]
fn only_a_typed_refusal_shows_guidance_without_typing() {
    use engines::Refusal;
    let hidden = Refusal::HelperHidden;
    let same_words = io::Error::new(io::ErrorKind::Unsupported, hidden.detail());
    assert_eq!(Refusal::of(&same_words), None);
    assert_eq!(Refusal::of(&io::Error::other(hidden.error())), None);
    assert_eq!(Refusal::by_code("helper_visible"), None);

    isolated(|rt, _| {
        let mut s = track(rt);
        let sid = s.binding.session_id.clone();
        let instance = s.binding.session_instance.clone();
        rt.core
            .attach_text(conpty_session::TextRequest {
                session_id: instance.clone(),
                cols: 80,
                rows: 24,
                flags: Default::default(),
                seed_history: None,
                seed: None,
            })
            .unwrap();
        let mut req = pending().request.unwrap();
        req.session_id = sid.clone();
        s.request = Some(req);
        rt.store
            .save(&mut s, "approval_requested", json!({}), None, None)
            .unwrap();
        let replies = vec![
            Err(hidden.error()),
            Err(io::Error::other("private driver message")),
            Ok(Vec::new()),
        ];
        let worker = rt.workers.get_mut(&instance).unwrap();
        worker.engine = Arc::new(std::sync::Mutex::new(Box::new(Replies(
            replies.into_iter(),
        ))));

        for (i, id) in ["answer", "untyped"].into_iter().enumerate() {
            let mut c = command(&s);
            c.command_id = id.into();
            let failed = rt.command("parent", c.clone()).unwrap();
            assert_eq!(failed["state"], "failed");
            assert_eq!(failed["delivery"], "failed");
            assert_eq!(failed["input_count"], 0);
            let mut payload = json!({"request_id":"R1"});
            if i == 0 {
                assert_eq!(failed["error_detail"], hidden.detail());
                payload["reason"] = json!("helper_hidden");
            } else {
                assert!(failed["error_detail"].is_null());
                assert!(!failed.to_string().contains("private driver message"));
            }
            assert_eq!(rt.command("parent", c).unwrap(), failed);
            assert_eq!(
                rt.store.receipt("parent", id, None).unwrap().unwrap(),
                failed
            );
            let events = rt.store.events("parent", &sid, 0, 100).unwrap();
            assert!(!json!(events).to_string().contains("private driver message"));
            let count = |kind: &str| events.iter().filter(|e| e["kind"] == kind).count();
            assert_eq!(count("answer_claimed"), i + 1);
            assert_eq!(count("input_refused"), i + 1);
            let event = events
                .iter()
                .rfind(|e| e["kind"] == "input_refused")
                .unwrap();
            assert_eq!(event["payload"], payload);
            s = rt.store.session("parent", &sid).unwrap();
            assert_eq!(s.wait()["state"], "ask");
            assert!(s.request.as_ref().unwrap().claim.is_none());
            assert!(s.wait()["error_detail"].is_null());
            assert_eq!(s.input_count, 0);
        }

        let mut quiet = command(&s);
        quiet.command_id = "quiet".into();
        let pending = rt.command("parent", quiet.clone()).unwrap();
        assert_eq!(pending["delivery"], "unconfirmed");
        assert!(pending["error_detail"].is_null());
        assert_eq!(rt.workers[&instance].input_count, 0);
        s = rt.store.session("parent", &sid).unwrap();
        let b = s.binding.clone();
        resolve(&mut rt.store, &mut s, &b, &seen(true)).unwrap();
        let confirmed = rt
            .store
            .receipt("parent", "quiet", Some(&quiet))
            .unwrap()
            .unwrap();
        assert_eq!(confirmed["delivery"], "confirmed");
        assert!(confirmed["error_detail"].is_null());
        assert_eq!(confirmed["input_count"], 0);
    });
}

#[test]
fn compact_profiles_omits_disabled_and_redundant_fields_while_preserving_full() {
    within(|dir| {
        let exe = env::current_exe().unwrap();
        let home = dir.join("home");
        fs::create_dir_all(&home).unwrap();
        let base = json!({
            "executable": exe,
            "cwd": dir,
            "roots": [dir],
            "home": home
        });
        let mut codex = base.clone();
        codex["engine"] = json!("codex");
        codex["model"] = json!("gpt-6.3-astra");
        codex["models"] = json!(["gpt-6.3-astra", "gpt-6.2-sol", "disabled-model"]);
        codex["thinking_level"] = json!("medium");
        codex["when_to_use"] = json!("keep brief under 272K");

        let mut claude = base.clone();
        claude["engine"] = json!("claude");
        claude["enabled"] = json!(false);
        claude["model"] = json!("claude-opus-5-5");

        let mut agy = base.clone();
        agy["engine"] = json!("agy");
        agy["model"] = json!("gemini-4-neon");
        agy["models"] = json!(["gemini-4-neon", "claude-opus-5-5"]);
        agy["description"] = json!("Antigravity runner");

        let mut kimi = base.clone();
        kimi["engine"] = json!("kimi");
        kimi["bypass_approvals"] = json!(true);

        let mut off_engine = base.clone();
        off_engine["engine"] = json!("doubao");

        let config = json!({
            "v": 1,
            "actor": "desktop",
            "token": "0123456789abcdef0123456789abcdef",
            "idle_timeout_minutes": 45,
            "concurrency": {
                "default": 4,
                "max_queue": 50,
                "queue_timeout_sec": 0,
                "engines": {"codex": 4, "agy": 2, "claude": 1, "doubao": 2},
                "model_groups": {"agy": {"gemini": 2}, "claude": {"anthropic": 1}}
            },
            "engines": {
                "codex": {
                    "enabled": true,
                    "disabled_models": ["disabled-model"],
                    "model_notes": {"gpt-6.3-astra": "core", "disabled-model": "hidden"}
                },
                "agy": {"enabled": true, "disabled_models": ["claude-opus-5-5"]},
                "doubao": {"enabled": false}
            },
            "routing": {
                "revision": 3,
                "active": "main",
                "items": [{"id": "main", "name": "Main", "instructions": "Route cleanly."}]
            },
            "profiles": {
                "codex": codex,
                "claude": claude,
                "agy": agy,
                "kimi": kimi,
                "doubao": off_engine
            }
        });
        let data = dir.join("data");
        fs::create_dir_all(&data).unwrap();
        let rt = start(&config, &data);

        let full = rt.profiles("parent", None).unwrap();
        let full_ids: Vec<_> = full["profiles"]
            .as_array()
            .unwrap()
            .iter()
            .map(|p| p["id"].as_str().unwrap())
            .collect();
        assert_eq!(full_ids, vec!["agy", "claude", "codex", "doubao", "kimi"]);

        let compact = rt.profiles_compact("parent", None).unwrap();
        let rows = compact["profiles"].as_array().unwrap();
        let ids: Vec<_> = rows.iter().map(|p| p["id"].as_str().unwrap()).collect();
        assert_eq!(ids, vec!["agy", "codex", "kimi"]);

        let codex_row = rows.iter().find(|p| p["id"] == "codex").unwrap();
        assert_eq!(codex_row["models"], json!(["gpt-6.2-sol", "gpt-6.3-astra"]));
        assert_eq!(codex_row["model_notes"], json!({"gpt-6.3-astra": "core"}));
        assert_eq!(codex_row["when_to_use"], "keep brief under 272K");
        assert!(codex_row.get("reason").is_none());
        assert!(codex_row.get("available").is_none());
        assert!(codex_row.get("running").is_none());
        assert!(codex_row.get("queued").is_none());
        assert!(codex_row.get("capabilities").is_none());
        assert!(codex_row.get("description").is_none());

        let agy_row = rows.iter().find(|p| p["id"] == "agy").unwrap();
        assert_eq!(agy_row["models"], json!(["gemini-4-neon"]));
        assert_eq!(agy_row["description"], "Antigravity runner");
        assert_eq!(
            agy_row["capabilities"],
            json!({"user_rules_can_skip_hub_cards": true})
        );

        let kimi_row = rows.iter().find(|p| p["id"] == "kimi").unwrap();
        assert_eq!(
            kimi_row["capabilities"],
            json!({"bypass": true, "user_rules_can_skip_hub_cards": true})
        );

        assert_eq!(compact["concurrency"]["default"], 4);
        assert_eq!(compact["concurrency"]["engines"], json!({"agy": 2}));
        assert_eq!(
            compact["concurrency"]["model_groups"],
            json!({"agy": {"gemini": 2}})
        );
        assert_eq!(compact["concurrency"]["idle_timeout_minutes"], 45);
        assert!(compact["concurrency"].get("queue_timeout_sec").is_none());
        assert!(compact.get("load").is_none());
        assert_eq!(compact["routing"]["instructions"], "Route cleanly.");
        assert!(compact["routing"].get("until_ms").is_none());
        assert!(compact.to_string().len() < full.to_string().len());
    });
}

#[test]
fn omitted_default_concurrency_is_unlimited_in_full_and_compact_views() {
    within(|dir| {
        let exe = env!("CARGO_MANIFEST_DIR");
        let base = json!({
            "engine": "agy",
            "enabled": true,
            "executable": format!("{exe}/Cargo.toml"),
            "cwd": exe,
            "home": exe,
            "model": "gemini-4-neon",
            "models": ["gemini-4-neon"]
        });
        let mut codex = base.clone();
        codex["engine"] = json!("codex");
        codex["model"] = json!("gpt-6.3-astra");
        codex["models"] = json!(["gpt-6.3-astra"]);

        let config = json!({
            "v": 1,
            "actor": "desktop",
            "token": "0123456789abcdef0123456789abcdef",
            "concurrency": {
                "max_queue": 100,
                "engines": {"codex": 25}
            },
            "profiles": {
                "agy": base,
                "codex": codex
            }
        });
        let data = dir.join("data");
        fs::create_dir_all(&data).unwrap();
        let rt = start(&config, &data);

        let full = rt.profiles("parent", None).unwrap();
        assert!(full["concurrency"]["default"].is_null());
        let full_rows = full["profiles"].as_array().unwrap();
        let full_agy = full_rows.iter().find(|p| p["id"] == "agy").unwrap();
        let full_codex = full_rows.iter().find(|p| p["id"] == "codex").unwrap();
        assert!(full_agy["limit"].is_null());
        assert_eq!(full_codex["limit"], 25);

        let compact = rt.profiles_compact("parent", None).unwrap();
        assert!(compact["concurrency"].get("default").is_none());
        assert_eq!(compact["concurrency"]["engines"], json!({"codex": 25}));
        let rows = compact["profiles"].as_array().unwrap();
        let agy_row = rows.iter().find(|p| p["id"] == "agy").unwrap();
        let codex_row = rows.iter().find(|p| p["id"] == "codex").unwrap();
        assert!(agy_row.get("limit").is_none());
        assert_eq!(codex_row["limit"], 25);
    });
}
