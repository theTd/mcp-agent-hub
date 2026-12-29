//! Where an engine may work, and which settings of a start it honours.
use super::*;

fn refused(r: &mut Rig, cid: &str, extra: Value) -> &'static str {
    let got = r.call("parent", cid, "spawn_subagent", None, task(extra));
    got.unwrap_err().1
}

#[test]
fn an_extra_root_is_a_plain_local_folder_that_holds_no_secrets() {
    within(|base| {
        let base = base.canonicalize().unwrap();
        let plain = |path: PathBuf| path.display().to_string().replace(r"\\?\", "");
        let new = |name: &str| {
            fs::create_dir_all(base.join(name)).unwrap();
            plain(base.join(name))
        };
        let (cwd, more) = (new("home/work"), new("more"));
        let secrets = ["home/.ssh/keys", "home/.codex", "home/AppData/Local"].map(new);
        let windows = env::var("SystemRoot").unwrap();
        let mut c = config();
        c["profiles"]["w"]["cwd"] = json!(cwd);
        c["profiles"]["w"]["home"] = json!(plain(base.join("home")));
        c["profiles"]["w"]["roots"] = json!([plain(base.clone()), windows]);
        rig(c, |r| {
            let holder = plain(base.join("home"));
            let mut bad = vec![
                holder,
                plain(base.clone()),
                windows.clone(),
                format!("{windows}/System32"),
                format!(r"\\?\{more}"),
                format!(r"\\localhost\{}", more.replace(':', "$")),
                "more".into(),
                more[2..].to_owned(),
                format!("{more}/none"),
            ];
            bad.extend(secrets);
            for (n, root) in bad.iter().enumerate() {
                let code = refused(r, &format!("b{n}"), json!({"extra_roots":[root]}));
                assert_eq!(code, "cwd_not_allowed", "{root}");
            }
            let many = (0..9).map(|n| new(&format!("many/{n}")));
            let many = many.collect::<Vec<_>>();
            assert_eq!(refused(r, "m", json!({"extra_roots":many})), "invalid");
            // Named twice or by another spelling, it is still one folder.
            let upper = more.to_uppercase();
            let v = json!({"extra_roots":[more, upper, cwd, format!("{more}/")]});
            let sid = r.spawn("ok", v);
            assert_eq!(r.session(&sid).spawn["extra_roots"], json!([more]));
            r.spawn("eight", json!({"extra_roots":many[..8]}));
        });
    });
}

#[test]
fn a_folder_that_has_changed_stops_a_waiting_start() {
    within(|base| {
        let base = base.canonicalize().unwrap();
        let more = base.join("more");
        fs::create_dir(&more).unwrap();
        let name = more.display().to_string().replace(r"\\?\", "");
        let mut c = config();
        c["profiles"]["w"]["roots"] = json!([base.display().to_string().replace(r"\\?\", "")]);
        rig(c, |r| {
            let a = r.spawn("a", json!({}));
            r.running(&a);
            let b = r.spawn("b", json!({"extra_roots":[name]}));
            let c = r.spawn("c", json!({}));
            fs::remove_dir(&more).unwrap();
            r.finish(&a, "A");
            r.running(&c);
            let s = r.session(&b);
            assert!(s.archived);
            assert_eq!(s.error_detail.as_deref(), Some("cwd_not_allowed"));
            assert!(!r
                .dir
                .join("runs")
                .join(&s.binding.session_instance)
                .exists());
        });
    });
}

#[test]
fn a_threshold_has_the_unit_and_the_range_of_its_engine() {
    let mut c = config();
    for engine in ["omp", "claude", "codex", "doubao"] {
        let mut profile = c["profiles"]["x"].clone();
        profile["engine"] = json!(engine);
        c["profiles"][engine] = profile;
    }
    rig(c, |r| {
        let plan = |engine: &str, extra: Value| {
            let mut payload = task(extra);
            payload["agent_type"] = json!(engine);
            r.rt.plan("parent", &payload, &[])
                .map(|s| s.spawn)
                .map_err(|e| e.1)
        };
        let limit =
            |unit: &str, value: i64| json!({"compaction_threshold":{"unit":unit,"value":value}});
        for (engine, unit, value, expected) in [
            ("omp", "percent", 1, None),
            ("omp", "percent", 99, None),
            ("omp", "tokens", 1000, None),
            ("omp", "tokens", 999, Some("invalid")),
            ("omp", "percent", 100, Some("invalid")),
            ("omp", "percent", 0, Some("invalid")),
            ("omp", "turns", 5, Some("invalid")),
            ("claude", "percent", 80, None),
            ("claude", "tokens", 90_000, Some("setting_unsupported")),
            ("codex", "tokens", 90_000, None),
            ("codex", "percent", 80, Some("setting_unsupported")),
            ("doubao", "percent", 80, Some("setting_unsupported")),
        ] {
            let got = plan(engine, limit(unit, value));
            assert_eq!(
                got.as_ref().err().copied(),
                expected,
                "{engine} {unit} {value}"
            );
            if let Ok(spawn) = got {
                assert_eq!(spawn["compaction_threshold"]["value"], value);
            }
        }
        let web = |url: &str| json!({"mcp_servers":{"web":{"url":url}}});
        for engine in ["doubao", "claude"] {
            assert!(plan(engine, web("http://127.0.0.1:9/mcp")).is_ok());
            assert!(plan(engine, web("https://h/mcp")).is_ok());
        }
    });
}

#[test]
fn no_engine_works_beside_the_credentials_of_the_hub() {
    within(|base| {
        let base = base.canonicalize().unwrap();
        let plain = |path: PathBuf| path.display().to_string().replace(r"\\?\", "");
        for name in ["hub", "work/deep"] {
            fs::create_dir_all(base.join(name)).unwrap();
        }
        let file = base.join("hub/profile.json");
        fs::write(&file, "{}").unwrap();
        let mut c = config();
        c["profiles"]["w"]["cwd"] = json!(plain(base.join("work")));
        c["profiles"]["w"]["roots"] = json!([plain(base.clone())]);
        rig(c, |r| {
            r.rt.secret = Some(file.clone());
            for (n, extra) in [
                json!({"cwd":plain(base.clone())}),
                json!({"cwd":plain(base.join("hub"))}),
                json!({"extra_roots":[plain(base.join("hub"))]}),
            ]
            .into_iter()
            .enumerate()
            {
                assert_eq!(refused(r, &format!("b{n}"), extra), "cwd_not_allowed");
            }
            // A neighbour of that folder is as good as any other.
            let v = json!({"cwd":plain(base.join("work/deep")),"extra_roots":[plain(base.join("work"))]});
            let sid = r.spawn("ok", v);
            r.running(&sid);
            let context = judge::context(&r.session(&sid), Some(&r.rt.set), &r.rt.data);
            assert!(context.to_string().contains("engine_private"));
        });
    });
}

#[cfg(windows)]
#[test]
fn a_junction_inside_the_same_root_cannot_replace_a_planned_directory() {
    use std::os::windows::process::CommandExt;
    within(|dir| {
        let base = dir.canonicalize().unwrap();
        let plain = |p: &Path| p.display().to_string().replace(r"\\?\", "");
        let cwd = base.join("planned");
        let other = base.join("other");
        fs::create_dir(&cwd).unwrap();
        fs::create_dir(&other).unwrap();
        let mut c = config();
        c["profiles"]["w"]["cwd"] = json!(plain(&cwd));
        c["profiles"]["w"]["roots"] = json!([plain(&base)]);
        rig(c, |r| {
            let mut s = r.rt.plan("parent", &task(json!({})), &[]).unwrap();
            fs::rename(&cwd, base.join("before")).unwrap();
            let cmd = PathBuf::from(env::var_os("SystemRoot").unwrap()).join(r"System32\cmd.exe");
            let made = std::process::Command::new(cmd)
                .creation_flags(0x08000000)
                .current_dir(plain(&base))
                .args(["/d", "/c", "mklink", "/J", "planned", "other"])
                .output()
                .unwrap();
            assert!(made.status.success(), "{made:?}");
            assert_eq!(cwd.canonicalize().unwrap(), other);
            let results = [
                r.rt.revalidate(&mut s, true),
                r.rt.revalidate(&mut s, false),
                r.rt.root(&r.rt.set.profiles["w"], &plain(&cwd)).map(drop),
            ];
            assert_eq!(cwd.canonicalize().unwrap(), other);
            fs::remove_dir(&cwd).unwrap();
            assert!(results.iter().all(Result::is_err), "{results:?}");
        });
    });
}

#[test]
fn registered_panels_honour_only_checked_roots() {
    within(|base| {
        let more = base.join("more files");
        fs::create_dir(&more).unwrap();
        let more = more
            .canonicalize()
            .unwrap()
            .display()
            .to_string()
            .replace(r"\\?\", "");
        for engine in ["agy", "kimi"] {
            let mut c = config();
            c["profiles"]["w"]["engine"] = json!(engine);
            c["profiles"]["w"]["roots"] = json!([more]);
            c["profiles"]["w"]["executable"] = json!(env::current_exe().unwrap());
            c["profiles"]["w"]["home"] = json!(base);
            for arg in ["--add-dir", "--add-dir=outside", "-add_dir=outside"] {
                let mut bad = c.clone();
                bad["profiles"]["w"]["args"] = json!([arg]);
                assert!(Config::parse(bad.to_string().as_bytes()).is_err());
            }
            rig(c, |r| {
                let profiles = r.rt.profiles("parent", None).unwrap();
                let p = profiles["profiles"]
                    .as_array()
                    .unwrap()
                    .iter()
                    .find(|p| p["id"] == "w")
                    .unwrap();
                assert_eq!(
                    p["capabilities"]["user_rules_can_skip_hub_cards"],
                    matches!(engine, "kimi" | "agy")
                );
                let mut s =
                    r.rt.plan("parent", &task(json!({"extra_roots":[more,more]})), &[])
                        .unwrap();
                assert_eq!(s.spawn["extra_roots"], json!([more]));
                r.rt.revalidate(&mut s, true).unwrap();
                let profile = r.rt.set.signed_in("w", s.account.as_deref()).unwrap();
                let mut adapter = engines::create(engine).unwrap();
                // Inspect the registered adapter's launch request. No CLI is started.
                let request = adapter
                    .launch(&profile, &s.spawn, &r.rt.runs, &s.binding)
                    .unwrap();
                let actual = request
                    .argv
                    .iter()
                    .filter(|arg| arg.starts_with("--add-dir"))
                    .collect::<Vec<_>>();
                assert_eq!(actual, vec![&format!("--add-dir={more}")]);
            });
        }
    });
}
