//! Which login, model and guide a start gets, and that they still hold when it
//! leaves the queue, resumes, or the engine says that a login has run out.
use super::*;

/// Two logins next to the data, a pool of both for `a/one`, and two guides.
fn shared(dir: &Path, limit: usize) -> Value {
    let home = |name: &str| {
        let home = dir.join(name);
        fs::create_dir_all(&home).unwrap();
        home
    };
    let mut c = config();
    c["concurrency"]["default"] = json!(limit);
    c["accounts"] = json!({"accounts":{"first":{"engine":"script","home":home("first")},
            "second":{"engine":"script","home":home("second")}},
        "bindings":{"script":{"b/one":"second"}},"pools":{"script":["first","second"]},
        "policies":{"script":{"a/one":"round_robin"}}});
    c["routing"] = json!({"revision":1,"active":"main",
        "items":[{"id":"main","name":"Main","instructions":"use w"},{"id":"spare","name":"Spare","instructions":"use x"}],
        "policy":{"fallbacks":{"main":"spare"}}});
    c
}
fn over(test: impl FnOnce(&mut Rig), limit: usize) {
    within(|dir| {
        let mut rt = start(&shared(dir, limit), &dir.join("data"));
        let dir = &dir.join("data");
        test(&mut Rig { rt: &mut rt, dir });
    });
}
fn configure(r: &mut Rig, cid: &str, change: Value) -> Result<Value> {
    r.call("desktop", cid, "configure", None, change)
}
fn login(r: &Rig, sid: &str) -> (Option<String>, String) {
    let s = r.session(sid);
    let run = r.dir.join("runs").join(&s.binding.session_instance);
    let seen = fs::read(run.join("profile.json")).unwrap();
    let seen: Value = serde_json::from_slice(&seen).unwrap();
    let home = Path::new(seen["home"].as_str().unwrap()).file_name();
    (s.account, home.unwrap().to_str().unwrap().into())
}
const OUT: &str = "usageLimitExceeded: You've hit your usage limit";

#[test]
fn round_robin_includes_uncommitted_batch_members() {
    over(
        |r| {
            let tasks = vec![task(json!({"model":"a/one"})); 3];
            let batch = r
                .call(
                    "parent",
                    "pool",
                    "spawn_subagents",
                    None,
                    json!({"tasks":tasks}),
                )
                .unwrap();
            let names = batch["members"]
                .as_array()
                .unwrap()
                .iter()
                .map(|m| {
                    r.session(m["session_id"].as_str().unwrap())
                        .account
                        .unwrap()
                })
                .collect::<Vec<_>>();
            assert_eq!(names, ["first", "second", "first"]);
        },
        1,
    );
}

#[test]
fn a_login_that_ran_out_rests_and_its_guide_steps_aside() {
    within(|dir| {
        let (config, data) = (shared(dir, 4), dir.join("data"));
        let mut rt = start(&config, &data);
        let mut r = Rig {
            rt: &mut rt,
            dir: &data,
        };
        let guide = |r: &Rig| {
            let route = &r.rt.profiles("parent", None).unwrap()["routing"];
            format!("{} {}", route["id"], route["source"]).replace('"', "")
        };
        let a = r.spawn("a", json!({}));
        let b = r.spawn("b", json!({}));
        let bound = r.spawn("c", json!({"model":"b/one"}));
        let own = r.spawn("d", json!({"model":"a/two"}));
        for sid in [&a, &b, &bound, &own] {
            r.running(sid);
        }
        let crate_dir = Path::new(env!("CARGO_MANIFEST_DIR"));
        let crate_dir = crate_dir.file_name().unwrap().to_str().unwrap();
        for (sid, account, home) in [
            (&a, Some("first"), "first"),
            (&b, Some("second"), "second"),
            (&bound, Some("second"), "second"),
            (&own, None, crate_dir),
        ] {
            let expected = (account.map(String::from), home.to_owned());
            assert_eq!(login(&r, sid), expected);
        }
        assert_eq!(guide(&r), "main global");
        assert_eq!(r.session(&a).route["revision"], 1);
        assert!(r.session(&a).route.get("instructions").is_none());
        // A failure of another kind changes nothing.
        r.report(&own, json!({"error":"serverError: 500"}));
        assert_eq!(guide(&r), "main global");
        r.report(&a, json!({"native_session":"n","error":OUT}));
        assert_eq!(guide(&r), "spare fallback");
        r.finish(&b, "B");
        // It is the turn of the first login, but that one rests.
        let e = r.spawn("e", json!({}));
        r.running(&e);
        assert_eq!(login(&r, &e).0.as_deref(), Some("second"));
        assert_eq!(r.session(&e).route["source"], "fallback");
        r.report(
            &e,
            json!({"error":"engine_error","trace":{"status":402,"message":"no credit"}}),
        );
        assert_eq!(
            r.session(&e).error_detail.as_deref(),
            Some("402  no credit")
        );
        // The spare guide has no spare of its own.
        assert_eq!(guide(&r), "spare fallback");
        let none = Err(Error(503, "accounts_exhausted"));
        let batch = json!({"tasks":[task(json!({"model":"a/two"})),task(json!({}))]});
        assert_eq!(r.call("parent", "f", "spawn_subagents", None, batch), none);
        assert!(r.rt.store.receipt("parent", "f.0", None).unwrap().is_none());
        let seen = r.rt.settings("desktop").unwrap()["settings"]["accounts"].clone();
        assert_eq!(seen["resting"].as_array().unwrap().len(), 2);
        assert!(!seen.to_string().contains("home"));
        assert_eq!(r.rt.settings("parent"), Err(Error(403, "owner_only")));
        rt.shutdown().unwrap();
        drop(rt);
        // What an engine said outlives the process.
        let mut rt = start(&config, &data);
        let mut r = Rig {
            rt: &mut rt,
            dir: &data,
        };
        let v = r.call("parent", "g", "spawn_subagent", None, task(json!({})));
        assert_eq!((v, guide(&r)), (none, "spare fallback".into()));
        // A conversation stays with its login, even while that one rests.
        r.say("again", "resume_subagent", &a, "go on").unwrap();
        r.running(&a);
        assert_eq!(login(&r, &a).1, "first");
        // Any edit of the guides ends the detour.
        let edit = json!({"routing":{"revision":1,"policy":{"fallback_minutes":5}}});
        configure(&mut r, "edit", edit.clone()).unwrap();
        assert_eq!(guide(&r), "main global");
        let stale = Err(Error(409, "revision_conflict"));
        assert_eq!(configure(&mut r, "late", edit), stale);
    });
}

#[test]
fn a_switch_reaches_queued_messages_starts_and_resumes() {
    let test = |r: &mut Rig| {
        let a = r.spawn("a", json!({}));
        r.running(&a);
        r.report(&a, json!({"native_session":"n","final_response":"A"}));
        let b = r.spawn("b", json!({}));
        r.running(&b);
        let next = r.spawn("c", json!({}));
        let other = r.spawn("d", json!({"model":"a/two"}));
        let bound = r.spawn("e", json!({"model":"b/one"}));
        assert_eq!(r.session(&next).account.as_deref(), Some("first"));
        r.say("m", "send_to_subagent", &a, "more").unwrap();
        // The queue looks at the login, the model and the engine once more.
        let off = json!({"accounts":{"accounts":{"first":{"enabled":false}}}});
        configure(r, "1", off).unwrap();
        r.until("the login to be refused", |r| r.session(&next).archived);
        assert_eq!(r.receipt("m")["state"], "cancelled");
        let handle = r.session(&a).wait_handle;
        assert_eq!(r.rt.store.take_wake("other", &handle), Err(UNKNOWN));
        assert_ne!(
            r.rt.store.take_wake("desktop", &handle).unwrap()["state"],
            "undelivered"
        );
        let wake = r.rt.store.take_wake("parent", &handle).unwrap();
        assert_eq!(wake["state"], "undelivered");
        assert_eq!(wake["messages"][0]["message_id"], "m");
        assert_ne!(
            r.rt.store.take_wake("parent", &handle).unwrap()["state"],
            "undelivered"
        );
        let s = r.session(&next);
        assert_eq!(
            (s.error.as_deref(), s.error_detail.as_deref()),
            (Some("cancelled"), Some("account_unavailable"))
        );
        let off = json!({"engines":{"script":{"disabled_model_groups":["b"]}},
            "profiles":{"w":{"disabled_models":["a/two"]}}});
        configure(r, "2", off).unwrap();
        r.until("the models to be refused", |r| {
            r.session(&other).archived && r.session(&bound).archived
        });
        let seen = r.rt.profiles("parent", None).unwrap()["profiles"].clone();
        assert_eq!(
            (&seen[0]["models"], &seen[1]["models"]),
            (&json!(["a/one"]), &json!(["a/one", "a/two"]))
        );
        for (cid, model) in [("f", "a/two"), ("g", "b/one")] {
            let v = r.call(
                "parent",
                cid,
                "spawn_subagent",
                None,
                task(json!({"model":model})),
            );
            assert_eq!(v, Err(Error(409, "model_disabled")));
        }
        r.act("close", "collect_and_terminate", &a).unwrap();
        r.until("closed", |r| r.rt.workers.len() == 1);
        let lost = Err(Error(409, "account_unavailable"));
        assert_eq!(r.say("n", "resume_subagent", &a, "x"), lost);
        configure(r, "3", json!({"engines":{"script":{"enabled":false}}})).unwrap();
        let v = r.call("parent", "h", "spawn_subagent", None, task(json!({})));
        assert_eq!(v, Err(Error(409, "engine_disabled")));
        // What runs goes on.
        r.finish(&b, "B");
    };
    over(test, 1);
}

#[test]
fn nobody_works_where_the_hub_or_a_login_lives() {
    within(|dir| {
        let mut c = shared(dir, 1);
        c["profiles"]["w"]["roots"] = json!([dir]);
        c["profiles"]["w"]["thinking_level"] = json!("high");
        fs::create_dir(dir.join("work")).unwrap();
        let data = dir.join("data");
        let mut rt = start(&c, &data);
        let mut r = Rig {
            rt: &mut rt,
            dir: &data,
        };
        for private in ["data", "data/runs", "first", "SECOND"] {
            let inside = task(json!({"cwd":dir.join(private)}));
            let v = r.call("parent", "x", "spawn_subagent", None, inside);
            assert_eq!(v, Err(Error(400, "cwd_not_allowed")), "{private}");
        }
        let profile = &r.rt.set.profiles["w"];
        let root = |name: &str| r.rt.root(profile, dir.join(name).to_str().unwrap());
        assert!(root("work").is_ok());
        // Their parent would open them as well.
        assert_eq!(root(""), Err(Error(400, "cwd_not_allowed")));
        let task = json!({"cwd":dir.join("work"),"task":"\n Read this \nand that"});
        let sid = r.spawn("a", task);
        let context = judge::context(&r.session(&sid), Some(&r.rt.set), &data);
        assert_eq!(context["engine_private"].as_array().unwrap().len(), 3);
        let spawn = r.session(&sid).spawn;
        assert_eq!(
            (&spawn["title"], &spawn["thinking_level"]),
            (&json!("Read this"), &json!("high"))
        );
    });
}

#[test]
fn a_batch_is_fixed_before_its_first_member_starts() {
    rig(config(), |r| {
        let batch = |n: usize| json!({"tasks":vec![task(json!({})); n]});
        let call = |r: &mut Rig, v: Value| r.call("parent", "g", "spawn_subagents", None, v);
        // The queue takes one of them, so the batch stops halfway.
        let limit = |n: usize| json!({"concurrency":{"max_queue":n}});
        configure(r, "1", limit(1)).unwrap();
        assert_eq!(call(r, batch(3)), Err(Error(503, "queue_full")));
        let v = r.receipt("g");
        assert_eq!(
            (&v["state"], v["results"][1]["state"].clone()),
            (&json!("incomplete"), json!("queued"))
        );
        assert_eq!(v["results"][2]["state"], "not_accepted");
        let reuse = Err(Error(409, "key_reuse"));
        assert_eq!(call(r, batch(2)), reuse);
        configure(r, "2", limit(9)).unwrap();
        let begun = v["results"][0]["session_id"].clone();
        let v = call(r, batch(3)).unwrap();
        assert_eq!(v["members"][0]["session_id"], begun);
        assert_eq!((&r.receipt("g"), call(r, batch(3))), (&v, Ok(v.clone())));
        assert_eq!(call(r, batch(1)), reuse);
        let all = r.rt.store.sessions("parent", &Default::default()).unwrap();
        assert_eq!(all["total"], 3);
        // A member's name that is already taken stops the batch as well.
        r.spawn("h.1", json!({}));
        let v = r.call(
            "parent",
            "h",
            "spawn_subagents",
            None,
            json!({"tasks":[task(json!({})),task(json!({"title":"x"}))]}),
        );
        assert_eq!(v, reuse);
        assert!(r.rt.store.receipt("parent", "h", None).unwrap().is_none());
    });
}

#[test]
fn an_idle_terminal_closes_and_its_conversation_stays() {
    rig(config(), |r| {
        let a = r.spawn("a", json!({}));
        r.running(&a);
        configure(r, "1", json!({"idle_timeout_minutes":1})).unwrap();
        r.finish(&a, "A");
        assert!(r.rt.pump().unwrap() <= Some(Duration::from_secs(60)));
        let instance = r.session(&a).binding.session_instance;
        let hour = Instant::now().checked_sub(Duration::from_secs(3600));
        r.rt.workers.get_mut(&instance).unwrap().idle = hour;
        r.until("the end", |r| r.rt.workers.is_empty());
        let s = r.session(&a);
        assert!(s.archived && s.final_response.as_deref() == Some("A"));
        r.say("b", "resume_subagent", &a, "go on").unwrap();
        r.running(&a);
    });
}

#[test]
fn a_message_left_in_the_composer_ends_its_process_only() {
    rig(config(), |r| {
        let a = r.spawn("a", json!({}));
        r.running(&a);
        r.finish(&a, "A");
        let old = r.session(&a).binding.session_instance;
        r.say("b", "send_to_subagent", &a, "one").unwrap();
        r.running(&a);
        r.say("c", "send_to_subagent", &a, "two").unwrap();
        r.report(&a, json!({"error":"follow_up_not_accepted","draft":true}));
        r.until("the end", |r| r.rt.workers.is_empty());
        let s = r.session(&a);
        assert!(s.archived && s.error.as_deref() == Some("follow_up_not_accepted"));
        assert_eq!(r.receipt("c")["state"], "cancelled");
        r.say("d", "resume_subagent", &a, "two").unwrap();
        r.running(&a);
        assert_ne!(r.session(&a).binding.session_instance, old);
    });
}

#[test]
fn recovery_gets_the_trusted_login_of_the_session_or_none() {
    within(|dir| {
        let home = dir.join("login");
        fs::create_dir_all(&home).unwrap();
        let mut c = config();
        c["concurrency"] = json!({"default":9});
        c["accounts"] = json!({"accounts":{"first":{"engine":"script","home":home}},
            "bindings":{"script":{"a/one":"first"}}});
        let (a, b) = {
            let mut rt = start(&c, dir);
            let mut r = Rig { rt: &mut rt, dir };
            let (a, b) = (
                r.spawn("a", json!({})),
                r.spawn("b", json!({"agent_type":"x"})),
            );
            r.running(&a);
            r.running(&b);
            assert_eq!(r.session(&a).account.as_deref(), Some("first"));
            (a, b)
        };
        c["profiles"]["x"]["enabled"] = json!(false);
        let mut rt = start(&c, dir);
        let r = Rig { rt: &mut rt, dir };
        let trusted = |sid: &str| -> Value {
            let instance = r.session(sid).binding.session_instance;
            let raw = fs::read(dir.join("runs").join(instance).join("trusted.json")).unwrap();
            serde_json::from_slice(&raw).unwrap()
        };
        assert_eq!(trusted(&a)["engine"], "script");
        assert_eq!(trusted(&a)["home"], json!(home));
        assert_eq!(trusted(&b), Value::Null);
        // It is handed over and kept nowhere.
        assert!(!json!(r.session(&a)).to_string().contains("executable"));
    });
}

#[test]
fn agy_unknown_quota_and_literal_suffixes_do_not_affect_other_models() {
    let mut accounts = crate::routing::Accounts::default();
    let mut q = crate::routing::Quota {
        at_ms: 10,
        engine: "agy".into(),
        model: None,
        account: "a".into(),
        preset: None,
        revision: 1,
        until_ms: None,
    };
    for model in [None, Some("  ".to_owned())] {
        q.model = model;
        assert_eq!(accounts.until(&q), 0);
    }
    q.model = None;
    q.until_ms = Some(500);
    assert_eq!(
        accounts.rests("agy", Some("other"), "a", std::slice::from_ref(&q)),
        500
    );
    q.model = Some("m-max".into());
    assert_eq!(
        accounts.rests("agy", Some("m-high"), "a", std::slice::from_ref(&q)),
        500
    );
    assert_eq!(
        accounts.rests("agy", Some("other"), "a", std::slice::from_ref(&q)),
        0
    );
    accounts
        .bindings
        .entry("agy".into())
        .or_default()
        .insert("m".into(), "a".into());
    assert_eq!(
        accounts.bound("agy", Some("m-high")).map(String::as_str),
        Some("a")
    );
    assert_eq!(accounts.bound("agy", Some("m-max")), None);
    assert_eq!(accounts.bound("agy", Some("m-minimal")), None);
}

#[test]
fn identity_boundary_codex_restart() {
    within(|dir| {
        let mut c = config();
        c["profiles"]["w"]["engine"] = json!("codex");
        for member in ["a", "b"] {
            let home = dir.join(member);
            fs::create_dir(&home).unwrap();
            c["accounts"]["accounts"][member] = json!({"engine":"codex","home":home});
        }
        c["accounts"]["pools"]["codex"] = json!(["a", "b"]);
        c["accounts"]["policies"]["codex"]["a/one"] = json!("usage_balanced");
        let data = dir.join("data");
        let now = now_ms();
        let open = || {
            let cfg = Config::parse(c.to_string().as_bytes()).unwrap();
            cfg.set.accounts.usage.import(
                &json!([{"engine":"codex","account":"b","at_ms":now-5000,"primary_used_pct":95}]),
            );
            Runtime::open(cfg, &data, Arc::new(Notify::new()), Signals::default()).unwrap()
        };
        let view = |rt: &Runtime| {
            rt.settings("desktop").unwrap()["settings"]["accounts"]["usage"]["codex"]["b"].clone()
        };
        let mut rt = open();
        assert_eq!(view(&rt)["primary_used_pct"], 95.0);
        let mut s = Session::new("x", "w", "codex", "work");
        for (member, pct) in [("a", 9), ("b", 6)] {
            s.account = Some(member.into());
            rt.store
                .record_account(
                    &rt.set.accounts.usage,
                    &s,
                    &json!({"account_rate":{"at_ms":now,"primary_used_pct":pct}}),
                )
                .unwrap();
        }
        let before = view(&rt);
        assert_eq!(before["fresh_rate"], true);
        assert_eq!(before["at_ms"], now);
        rt.shutdown().unwrap();
        drop(rt);
        let mut rt = open();
        assert_eq!(view(&rt), before);
        let plan = |pending: &[(usize, Session)]| {
            rt.plan("parent", &task(json!({"model":"a/one"})), pending)
                .unwrap()
        };
        let first = plan(&[]);
        assert_eq!(first.account.as_deref(), Some("b"));
        assert_eq!(plan(&[(0, first)]).account.as_deref(), Some("a"));
        rt.shutdown().unwrap();
    });
}

#[test]
fn agy_effort_is_bound_to_an_allowed_base_model() {
    let mut c = config();
    c["profiles"]["w"]["engine"] = json!("agy");
    c["profiles"]["w"]["thinking_level"] = json!("low");
    rig(c, |r| {
        let plan = |extra: Value| r.rt.plan("parent", &task(extra), &[]);
        for level in ["minimal", "max", "other"] {
            assert!(matches!(
                plan(json!({"thinking_level":level})),
                Err(INVALID)
            ));
        }
        let p = plan(json!({"model":"a/one-high"})).unwrap();
        assert_eq!(p.model.as_deref(), Some("a/one"));
        assert_eq!(p.spawn["thinking_level"], "high");
        let p = plan(json!({"model":"a/one-high","thinking_level":"medium"})).unwrap();
        assert_eq!(p.spawn["thinking_level"], "medium");
        for invalid in ["a/one-max", "other-high"] {
            assert!(plan(json!({"model":invalid})).is_err());
        }
        r.rt.set
            .profiles
            .get_mut("w")
            .unwrap()
            .disabled_models
            .push("a/one".into());
        assert!(r
            .rt
            .plan("parent", &task(json!({"model":"a/one-high"})), &[])
            .is_err());
    });
}

#[test]
fn omitted_default_concurrency_starts_six_turns_without_queuing() {
    let mut c = config();
    c.as_object_mut().unwrap().remove("concurrency");
    rig(c, |r| {
        let mut sids = Vec::new();
        for i in 0..6 {
            let sid = r.spawn(&format!("u-{i}"), json!({}));
            sids.push(sid);
        }
        r.until("all six sessions running without queuing", |r| {
            sids.iter()
                .all(|sid| r.session(sid).status == Status::Running)
        });
        assert!(r.rt.queue.is_empty());
        for sid in &sids {
            r.finish(sid, "ok");
        }
    });
}
