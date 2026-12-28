use super::*;

fn command(cid: &str, action: &str, target: Value, revision: i64) -> Command {
    Command {
        v: 1,
        command_id: cid.into(),
        action: action.into(),
        target,
        payload: json!({"expected_revision":revision}),
    }
}

fn open(path: &Path) -> Store {
    Store::open(path, "desktop", Signals::default()).unwrap()
}

fn fixture(f: impl FnOnce(&Path)) {
    let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../.local-build/control");
    std::fs::create_dir_all(&root).unwrap();
    let path = root.canonicalize().unwrap().join(id("control-"));
    f(&path);
    std::fs::remove_file(path).unwrap();
}

fn queued(db: &mut Store) -> (Session, Command) {
    let mut s = Session::new("a", "w", "omp", "private");
    let c = command("C1", "spawn_subagent", Value::Null, 0);
    s.status = Status::Queued;
    s.ticket = Some(9);
    s.launching = Some(Origin::new("a", &c));
    let mut body = s.view();
    body["state"] = json!("queued");
    let receipt = Receipt {
        actor: "a",
        command: &c,
        body: &body,
    };
    db.save(&mut s, "spawn_queued", json!({}), Some(receipt), None)
        .unwrap();
    (s, c)
}

#[test]
fn overlapping_pauses_survive_restart_and_a_failed_release() {
    fixture(|path| {
        let mut db = open(path);
        let (s, _) = queued(&mut db);
        let target = json!({"scope_kind":"scope","scope_id":"actor:a"});
        let pause = command("P", "pause_dispatch", target.clone(), 0);
        let task = json!({"scope_kind":"task","scope_id":s.binding.task_id});
        assert_eq!(db.pause("a", &pause), Err(Error(403, "owner_only")));
        assert_eq!(db.pauses("a"), Err(Error(403, "owner_only")));
        db.pause("desktop", &pause).unwrap();
        db.pause("desktop", &command("PT", "pause_dispatch", task.clone(), 0))
            .unwrap();
        let fresh = Session::new("a", "w", "omp", "new");
        assert!(db.stopped(&fresh).unwrap());
        assert!(!db.stopped(&Session::new("b", "w", "omp", "other")).unwrap());
        drop(db);
        let mut db = open(path);
        assert_eq!(
            db.pauses("desktop").unwrap()["pauses"]
                .as_array()
                .unwrap()
                .len(),
            2
        );
        let release = command("R", "resume_dispatch", target, 1);
        db.db.execute_batch("CREATE TEMP TRIGGER veto BEFORE INSERT ON receipts BEGIN SELECT RAISE(ABORT,'veto'); END;").unwrap();
        assert_eq!(db.pause("desktop", &release), Err(UNAVAILABLE));
        assert!(db.stopped(&fresh).unwrap());
        db.db.execute_batch("DROP TRIGGER veto").unwrap();
        db.pause("desktop", &release).unwrap();
        assert_eq!(db.pause("desktop", &pause), Err(STALE));
        assert!(!db.stopped(&fresh).unwrap());
        assert!(db.stopped(&s).unwrap());
        db.pause("desktop", &command("RT", "resume_dispatch", task, 1))
            .unwrap();
        assert!(!db.stopped(&s).unwrap());
        assert_eq!(
            db.session("a", &s.binding.session_id).unwrap().ticket,
            Some(9)
        );
    });
}

#[test]
fn lost_controller_does_not_regain_pending_work_or_learn_its_result() {
    let mut db = open(Path::new(":memory:"));
    let (s, c) = queued(&mut db);
    let sid = &s.binding.session_id;
    let group = command("G", "create_wait_group", Value::Null, 0);
    let body = json!({"members":[s.view()],"state":"accepted","wait_handle":"wg_g"});
    db.create_group(
        "wg_g",
        "all",
        std::slice::from_ref(&s.wait_handle),
        Receipt {
            actor: "a",
            command: &group,
            body: &body,
        },
    )
    .unwrap();
    db.detach_missing(&["b".into()]).unwrap();
    db.detach_missing(&["a".into(), "b".into()]).unwrap();
    assert!(matches!(db.session("a", sid), Err(UNKNOWN)));
    let lost = db.session("desktop", sid).unwrap();
    assert_eq!(db.show(&lost).unwrap()["needs_takeover"], true);
    assert!(db.stopped(&lost).unwrap());
    db.transfer(lost, "b", None).unwrap();
    assert_eq!(db.wait("a", "wg_g"), Err(UNKNOWN));
    assert_eq!(db.wait("b", "wg_g"), Err(UNKNOWN));
    assert_eq!(db.wait("a", &s.wait_handle), Err(UNKNOWN));
    let mut live = db.session("b", sid).unwrap();
    assert_eq!(live.ticket, Some(9));
    live.status = Status::Running;
    live.ticket = None;
    live.final_response = Some("new identity".into());
    db.save(&mut live, "started", json!({}), None, None)
        .unwrap();
    assert_eq!(db.receipt("a", "C1", Some(&c)), Err(UNKNOWN));
    assert_eq!(db.receipt("a", "G", None), Err(UNKNOWN));
    assert_eq!(
        db.wait("b", &s.wait_handle).unwrap()["final_response"],
        "new identity"
    );
    assert_eq!(db.sessions("a", &Filter::default()).unwrap()["total"], 0);
    assert_eq!(db.approvals("a", sid), Err(UNKNOWN));
    assert_eq!(db.events("a", sid, 0, 10), Err(UNKNOWN));
    assert_eq!(db.receipt("b", "C1", None).unwrap(), None);
}

#[test]
fn pending_card_moves_once_and_failed_handoff_never_grants_access() {
    fixture(|path| {
        let mut db = open(path);
        let mut s = Session::new("a", "w", "omp", "task");
        s.status = Status::Running;
        s.judged = true;
        let sid = s.binding.session_id.clone();
        s.request = Some(
            serde_json::from_value(json!({"session_id":sid,"request_id":"old",
            "call_id":"call","native_session":"n","native_pid":1,"command":"echo test",
            "tool":"bash","option_digest":"d","options":["approve","deny"],"held":true,
            "principle_required":true}))
            .unwrap(),
        );
        db.save(&mut s, "approval_requested", json!({}), None, None)
            .unwrap();
        let change = command("H", "handoff", json!({"session_id":sid}), s.revision);
        db.db.execute_batch("CREATE TEMP TRIGGER veto BEFORE INSERT ON events BEGIN SELECT RAISE(ABORT,'veto'); END;").unwrap();
        assert_eq!(db.transfer(s.clone(), "b", Some(&change)), Err(UNAVAILABLE));
        assert!(matches!(db.session("b", &sid), Err(UNKNOWN)));
        assert_eq!(db.receipt("desktop", "H", None).unwrap(), None);
        assert!(db.session("a", &sid).unwrap().request.unwrap().held);
        db.db.execute_batch("DROP TRIGGER veto").unwrap();
        let reader = db.reader().unwrap();
        reader
            .snapshot(|view| {
                view.session("a", &sid)?;
                db.transfer(s.clone(), "b", Some(&change))?;
                // The same read cannot mix the original authorization with a later event.
                assert_eq!(view.events("a", &sid, 0, 10)?.len(), 1);
                Ok(())
            })
            .unwrap();
        assert_eq!(reader.events("a", &sid, 0, 10), Err(UNKNOWN));
        assert_eq!(db.transfer(s.clone(), "a2", None), Err(STALE));
        let v = reader.wait("b", &s.wait_handle).unwrap();
        assert_eq!(v["state"], "ask");
        assert_ne!(v["requests"][0]["request_id"], "old");
        assert_eq!(v["requests"][0]["principle_required"], true);
        assert_eq!(v["requests"][0]["call_id"], "call");
        assert_eq!(
            db.receipt("desktop", "H", Some(&change)).unwrap().unwrap()["revision"],
            2
        );
    });
}

#[test]
fn late_confirmation_cannot_restore_a_permit_or_replay_a_claim() {
    let mut db = open(Path::new(":memory:"));
    let mut s = Session::new("a", "w", "omp", "task");
    s.status = Status::Running;
    let sid = s.binding.session_id.clone();
    let c = command("A", "respond_to_subagent", json!({"session_id":sid}), 0);
    s.request = Some(
        serde_json::from_value(json!({"session_id":sid,"request_id":"rid",
        "call_id":"call","native_session":"n","native_pid":1,"command":"echo test",
        "tool":"bash","option_digest":"d","options":["approve","deny"],
        "held":true,"claim":{"actor":"a","command_id":"A","decision":"approve"}}))
        .unwrap(),
    );
    let mut body = s.wait();
    body["state"] = json!("unconfirmed");
    db.save(
        &mut s,
        "answer_claimed",
        json!({}),
        Some(Receipt {
            actor: "a",
            command: &c,
            body: &body,
        }),
        None,
    )
    .unwrap();
    let pending =
        json!({"principle":{"id":"P","body":{"decision":"permit","subject_family":"echo"}}});
    let rules = json!({"approval_reviewer":true,"rules":[
        {"rule_id":"a","effect":"approve","argv":["echo"]},
        {"rule_id":"d","effect":"deny","argv":["run"]}]});
    db.db
        .execute(
            "INSERT INTO policy_sessions VALUES(?,1,?)",
            params![sid, rules.to_string()],
        )
        .unwrap();
    db.db.execute("INSERT INTO policy_decisions(id,sid,request_id,command_id,state,source,reason,subject_hash,digest,body,at_ms)
        VALUES('D',?,'rid','A','claimed','answer','answered','hash','',?,1)",params![sid,pending.to_string()]).unwrap();
    db.transfer(s, "b", None).unwrap();
    let mut s = db.session("b", &sid).unwrap();
    assert_eq!(s.wait()["state"], "unconfirmed");
    let rules = db.approvals("b", &sid).unwrap();
    assert_eq!(rules["approval_reviewer"], false);
    assert_eq!(rules["rules"].as_array().unwrap().len(), 1);
    assert_eq!(rules["rules"][0]["effect"], "deny");
    let claim = s.request.take().unwrap().claim.unwrap();
    assert_eq!(claim.actor, "a");
    db.save(
        &mut s,
        "approval_resolved",
        json!({"request_id":"rid"}),
        None,
        Some((&claim, "confirmed")),
    )
    .unwrap();
    assert_eq!(db.receipt("a", "A", Some(&c)), Err(UNKNOWN));
    assert_eq!(db.receipt("b", "A", None).unwrap(), None);
    let now = db.approvals("b", &sid).unwrap();
    assert_eq!(now["principles"], json!([]));
    assert_eq!(now["audit"][0]["state"], "confirmed");
}

#[test]
fn even_a_detached_unconfirmed_input_blocks_archive_removal_and_resume() {
    let mut db = open(Path::new(":memory:"));
    let mut s = Session::new("a", "w", "omp", "task");
    s.status = Status::Done;
    s.archive();
    let target = json!({"session_id":s.binding.session_id});
    let c = command("I", "interrupt_subagent", target.clone(), 0);
    let body = json!({"session_id":s.binding.session_id,"command_id":"I","state":"unconfirmed"});
    db.save(
        &mut s,
        "archived",
        json!({}),
        Some(Receipt {
            actor: "a",
            command: &c,
            body: &body,
        }),
        None,
    )
    .unwrap();
    let delete = command("D", "delete_archive", target, 1);
    let pending = Error(409, "transition_pending");
    assert_eq!(db.check_archived(&s), Err(pending));
    assert_eq!(db.delete_archive(&s, &delete), Err(pending));
    assert!(db.archive("a", &s.binding.session_id).is_ok());
    assert_eq!(db.receipt("desktop", "D", None).unwrap(), None);
}

#[test]
fn deletion_is_atomic_and_a_completed_command_stays_consumed() {
    fixture(|path| {
        let mut db = open(path);
        let (mut s, spawn) = queued(&mut db);
        let sid = s.binding.session_id.clone();
        let target = json!({"session_id":sid});
        let delete = command("D", "delete_archive", target.clone(), 2);
        assert_eq!(db.delete_archive(&s, &delete), Err(STALE));
        s.fail("cancelled");
        s.archive();
        db.save(&mut s, "archived", json!({}), None, None).unwrap();
        let group = command("batch", "spawn_subagents", Value::Null, 0);
        let body =
            json!({"members":[{"session_id":sid,"final_response":"private"}],"wait_handle":"wg_g"});
        db.create_group(
            "wg_g",
            "any",
            std::slice::from_ref(&s.wait_handle),
            Receipt {
                actor: "a",
                command: &group,
                body: &body,
            },
        )
        .unwrap();
        let mut legacy = s.clone();
        legacy.binding.session_id = "legacy_123".into();
        assert_eq!(db.delete_archive(&legacy, &delete), Err(UNKNOWN));
        assert_eq!(
            db.delete_archive(&s, &command("stale", "delete_archive", target, 1)),
            Err(STALE)
        );
        db.db.execute_batch("CREATE TEMP TRIGGER veto BEFORE INSERT ON receipts BEGIN SELECT RAISE(ABORT,'veto'); END;").unwrap();
        let seq = latest(&db.db).unwrap();
        assert_eq!(db.delete_archive(&s, &delete), Err(UNAVAILABLE));
        assert_eq!(latest(&db.db).unwrap(), seq);
        assert_eq!(
            db.archive("a", &sid).unwrap()["events"]
                .as_array()
                .unwrap()
                .len(),
            2
        );
        assert_eq!(
            db.receipt("a", "C1", None).unwrap().unwrap()["state"],
            "cancelled"
        );
        db.db.execute_batch("DROP TRIGGER veto").unwrap();
        db.delete_archive(&s, &delete).unwrap();
        drop(db);
        let mut db = open(path);
        assert_eq!(db.wait("a", "wg_g"), Err(UNKNOWN));
        assert_eq!(db.archive("desktop", &sid), Err(UNKNOWN));
        assert!(latest(&db.db).unwrap() > seq);
        for (who, request) in [("a", &spawn), ("a", &group), ("desktop", &delete)] {
            let previous = db
                .receipt(who, &request.command_id, Some(request))
                .unwrap()
                .unwrap();
            assert_eq!(
                previous,
                json!({"v":1,"command_id":request.command_id,"state":"deleted"})
            );
        }
        let other = command("C1", "spawn_subagent", Value::Null, 3);
        assert_eq!(
            db.receipt("a", "C1", Some(&other)),
            Err(Error(409, "key_reuse"))
        );
        let old = (s.binding.clone(), true);
        s.archived = false;
        assert_eq!(
            db.advance(&mut s, "resume", json!({}), None, old),
            Err(STALE)
        );
    });
}
