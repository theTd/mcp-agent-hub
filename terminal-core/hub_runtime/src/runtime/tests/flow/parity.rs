use super::*;
use crate::store::Filter;

#[test]
fn interactive_idle_then_first_turn_and_interjection_fallback() {
    rig(config(), |r| {
        let empty = json!({"agent_type":"w","leaf_worker":false});
        assert_eq!(
            r.call(
                "parent",
                "bad",
                "spawn_subagent",
                None,
                json!({"agent_type":"w","leaf_worker":true})
            ),
            Err(INVALID)
        );
        let result = r
            .call("parent", "empty", "spawn_subagent", None, empty)
            .unwrap();
        let sid = result["session_id"].as_str().unwrap();
        r.until("idle", |r| r.session(sid).status == Status::Idle);
        let s = r.session(sid);
        assert!(!s.settled());
        let view = s.wait();
        assert_eq!(view["state"], "waiting");
        assert_eq!(view["process_alive"], true);
        assert_eq!(view["turn_open"], false);
        r.say("first", "send_to_subagent", sid, "first question")
            .unwrap();
        r.running(sid);
        let before = r.session(sid);
        assert_eq!(before.task, "first question");
        assert_ne!(before.binding.turn_id, s.binding.turn_id);
        let extra = json!({"text":"next","intent":"interject"});
        let got = r
            .call(
                "parent",
                "live",
                "send_to_subagent",
                Some(sid),
                extra.clone(),
            )
            .unwrap();
        assert_eq!(got["fallback_reason"], "queued_until_turn_end");
        assert_eq!(got["state"], "queued");
        assert_eq!(
            r.call("parent", "live", "send_to_subagent", Some(sid), extra)
                .unwrap(),
            got
        );
        assert_eq!(r.session(sid).messages.len(), 1);
        r.report(sid, json!({"native_session":"n","final_response":"done"}));
        r.until("next", |r| {
            r.session(sid).binding.turn_id != before.binding.turn_id
        });
    })
}

struct Steer;
impl Adapter for Steer {
    fn launch(&mut self, _: &Value, _: &Value, _: &Path, _: &Binding) -> io::Result<SpawnRequest> {
        unreachable!()
    }
    fn respond(&mut self, _: &Binding, _: &Value, _: &str, _: &str) -> io::Result<Vec<u8>> {
        unreachable!()
    }
    fn observe(&mut self, _: &Binding, _: u32, _: &str) -> io::Result<Value> {
        Ok(Value::Null)
    }
    fn steer(&mut self, _: &Binding, _: &str, text: &str, _: &str) -> io::Result<Vec<u8>> {
        assert_eq!(text, "live note");
        Ok(b"rem live note\r".to_vec())
    }
}
#[test]
fn steer_preserves_turn_and_records_once() {
    rig(config(), |r| {
        let sid = r.spawn("s", json!({}));
        r.running(&sid);
        let s = r.session(&sid);
        let w = &r.rt.workers[&s.binding.session_instance];
        *lock(&w.engine) = Box::new(Steer);
        let input = json!({"text":"live note","intent":"interject"});
        for _ in 0..2 {
            let response = r
                .call(
                    "parent",
                    "inject",
                    "send_to_subagent",
                    Some(&sid),
                    input.clone(),
                )
                .unwrap();
            assert_eq!(response["state"], "accepted");
            assert_eq!(response["mode"], "interject");
        }
        let after = r.session(&sid);
        assert_eq!(after.binding, s.binding);
        assert_eq!(after.input_count, 1);
        let feed = r.rt.store.feed("parent", &sid, 30, None).unwrap();
        assert!(feed.to_string().contains("live note"), "{feed}");
    })
}

#[test]
fn owner_creates_edits_launches_and_restores() {
    rig(config(), |r| {
        let mut create = config()["profiles"]["w"].clone();
        create.as_object_mut().unwrap().remove("home");
        create["id"] = json!("new");
        create["env"] = json!({"MY_VAR":"base"});
        let add = json!({"create_profile":create});
        assert_eq!(
            r.call("parent", "a", "configure", None, add.clone()),
            Err(Error(403, "owner_only"))
        );
        r.call("desktop", "a", "configure", None, add.clone())
            .unwrap();
        assert!(r.dir.join("engine-homes/new").is_dir());
        let patch = json!({"profiles":{"new":{"model":"different","models":["different"],"args":["--example"],"mcp_servers":{"helper":{"command":"demo","args":["x"]}},"bypass_approvals":true,"max_concurrency":2,"name":"New","description":"D","when_to_use":"T","thinking_level":"low","disabled_models":[],"loopback_proxy":"http://127.0.0.1:1234"}}});
        r.call("desktop", "edit", "configure", None, patch).unwrap();
        let saved = r.rt.store.settings().unwrap();
        assert_eq!(
            r.rt.config.load_settings(&saved).unwrap().profiles["new"]
                .model
                .as_deref(),
            Some("different")
        );
        let owner = r.rt.settings("desktop").unwrap();
        assert_eq!(owner["settings"]["profiles"]["new"]["editable"], true);
        assert_eq!(
            owner["settings"]["profiles"]["new"]["env"]["MY_VAR"],
            "base"
        );
        assert!(!r
            .rt
            .profiles("parent", None)
            .unwrap()
            .to_string()
            .contains("MY_VAR"));
        let copy = json!({"create_profile":{"id":"copy","template":"new","name":"Duplicate"}});
        r.call("desktop", "duplicate", "configure", None, copy)
            .unwrap();
        let remove = json!({"remove_profile":"new"});
        r.call("desktop", "remove", "configure", None, remove.clone())
            .unwrap();
        assert_eq!(r.rt.set.profiles["copy"].env["MY_VAR"], "base");
        assert_eq!(r.rt.profiles("parent", None).unwrap()["default_cwd"], "");
        r.call("desktop", "undo", "configure", None, add).unwrap();
        let payload = task(
            json!({"agent_type":"new","env":{"MY_VAR":"override"},"extra_args":["--extra"],"mcp_servers":{"one":{"command":"demo"}},"approval_reviewer_notes":"notes","approval_reviewer_max_auto_approvals":2}),
        );
        assert!(r
            .call("parent", "user", "spawn_subagent", None, payload.clone())
            .is_err());
        let out = r
            .call("desktop", "web-launch", "spawn_subagent", None, payload)
            .unwrap();
        let sid = out["session_id"].as_str().unwrap();
        r.until("started", |r| {
            r.rt.store.session("desktop", sid).unwrap().status == Status::Running
        });
        let s = r.rt.store.session("desktop", sid).unwrap();
        let p: Value = serde_json::from_slice(
            &fs::read(
                r.dir
                    .join("runs")
                    .join(&s.binding.session_instance)
                    .join("profile.json"),
            )
            .unwrap(),
        )
        .unwrap();
        assert_eq!(p["env"]["MY_VAR"], "override");
        assert_eq!(p["args"], json!(["--extra"]));
        assert_eq!(
            judge::context(&s, None, r.dir)["task"]["review_notes"],
            "notes"
        );
        assert_eq!(
            r.call("desktop", "busy", "configure", None, remove),
            Err(Error(409, "profile_in_use"))
        );
    })
}

#[test]
fn account_delete_checks_every_reference_before_removing_only_the_child() {
    let mut cfg = config();
    cfg["profiles"]["x"]["engine"] = json!("agy");
    rig(cfg, |r| {
        r.call(
            "desktop",
            "add",
            "configure",
            None,
            json!({"accounts":{"add":{"engine":"agy","name":"fixture"}}}),
        )
        .unwrap();
        let id = r.rt.set.accounts.managed.keys().next().unwrap().clone();
        let del = json!({"accounts":{"delete":{"engine":"agy","account":id}}});
        let child = r.dir.join("accounts").join(&id);
        fs::create_dir_all(&child).unwrap();
        fs::write(child.join("sample"), "test").unwrap();
        let change = |r: &mut Rig| r.call("desktop", "del", "configure", None, del.clone());
        r.rt.set
            .accounts
            .bindings
            .entry("agy".into())
            .or_default()
            .insert("model".into(), id.clone());
        assert_eq!(change(r), Err(Error(409, "account_bound")));
        r.rt.set.accounts.bindings.clear();
        r.rt.set
            .accounts
            .pools
            .insert("agy".into(), vec![id.clone()]);
        assert_eq!(change(r), Err(Error(409, "account_conflict")));
        r.rt.set.accounts.pools.clear();
        let mut s = Session::new("parent", "x", "agy", "sample");
        s.account = Some(id.clone());
        r.rt.store
            .save(&mut s, "spawn", json!({}), None, None)
            .unwrap();
        assert_eq!(change(r), Err(Error(409, "account_in_use")));
        s.fail("cancelled");
        s.archive();
        r.rt.store
            .save(&mut s, "archived", json!({}), None, None)
            .unwrap();
        change(r).unwrap();
        assert!(!child.exists() && child.parent().unwrap().exists());
        assert!(!r.rt.set.accounts.managed.contains_key(&id));
        assert_eq!(
            r.call("desktop", "again", "configure", None, del),
            Err(Error(409, "account_not_managed"))
        );
    })
}

#[test]
fn reviewer_selection_masks_key_and_falls_back() {
    rig(config(), |r| {
        assert_eq!(
            r.rt.reviewer_probe("parent").err(),
            Some(Error(403, "owner_only"))
        );
        assert_eq!(
            r.rt.reviewer_probe("desktop").unwrap().1["error_code"],
            "not_configured"
        );
        r.rt.set.approval.agent = Some("x".into());
        for enabled in [false, true] {
            let backend = crate::critic::Backend::new(
                &json!({"enabled":enabled,"base_url":"https://example.invalid","model":"judge"}),
                Some("synthetic-secret".into()),
            )
            .unwrap();
            r.rt.review_backend = Some(backend);
            let (backend, result) = r.rt.reviewer_probe("desktop").unwrap();
            assert_eq!(backend.is_some(), enabled);
            assert_eq!(result["mode"], if enabled { "api" } else { "agent" });
            let v = r.rt.settings("desktop").unwrap();
            assert_eq!(
                v["settings"]["approval"]["backend"]["api_key_configured"],
                true
            );
            assert!(!v.to_string().contains("synthetic-secret"));
        }
    })
}

#[test]
fn session_metadata_pending_and_archive() {
    within(|dir| {
        let mut store = open(dir);
        let mut s = pending();
        s.native_session = Some("native".into());
        s.group = Some("shared".into());
        let sid = s.binding.session_id.clone();
        store
            .save(&mut s, "started", json!({}), None, None)
            .unwrap();
        let delta = json!({"key":"tool:a","kind":"tool","op":"tool_call","payload":{"status":"running","title":"edit","files_changed":["a","a","b"]}});
        store
            .save_feed(
                &sid,
                &s.binding.session_instance,
                &s.binding.turn_id,
                &[delta.clone(), delta],
            )
            .unwrap();
        let row = store.sessions("parent", &Filter::default()).unwrap()["sessions"][0].clone();
        assert_eq!(row["step_count"], 1);
        assert_eq!(row["files_changed"], json!(["a", "b"]));
        assert_eq!(row["current_activity"], "edit");
        assert_eq!(row["conversation_ref"]["session_id"], "native");
        assert_eq!(row["approval_principle_group"], "shared");
        assert_eq!(row["requests"][0]["active_principles"]["count"], 0);
        assert_eq!(
            store.feed("parent", &sid, 20, None).unwrap()["pending_request"]["active_principles"]
                ["count"],
            0
        );
        assert!(
            store.sessions("other", &Filter::default()).unwrap()["recent_events"]
                .as_array()
                .unwrap()
                .is_empty()
        );
        s.fail("closed");
        s.archive();
        store
            .save(&mut s, "archived", json!({}), None, None)
            .unwrap();
        let archived = store.archive("parent", &sid).unwrap();
        assert_eq!(archived["step_count"], 1);
        assert_eq!(archived["files_changed"], row["files_changed"]);
        assert!(archived["last_output_at_ms"].is_number());
    });
}

#[test]
fn audit_uses_window_before_limit_and_never_returns_credentials() {
    within(|dir| {
        let store = open(dir);
        let db = rusqlite::Connection::open(dir.join("runtime.db")).unwrap();
        for (n, verdict) in ["MATCH", "HIGH_RISK", "WARNING", "MATCH"]
            .iter()
            .enumerate()
        {
            let v = json!({"reviewed_at_ms":if n==3{0}else{now_ms()},"verdict":verdict,"overridden":n==2,"reason":"Bearer synthetic","private":"synthetic"});
            db.execute("INSERT INTO routing_reviews(sid,turn,actor,body,credential) VALUES(?,'t','parent',?,?)",rusqlite::params![format!("s{n}"),v.to_string(),format!("synthetic{n}")]).unwrap();
        }
        assert_eq!(
            store.recent_reviews("parent", 1, 168),
            Err(Error(403, "owner_only"))
        );
        let v = store.recent_reviews("desktop", 1, 168).unwrap();
        assert_eq!(v["total"], 3);
        assert_eq!(v["items"].as_array().unwrap().len(), 1);
        assert_eq!(v["summary"]["override_rate"], 0.5);
        assert!(!v.to_string().contains("synthetic"));
    })
}

#[test]
fn restore_revision_dismisses_only_old_quota_triggers() {
    let mut cfg = config();
    cfg["routing"] = json!({"revision":2,"active":"main","items":[{"id":"main","name":"Main","instructions":"a"},{"id":"backup","name":"Backup","instructions":"b"}],"policy":{"fallbacks":{"main":"backup"}}});
    rig(cfg, |r| {
        let quotas = [Quota {
            engine: "script".into(),
            model: None,
            account: "one".into(),
            preset: Some("main".into()),
            revision: 2,
            at_ms: now_ms(),
            until_ms: None,
        }];
        assert_eq!(r.rt.set.routing.effective(None, &quotas)["id"], "backup");
        let change = json!({"routing":{"revision":2,"restore_fallback":true,"restore_id":"main"}});
        r.call("desktop", "restore", "configure", None, change.clone())
            .unwrap();
        assert_eq!(r.rt.set.routing.effective(None, &quotas)["id"], "main");
        assert_eq!(
            r.call("desktop", "stale", "configure", None, change),
            Err(Error(409, "revision_conflict"))
        );
    })
}

#[test]
fn restart_ack_alerts_and_owner_visibility() {
    within(|dir| {
        let mut store = open(dir);
        let mut s = Session::new("parent", "db", "doubao", "work");
        s.pid = Some(42);
        s.status = Status::Running;
        s.dispatch = json!({"stage":"stopped","at_ms":now_ms()});
        store
            .save(&mut s, "started", json!({}), None, None)
            .unwrap();
        let db = rusqlite::Connection::open(dir.join("runtime.db")).unwrap();
        db.execute("INSERT INTO undelivered(handle,sid,actor,cid,reason,at_ms) VALUES('w',?,'parent','c','drop',123)",[&s.binding.session_id]).unwrap();
        let body = json!({"command_id":"restart","state":"restarting","sessions":[{"session_id":s.binding.session_id,"status":"running"}]});
        db.execute(
            "INSERT INTO receipts VALUES('desktop','restart','d',?)",
            [body.to_string()],
        )
        .unwrap();
        store.restarted().unwrap();
        let list = store.sessions("desktop", &Filter::default()).unwrap();
        assert_eq!(list["sessions"][0]["undelivered_count"], 1);
        assert_eq!(list["sessions"][0]["undelivered_since_ms"], 123);
        assert_eq!(list["doubao_dispatch_degraded"]["affected_sessions"], 1);
        assert_eq!(list["restart_result"]["restored_count"], 1);
        assert!(store.sessions("parent", &Filter::default()).unwrap()["restart_result"].is_null());
        assert_eq!(
            store.ack_restart("desktop", "old"),
            Err(Error(409, "stale_restart_id"))
        );
        assert_eq!(
            store.ack_restart("parent", "restart"),
            Err(Error(403, "owner_only"))
        );
        store.ack_restart("desktop", "restart").unwrap();
        assert!(store.sessions("desktop", &Filter::default()).unwrap()["restart_result"].is_null());
    })
}

#[test]
fn discovery_refresh_reads_profile_home_and_filters_hidden() {
    within(|dir| {
        let mut cfg = config();
        cfg["profiles"]["x"]["engine"] = json!("codex");
        cfg["profiles"]["x"]["home"] = json!(dir);
        fs::write(dir.join("models_cache.json"),json!({"models":[{"slug":"gpt-new","display_name":"GPT New","context_window":123456,"supported_reasoning_levels":[{"effort":"low"}]},{"slug":"private","visibility":"hide"}]}).to_string()).unwrap();
        let rt = start(&cfg, dir);
        assert_eq!(
            rt.scan_targets("parent").err(),
            Some(Error(403, "owner_only"))
        );
        crate::discovery::refresh(rt.scan_targets("desktop").unwrap());
        let view = rt.profiles("desktop", None).unwrap();
        let model = view["profiles"]
            .as_array()
            .unwrap()
            .iter()
            .find(|p| p["id"] == "x")
            .unwrap();
        assert_eq!(model["editable"], true);
        let found = model["model_details"]
            .as_array()
            .unwrap()
            .iter()
            .find(|m| m["id"] == "gpt-new")
            .unwrap();
        assert_eq!(found["context_window"], 123456);
        assert_eq!(found["thinking_levels"], json!(["low"]));
        assert!(!model.to_string().contains("private"));
    })
}

#[test]
fn spawn_peer_provenance_is_advisory_and_batch_members_share_principles() {
    rig(config(), |r| {
        let sid = r.spawn("root", json!({"title":"Root"}));
        r.running(&sid);
        let pid = r.session(&sid).pid.unwrap();
        let peer = crate::caller::Peer {
            pid: 88,
            process: "client.exe".into(),
            ancestors: vec![88, pid],
        };
        let mut c = judge::command(
            "spawn_subagents",
            Value::Null,
            json!({"tasks":[task(json!({})),task(json!({}))]}),
        );
        c.command_id = "batch".into();
        let admission = r.rt.prepare_from("parent", c, Some(peer)).unwrap();
        assert!(matches!(admission, Admission::Done(_)));
        let rows = r.rt.store.sessions("parent", &Filter::default()).unwrap();
        for n in 0..2 {
            let row = &rows["sessions"][n];
            assert_eq!(row["spawned_by"], json!({"session_id":sid,"title":"Root"}));
            assert_eq!(row["approval_principle_group"], "parent/batch");
            assert!(row["current_activity"]
                .as_str()
                .unwrap()
                .contains("共 2 个"));
        }
        let c = judge::command("spawn_subagent", Value::Null, task(json!({})));
        let peer = crate::caller::Peer {
            pid: 88,
            process: "client.exe".into(),
            ancestors: vec![88],
        };
        r.rt.prepare_from("parent", c, Some(peer)).unwrap();
        let rows = r.rt.store.sessions("parent", &Filter::default()).unwrap();
        assert_eq!(
            rows["sessions"][0]["spawned_by"],
            json!({"process":"client.exe","pid":88})
        );
        let policy = r.rt.plan(REVIEWER, &task(json!({})), &[]).unwrap();
        assert_eq!(
            policy.view()["spawned_by"],
            json!({"process":"审批代理","pid":null})
        );
    })
}

#[test]
fn interjection_does_not_answer_pending_card() {
    rig(config(), |r| {
        let sid = r.spawn("worker", json!({}));
        r.running(&sid);
        r.report(&sid, card("call", "echo hi"));
        let s = r.session(&sid);
        let req = s.request.unwrap();
        let reply = r
            .call(
                "parent",
                "defer",
                "send_to_subagent",
                Some(&sid),
                json!({"text":"later","intent":"interject"}),
            )
            .unwrap();
        assert_eq!(reply["fallback_reason"], "queued_until_turn_end");
        let after = r.session(&sid);
        assert_eq!(after.request.unwrap().request_id, req.request_id);
        assert_eq!(after.input_count, s.input_count);
        assert_eq!(after.messages[0].text, "later");
    })
}

#[test]
fn online_verify_uses_the_managed_home_and_immediately_updates_settings() {
    let mut cfg = config();
    cfg["profiles"]["x"]["engine"] = json!("agy");
    rig(cfg, |r| {
        r.call(
            "desktop",
            "add",
            "configure",
            None,
            json!({"accounts":{"add":{"engine":"agy","name":"test"}}}),
        )
        .unwrap();
        let id = r.rt.set.accounts.managed.keys().next().unwrap().clone();
        let home = r.dir.join("accounts").join(&id);
        let change = json!({"accounts":{"verify":{"account":id,"engine":"agy"}}});
        let verify = |r: &mut Rig| r.call("desktop", "verify", "configure", None, change.clone());
        assert_eq!(
            r.call("parent", "denied", "configure", None, change.clone()),
            Err(Error(403, "owner_only"))
        );
        assert_eq!(verify(r), Err(Error(409, "login_failed")));
        let tokens = home.join(".gemini/antigravity-cli");
        fs::create_dir_all(&tokens).unwrap();
        fs::write(home.join(".hub-id"), "wrong").unwrap();
        assert_eq!(verify(r), Err(Error(409, "account_home_unsafe")));
        fs::write(home.join(".hub-id"), &id).unwrap();
        assert_eq!(verify(r), Err(Error(409, "login_failed")));
        assert_eq!(
            r.rt.store.settings().unwrap()["managed_accounts"][&id]["verified"],
            false
        );
        fs::write(tokens.join("antigravity-oauth-token"), "synthetic").unwrap();
        let _login = crate::config::accounts::account_lock(r.dir, &id).unwrap();
        verify(r).unwrap();
        assert_eq!(
            r.rt.store.settings().unwrap()["managed_accounts"][&id]["verified"],
            true
        );
        assert_eq!(r.rt.set.accounts.state(&id), "ready");
        let settings = r.rt.settings("desktop").unwrap();
        let row = &settings["settings"]["accounts"]["accounts"][&id];
        assert_eq!(row["state"], "ready");
        assert_eq!(row["status"], "ready");
        assert_eq!(
            r.call(
                "desktop",
                "delete",
                "configure",
                None,
                json!({"accounts":{"delete":{"engine":"agy","account":id}}})
            ),
            Err(Error(409, "account_in_use"))
        );
    });
}

#[test]
fn codex_delete_requires_the_full_owner_marker_inside_the_short_home() {
    let mut cfg = config();
    cfg["profiles"]["x"]["engine"] = json!("codex");
    rig(cfg, |r| {
        // Model an existing account even on a test path too long for a new Codex socket.
        let id = "1234abcd1234abcd1234";
        r.rt.settings["managed_accounts"][id] =
            json!({"engine":"codex","name":"fixture","verified":false});
        r.rt.set = r.rt.config.load_settings(&r.rt.settings).unwrap();
        let home = r.dir.join("c1234");
        fs::create_dir(&home).unwrap();
        let marker = home.join(".hub-id");
        let payload = json!({"accounts":{"delete":{"engine":"codex","account":id}}});
        let delete = |r: &mut Rig| r.call("desktop", "delete", "configure", None, payload.clone());
        assert_eq!(delete(r), Err(Error(409, "account_home_unsafe")));
        for wrong in ["1234abcd1234abcd0000", "1234abcd1234abcd1234\n"] {
            fs::write(&marker, wrong).unwrap();
            assert_eq!(delete(r), Err(Error(409, "account_home_unsafe")));
            assert!(r.rt.set.accounts.managed.contains_key(id));
            assert_eq!(fs::read_to_string(&marker).unwrap(), wrong);
        }
        fs::write(&marker, id).unwrap();
        let verify = json!({"accounts":{"verify":{"engine":"codex","account":id}}});
        fs::write(home.join("auth.json"), "").unwrap();
        assert_eq!(
            r.call("desktop", "verify", "configure", None, verify.clone()),
            Err(Error(409, "login_failed"))
        );
        fs::write(home.join("auth.json"), "synthetic").unwrap();
        r.call("desktop", "verify", "configure", None, verify)
            .unwrap();
        assert!(r.rt.set.accounts.managed[id]);
        fs::write(&marker, "1234abcd1234abcd0000").unwrap();
        assert_eq!(delete(r), Err(Error(409, "account_home_unsafe")));
        assert_eq!(
            r.rt.store.settings().unwrap()["managed_accounts"][id]["verified"],
            true
        );
        fs::write(&marker, id).unwrap();
        delete(r).unwrap();
        assert!(!home.exists());
        assert!(!r.rt.set.accounts.managed.contains_key(id));
        assert!(r.rt.store.settings().unwrap()["managed_accounts"]
            .get(id)
            .is_none());
    });
}

#[test]
fn wait_is_stable_across_output_samples_and_late_feed_retries() {
    within(|dir| {
        let mut store = open(dir);
        for status in [Status::Done, Status::Failed] {
            let mut s = pending();
            let b = s.binding.clone();
            let sid = &b.session_id;
            store
                .save(&mut s, "started", json!({}), None, None)
                .unwrap();
            let ask = store.wait("parent", &s.wait_handle).unwrap();
            assert!(ask.get("last_output_at_ms").is_none());
            let sample = s.updated_at_ms + 1;
            store.printed(&b, sample).unwrap();
            assert_eq!(
                store.session("parent", sid).unwrap().last_output_at_ms,
                Some(sample)
            );
            assert_eq!(store.wait("parent", &s.wait_handle).unwrap(), ask);

            s.request = None;
            s.status = status;
            store
                .save(&mut s, "settled", json!({}), None, None)
                .unwrap();
            let done = store.wait("parent", &s.wait_handle).unwrap();
            let at = s.last_output_at_ms.unwrap();
            assert!(done.get("last_output_at_ms").is_none());
            thread::sleep(Duration::from_millis(5));
            let tool = json!({"kind":"tool","key":"late","payload":{"files_changed":["late.rs"]}});
            store.printed(&b, at + 100).unwrap();
            store
                .save_feed(sid, &b.session_instance, &b.turn_id, &[tool])
                .unwrap();
            assert_eq!(store.wait("parent", &s.wait_handle).unwrap(), done);
            let rows = store.sessions("parent", &Filter::default()).unwrap();
            let row = rows["sessions"]
                .as_array()
                .unwrap()
                .iter()
                .find(|r| r["session_id"] == *sid)
                .unwrap();
            assert_eq!(row["last_output_at_ms"], at);
            assert_eq!(row["files_changed"], json!(["late.rs"]));
            assert_eq!(row["step_count"], 1);

            s.archive();
            store
                .save(&mut s, "archived", json!({}), None, None)
                .unwrap();
            store.printed(&b, at + 200).unwrap();
            let late = json!({"kind":"assistant","key":"late-message","payload":{"text":"end"}});
            store
                .save_feed(sid, &b.session_instance, &b.turn_id, &[late])
                .unwrap();
            assert_eq!(
                store.archive("parent", sid).unwrap()["last_output_at_ms"],
                at
            );
        }
    });
}

#[test]
fn r1_override_null_inherits_required_fields() {
    rig(config(), |r| {
        let original = json!(r.rt.set.profiles["w"]);
        let changed = json!({"profiles":{"w":{"executable":r.dir.join("other.exe"),"cwd":r.dir,"name":"custom","model":"test"}}});
        r.call("desktop", "edit", "configure", None, changed)
            .unwrap();
        assert_ne!(
            json!(r.rt.set.profiles["w"].executable),
            original["executable"]
        );
        let clear = json!({"profiles":{"w":{"executable":null,"cwd":null,"home":null,"name":null,"env":null,"model":null}}});
        let receipt = r
            .call("desktop", "clear", "configure", None, clear)
            .unwrap();
        assert_eq!(receipt["state"], "accepted");
        let saved = r.rt.store.settings().unwrap();
        let restored = r.rt.config.load_settings(&saved).unwrap();
        let p = json!(restored.profiles["w"]);
        for k in ["executable", "cwd", "home", "name", "env"] {
            assert_eq!(p[k], original[k]);
            assert!(saved["owner_profiles"]["w"].get(k).is_none());
        }
        assert!(p["model"].is_null());
    });
}
#[test]
fn r1_routing_view_shows_only_current_quota_failovers() {
    let mut cfg = config();
    cfg["routing"] = json!({"revision":2,"active":"main","items":[{"id":"main","name":"Main","instructions":"a"},{"id":"backup","name":"Backup","instructions":"b"}],"policy":{"fallbacks":{"main":"backup"},"fallback_minutes":5}});
    rig(cfg, |r| {
        let now = now_ms();
        let q = |revision, at_ms| Quota {
            engine: "script".into(),
            model: None,
            account: "one".into(),
            preset: Some("main".into()),
            revision,
            at_ms,
            until_ms: None,
        };
        let quotas = [q(1, now + 1), q(2, now - 600_000), q(2, now)];
        assert_eq!(
            r.rt.set.view(&quotas[..2])["routing"]["failovers"],
            json!({})
        );
        assert_eq!(
            r.rt.set.view(&quotas)["routing"]["failovers"]["main"],
            json!({"id":"backup","until_ms":now+300_000})
        );
        r.call(
            "desktop",
            "restore",
            "configure",
            None,
            json!({"routing":{"revision":2,"restore_fallback":true}}),
        )
        .unwrap();
        assert_eq!(r.rt.set.view(&quotas)["routing"]["failovers"], json!({}));
    });
}
#[test]
fn r1_owner_removal_and_client_cwd() {
    rig(config(), |r| {
        r.call(
            "desktop",
            "add",
            "configure",
            None,
            json!({"create_profile":{"id":"copy","template":"w"}}),
        )
        .unwrap();
        let owner = r.rt.profiles("desktop", None).unwrap();
        for (id, allowed) in [("w", false), ("copy", true)] {
            let row = owner["profiles"]
                .as_array()
                .unwrap()
                .iter()
                .find(|p| p["id"] == id)
                .unwrap();
            assert_eq!(row["removable"], allowed);
        }
        assert_eq!(
            r.rt.store.sessions("parent", &Filter::default()).unwrap()["default_cwd"],
            ""
        );
    });
}
#[test]
fn r1_undelivered_count_deduplicates_group_handles() {
    within(|dir| {
        let mut store = open(dir);
        let mut s = pending();
        store
            .save(&mut s, "started", json!({}), None, None)
            .unwrap();
        let db = rusqlite::Connection::open(dir.join("runtime.db")).unwrap();
        for (handle, at) in [("session", 123), ("group", 124)] {
            db.execute("INSERT INTO undelivered(handle,sid,actor,cid,reason,at_ms) VALUES(?1,?2,'parent','same','drop',?3)",rusqlite::params![handle,s.binding.session_id,at]).unwrap();
        }
        let rows = store.sessions("parent", &Filter::default()).unwrap();
        assert_eq!(rows["sessions"][0]["undelivered_count"], 1);
        assert_eq!(rows["sessions"][0]["undelivered_since_ms"], 123);
    })
}
#[test]
fn r1_omp_provider_survives_nested_yaml() {
    within(|dir| {
        let mut cfg = config();
        cfg["profiles"]["x"]["engine"] = json!("omp");
        cfg["profiles"]["x"]["home"] = json!(dir);
        fs::create_dir(dir.join("agent")).unwrap();
        fs::write(dir.join("agent/models.yml"),"providers:\n  alpha:\n    headers:\n      foo: x\n    models:\n      - id: first\n        compat:\n          cost:\n      - id: second\n  beta:\n    models:\n      - id: third\n").unwrap();
        let rt = start(&cfg, dir);
        crate::discovery::refresh(rt.scan_targets("desktop").unwrap());
        for id in ["alpha/first", "alpha/second", "beta/third"] {
            assert!(crate::discovery::known(&rt.set.profiles["x"], id), "{id}");
        }
    });
}
#[test]
fn r1_owner_cannot_override_codex_transport() {
    let mut cfg = config();
    cfg["profiles"]["x"]["engine"] = json!("codex");
    rig(cfg, |r| {
        for arg in [
            "--remote=ws://127.0.0.1:1",
            "--remote-auth-token-env=TEST",
            "--remote",
            "--remote-auth-token-env",
        ] {
            let change = json!({"profiles":{"x":{"args":[arg]}}});
            assert_eq!(
                r.rt.config.amend(&r.rt.set, &r.rt.settings, &change),
                Err(INVALID),
                "{arg}"
            );
            assert!(
                r.rt.set
                    .launch_profile("x", None, &json!({"extra_args":[arg]}))
                    .is_none(),
                "{arg}"
            );
        }
    })
}
