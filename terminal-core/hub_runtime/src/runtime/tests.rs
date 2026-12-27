use super::*;
use std::{env, io::Write, process};

fn pending() -> Session {
    let mut s = Session::new("parent", "task");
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
        options: vec!["approve".into(), "deny".into()],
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
fn answer(c: &Command) -> Answer {
    serde_json::from_value(c.payload.clone()).unwrap()
}
fn memory() -> (Store, Signals) {
    let signals = Signals::default();
    (
        Store::open(Path::new(":memory:"), signals.clone()).unwrap(),
        signals,
    )
}

#[test]
fn late_turn_and_terminal_cannot_settle_current_work() {
    let (mut store, _) = memory();
    let mut current = Session::new("parent", "current");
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
        settle(&mut store, &mut current, &binding, Err("late".into())),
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
                command: &c,
                body: &json!({"state":"existing"}),
            }),
            None,
        )
        .unwrap();
    let mut rx = signals.listen(&s.wait_handle).unwrap();
    assert_eq!(*rx.borrow_and_update(), 1);
    // Fail the receipt insert after UPDATE sessions, before the event insert.
    let result = handoff(&mut store, &mut s, &c, answer(&c), |_| {
        panic!("uncommitted write")
    });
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
    let failed = handoff(&mut store, &mut s, &c, answer(&c), |_| false).unwrap();
    assert_eq!(failed["delivery"], "failed");
    assert_eq!(
        store.wait("parent", &s.wait_handle).unwrap()["state"],
        "ask"
    );
    c.command_id = "retry".into();
    let mut attempts = 0;
    handoff(&mut store, &mut s, &c, answer(&c), |key| {
        assert_eq!(key, b"\x11");
        attempts += 1;
        true
    })
    .unwrap();
    assert_eq!(
        handoff(&mut store, &mut s, &c, answer(&c), |_| {
            attempts += 1;
            true
        }),
        Err(Error(409, "already_resolved"))
    );
    assert_eq!(attempts, 1);
    let b = s.binding.clone();
    resolve(&mut store, &mut s, &b, false).unwrap();
    assert_eq!(
        store.receipt("parent", "retry", Some(&c)).unwrap().unwrap()["state"],
        "failed"
    );
}

#[test]
fn approval_policy_is_checked_before_claiming() {
    let mut req = pending().request.unwrap();
    let mut a = Answer {
        decision: "deny".into(),
        deny_reason: None,
        approval_principle: None,
    };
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
        assert_eq!(a.validate(&req), Err(Error(403, "deny_reason_required")));
    }
    req.principle_required = true;
    assert_eq!(a.validate(&req), Err(Error(403, "principle_required")));
    a.deny_reason = Some("先别推".into());
    a.approval_principle = Some("Read only".into());
    assert_eq!(a.validate(&req), Ok(()));
    a.decision = "approve".into();
    assert_eq!(a.validate(&req), Err(INVALID));
    a.deny_reason = None;
    assert_eq!(a.validate(&req), Ok(()));
    req.incomplete_command = true;
    assert_eq!(
        a.validate(&req),
        Err(Error(403, "incomplete_command_cannot_approve"))
    );
    a.decision = "deny".into();
    a.deny_reason = Some("缺少正文".into());
    assert_eq!(a.validate(&req), Ok(()));
}

fn scratch() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .unwrap()
        .parent()
        .unwrap()
        .join(".local-build/core")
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

// In the child, skip *all* destructors (SQLite WAL checkpoint included).
fn interrupted(dir: &Path, point: &str) {
    assert_eq!(dir.parent(), Some(scratch().as_path()));
    let mut store = Store::open(&dir.join("runtime.db"), Signals::default()).unwrap();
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
    fs::write(&transcript, SESSION).unwrap();
    fs::write(&events, ASK).unwrap();
    store
        .save(&mut s, "approval_requested", json!({}), None, None)
        .unwrap();
    handoff(&mut store, &mut s, &c, answer(&c), |key| {
        if point == "before" {
            process::exit(71)
        }
        let mut terminal = fs::File::create_new(dir.join("terminal")).unwrap();
        terminal.write_all(key).unwrap();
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
        fs::write(transcript, format!("{SESSION}{DONE}")).unwrap();
        if point == "confirmed" {
            return true;
        }
        process::exit(73)
    })
    .unwrap();
    let binding = s.binding.clone();
    resolve(&mut store, &mut s, &binding, true).unwrap();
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
        let mut store = Store::open(&dir.join("runtime.db"), Signals::default()).unwrap();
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
        recover(&mut store, &dir).unwrap();
        recover(&mut store, &dir).unwrap();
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
        let terminal = dir.join("terminal");
        if point == "before" {
            assert!(!terminal.exists())
        } else {
            assert_eq!(fs::read(&terminal).unwrap(), b"\x11");
            fs::remove_file(terminal).unwrap();
        }
        // Remove only files this case created, never recursively remove a test parent.
        let run = dir.join(old.binding.session_instance);
        fs::remove_file(run.join("sessions/omp.jsonl")).unwrap();
        fs::remove_dir(run.join("sessions")).unwrap();
        fs::remove_file(run.join("approval.jsonl")).unwrap();
        fs::remove_dir(run).unwrap();
        fs::remove_file(dir.join("runtime.db")).unwrap();
        fs::remove_dir(dir).unwrap();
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
    publish_card(&mut store, &mut s, Some(new), Duration::ZERO).unwrap();
    assert_eq!(s.revision, 3);
    assert_eq!(request(&s, &old.target).unwrap_err(), STALE);
    let late = Binding {
        turn_id: "old".into(),
        ..s.binding.clone()
    };
    assert_eq!(resolve(&mut store, &mut s, &late, true), Err(STALE));
    assert_eq!(s.request.unwrap().request_id, "R2");
}

fn isolated(test: impl FnOnce(&mut Runtime, &rusqlite::Connection)) {
    fs::create_dir_all(scratch()).unwrap();
    let dir = scratch().join(id("events-"));
    fs::create_dir(&dir).unwrap();
    let profile = Profile {
        executable: dir.join("unused"),
        cwd: dir.clone(),
        home: dir.clone(),
        model: "isolated".into(),
        loopback_proxy: None,
    };
    let mut rt = Runtime::open(profile, &dir, Arc::new(Notify::new()), Signals::default()).unwrap();
    rt.watcher = None;
    let db = rusqlite::Connection::open(dir.join("runtime.db")).unwrap();
    test(&mut rt, &db);
    drop(db);
    drop(rt);
    fs::remove_file(dir.join("hub.lock")).unwrap();
    fs::remove_file(dir.join("runtime.db")).unwrap();
    for run in fs::read_dir(dir.join("runs")).unwrap() {
        let run = run.unwrap().path();
        for file in ["approval.jsonl", "sessions/test.jsonl"] {
            if run.join(file).is_file() {
                fs::remove_file(run.join(file)).unwrap();
            }
        }
        fs::remove_dir(run.join("sessions")).unwrap();
        fs::remove_dir(run).unwrap();
    }
    fs::remove_dir(dir.join("runs")).unwrap();
    fs::remove_dir(dir).unwrap();
}

fn track(rt: &mut Runtime) -> Session {
    let mut s = pending();
    s.request = None;
    rt.store
        .save(&mut s, "started", json!({}), None, None)
        .unwrap();
    let w = Worker::new(&s, &rt.runs);
    fs::create_dir_all(rt.runs.join(&s.binding.session_instance).join("sessions")).unwrap();
    rt.engines.insert(s.binding.session_instance.clone(), w);
    s
}

fn loaded(pid: u32) -> String {
    format!("{}\n", json!({"event":"extension_loaded", "pid":pid}))
}

#[test]
fn logger_before_card_is_durable_and_fenced_to_the_instance() {
    isolated(|rt, _| {
        let mut current = track(rt);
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
        rt.engines
            .get_mut(&stale.binding.session_instance)
            .unwrap()
            .omp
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
        assert_eq!(rt.store.remember_logger(&mut stale, 37), Err(STALE));
        assert_eq!(rt.store.remember_logger(&mut current, 38), Err(STALE));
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
            let mut s = track(rt);
            if let Some(pid) = known {
                rt.store.remember_logger(&mut s, pid).unwrap();
            }
            let root = rt.runs.join(&s.binding.session_instance);
            fs::write(root.join("approval.jsonl"), loaded(logged)).unwrap();
            fs::write(
                root.join("sessions/test.jsonl"),
                format!(
                    "{}\n{}\n",
                    SESSION.lines().next().unwrap(),
                    DONE.lines().last().unwrap()
                ),
            )
            .unwrap();
            recover(&mut rt.store, &rt.runs).unwrap();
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
        let mut s = Session::new("parent", "launch");
        rt.store
            .save(&mut s, "spawn_accepted", json!({}), None, None)
            .unwrap();
        let mut w = Worker::new(&s, &rt.runs);
        w.pending = Some(Effect::Running(mpsc::channel().1));
        rt.engines.insert(s.binding.session_instance.clone(), w);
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
        for worker in rt.engines.values_mut() {
            worker.exit = Some((37, Some(0)));
            worker.dirty = true;
        }
        rt.engines
            .get_mut(&d.binding.session_instance)
            .unwrap()
            .omp
            .binding
            .turn_id = "prior".into();
        assert!(rt.pump().unwrap().is_some());
        let view = |rt: &Runtime, s: &Session| rt.store.wait(&s.owner, &s.wait_handle).unwrap();
        assert_eq!(view(rt, &b)["error"], "engine_exited");
        for s in [&a, &c, &d] {
            assert_eq!(view(rt, s)["state"], "waiting");
        }
        assert_eq!(rt.engines.len(), 2);
        for worker in rt.engines.values_mut() {
            worker.dirty = true;
            worker.due = Some(Instant::now() + Duration::from_secs(10));
        }
        rt.pump().unwrap();
        assert!(rt.engines.values().all(|worker| worker.failures == 1));
        db.execute_batch("DROP TRIGGER fail_exit;").unwrap();
        fs::create_dir(runs.join("sessions")).unwrap();
        fs::write(runs.join("sessions/test.jsonl"), format!("{SESSION}{DONE}")).unwrap();
        for worker in rt.engines.values_mut() {
            worker.due = Some(Instant::now());
        }
        rt.pump().unwrap();
        assert_eq!(view(rt, &a)["error"], "engine_exited");
        assert_eq!(view(rt, &c)["final_response"], "HUB_OK");
        assert!(rt.engines.is_empty());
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
                s.closing = Some(kind.into());
            } else {
                s.launching = Some(kind.into());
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
                        command: &c,
                        body: &body,
                    }),
                    None,
                )
                .unwrap();
            let mut w = Worker::new(&s, &rt.runs);
            fs::create_dir_all(rt.runs.join(&s.binding.session_instance).join("sessions")).unwrap();
            w.pending = Some(match kind {
                "started" => Effect::Launch(Ok(37)),
                "launch_failed" => Effect::Launch(Err("test".into())),
                _ => Effect::Stop(true),
            });
            rt.engines.insert(s.binding.session_instance.clone(), w);
            db.execute_batch(&format!(
                "CREATE TRIGGER fail_effect BEFORE INSERT ON events WHEN NEW.kind='{kind}'
                BEGIN SELECT RAISE(ABORT,'busy'); END;"
            ))
            .unwrap();
            rt.pump().unwrap();
            let worker = rt.engines.get_mut(&s.binding.session_instance).unwrap();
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
