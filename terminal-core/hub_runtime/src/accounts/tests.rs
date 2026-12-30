use super::*;
use crate::routing::Quota;
use usage::{agy_tokens, codex_rate};

fn config() -> Config {
    let root = env!("CARGO_MANIFEST_DIR");
    let file = json!({"v":1,"actor":"owner","token":"synthetic-token-for-tests",
        "profiles":{"primary":{"engine":"codex","executable":format!("{root}/Cargo.toml"),
            "cwd":root,"home":root,"model":"m","models":["m","n"],
            "env":{"OPENAI_API_KEY":"synthetic-only","CodeX_Home":"hidden","LANG":"C"}}},
        "approval":{"review":{"backend":{"model":"private"}}},"routing_critic":{"model":"private"},
        "accounts":{"accounts":{"a":{"engine":"codex","name":"First","home":root},
            "b":{"engine":"codex","name":"Second","home":format!("{root}/src")}},
            "pools":{"codex":["a","b"]},"policies":{"codex":{"n":"usage_balanced"}}}});
    let mut c = Config::parse(file.to_string().as_bytes()).unwrap();
    // Only the separate synthetic fixture creates real account directories.
    c.account_root = Some(
        Path::new(root)
            .ancestors()
            .find(|p| p.parent().is_none())
            .unwrap()
            .join(crate::contract::id("hub-test-")),
    );
    c
}

#[test]
fn isolated_agy_rejects_redirects_before_start() {
    let mut c = config();
    let p = c.set.profiles.get_mut("primary").unwrap();
    p.engine = "agy".into();
    c.set.accounts.accounts.get_mut("a").unwrap().engine = "agy".into();
    for name in [
        "gemini-dir",
        "app-data-dir",
        "use-host-auth",
        "host-bridge-url",
        "cli-dir-name",
        "csrf-token",
        "release-base-url",
        "bg-updater",
        "hub",
        "hub-port",
        "remote-agent",
        "remote-control",
        "server",
        "no-server",
        "auth",
        "account",
        "data-dir",
        "home",
    ] {
        for arg in [
            format!("--{name}=x"),
            format!("-{}", name.replace('-', "_")),
            format!("--{}=x", name.to_uppercase().replace('-', "_")),
        ] {
            c.set.profiles.get_mut("primary").unwrap().args = vec![arg.clone()];
            assert!(c.set.signed_in("primary", Some("a")).is_none(), "{arg}");
        }
    }
    for arg in [
        "login",
        "logout",
        "server",
        "mic-serve",
        "install",
        "update",
        "remote-control",
    ] {
        c.set.profiles.get_mut("primary").unwrap().args = vec!["--".into(), arg.into()];
        assert!(c.set.signed_in("primary", Some("a")).is_none(), "{arg}");
    }
    c.set.profiles.get_mut("primary").unwrap().args = vec!["--verbose".into()];
    let signed = c.set.signed_in("primary", Some("a")).unwrap();
    assert_eq!(signed["env"]["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"], "true");
    assert!(signed["env"].get("OPENAI_API_KEY").is_none());
}

#[test]
fn codex_socket_budget_counts_utf8_and_the_entire_control_suffix() {
    use super::super::layout::{control_socket, home};
    let mut cfg = config();
    let add = json!({"accounts":{"add":{"engine":"codex","name":"新账号"}}});
    for (user, size) in [("bob", 68), ("张三", 71), ("A B", 68), ("普通用户", 77)] {
        // Only calculate these illustrative names. Never access a user path.
        let base = format!(r"X:\Users\{user}\AppData\Local");
        let data = format!(r"{base}\mcp-agent-hub-rust-portable\portable\data");
        assert_eq!(data.len(), size);
        assert_eq!(
            control_socket(Path::new(&data)),
            Err(Error(409, "account_home_too_long"))
        );
        cfg.account_root = Some(data.into());
        assert_eq!(
            cfg.amend(&cfg.set, &json!({}), &add),
            Err(Error(409, "account_home_too_long"))
        );
        let short = format!(r"{base}\mah-r\portable\data");
        let dir = home(Some(Path::new(&short)), "abcde123456789012345").unwrap();
        assert_eq!(dir.file_name().unwrap(), "cabcd");
        assert_eq!(
            control_socket(&dir).unwrap().to_str().unwrap().len(),
            short.len() + 49
        );
    }
    for prefix in [r"X:\", r"\\?\X:\"] {
        let dir = format!("{prefix}{}", "界".repeat(20));
        assert!(control_socket(Path::new(&format!("{dir}a"))).is_ok());
        assert_eq!(
            control_socket(Path::new(&format!("{dir}ab"))),
            Err(Error(409, "account_home_too_long"))
        );
    }
}

#[test]
fn pending_codex_homes_cannot_collide_or_inherit_another_identity() {
    let cfg = config();
    let id = "abcd0000000000000000";
    let other = "abcd1111111111111111";
    let mut saved =
        json!({"managed_accounts":{(id):{"engine":"codex","name":"A","verified":false}}});
    let first = cfg.overlay(&saved).unwrap();
    assert_eq!(
        first.accounts.accounts[id].home.as_ref().unwrap(),
        &cfg.account_root.as_ref().unwrap().join("cabcd")
    );
    saved["managed_accounts"][other] = json!({"engine":"codex","name":"B","verified":false});
    assert!(cfg.overlay(&saved).is_err());
    saved["managed_accounts"]
        .as_object_mut()
        .unwrap()
        .remove(other);
    let added = cfg
        .amend(
            &first,
            &saved,
            &json!({"accounts":{"add":{"engine":"codex","name":"B"}}}),
        )
        .unwrap();
    let after = cfg.overlay(&added).unwrap();
    assert_eq!(after.accounts.managed.len(), 2);
    assert_eq!(
        after.accounts.accounts[id].home,
        first.accounts.accounts[id].home
    );
    assert!(after.accounts.valid());
    assert!(added["managed_accounts"][id].get("home").is_none());
    let mut moved = cfg;
    moved.account_root = Some(Path::new(r"X:\").join("x".repeat(56)));
    let set = moved.overlay(&added).unwrap();
    assert_eq!(set.accounts.state(id), "home_too_long");
    assert_eq!(
        set.accounts.home(Some(id)),
        Err(Error(409, "account_home_too_long"))
    );
}

#[test]
fn derived_profiles_inherit_without_copying_authority() {
    let c = config();
    let add =
        json!({"create_profile":{"template":"primary","id":"extra","model":"n","name":"测试"}});
    let saved = c.amend(&c.set, &json!({}), &add).unwrap();
    assert!(!saved.to_string().contains("synthetic"));
    let set = c.overlay(&saved).unwrap();
    let mut swapped = config();
    swapped.set.profiles.get_mut("primary").unwrap().engine = "agy".into();
    assert_eq!(
        swapped.overlay(&saved).err(),
        Some(Error(409, "profile_template_conflict"))
    );
    let seen = set.view(&[]);
    assert_eq!(seen["profiles"]["extra"]["template"], "primary");
    assert_eq!(seen["profiles"]["extra"]["model"], "n");
    for hidden in [
        "private",
        "synthetic",
        "CodeX_Home",
        "Cargo.toml",
        "OPENAI_API_KEY",
    ] {
        assert!(!seen.to_string().contains(hidden));
    }
    assert_eq!(c.routing_critic["model"], "private");
    assert_eq!(c.review_backend["model"], "private");
    let signed = set.signed_in("extra", Some("a")).unwrap();
    assert_eq!(
        signed["env"],
        json!({"LANG":"C","CODEX_HOME":env!("CARGO_MANIFEST_DIR")})
    );
    for change in [
        add.clone(),
        json!({"create_profile":{"template":"primary","id":"legacy_bad"}}),
        json!({"create_profile":{"template":"primary","id":"__proto__"}}),
        json!({"create_profile":{"template":"extra","id":"loop"}}),
        json!({"create_profile":{"template":"primary","id":"bad","executable":"another"}}),
        json!({"create_profile":{"template":"primary","id":"bad","args":["--remote"]}}),
        json!({"create_profile":{"template":"primary","id":"bad","model":"--login"}}),
        json!({"profiles":{"extra":{"env":{"invalid=name":"no"}}}}),
        json!({"profiles":{"primary":{"model":"--injected"}}}),
        json!({"remove_profile":"primary"}),
        json!({"routing_critic":{"enabled":true}}),
        json!({"approval":{"review":{"backend":{"headers":{}}}}}),
    ] {
        assert!(c.amend(&set, &saved, &change).is_err(), "{change}");
    }
    let off = c
        .amend(
            &set,
            &saved,
            &json!({"profiles":{"primary":{"enabled":false}}}),
        )
        .unwrap();
    assert!(!c.overlay(&off).unwrap().profiles["extra"].enabled);
    let remove = json!({"remove_profile":"extra"});
    let approved = c
        .amend(&set, &saved, &json!({"approval":{"agent":"extra"}}))
        .unwrap();
    assert_eq!(
        c.amend(&c.overlay(&approved).unwrap(), &approved, &remove),
        Err(Error(409, "profile_in_use"))
    );
    let retired = c.amend(&set, &saved, &remove).unwrap();
    let set = c.overlay(&retired).unwrap();
    assert!(!set.profiles.contains_key("extra"));
    assert!(c.amend(&set, &retired, &add).is_ok());
}

#[test]
fn account_edits_are_atomic_and_cannot_forge_a_login() {
    let c = config();
    let edit = |v| c.amend(&c.set, &json!({}), &json!({"accounts":v}));
    assert!(c
        .overlay(&json!({"approval":{"review":{"enabled":"wrong"}}}))
        .is_err());
    assert!(c
        .overlay(&json!({"approval":{"review":{"extra_headers":{"x":"unknown"}}}}))
        .is_err());
    assert!(c.overlay(&json!({"templates":"invalid"})).is_err());
    let add = edit(json!({"add":{"engine":"codex","name":"工作"}})).unwrap();
    let set = c.overlay(&add).unwrap();
    let id = set.accounts.managed.keys().next().unwrap();
    assert_eq!(set.accounts.state(id), "login_required");
    assert!(set.signed_in("primary", Some(id)).is_none());
    assert!(c
        .amend(
            &set,
            &add,
            &json!({"accounts":{"bindings":{"codex":{"m":id}}}})
        )
        .is_err());
    for bad in [
        json!({"add":{"engine":"codex","name":"First"}}),
        json!({"add":{"engine":"codex","name":"x","home":"local"}}),
        json!({"add":{"engine":"codex","name":"x","verified":true}}),
        json!({"add":{"engine":"other","name":"x"}}),
        json!({"accounts":{"a":{"verified":true}}}),
        json!({"accounts":{"b":{"name":"FIRST"}}}),
        json!({"login":"a"}),
        json!({"bindings":{"agy":{"n":"a"}}}),
        json!({"bindings":{"codex":{"n":"a"}}}),
        json!({"weights":{"codex":{"default":1}}}),
        json!({"pools":{"codex":[]}}),
        json!({"policies":{"codex":{"m":"weighted_random"}},"weights":{"codex":{"a":0,"b":0}}}),
        json!({"clear_cooldown":{"engine":"codex","member":"a","model":"scope"}}),
    ] {
        assert!(edit(bad.clone()).is_err(), "{bad}");
    }
    let bind =
        edit(json!({"bindings":{"codex":{"n":"a"}},"policies":{"codex":{"n":null}}})).unwrap();
    let set = c.overlay(&bind).unwrap();
    assert_eq!(set.accounts.bound("codex", Some("n")).unwrap(), "a");
    let mut disable = json!({"accounts":{"accounts":{"a":{"enabled":false}}}});
    assert_eq!(
        c.amend(&set, &bind, &disable),
        Err(Error(409, "account_bound"))
    );
    disable["accounts"]["bindings"] = json!({"codex":{"n":null}});
    let off = c.amend(&set, &bind, &disable).unwrap();
    assert_eq!(c.overlay(&off).unwrap().accounts.state("a"), "disabled");
}

#[test]
fn clearing_is_scoped_durable_and_does_not_erase_new_quota_events() {
    let c = config();
    let change =
        json!({"accounts":{"clear_cooldown":{"engine":"agy","member":"default","model":"M-high"}}});
    let saved = c.amend(&c.set, &json!({}), &change).unwrap();
    let set = c.overlay(&saved).unwrap();
    let mut q = Quota {
        engine: "agy".into(),
        account: DEFAULT.into(),
        model: Some("m-low".into()),
        at_ms: now_ms() - 1000,
        until_ms: Some(now_ms() + 60_000),
        ..Default::default()
    };
    assert!(set.view(&[q.clone()])["accounts"]["resting"]
        .as_array()
        .unwrap()
        .is_empty());
    q.model = Some("other".into());
    assert!(set.accounts.until(&q) > 0);
    let all = c
        .amend(
            &set,
            &saved,
            &json!({"accounts":{"clear_cooldown":{"engine":"agy","member":"default"}}}),
        )
        .unwrap();
    let set = c.overlay(&all).unwrap();
    assert_eq!(set.accounts.until(&q), 0);
    q.at_ms = now_ms() + 1;
    assert!(set.accounts.until(&q) > 0);
}

#[test]
fn rates_require_fresh_comparable_data_and_charge_inflight_work() {
    let c = config();
    let a = &c.set.accounts;
    let pick = |busy| {
        a.choose("codex", Some("n"), None, &[], |id| {
            if id == "b" {
                busy
            } else {
                0
            }
        })
        .unwrap()
        .unwrap()
    };
    let now = now_ms();
    let rows = json!([{"engine":"codex","account":"a","at_ms":now,"primary_used_pct":4,"secondary_used_pct":9},
        {"engine":"codex","account":"b","at_ms":now,"primary_used_pct":2,"primary_resets_at_ms":now-1}]);
    a.usage.import(&rows);
    assert_eq!(pick(0), "a");
    let mut session = Session::new("x", "primary", "codex", "work");
    session.account = Some("b".into());
    let rate =
        codex_rate(&json!({"primary":{"usedPercent":6,"resetsAt":now/1000+600},"token":"hidden"}))
            .unwrap();
    let db = rusqlite::Connection::open_in_memory().unwrap();
    a.usage.restore(&db).unwrap();
    a.usage
        .record(&db, &session, &json!({"account_rate":rate}))
        .unwrap();
    assert_eq!(pick(0), "b");
    assert_eq!(pick(1), "a");
    assert!(!a.usage.view(a).to_string().contains("hidden"));
    assert!(codex_rate(&json!({"primary":{"usedPercent":120}})).is_none());
    let a = &c.overlay(&json!({})).unwrap().accounts;
    assert_eq!(a.usage.view(a)["codex"]["b"]["fresh_rate"], true);
    let pool = || a.pools["codex"].iter().collect();
    assert_eq!(
        a.usage
            .balance("codex", pool(), now + 31 * 60000, |_| 0)
            .unwrap(),
        "a"
    );
}

#[test]
fn identity_boundary_codex_rejects_dirty_and_expired_evidence() {
    let db = rusqlite::Connection::open_in_memory().unwrap();
    let a = config().set.accounts;
    let now = now_ms();
    a.usage.restore(&db).unwrap();
    let mut session = Session::new("x", "primary", "codex", "work");
    let record = |s: &Session, rate: Value| {
        a.usage
            .record(&db, s, &json!({"account_rate":rate}))
            .unwrap()
    };
    let good = json!({"at_ms":now,"primary_used_pct":9});
    for id in ["missing", "../other", ""] {
        session.account = Some(id.into());
        record(&session, good.clone());
    }
    session.account = Some("a".into());
    for bad in [
        json!([now, 1, 2, null, null]),
        json!({"at_ms":now}),
        json!({"primary_used_pct":0}),
        json!({"at_ms":now+60000,"primary_used_pct":1}),
        json!({"at_ms":now,"primary_used_pct":-1}),
        json!({"at_ms":now,"primary_used_pct":1,"account":"b"}),
        json!({"at_ms":now,"primary_used_pct":1,"token":"hidden"}),
        json!({"at_ms":now,"primary_used_pct":1,"secondary_resets_at_ms":now+60000}),
    ] {
        record(&session, bad);
    }
    assert_eq!(
        db.query_row("SELECT count(*) FROM codex_account_rates", [], |r| r
            .get::<_, i64>(0))
            .unwrap(),
        0
    );
    assert_eq!(a.usage.view(&a), json!({}));
    record(
        &session,
        json!({"at_ms":now-1000,"primary_used_pct":50,"primary_resets_at_ms":now-1}),
    );
    record(&session, json!({"at_ms":now-2000,"primary_used_pct":0}));
    record(&session, json!({"at_ms":now-1000,"primary_used_pct":0}));
    db.execute(
        "INSERT INTO codex_account_rates(account,at_ms,primary_used_pct) VALUES('b',?,101)",
        [now],
    )
    .unwrap();
    let b = config().set.accounts;
    b.usage
        .import(&json!([{"engine":"codex","account":"a","at_ms":now-3000,"primary_used_pct":1}]));
    b.usage.restore(&db).unwrap();
    let view = b.usage.view(&b);
    assert_eq!(view["codex"]["a"]["fresh_rate"], false);
    assert_eq!(view["codex"]["a"]["primary_used_pct"], 50.0);
    assert!(view["codex"]["b"].is_null());
    db.execute_batch("PRAGMA query_only=ON").unwrap();
    assert!(b
        .usage
        .record(&db, &session, &json!({"account_rate":good}))
        .is_err());
    assert_eq!(b.usage.view(&b), view);
}

#[test]
fn agy_usage_restart_preserves_the_window_and_default_identity_timeout() {
    let db = rusqlite::Connection::open_in_memory().unwrap();
    let now = now_ms();
    let ids = [DEFAULT.to_string(), "b".to_string()];
    let pick = |meter: &Usage, at| {
        meter
            .balance("agy", ids.iter().collect(), at, |_| 0)
            .unwrap()
            .clone()
    };
    let mut s = Session::new("x", "test", "agy", "work");
    let before = Usage::default();
    before.restore(&db).unwrap();
    let record = |u: &Usage, s: &Session, n: u64| {
        u.record(
            &db,
            s,
            &json!({"account_tokens":[[1,n],[1,n],[1,5],[-1,500],[2,0],[3,u64::MAX]]}),
        )
        .unwrap()
    };
    record(&before, &s, 110);
    s.account = Some("b".into());
    record(&before, &s, 20);
    assert_eq!(pick(&before, now_ms()), "b");
    drop(before);
    let restored = Usage::default();
    restored.restore(&db).unwrap();
    assert_eq!(pick(&restored, now_ms()), "b");
    assert_eq!(pick(&restored, now + 11 * 60_000), DEFAULT);
    let mut named = s.clone();
    named.account = Some("a".into());
    record(&restored, &named, 110);
    let named_ids = ["a".to_string(), "b".to_string()];
    let named_pick = |hours: i64| {
        restored
            .balance(
                "agy",
                named_ids.iter().collect(),
                now + hours * 3_600_000,
                |_| 0,
            )
            .unwrap()
            .clone()
    };
    assert_eq!(named_pick(4), "b");
    assert_eq!(named_pick(6), "a");
    db.execute(
        "UPDATE agy_account_steps SET at_ms=? WHERE account='b'",
        [now - 6 * 3_600_000],
    )
    .unwrap();
    let again = Usage::default();
    again.restore(&db).unwrap();
    record(&again, &s, 20);
    assert_eq!(pick(&again, now_ms()), DEFAULT);
    record(&again, &s, 30);
    assert_eq!(pick(&again, now_ms()), "b");
    assert_eq!(
        db.query_row("SELECT COUNT(*) FROM agy_account_steps", [], |r| r
            .get::<_, i64>(0))
            .unwrap(),
        3
    );
    let failed = Usage::default();
    db.execute_batch("PRAGMA query_only=ON").unwrap();
    s.account = None;
    assert!(failed
        .record(&db, &s, &json!({"account_tokens":[[2,1]]}))
        .is_err());
    assert_eq!(failed.view(&Accounts::default()), json!({}));
}

#[test]
fn planner_rescans_do_not_double_count_or_replace_a_newer_reading() {
    let c = config();
    let meter = &c.set.accounts.usage;
    let db = rusqlite::Connection::open_in_memory().unwrap();
    meter.restore(&db).unwrap();
    let pool = || c.set.accounts.pools["codex"].iter().collect();
    let pick = |n| {
        meter
            .balance("agy", pool(), now_ms(), |id| if id == "b" { n } else { 0 })
            .unwrap()
    };
    let mut s = Session::new("x", "test", "agy", "work");
    let step=agy_tokens(&json!({"step_index":1,"usage":{"input_tokens":100,"cache_read_tokens":10,"output_tokens":5}})).unwrap();
    assert_eq!(step, (1, 115));
    s.account = Some("a".into());
    meter
        .record(&db, &s, &json!({"account_tokens":[step,step,[1,2]]}))
        .unwrap();
    assert_eq!(pick(0), "a");
    s.account = Some("b".into());
    meter
        .record(&db, &s, &json!({"account_tokens":[[0,100]]}))
        .unwrap();
    assert_eq!(pick(0), "b");
    assert_eq!(pick(1), "a");
    meter
        .record(&db, &s, &json!({"account_tokens":[[0,120]]}))
        .unwrap();
    assert_eq!(pick(0), "a");
}

#[test]
fn a_broken_template_profile_never_blocks_an_unaffected_account_login() {
    use std::sync::atomic::{AtomicU64, Ordering};
    #[derive(Clone, Copy, Debug)]
    enum Broken {
        MissingTemplate,
        SameName,
        EngineChanged,
        RetiredModel,
    }
    struct Scratch(std::path::PathBuf);
    impl Drop for Scratch {
        fn drop(&mut self) {
            let _ = std::fs::remove_dir_all(&self.0);
        }
    }
    static SEQ: AtomicU64 = AtomicU64::new(0);
    for case in [
        Broken::MissingTemplate,
        Broken::SameName,
        Broken::EngineChanged,
        Broken::RetiredModel,
    ] {
        let root = std::env::temp_dir().join(format!(
            "hub-login-fixture-{:x}-{:x}",
            std::process::id(),
            SEQ.fetch_add(1, Ordering::Relaxed)
        ));
        let _scratch = Scratch(root.clone());
        std::fs::create_dir(&root).unwrap();
        let data = root.join("data");
        std::fs::create_dir(&data).unwrap();
        std::fs::write(data.join("hub.lock"), "").unwrap();
        let exe = root.join("agy.exe");
        std::fs::write(&exe, "synthetic").unwrap();
        let base = json!({"engine":"agy","executable":exe,"cwd":root,"home":root,"model":"base-model","models":["alt-model"]});
        let base_file =
            json!({"v":1,"actor":"owner","token":"0123456789abcdef","profiles":{"base":base}});
        let mut setup = Config::parse(base_file.to_string().as_bytes()).unwrap();
        setup.account_root = Some(data.clone());
        let created = setup
            .amend(
                &setup.set,
                &json!({}),
                &json!({"create_profile":{"id":"copy","template":"base","model":"alt-model"}}),
            )
            .unwrap();
        let mut saved = setup
            .amend(
                &setup.set,
                &created,
                &json!({"accounts":{"add":{"engine":"agy","name":"synthetic"}}}),
            )
            .unwrap();
        let id = saved["managed_accounts"]
            .as_object()
            .unwrap()
            .keys()
            .next()
            .unwrap()
            .clone();
        let mut profiles = serde_json::Map::new();
        profiles.insert("base".into(), base.clone());
        match case {
            Broken::MissingTemplate => {
                saved["templates"]["copy"]["profile"] = json!("gone");
                saved["approval"] = json!({"agent":"copy"});
            }
            Broken::SameName => {
                profiles.insert("copy".into(), base.clone());
            }
            Broken::EngineChanged => {
                saved["templates"]["copy"]["engine"] = json!("codex");
            }
            Broken::RetiredModel => {
                saved["profiles"]["copy"]["model"] = json!("retired-model");
            }
        }
        let file = json!({"v":1,"actor":"owner","token":"0123456789abcdef","profiles":profiles});
        let profile = root.join("profile.json");
        std::fs::write(&profile, file.to_string()).unwrap();
        let mut cfg = Config::parse(file.to_string().as_bytes()).unwrap();
        cfg.account_root = Some(data.clone());
        if matches!(case, Broken::RetiredModel) {
            let strict = cfg.overlay(&saved).unwrap();
            assert!(!strict.profiles["copy"].enabled);
            assert_eq!(strict.profiles["copy"].model.as_deref(), Some("base-model"));
        } else {
            // The strict write path still rejects the broken reference.
            assert_eq!(
                cfg.overlay(&saved).err(),
                Some(Error(409, "profile_template_conflict")),
                "{case:?}"
            );
        }
        let set = cfg.load_settings(&saved).unwrap();
        assert!(set.accounts.managed.contains_key(&id) && set.profiles["base"].enabled);
        assert_eq!(set.accounts.accounts[&id].engine, "agy");
        if matches!(case, Broken::RetiredModel) {
            assert!(!set.profiles["copy"].enabled);
            assert_eq!(set.profiles["copy"].model.as_deref(), Some("base-model"));
        } else {
            assert!(!set.profiles.contains_key("copy"), "{case:?}");
        }
        if matches!(case, Broken::MissingTemplate) {
            // The broken reference must not keep its review grant.
            assert!(set.approval.agent.is_none());
        }
        let db = rusqlite::Connection::open(data.join("runtime.db")).unwrap();
        db.execute_batch(
            "CREATE TABLE settings(id INTEGER, body TEXT);CREATE TABLE sessions(archived INTEGER);",
        )
        .unwrap();
        db.execute("INSERT INTO settings VALUES(1,?)", [saved.to_string()])
            .unwrap();
        let before: String = db
            .query_row("SELECT body FROM settings", [], |r| r.get(0))
            .unwrap();
        let idle = |_: &std::path::Path,
                    _: &std::path::Path,
                    _: &std::collections::HashMap<String, String>| Ok(());
        assert_eq!(
            local::maintain(&profile, &data, &id, |_, _, _| false, idle),
            Err(Error(403, "local_confirmation_required")),
            "{case:?}"
        );
        let after: String = db
            .query_row("SELECT body FROM settings", [], |r| r.get(0))
            .unwrap();
        assert_eq!(before, after, "{case:?}");
    }
}

#[test]
fn account_launch_overrides_preserve_isolation() {
    let c = config();
    let launch = |spawn: Value| c.set.launch_profile("primary", Some("a"), &spawn);
    assert!(launch(json!({"env":{"codex_home":"elsewhere"}})).is_none());
    assert!(launch(json!({"env":{"OPENAI_API_KEY":"synthetic"}})).is_none());
    assert!(launch(json!({"extra_args":["--home=elsewhere"]})).is_none());
    let profile = launch(json!({"env":{"LANG":"C.UTF-8"},"extra_args":["--verbose"]})).unwrap();
    assert_eq!(profile["env"]["LANG"], "C.UTF-8");
    assert_eq!(profile["env"]["CODEX_HOME"], env!("CARGO_MANIFEST_DIR"));
    assert_eq!(profile["args"][0], "--verbose");
}
