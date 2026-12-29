//! Answers that nobody was asked for, and what a person sees instead.
use super::*;

const REVIEW: &str = r#"{"review":{"enabled":true},"agent":"x"}"#;

fn rule(id: &str, effect: &str, argv: &[&str], uses: i64) -> Value {
    json!({"rule_id":id,"effect":effect,"argv":argv,"remaining":uses})
}
impl Rig<'_> {
    fn open(&self, sid: &str) -> Request {
        self.session(sid).request.unwrap()
    }
    fn view(&self, sid: &str) -> Value {
        self.rt.store.show(&self.session(sid)).unwrap()
    }
    fn approvals(&self, sid: &str) -> Value {
        self.rt.store.approvals("parent", sid).unwrap()
    }
    fn rules(&mut self, cid: &str, sid: &str, rules: Value) -> Result<Value> {
        self.call(
            "parent",
            cid,
            "configure_approvals",
            Some(sid),
            json!({"rules":rules}),
        )
    }
    fn answer(&mut self, cid: &str, sid: &str, payload: Value) -> Result<Value> {
        let target = json!({"session_id":sid,"request_id":self.open(sid).request_id});
        self.rt.command(
            "parent",
            Command {
                v: 1,
                command_id: cid.into(),
                action: "respond_to_subagent".into(),
                target,
                payload,
            },
        )
    }
}

#[test]
fn a_rule_answers_once_and_then_the_caller_is_asked() {
    rig(config(), |r| {
        let sid = r.spawn("a", json!({}));
        r.running(&sid);
        let foreign = r.call(
            "other",
            "1",
            "configure_approvals",
            Some(&sid),
            json!({"rules":[]}),
        );
        assert_eq!(foreign, Err(UNKNOWN));
        for bad in [
            json!({}),
            json!({"approval_mode":"bypass"}),
            json!({"rules":[{"argv":["x"]}]}),
        ] {
            assert_eq!(
                r.call("parent", "1", "configure_approvals", Some(&sid), bad),
                Err(INVALID)
            );
        }
        assert!(!r.session(&sid).judged);
        let rules = json!([
            rule("yes", "approve", &["echo", "one"], 1),
            rule("no", "deny", &["echo", "two"], 5)
        ]);
        r.rules("2", &sid, rules).unwrap();

        r.report(&sid, card("c1", "echo one"));
        r.until("the rule to approve", |r| r.open(&sid).claim.is_some());
        let req = r.open(&sid);
        let claim = req.claim.unwrap();
        assert_eq!(
            (claim.actor.as_str(), claim.decision.as_str()),
            (REVIEWER, "approve")
        );
        assert_eq!((req.held, &req.advice["rule_id"]), (true, &json!("yes")));
        assert_eq!(
            (&r.view(&sid)["state"], r.times(&sid, "answer_claimed")),
            (&json!("waiting"), 1)
        );
        // Nobody can answer it a second time, and the terminal alone proves nothing.
        assert_eq!(
            r.answer("3", &sid, json!({"decision":"approve"})),
            Err(Error(409, "already_resolved"))
        );
        assert_eq!(r.approvals(&sid)["audit"][0]["state"], "claimed");
        r.report(&sid, json!({"resolved":{"call_id":"c1","approved":true}}));
        let audit = &r.approvals(&sid)["audit"][0];
        assert_eq!(
            (&audit["state"], &audit["source"]),
            (&json!("confirmed"), &json!("rule"))
        );

        r.report(&sid, card("c2", "echo two"));
        r.until("the rule to deny", |r| r.open(&sid).claim.is_some());
        let deny_claim = r.open(&sid).claim.unwrap();
        assert_eq!(
            (deny_claim.actor.as_str(), deny_claim.decision.as_str()),
            (REVIEWER, "deny")
        );
        let first_turn = r.session(&sid).binding.turn_id;
        r.report(
            &sid,
            json!({
                "resolved": {
                    "call_id": "c2",
                    "approved": false,
                    "feedback_text": "Tool request denied. Reason: not this one"
                },
                "final_response": "denied"
            }),
        );
        r.until("rule denial feedback turn", |r| {
            let s = r.session(&sid);
            s.binding.turn_id != first_turn
                && s.status == Status::Running
                && r.times(&sid, "feedback_started") == 1
        });
        assert_eq!(
            r.rt.store
                .receipt(REVIEWER, &deny_claim.command_id, None)
                .unwrap()
                .unwrap()["feedback"],
            "unconfirmed"
        );
        r.finish(&sid, "heard not this one");
        assert_eq!(
            r.rt.store
                .receipt(REVIEWER, &deny_claim.command_id, None)
                .unwrap()
                .unwrap()["feedback"],
            "delivered"
        );
        r.call(
            "parent",
            "next",
            "send_to_subagent",
            Some(&sid),
            json!({"text":"go on"}),
        )
        .unwrap();
        r.running(&sid);

        // The one use is spent.
        r.report(&sid, card("c3", "echo one"));
        r.until("the caller to be asked", |r| r.view(&sid)["state"] == "ask");
        let req = r.open(&sid);
        assert!(!req.held && req.claim.is_none());
        assert_eq!(
            (&req.advice["action"], req.advice["reason"].is_string()),
            (&json!("ask"), true)
        );
        let permit = json!({"option_index":1,"approval_principle":"printing is fine"});
        r.answer("4", &sid, permit).unwrap();
        // Nothing follows from a permit before the engine has confirmed it.
        assert_eq!(r.approvals(&sid)["principles"], json!([]));
        r.report(
            &sid,
            json!({"resolved":{"call_id":"c3","approved":true},"final_response":"ok"}),
        );
        // It knows the program that the card would run.
        let principle = &r.approvals(&sid)["principles"][0];
        assert_eq!(
            (&principle["decision"], &principle["match"]["program"]),
            (&json!("permit"), &json!("echo"))
        );
        assert_eq!(r.receipt("4")["state"], "confirmed");
        let audit = &r.approvals(&sid)["audit"][0];
        assert_eq!(
            (&audit["source"], &audit["actor"]),
            (&json!("answer"), &json!("parent"))
        );
    });
}

#[test]
fn a_refused_key_returns_the_use_and_asks() {
    rig(config(), |r| {
        let sid = r.spawn("a", json!({}));
        r.running(&sid);
        r.rules("1", &sid, json!([rule("yes", "approve", &["gone"], 1)]))
            .unwrap();
        r.report(&sid, card("c1", "gone"));
        r.until("the caller to be asked", |r| r.view(&sid)["state"] == "ask");
        assert_eq!(
            (r.times(&sid, "input_refused"), r.session(&sid).input_count),
            (1, 0)
        );
        let view = r.approvals(&sid);
        assert_eq!(
            (&view["rules"][0]["remaining"], &view["audit"][0]["state"]),
            (&json!(1), &json!("refused"))
        );
        assert_eq!(r.open(&sid).advice["action"], "ask");
        assert_eq!(r.open(&sid).advice["reason"], "input_refused");
        assert_eq!(r.times(&sid, "approval_published"), 1);
        assert!(!r.open(&sid).principle_required);
        // The same card is never tried again.
        for _ in 0..5 {
            r.rt.pump().unwrap();
        }
        assert_eq!(r.times(&sid, "answer_claimed"), 1);
    });
}

#[test]
fn a_person_overtakes_the_policy_and_an_incomplete_card_skips_it() {
    rig(config(), |r| {
        let sid = r.spawn("a", json!({}));
        r.running(&sid);
        r.rules(
            "1",
            &sid,
            json!([rule("yes", "approve", &["echo", "one"], 9)]),
        )
        .unwrap();
        let mut cut = card("c1", "echo one");
        cut["request"]["incomplete_command"] = json!(true);
        r.report(&sid, cut);
        assert_eq!(r.view(&sid)["state"], "ask");
        r.report(&sid, json!({"request":null}));

        // Commit the held card, then answer before the policy has looked at it.
        let mut s = r.session(&sid);
        let mut req: Request =
            serde_json::from_value(card("c2", "echo one")["request"].clone()).unwrap();
        (req.request_id, req.session_id, req.held) = (id("request-"), sid.clone(), true);
        req.root_pid = s.pid.unwrap();
        s.request = Some(req);
        r.rt.store
            .save(&mut s, "approval_requested", json!({}), None, None)
            .unwrap();
        assert_eq!(r.view(&sid)["state"], "waiting");
        r.answer(
            "2",
            &sid,
            json!({"decision":"deny","custom_input":"not in this folder"}),
        )
        .unwrap();
        r.report(&sid, json!({"resolved":{"call_id":"c2","approved":false}}));
        assert_eq!(
            (&r.receipt("2")["state"], r.times(&sid, "answer_claimed")),
            (&json!("confirmed"), 1)
        );
        let view = r.approvals(&sid);
        assert_eq!(
            (
                &view["rules"][0]["remaining"],
                &view["principles"][0]["text"]
            ),
            (&json!(9), &json!("not in this folder"))
        );
        let principle = view["principles"][0]["principle_id"].clone();
        let revoke = json!({"revoke_principles":[principle]});
        r.call(
            "parent",
            "3",
            "configure_approvals",
            Some(&sid),
            revoke.clone(),
        )
        .unwrap();
        assert_eq!(r.approvals(&sid)["principles"], json!([]));
        assert_eq!(
            r.call("parent", "4", "configure_approvals", Some(&sid), revoke),
            Err(STALE)
        );
    });
}

#[test]
fn a_restart_never_repeats_an_unattended_answer() {
    within(|dir| {
        let mut c = config();
        c["approval"] = serde_json::from_str(REVIEW).unwrap();
        let sid = {
            let mut rt = start(&c, dir);
            let mut r = Rig { rt: &mut rt, dir };
            let sid = r.spawn("a", json!({"approval_reviewer":true}));
            r.running(&sid);
            assert!(r.session(&sid).judged);
            r.rules(
                "1",
                &sid,
                json!([rule("yes", "approve", &["echo", "one"], 9)]),
            )
            .unwrap();
            r.report(&sid, card("c1", "echo one"));
            r.until("the rule to approve", |r| r.open(&sid).claim.is_some());
            sid
        };
        let mut rt = start(&c, dir);
        let r = Rig { rt: &mut rt, dir };
        assert_eq!(r.times(&sid, "answer_claimed"), 1);
        let view = r.approvals(&sid);
        assert_eq!(
            (&view["audit"][0]["state"], &view["rules"][0]["remaining"]),
            (&json!("unconfirmed"), &json!(8))
        );
        assert_eq!(view["approval_reviewer"], true);
    });
}

#[test]
fn a_reviewer_reads_foreign_text_and_so_never_works_unchecked() {
    let mut c = config();
    c["concurrency"] = json!({"default":2});
    c["profiles"]["x"]["bypass_approvals"] = json!(true);
    rig(c, |r| {
        let c = r.rt.reviewer("x", &json!("read this"));
        let v = r.rt.spawn(REVIEWER, &c).unwrap();
        let sid = v["session_id"].as_str().unwrap();
        r.until("the reviewer", |r| {
            let s = r.rt.store.session(REVIEWER, sid).unwrap();
            s.status == Status::Running
        });
        let instance = v["session_instance"].as_str().unwrap();
        let root = r.dir.join("runs").join(instance);
        let read = |name: &str| -> Value {
            serde_json::from_slice(&fs::read(root.join(name)).unwrap()).unwrap()
        };
        assert_eq!(read("spawn.json")["approval_mode"], "ask");
        assert_eq!(read("profile.json")["bypass_approvals"], false);
        // The profile itself keeps what its owner allowed.
        let b = r.spawn("b", json!({"agent_type":"x","approval_mode":"bypass"}));
        assert_eq!(r.session(&b).spawn["approval_mode"], "bypass");
    });
}

#[test]
fn a_replaced_card_keeps_its_answer_open_until_there_is_proof() {
    rig(config(), |r| {
        let sid = r.spawn("a", json!({}));
        r.running(&sid);
        r.rules(
            "0",
            &sid,
            json!([rule("yes", "approve", &["echo", "three"], 9)]),
        )
        .unwrap();
        let ledger = |r: &Rig, cid: &str| {
            let view = r.approvals(&sid);
            let mut rows = view["audit"].as_array().unwrap().iter();
            rows.find(|row| row["command_id"] == cid).unwrap()["state"].clone()
        };
        r.report(&sid, card("c1", "echo one"));
        r.until("the card", |r| r.view(&sid)["state"] == "ask");
        r.answer("1", &sid, json!({"decision":"approve"})).unwrap();
        r.report(&sid, card("c2", "echo two"));
        r.until("the next card", |r| r.view(&sid)["state"] == "ask");
        assert_eq!(r.receipt("1")["state"], "unconfirmed");
        assert_eq!(
            r.say("hold", "send_to_subagent", &sid, "later"),
            Err(Error(409, "transition_pending"))
        );
        assert_eq!(ledger(r, "1"), "unconfirmed");
        // The proof of the first arrives while the second is open.
        r.report(&sid, json!({"resolved":{"call_id":"c1","approved":true}}));
        assert_eq!(r.receipt("1")["state"], "confirmed");
        assert_eq!(ledger(r, "1"), "confirmed");
        assert_eq!(r.open(&sid).call_id, "c2");
        // This time only: a standing word would hold against the rule below.
        let no = json!({"decision":"deny","deny_reason":"not this one","principle_one_off":true});
        r.answer("2", &sid, no).unwrap();
        // Nothing answers the same command again while its last answer is open.
        r.report(&sid, card("c3", "echo three"));
        r.until("the rule", |r| r.open(&sid).claim.is_some());
        let typed = |r: &Rig| r.rt.workers[&r.session(&sid).binding.session_instance].input_count;
        let before = typed(r);
        r.report(&sid, card("c4", "echo three"));
        r.until("the caller to be asked", |r| r.view(&sid)["state"] == "ask");
        assert_eq!(r.open(&sid).advice["reason"], "unconfirmed_repeat");
        assert_eq!(typed(r), before);
        // Proof of the opposite is a failure, and it comes once.
        r.report(&sid, json!({"resolved":{"call_id":"c2","approved":true}}));
        assert_eq!(r.receipt("2")["state"], "failed");
        r.report(&sid, json!({"resolved":{"call_id":"c2","approved":false}}));
        assert_eq!(r.receipt("2")["state"], "failed");
    });
}

#[test]
fn a_person_owes_no_reason_and_a_question_no_principle() {
    rig(config(), |r| {
        let sid = r.spawn("a", json!({}));
        r.running(&sid);
        let mut call = 0;
        let mut ask = |r: &mut Rig, change: Value| {
            call += 1;
            let mut next = card(&format!("c{call}"), "echo one");
            next["request"]["principle_required"] = json!(true);
            merge(&mut next["request"], &change);
            r.report(&sid, next);
            let target = json!({"session_id":sid,"request_id":r.open(&sid).request_id});
            target
        };
        let mut n = 0;
        let mut say = |r: &mut Rig, actor: &str, target: &Value, payload: Value| {
            n += 1;
            let c = Command {
                v: 1,
                command_id: format!("n{n}"),
                action: "respond_to_subagent".into(),
                target: target.clone(),
                payload,
            };
            let got = r.rt.command(actor, c);
            got.map(|v| v["state"].as_str().unwrap().to_owned())
                .map_err(|e| e.1)
        };
        let sent = || Ok("unconfirmed".to_owned());
        let deny = |why: &str| json!({"decision":"deny","deny_reason":why});

        // An agent has to say more, and the first gap is named first.
        let at = ask(r, json!({}));
        let owed = [
            (deny("no"), "principle_required"),
            (json!({"decision":"approve"}), "principle_required"),
            (
                json!({"decision":"deny","approval_principle":"never print here"}),
                "deny_reason_required",
            ),
        ];
        for (payload, code) in owed {
            assert_eq!(say(r, "parent", &at, payload), Err(code));
        }
        // No claim in the payload makes an agent a person.
        let mut claim = deny("no");
        claim["caller"] = json!("person");
        assert_eq!(say(r, "parent", &at, claim), Err("invalid"));
        assert_eq!(r.session(&sid).input_count, 0);
        // The console sends an empty reason for a bare refusal.
        assert_eq!(say(r, "desktop", &at, deny("")), sent());
        assert_eq!(r.approvals(&sid)["principles"], json!([]));
        for word in ["no", "x"] {
            let at = ask(r, json!({}));
            assert_eq!(say(r, "desktop", &at, deny(word)), sent());
        }
        let at = ask(r, json!({}));
        assert_eq!(
            say(r, "desktop", &at, json!({"decision":"approve"})),
            sent()
        );

        // A question may be left without an answer by anyone.
        let question = json!({"options":["answer","deny"],"tool":"question"});
        let at = ask(r, question.clone());
        assert_eq!(say(r, "parent", &at, json!({"decision":"deny"})), sent());
        let at = ask(r, question);
        assert_eq!(say(r, "parent", &at, json!({"answer":"blue"})), sent());
        // It may offer nothing but its own choices, which only a question can have.
        let choices = json!(["staging", "production", "deny"]);
        let form = json!({"options":choices,"details":{"question":true}});
        let at = ask(r, form);
        assert_eq!(json!(r.open(&sid).options), choices);
        assert_eq!(
            say(r, "parent", &at, json!({"decision":"production"})),
            sent()
        );
        let at = ask(r, json!({"options":choices}));
        assert_eq!(r.open(&sid).options, ["deny"]);
        assert_eq!(say(r, "desktop", &at, json!({"decision":"deny"})), sent());

        // Nobody approves what cannot be read, and an unknown option is not offered.
        let at = ask(r, json!({"incomplete_command":true}));
        assert_eq!(
            say(r, "desktop", &at, json!({"decision":"approve"})),
            Err("incomplete_command_cannot_approve")
        );
        let options = json!(["approve", "deny", "approve_session", "approve_always"]);
        let at = ask(r, json!({"options":options}));
        assert_eq!(r.open(&sid).options, ["approve", "deny"]);
        for wide in ["approve_session", "approve_always"] {
            assert_eq!(
                say(r, "desktop", &at, json!({"decision":wide})),
                Err("invalid")
            );
        }
        let scope = json!({"options":options,"details":{"session_scope":"this command"}});
        let at = ask(r, scope);
        assert_eq!(r.open(&sid).options, ["approve", "deny", "approve_session"]);
        assert_eq!(
            say(r, "desktop", &at, json!({"decision":"approve_session"})),
            sent()
        );

        // A reason alone is a refusal. Two different ones are a mistake.
        let at = ask(r, json!({"principle_required":false}));
        let two = json!({"decision":"deny","deny_reason":"one reason","custom_input":"another"});
        assert_eq!(say(r, "parent", &at, two), Err("invalid"));
        let same = json!({"deny_reason":"wrong folder","custom_input":"wrong folder"});
        assert_eq!(say(r, "parent", &at, same), sent());
        assert_eq!(r.open(&sid).claim.unwrap().decision, "deny");
        // Whatever is open, the console of an agent takes no keys.
        let ticket = r.rt.terminal("desktop", &sid, "http://127.0.0.1").unwrap();
        assert_eq!(ticket["input"], false);
    });
}

#[test]
fn the_policy_reads_the_instruction_of_this_turn() {
    rig(config(), |r| {
        let sid = r.spawn("a", json!({"task":"write the file","title":"Report"}));
        r.running(&sid);
        let told = |r: &Rig| {
            let s = r.session(&sid);
            let task = judge::context(&s, None, &r.rt.data)["task"].take();
            assert_eq!(task["turn_id"], json!(s.binding.turn_id));
            assert_eq!(
                (&task["title"], &task["text"]),
                (&json!("Report"), &json!("write the file"))
            );
            task["message"].as_str().unwrap().to_owned()
        };
        assert_eq!(told(r), "write the file");
        r.finish(&sid, "one");
        r.say("m", "send_to_subagent", &sid, "only read from now on")
            .unwrap();
        r.running(&sid);
        assert_eq!(told(r), "only read from now on");
        r.finish(&sid, "two");
        r.act("close", "collect_and_terminate", &sid).unwrap();
        r.until("closed", |r| r.rt.workers.is_empty());
        r.say("again", "resume_subagent", &sid, "delete nothing")
            .unwrap();
        assert_eq!(told(r), "delete nothing");
        // A session from before that was kept has no instruction to rely on.
        r.running(&sid);
        let db = rusqlite::Connection::open(r.dir.join("runtime.db")).unwrap();
        db.execute(
            "UPDATE sessions SET image=json_remove(image,'$.intent')",
            [],
        )
        .unwrap();
        let task = judge::context(&r.session(&sid), None, &r.rt.data)["task"].take();
        assert!(task["turn_id"].is_null() && task["message"].is_null());
    });
}

#[test]
fn only_the_hub_makes_a_reviewer_and_a_reviewer_has_no_tools() {
    let mut c = config();
    c["concurrency"] = json!({"default":3});
    rig(c, |r| {
        let own = r.call(
            "desktop",
            "own",
            "spawn_subagent",
            None,
            task(json!({"toolless":true})),
        );
        assert_eq!(own, Err(INVALID));
        let read = |r: &Rig, v: &Value| -> Value {
            let root = r
                .dir
                .join("runs")
                .join(v["session_instance"].as_str().unwrap());
            serde_json::from_slice(&fs::read(root.join("spawn.json")).unwrap()).unwrap()
        };
        let reviewed = |r: &mut Rig, asks: bool| {
            let c = r.rt.reviewer("x", &json!("read this"));
            let v = r.rt.spawn(REVIEWER, &c).unwrap();
            let sid = v["session_id"].as_str().unwrap().to_owned();
            let state = |r: &Rig| r.rt.store.session(REVIEWER, &sid).unwrap();
            r.until("the reviewer", |r| state(r).status == Status::Running);
            assert_eq!(read(r, &v)["toolless"], true);
            let root = r
                .dir
                .join("runs")
                .join(v["session_instance"].as_str().unwrap());
            let tell = |r: &mut Rig, facts: Value| {
                fs::write(root.join("facts.json"), facts.to_string()).unwrap();
                r.until("the report", |_| !root.join("facts.json").exists());
            };
            if asks {
                tell(r, card("c1", "echo one"));
                assert_eq!(r.rt.store.reviewed(Some(&sid), false), Ok(Some(None)));
            }
            tell(r, json!({"final_response":"verdict"}));
            r.rt.store.reviewed(Some(&sid), false).unwrap()
        };
        assert_eq!(reviewed(r, false), Some(Some("verdict".into())));
        // One that has asked for a tool is not heard, even if it went on without it.
        assert_eq!(reviewed(r, true), Some(None));
        let sid = r.spawn("a", json!({}));
        r.running(&sid);
        let s = json!(r.session(&sid).binding);
        assert!(read(r, &s)["toolless"].is_null());
    });
}

#[test]
fn a_shared_principle_reaches_its_own_batch_only() {
    let mut c = config();
    c["concurrency"]["default"] = json!(4);
    rig(c, |r| {
        let batch = json!({"tasks":[task(json!({})),task(json!({}))]});
        let v = r
            .call("parent", "g", "spawn_subagents", None, batch)
            .unwrap();
        let [a, b] = [0, 1].map(|i| v["members"][i]["session_id"].as_str().unwrap().to_owned());
        let alone = r.spawn("g.9", json!({}));
        for sid in [&a, &b, &alone] {
            r.running(sid);
        }
        let answer = |r: &mut Rig, sid: &str, call: &str, payload: Value| {
            r.report(sid, card(call, "echo one"));
            let approved = payload["decision"] == "approve";
            r.answer(call, sid, payload).unwrap();
            r.report(
                sid,
                json!({"resolved":{"call_id":call,"approved":approved}}),
            );
        };
        let words = |r: &Rig, sid: &str| {
            let view = r.approvals(sid);
            let all = view["principles"].as_array().unwrap().iter();
            all.map(|p| {
                (
                    p["decision"].as_str().unwrap().to_owned(),
                    p["scope"].clone(),
                )
            })
            .collect::<Vec<_>>()
        };
        let yes = json!({"decision":"approve","approval_principle":"printing is fine",
            "principle_group_scope":true});
        answer(r, &a, "c1", yes);
        for sid in [&a, &b] {
            assert_eq!(words(r, sid), [("permit".into(), json!("group"))]);
        }
        assert_eq!(words(r, &alone), []);
        // The opposite word of a member takes it back for all of them.
        let no = json!({"decision":"deny","deny_reason":"never print here",
            "principle_group_scope":true});
        answer(r, &b, "c2", no);
        assert_eq!(words(r, &a), [("forbid".into(), json!("group"))]);
        assert_eq!(words(r, &alone), []);
    });
}

#[test]
fn the_mode_on_record_is_the_one_that_the_engine_runs_in() {
    let mut c = config();
    c["concurrency"] = json!({"default":9});
    c["profiles"]["x"]["bypass_approvals"] = json!(true);
    rig(c, |r| {
        for (cid, agent, asked, runs) in [
            ("a", "x", Value::Null, "bypass"),
            ("b", "x", json!("ask"), "ask"),
            ("c", "w", Value::Null, "ask"),
            // Only some engines have a review of their own.
            ("d", "x", json!("auto"), "ask"),
        ] {
            let sid = r.spawn(cid, json!({"agent_type":agent,"approval_mode":asked}));
            r.running(&sid);
            let instance = r.session(&sid).binding.session_instance;
            let raw = fs::read(r.dir.join("runs").join(instance).join("spawn.json")).unwrap();
            let spawn: Value = serde_json::from_slice(&raw).unwrap();
            assert_eq!(spawn["approval_mode"], runs, "{cid}");
            assert_eq!(r.approvals(&sid)["approval_mode"], runs, "{cid}");
            assert_eq!(r.session(&sid).spawn["approval_mode"], runs, "{cid}");
        }
        // Whoever asks to be asked does not get the answer of one that was not.
        let ask = task(json!({"agent_type":"x","approval_mode":"ask"}));
        assert_eq!(
            r.call("parent", "a", "spawn_subagent", None, ask),
            Err(Error(409, "key_reuse"))
        );
    });
}

#[test]
fn a_session_that_left_the_mode_to_its_profile_follows_it() {
    within(|dir| {
        let mut c = config();
        c["concurrency"] = json!({"default":9});
        c["profiles"]["x"]["bypass_approvals"] = json!(true);
        let mut rt = start(&c, dir);
        let mut r = Rig { rt: &mut rt, dir };
        let own = r.spawn("own", json!({"agent_type":"x"}));
        let said = r.spawn("said", json!({"agent_type":"x","approval_mode":"bypass"}));
        for sid in [&own, &said] {
            r.running(sid);
            r.finish(sid, "A");
        }
        rt.shutdown().unwrap();
        drop(rt);
        c["profiles"]["x"]["bypass_approvals"] = json!(false);
        let mut rt = start(&c, dir);
        let mut r = Rig { rt: &mut rt, dir };
        // What a caller named is refused, not changed.
        assert_eq!(
            r.say("1", "resume_subagent", &said, "go on"),
            Err(Error(403, "bypass_not_allowed"))
        );
        r.say("2", "resume_subagent", &own, "go on").unwrap();
        r.running(&own);
        assert_eq!(r.session(&own).spawn["approval_mode"], "ask");
        assert_eq!(r.approvals(&own)["approval_mode"], "ask");
    });
}

#[test]
fn final_text_does_not_unlock_an_unconfirmed_answer() {
    rig(config(), |r| {
        let sid = r.spawn("a", json!({}));
        r.running(&sid);
        r.say("m", "send_to_subagent", &sid, "queued").unwrap();
        r.report(&sid, card("c1", "echo one"));
        r.answer("yes", &sid, json!({"decision":"approve"}))
            .unwrap();
        r.finish(&sid, "ok");
        r.rt.pump().unwrap();
        assert_eq!(r.session(&sid).wait()["state"], "unconfirmed");
        assert_eq!(r.receipt("m")["state"], "cancelled");
        for action in ["resume_subagent", "send_to_subagent"] {
            assert_eq!(
                r.say(action, action, &sid, "later"),
                Err(Error(409, "transition_pending"))
            );
        }
        assert_eq!(r.receipt("yes")["state"], "unconfirmed");
        assert_eq!(r.session(&sid).input_count, 1);
    });
}

#[test]
fn handoff_retires_queued_text_and_correlates_the_open_card() {
    rig(config(), |r| {
        let sid = r.spawn("a", json!({}));
        r.running(&sid);
        r.say("m", "send_to_subagent", &sid, "queued").unwrap();
        r.report(&sid, card("c1", "echo one"));
        let before = r.open(&sid).request_id;
        r.call(
            "desktop",
            "give",
            "handoff",
            Some(&sid),
            json!({"expected_revision":r.session(&sid).revision,"owner":"other"}),
        )
        .unwrap();
        let s = r.rt.store.session("other", &sid).unwrap();
        assert!(s.messages.is_empty());
        assert!(r.rt.queue.is_empty());
        let after = s.request.unwrap().request_id;
        assert_ne!(after, before);
        assert_eq!(r.rt.store.receipt("parent", "m", None), Err(UNKNOWN));
        let db = rusqlite::Connection::open(r.dir.join("runtime.db")).unwrap();
        let raw: String = db
            .query_row(
                "SELECT payload FROM events WHERE sid=? AND kind='handoff'",
                [&sid],
                |r| r.get(0),
            )
            .unwrap();
        let payload: Value = serde_json::from_str(&raw).unwrap();
        assert_eq!(payload["previous_request_id"], before);
        assert_eq!(payload["request"]["request_id"], after);
        assert_eq!(payload["request"]["command"], "echo one");
        r.call(
            "desktop",
            "back",
            "handoff",
            Some(&sid),
            json!({"expected_revision":s.revision,"owner":"parent"}),
        )
        .unwrap();
        assert_eq!(r.receipt("m")["state"], "cancelled");
        assert_eq!(r.receipt("m")["reason"], "control_changed");
    });
}

#[test]
fn local_reviewer_never_queues_behind_its_own_subject() {
    rig(config(), |r| {
        let sid = r.spawn("a", json!({}));
        r.running(&sid);
        let c = r.rt.reviewer("x", &json!("read"));
        assert_eq!(r.rt.spawn(REVIEWER, &c), Err(Error(503, "reviewer_busy")));
        assert!(r.rt.queue.is_empty());
    });
}

#[test]
fn a_batch_never_adopts_an_unrelated_receipt() {
    rig(config(), |r| {
        let sid = r.spawn("B.1", json!({}));
        r.running(&sid);
        let mut batch = judge::command(
            "respond_to_subagents",
            Value::Null,
            json!({"answers":[42,42]}),
        );
        batch.command_id = "B".into();
        let commands = crate::api::answers(&batch).unwrap();
        assert!(r.rt.batch("parent", &batch, &commands, "accepted").is_err());
        assert!(r.rt.store.receipt("parent", "B", None).unwrap().is_none());
    });
}

#[test]
fn input_identity_distinguishes_repeated_navigation_keys() {
    rig(config(), |r| {
        let sid = r.spawn("a", json!({}));
        r.running(&sid);
        for id in [1, 1, 2] {
            r.report(&sid, json!({"input_id":id,"input":"rem key\r"}));
        }
        assert_eq!(
            r.rt.workers[&r.session(&sid).binding.session_instance].input_count,
            2
        );
        r.finish(&sid, "ok");
        assert_eq!(r.session(&sid).input_count, 2);
    });
}

#[test]
fn only_a_signalled_async_question_may_reopen_done() {
    rig(config(), |r| {
        let sid = r.spawn("start", json!({}));
        r.running(&sid);
        r.finish(&sid, "saved");
        let mut s = r.session(&sid);
        assert_eq!(s.wait()["state"], "done");
        s.engine = "codex".into();
        r.rt.store
            .save(&mut s, "fixture", json!({}), None, None)
            .unwrap();
        let group = r
            .call(
                "parent",
                "watch",
                "create_wait_group",
                None,
                json!({"handles":[s.wait_handle]}),
            )
            .unwrap();
        let group = group["wait_handle"].as_str().unwrap();
        assert_eq!(r.rt.store.wait("parent", group).unwrap()["state"], "done");
        let instance = &s.binding.session_instance;
        let signal = worker::notifier(r.rt.workers[instance].signalled.clone(), r.rt.wake.clone());
        let root = r.dir.join("runs").join(instance);
        let emit = |r: &mut Rig, v: Value| {
            fs::write(root.join("facts.json"), v.to_string()).unwrap();
            signal();
            r.rt.pump().unwrap();
        };
        let mut late = card("q", "choose");
        merge(
            &mut late,
            &json!({"late_question":true,"request":{"details":{"async":true,"question":true},
            "tool":"request_user_input","options":["answer","deny"]}}),
        );
        let mut old = late.clone();
        old["turn_id"] = json!("old");
        emit(r, old);
        assert_eq!(r.session(&sid).wait()["state"], "done");
        let mut foreign = late.clone();
        foreign["request"]["native_session"] = json!("somebody_else");
        emit(r, foreign);
        let mut plain = late.clone();
        plain["request"]["details"]["async"] = json!(false);
        emit(r, plain);
        assert_eq!(r.session(&sid).wait()["state"], "done");
        emit(r, late.clone());
        assert_eq!(r.rt.store.wait("parent", group).unwrap()["state"], "ask");
        assert_eq!(
            r.act("collect", "collect_and_terminate", &sid),
            Err(Error(409, "still_running"))
        );
        assert_eq!(
            r.rt.store.wait("parent", &s.wait_handle).unwrap()["state"],
            "ask"
        );
        let req = r.open(&sid).request_id;
        let answer = json!({"answer":"blue"});
        assert_eq!(
            r.answer("ans", &sid, answer.clone()).unwrap()["state"],
            "unconfirmed"
        );
        emit(r, late.clone());
        assert_eq!(r.open(&sid).request_id, req);
        assert_eq!(r.session(&sid).wait()["state"], "unconfirmed");
        assert_eq!(
            r.answer("again", &sid, answer),
            Err(Error(409, "already_resolved"))
        );
        assert_eq!(
            r.say("later", "send_to_subagent", &sid, "more"),
            Err(Error(409, "transition_pending"))
        );
        emit(
            r,
            json!({"late_question":true,"resolved":{"call_id":"q","approved":true}}),
        );
        assert_eq!(r.receipt("ans")["state"], "confirmed");
        emit(r, late);
        assert!(r.session(&sid).request.is_none());
        let after = r.session(&sid);
        assert_eq!(after.wait()["state"], "done");
        assert_eq!(after.final_response, s.final_response);
        assert_eq!(after.ended_at_ms, s.ended_at_ms);
        assert_eq!(r.times(&sid, "turn_ended"), 1);
        assert_eq!(r.times(&sid, "answer_claimed"), 1);
    });
}

#[test]
fn feedback_proof_is_once_per_denied_claim_and_turn() {
    rig(config(), |r| {
        let sid = r.spawn("a", json!({}));
        r.running(&sid);
        r.report(&sid, card("c", "echo one"));
        r.answer(
            "no",
            &sid,
            json!({"decision":"deny","deny_reason":"only read"}),
        )
        .unwrap();
        r.report(
            &sid,
            json!({"resolved":{"call_id":"c","approved":false,"feedback":"unconfirmed"}}),
        );
        let proof = |actor: &str, call: &str, state: &str| json!({"feedback":{"actor":actor,"call_id":call,"command_id":"no","state":state}});
        assert_eq!(r.receipt("no")["state"], "confirmed");
        r.report(&sid, proof("other", "c", "delivered"));
        r.report(&sid, proof("parent", "old", "delivered"));
        let mut old = proof("parent", "c", "delivered");
        old["turn_id"] = json!("old");
        r.report(&sid, old);
        assert_eq!(r.receipt("no")["feedback"], "unconfirmed");
        r.report(&sid, proof("parent", "c", "delivered"));
        r.report(&sid, proof("parent", "c", "failed"));
        assert_eq!(r.receipt("no")["feedback"], "delivered");
        assert_eq!(r.session(&sid).input_count, 1);
    });
}

#[test]
fn disabled_and_enabled_review_differ_on_an_incomplete_command() {
    for enabled in [false, true] {
        let mut cfg = config();
        cfg["approval"] = json!({"review":{"enabled":enabled}});
        rig(cfg, |r| {
            let sid = r.spawn("a", json!({"approval_reviewer":true}));
            r.running(&sid);
            let mut s = r.session(&sid);
            s.engine = "omp".into();
            r.rt.store
                .save(&mut s, "fixture", json!({}), None, None)
                .unwrap();
            let mut cut = card("q", "echo one");
            cut["request"]["incomplete_command"] = json!(true);
            r.report(&sid, cut);
            r.until("published", |r| !r.open(&sid).held);
            assert_eq!(r.open(&sid).principle_required, enabled);
            let got = r.answer(
                "no",
                &sid,
                json!({"decision":"deny","deny_reason":"incomplete"}),
            );
            if enabled {
                assert_eq!(got, Err(Error(403, "principle_required")))
            } else {
                got.unwrap();
            }
        });
    }
}

#[test]
fn review_escalates_a_refused_policy_key_once_with_its_principle() {
    let mut cfg = config();
    cfg["approval"] = json!({"review":{"enabled":true}});
    rig(cfg, |r| {
        let sid = r.spawn("a", json!({"approval_reviewer":true}));
        r.running(&sid);
        r.rules("cfg", &sid, json!([rule("no", "deny", &["gone"], 1)]))
            .unwrap();
        let mut s = r.session(&sid);
        s.engine = "omp".into();
        r.rt.store
            .save(&mut s, "fixture", json!({}), None, None)
            .unwrap();
        r.report(&sid, card("c", "gone"));
        r.until("published", |r| r.view(&sid)["state"] == "ask");
        assert_eq!(r.open(&sid).advice["reason"], "input_refused");
        assert!(r.open(&sid).principle_required);
        for decision in ["approve", "deny"] {
            assert_eq!(
                r.answer(decision, &sid, json!({"decision":decision})),
                Err(Error(403, "principle_required"))
            );
        }
        assert_eq!(r.times(&sid, "approval_published"), 1);
        assert_eq!(r.times(&sid, "answer_claimed"), 1);
        assert_eq!(r.session(&sid).input_count, 0);
    });
}

#[test]
fn a_full_local_review_slot_publishes_without_spending_the_budget() {
    let mut cfg = config();
    cfg["approval"] = serde_json::from_str(REVIEW).unwrap();
    rig(cfg, |r| {
        let sid = r.spawn("a", json!({"approval_reviewer":true}));
        r.running(&sid);
        let mut s = r.session(&sid);
        s.engine = "omp".into();
        s.spawn["cwd"] = json!(env::temp_dir());
        r.rt.store
            .save(&mut s, "fixture", json!({}), None, None)
            .unwrap();
        r.report(&sid, card("r", "echo one"));
        r.until("manual decision", |r| !r.open(&sid).held);
        let req = r.open(&sid);
        assert_eq!(req.advice["reason"], "reviewer_busy", "{}", req.advice);
        assert!(req.principle_required);
        assert!(r.rt.queue.is_empty());
        assert!(r.approvals(&sid)["audit"].as_array().unwrap().is_empty());
        assert_eq!(r.session(&sid).input_count, 0);
    });
}

#[test]
fn reviewer_custom_deny_reason_does_not_leak_across_ownership_transfer() {
    rig(config(), |r| {
        let sid = r.spawn("a", json!({}));
        r.running(&sid);
        let mut custom = rule("no", "deny", &["echo", "secret"], 2);
        custom["deny_reason"] = json!("secret-owner-a-reason");
        r.rules("cfg-a", &sid, json!([custom])).unwrap();

        // Trigger automatic REVIEWER denial claim under owner "parent".
        r.report(&sid, card("c1", "echo secret"));
        r.until("rule claim under parent", |r| r.open(&sid).claim.is_some());
        let claim = r.open(&sid).claim.unwrap();
        assert_eq!(claim.actor, REVIEWER);
        assert_eq!(claim.owner.as_deref(), Some("parent"));

        // Transfer session to "other" BEFORE delayed native denial confirmation arrives.
        let rev = r.session(&sid).revision;
        r.call(
            "desktop",
            "ho-1",
            "handoff",
            Some(&sid),
            json!({"owner":"other","expected_revision":rev}),
        )
        .unwrap();
        // Inherited deny rule keeps its restriction but strips owner A's custom reason.
        let inherited = r.rt.store.approvals("other", &sid).unwrap();
        let rules = inherited["rules"].as_array().unwrap();
        assert_eq!(rules.len(), 1);
        assert_eq!(rules[0]["effect"], "deny");
        assert!(rules[0]["deny_reason"].is_null(), "{rules:?}");
        // Owner B removes the rule, then transfers ownership BACK to "parent" (A -> B -> A)
        // before delayed native confirmation arrives. Returning to A must never revive A's
        // pre-transfer policy feedback.
        r.call(
            "other",
            "cfg-b",
            "configure_approvals",
            Some(&sid),
            json!({"rules":[]}),
        )
        .unwrap();
        let rev_b = r.rt.store.session("other", &sid).unwrap().revision;
        r.call(
            "desktop",
            "ho-back",
            "handoff",
            Some(&sid),
            json!({"owner":"parent","expected_revision":rev_b}),
        )
        .unwrap();

        // Delayed native confirmation carrying owner A's custom text arrives after A -> B -> A.
        let s_before = r.rt.store.session("parent", &sid).unwrap();
        let turn_before = s_before.binding.turn_id.clone();
        let run_root = r.dir.join("runs").join(&s_before.binding.session_instance);
        let delayed = json!({
            "resolved": {
                "call_id": "c1",
                "approved": false,
                "feedback_text": "Tool request denied. Reason: secret-owner-a-reason"
            },
            "final_response": "denied"
        });
        fs::write(run_root.join("facts.tmp"), delayed.to_string()).unwrap();
        fs::rename(run_root.join("facts.tmp"), run_root.join("facts.json")).unwrap();
        r.until("delayed report to be read", |_| {
            !run_root.join("facts.json").exists()
        });
        // Original claim settles once (confirmed) with feedback=failed; old text never starts a turn.
        let receipt =
            r.rt.store
                .receipt(REVIEWER, &claim.command_id, None)
                .unwrap()
                .unwrap();
        assert_eq!(receipt["delivery"], "confirmed");
        assert_eq!(receipt["feedback"], "failed");
        let events = r.rt.store.events("desktop", &sid, 0, 200).unwrap();
        let count = |k: &str| events.iter().filter(|e| e["kind"] == k).count();
        assert_eq!(count("feedback_started"), 0);
        assert_eq!(count("approval_resolved"), 1);
        let s_after = r.rt.store.session("parent", &sid).unwrap();
        assert_eq!(s_after.binding.turn_id, turn_before);
        assert_eq!(s_after.status, Status::Done);
    });
}

#[test]
fn omitted_approval_reviewer_inherits_global_default_and_explicit_false_opts_out() {
    within(|dir| {
        let mut c = config();
        c["concurrency"] = json!({"default":9});
        c["approval"] = json!({
            "review": {
                "enabled": true,
                "default_enabled": true,
                "engines": {"agy": true, "omp": false, "codex": true}
            }
        });
        for (name, engine) in [
            ("agy_p", "agy"),
            ("omp_p", "omp"),
            ("codex_p", "codex"),
            ("claude_p", "claude"),
            ("claude_bypass", "claude"),
        ] {
            let mut p = c["profiles"]["x"].clone();
            p["engine"] = json!(engine);
            p["home"] = json!(dir);
            if name == "claude_bypass" {
                p["bypass_approvals"] = json!(true);
            }
            c["profiles"][name] = p;
        }
        let mut rt = start(&c, dir);
        let mut r = Rig { rt: &mut rt, dir };

        let configured_reviewer = |s: &Session| -> Value {
            match &s.audit[0].1 {
                Audit::Configure(set) => set["approval_reviewer"].clone(),
                _ => Value::Null,
            }
        };
        let plan_as = |rt: &Runtime, actor: &str, extra: Value| -> Session {
            rt.plan(actor, &task(extra), &[]).unwrap()
        };

        // End-to-end spawn_subagent + SQLite policy_sessions + fingerprint check on agy_p.
        let agy_default = r.spawn("agy-def", json!({"agent_type":"agy_p"}));
        assert!(r.session(&agy_default).judged);
        assert_eq!(r.approvals(&agy_default)["approval_reviewer"], true);
        assert_eq!(r.session(&agy_default).spawn["approval_mode"], "ask");

        // Explicit approval_reviewer: null matches omitted in both Spawn and fingerprint replay.
        let replay = r
            .call(
                "parent",
                "agy-def",
                "spawn_subagent",
                None,
                task(json!({"agent_type":"agy_p","approval_reviewer":null})),
            )
            .unwrap();
        assert_eq!(replay["session_id"], agy_default);

        // Explicit approval_reviewer: false overrides default_enabled and differs in fingerprint.
        let agy_off = r.spawn(
            "agy-off",
            json!({"agent_type":"agy_p","approval_reviewer":false}),
        );
        assert!(!r.session(&agy_off).judged);
        assert_eq!(r.approvals(&agy_off)["approval_reviewer"], false);
        assert_eq!(
            r.call(
                "parent",
                "agy-def",
                "spawn_subagent",
                None,
                task(json!({"agent_type":"agy_p","approval_reviewer":false}))
            ),
            Err(Error(409, "key_reuse"))
        );

        // Batch `spawn_subagents` fingerprinting also distinguishes omitted vs explicit false.
        let batch_cmd = |extra: Value| Command {
            v: 1,
            command_id: "batch-1".into(),
            action: "spawn_subagents".into(),
            target: Value::Null,
            payload: json!({"tasks":[task(extra)]}),
        };
        assert_eq!(
            batch_cmd(json!({"agent_type":"agy_p"})).fingerprint(),
            batch_cmd(json!({"agent_type":"agy_p","approval_reviewer":null})).fingerprint()
        );
        assert_ne!(
            batch_cmd(json!({"agent_type":"agy_p"})).fingerprint(),
            batch_cmd(json!({"agent_type":"agy_p","approval_reviewer":false})).fingerprint()
        );

        // Engine explicitly disabled in review.engines stays false when omitted,
        // while explicit approval_reviewer: true still records opt-in.
        let omp_default = plan_as(r.rt, "parent", json!({"agent_type":"omp_p"}));
        assert!(!omp_default.judged);
        assert_eq!(configured_reviewer(&omp_default), false);
        let omp_opt_in = plan_as(
            r.rt,
            "parent",
            json!({"agent_type":"omp_p","approval_reviewer":true}),
        );
        assert!(omp_opt_in.judged);
        assert_eq!(configured_reviewer(&omp_opt_in), true);

        // Native auto engines default to approval_mode=auto when bypass_approvals is false.
        let codex_default = plan_as(r.rt, "parent", json!({"agent_type":"codex_p"}));
        assert_eq!(codex_default.spawn["approval_mode"], "auto");
        assert!(codex_default.judged);
        assert_eq!(configured_reviewer(&codex_default), true);

        let claude_default = plan_as(r.rt, "parent", json!({"agent_type":"claude_p"}));
        assert_eq!(claude_default.spawn["approval_mode"], "auto");
        // Engine key omitted from review.engines defaults to allowed.
        assert_eq!(configured_reviewer(&claude_default), true);

        // Explicit ask overrides native auto default; bypass_approvals profile still defaults to bypass.
        let claude_ask = plan_as(
            r.rt,
            "parent",
            json!({"agent_type":"claude_p","approval_mode":"ask"}),
        );
        assert_eq!(claude_ask.spawn["approval_mode"], "ask");
        let claude_bypass = plan_as(r.rt, "parent", json!({"agent_type":"claude_bypass"}));
        assert_eq!(claude_bypass.spawn["approval_mode"], "bypass");

        // Interactive shell never inherits approval_reviewer.
        let shell = plan_as(r.rt, "desktop", json!({"agent_type":"shell"}));
        assert!(!shell.judged);
        assert_eq!(configured_reviewer(&shell), false);

        // Internal reviewer session never opts into recursive review.
        let rev_cmd = r.rt.reviewer("agy_p", &json!("judge this"));
        let rev = r.rt.plan(REVIEWER, &rev_cmd.payload, &[]).unwrap();
        assert!(!rev.judged);
        assert_eq!(configured_reviewer(&rev), false);

        // Turning default_enabled off keeps omitted approval_reviewer as false.
        r.call(
            "desktop",
            "turn-off-default",
            "configure",
            None,
            json!({"approval":{"review":{"enabled":true,"default_enabled":false,"engines":{"agy":true}}}}),
        )
        .unwrap();
        let agy_no_default = plan_as(r.rt, "parent", json!({"agent_type":"agy_p"}));
        assert!(!agy_no_default.judged);
        assert_eq!(configured_reviewer(&agy_no_default), false);

        // `revalidate()` transitions a native-auto profile-default session from bypass -> auto
        // when `profile.bypass_approvals` flips from true to false.
        let mut s_byp = plan_as(r.rt, "parent", json!({"agent_type":"claude_bypass"}));
        assert_eq!(s_byp.spawn["approval_mode"], "bypass");
        assert_eq!(s_byp.spawn["mode_source"], "profile");
        r.rt.set.profiles.get_mut("claude_bypass").unwrap().bypass_approvals = false;
        r.rt.revalidate(&mut s_byp, true).unwrap();
        assert_eq!(s_byp.spawn["approval_mode"], "auto");
        assert_eq!(s_byp.spawn["mode_source"], "profile");

        rt.shutdown().unwrap();
    });
}

#[test]
fn native_auto_session_publishes_escalated_card_without_holding_for_hub_judge() {
    let mut cfg = config();
    cfg["approval"] = json!({"review":{"enabled":true,"default_enabled":true}});
    rig(cfg, |r| {
        let sid = r.spawn("a", json!({"approval_reviewer":true}));
        r.running(&sid);
        let mut s = r.session(&sid);
        s.engine = "codex".into();
        s.spawn["approval_mode"] = json!("auto");
        s.audit.push((
            judge::context(&s, None, &r.rt.data),
            Audit::Configure(json!({"approval_mode":"auto"})),
        ));
        r.rt.store
            .save(&mut s, "fixture", json!({}), None, None)
            .unwrap();
        r.report(&sid, card("c1", "echo escalated"));
        let req = r.open(&sid);
        assert!(!req.held, "native_auto cards should publish directly without hub-inspect");
        assert!(!req.principle_required);
        assert_eq!(r.approvals(&sid)["approval_reviewer"], true);
    });
}
