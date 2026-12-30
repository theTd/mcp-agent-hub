//! Queue, turns, groups and answers over real terminals. The engine is a plain
//! `cmd.exe` whose native evidence each test writes itself.
mod approvals;
mod boundaries;
mod choices;
mod delivery;
mod desktop;
mod endings;
mod parity;
mod places;
use super::*;
use crate::engines::{environment, Adapter, Features};
use conpty_session::SpawnRequest;
use std::{
    sync::{Mutex, MutexGuard},
    thread,
};

pub const SCRIPT: Features = Features {
    follow_up: true,
    resume: true,
    interrupt: true,
    interactive: false,
    reserved: &[],
};
pub fn script() -> Box<dyn Adapter> {
    Box::new(Script::default())
}
/// One that finds the files of an ended process, with what its owner trusts.
pub fn script_again(profile: &Value) -> Box<dyn Adapter> {
    Box::new(Script(PathBuf::new(), profile.clone(), Vec::new()))
}
#[derive(Default)]
struct Script(PathBuf, Value, Vec<Value>);
impl Adapter for Script {
    fn launch(
        &mut self,
        profile: &Value,
        spawn: &Value,
        runs: &Path,
        b: &Binding,
    ) -> io::Result<SpawnRequest> {
        self.0 = runs.join(&b.session_instance);
        fs::create_dir(&self.0)?;
        fs::write(self.0.join("spawn.json"), spawn.to_string())?;
        fs::write(self.0.join("profile.json"), profile.to_string())?;
        if spawn["task"] == "refuse" {
            return Err(io::ErrorKind::PermissionDenied.into());
        }
        Ok(SpawnRequest {
            session_id: b.session_instance.clone(),
            argv: ["cmd.exe", "/d", "/q", "/k"].map(String::from).to_vec(),
            cwd: spawn["cwd"].as_str().map(String::from),
            env: environment(profile, &self.0)?,
            cols: 120,
            rows: 36,
            flags: Default::default(),
            seed_history: None,
            ws_prefix: None,
        })
    }
    fn observe(&mut self, b: &Binding, pid: u32, screen: &str) -> io::Result<Value> {
        let path = self.0.join("facts.json");
        let mut facts: Value = if let Ok(raw) = fs::read(&path) {
            fs::remove_file(path)?;
            serde_json::from_slice(&raw)?
        } else {
            // What a process that has ended still says on its screen.
            let mut rows = screen.lines().filter(|_| pid == 0);
            let said = rows.find_map(|row| row.trim().strip_prefix("FACTS "));
            let facts = said.and_then(|said| serde_json::from_str(said).ok());
            facts.unwrap_or(json!({}))
        };
        for (name, value) in [
            ("turn_id", &b.turn_id),
            ("session_instance", &b.session_instance),
        ] {
            if facts[name].is_null() {
                facts[name] = json!(value);
            }
        }
        let feed_path = self.0.join("feed.json");
        if let Ok(raw) = fs::read(&feed_path) {
            fs::remove_file(feed_path)?;
            if let Ok(Value::Array(items)) = serde_json::from_slice::<Value>(&raw) {
                self.2.extend(items);
            }
        }
        Ok(facts)
    }
    fn take_feed(&mut self) -> Vec<Value> {
        std::mem::take(&mut self.2)
    }
    fn respond(
        &mut self,
        _: &Binding,
        req: &Value,
        decision: &str,
        _: &str,
    ) -> io::Result<Vec<u8>> {
        if req["command"] == "gone" {
            return Err(io::ErrorKind::WouldBlock.into());
        }
        Ok(format!("rem {decision}\r").into())
    }
    fn follow_up(&mut self, _: &Binding, text: &str) -> io::Result<Vec<u8>> {
        Ok(format!("rem {text}\r").into())
    }
    fn extra(&mut self, _: &Binding, command: &Value) -> io::Result<Value> {
        if command["action"] == "input_refused" {
            fs::write(self.0.join("refused.json"), command.to_string())?;
            return Ok(json!({}));
        }
        if self.0.join("check_panel").exists() && !command["screen"].is_string() {
            return Err(io::ErrorKind::InvalidData.into());
        }
        if self.0.join("early").exists() {
            return Err(io::ErrorKind::WouldBlock.into());
        }
        Ok(json!({"input":"rem stop\r"}))
    }
    fn recover(&mut self, runs: &Path, b: &Binding, _: &Value) -> io::Result<()> {
        self.0 = runs.join(&b.session_instance);
        if self.0.join("locked").exists() {
            return Err(io::ErrorKind::PermissionDenied.into());
        }
        fs::write(self.0.join("trusted.json"), self.1.to_string())
    }
    fn close(&mut self) {
        // The peers of a bridge may take their time.
        let end = Instant::now() + Duration::from_secs(5);
        while self.0.join("hold").exists() && Instant::now() < end {
            thread::sleep(Duration::from_millis(5));
        }
    }
    fn poll(&self) -> Option<Duration> {
        None
    }
    fn watches_screen(&self) -> bool {
        false
    }
}

fn config() -> Value {
    let dir = env!("CARGO_MANIFEST_DIR");
    let cmd = format!("{}/System32/cmd.exe", env::var("SystemRoot").unwrap());
    let profile = json!({"engine":"script","executable":cmd,"cwd":dir,"home":dir,
        "model":"a/one","models":["a/two","b/one"]});
    let mut shell = profile.clone();
    shell["engine"] = json!("pwsh");
    json!({"v":1,"actor":"desktop","token":"0123456789abcdef",
        "clients":[{"actor":"parent","token":"parent-0123456789"},{"actor":"other","token":"other-0123456789"}],
        "profiles":{"w":profile,"x":profile,"shell":shell},
        "concurrency":{"default":1}})
}
struct Rig<'a> {
    rt: &'a mut Runtime,
    dir: &'a Path,
}
impl Rig<'_> {
    fn call(
        &mut self,
        actor: &str,
        cid: &str,
        action: &str,
        sid: Option<&str>,
        payload: Value,
    ) -> Result<Value> {
        let target = sid.map_or(Value::Null, |sid| json!({"session_id":sid}));
        self.rt.command(
            actor,
            Command {
                v: 1,
                command_id: cid.into(),
                action: action.into(),
                target,
                payload,
            },
        )
    }
    fn act(&mut self, cid: &str, action: &str, sid: &str) -> Result<Value> {
        self.call("parent", cid, action, Some(sid), json!({}))
    }
    fn say(&mut self, cid: &str, action: &str, sid: &str, text: &str) -> Result<Value> {
        self.call("parent", cid, action, Some(sid), json!({"text":text}))
    }
    fn spawn(&mut self, cid: &str, extra: Value) -> String {
        let v = self
            .call("parent", cid, "spawn_subagent", None, task(extra))
            .unwrap();
        v["session_id"].as_str().unwrap().into()
    }
    fn session(&self, sid: &str) -> Session {
        self.rt.store.session("parent", sid).unwrap()
    }
    fn receipt(&self, cid: &str) -> Value {
        self.rt.store.receipt("parent", cid, None).unwrap().unwrap()
    }
    fn until(&mut self, what: &str, done: impl Fn(&Self) -> bool) {
        let end = Instant::now() + Duration::from_secs(20);
        while !done(self) {
            assert!(Instant::now() < end, "timeout: {what}");
            let _ = self.rt.pump();
            thread::sleep(Duration::from_millis(5));
        }
    }
    fn running(&mut self, sid: &str) {
        self.until("running", |r| r.session(sid).status == Status::Running);
    }
    /// The engine reports something, as a file its adapter reads whole.
    fn report(&mut self, sid: &str, facts: Value) {
        let root = self
            .dir
            .join("runs")
            .join(&self.session(sid).binding.session_instance);
        fs::write(root.join("facts.tmp"), facts.to_string()).unwrap();
        fs::rename(root.join("facts.tmp"), root.join("facts.json")).unwrap();
        self.until("the report to be read", |_| {
            !root.join("facts.json").exists()
        });
    }
    fn finish(&mut self, sid: &str, answer: &str) {
        self.report(sid, json!({"native_session":"n","final_response":answer}));
        assert_eq!(self.session(sid).final_response.as_deref(), Some(answer));
    }
    fn kinds(&self, sid: &str) -> Vec<String> {
        let db = rusqlite::Connection::open(self.dir.join("runtime.db")).unwrap();
        let mut stmt = db
            .prepare("SELECT kind FROM events WHERE sid=? ORDER BY seq")
            .unwrap();
        let rows = stmt.query_map([sid], |r| r.get(0)).unwrap();
        rows.collect::<rusqlite::Result<_>>().unwrap()
    }
    fn times(&self, sid: &str, kind: &str) -> usize {
        self.kinds(sid).iter().filter(|k| *k == kind).count()
    }
}
fn task(extra: Value) -> Value {
    let mut payload = json!({"agent_type":"w","leaf_worker":true,"task":"work"});
    merge(&mut payload, &extra);
    payload
}
fn rig(config: Value, test: impl FnOnce(&mut Rig)) {
    within(|dir| {
        let mut rt = start(&config, dir);
        test(&mut Rig { rt: &mut rt, dir });
    });
}
fn card(call: &str, command: &str) -> Value {
    json!({"request":{"call_id":call,"native_session":"n","native_pid":1,"command":command,"tool":"bash",
        "option_digest":call,"options":["approve","deny"],"claim":null}})
}

#[test]
fn a_freed_slot_starts_the_next_one_exactly_once() {
    rig(config(), |r| {
        let a = r.spawn("a", json!({}));
        let b = r.spawn("b", json!({}));
        let c = r.spawn("c", json!({}));
        r.running(&a);
        assert_eq!(r.receipt("b")["state"], "queued");
        assert_eq!(
            r.rt.store.show(&r.session(&c)).unwrap()["queue"]["position"],
            2
        );
        assert_eq!(
            r.act("cancel-a", "cancel_queue", &a),
            Err(Error(409, "not_queued"))
        );
        assert_eq!(
            r.say("early", "send_to_subagent", &b, "x"),
            Err(Error(409, "session_queued"))
        );
        // A cancelled start never gets a terminal, also when its turn would have come.
        assert_eq!(
            r.act("cancel-b", "cancel_queue", &b).unwrap()["state"],
            "cancelled"
        );
        assert_eq!(r.receipt("b")["state"], "cancelled");
        r.finish(&a, "A");
        r.running(&c);
        assert_eq!(
            r.act("cancel-c", "cancel_queue", &c),
            Err(Error(409, "not_queued"))
        );
        assert_eq!(r.kinds(&b), ["spawn_queued", "queue_cancelled"]);
        assert_eq!(r.kinds(&c), ["spawn_queued", "dequeued", "started"]);
        assert_eq!(r.receipt("c")["state"], "accepted");
        assert_eq!(r.rt.workers.len(), 2);
    });
}

#[test]
fn a_cancel_racing_the_queue_has_one_winner() {
    // The pump and the canceller compete for the writer as two HTTP requests would.
    rig(config(), |r| {
        let (mut started, mut cancelled) = (0, 0);
        let mut sid = r.spawn("s0", json!({}));
        r.running(&sid);
        for i in 1..=12 {
            let next = r.spawn(&format!("s{i}"), json!({}));
            let facts = json!({"final_response":"done"}).to_string();
            let root = r
                .dir
                .join("runs")
                .join(&r.session(&sid).binding.session_instance);
            let outcome = {
                let rt = Mutex::new(&mut *r.rt);
                fn take<'a, 'b>(rt: &'a Mutex<&'b mut Runtime>) -> MutexGuard<'a, &'b mut Runtime> {
                    rt.lock().unwrap()
                }
                thread::scope(|scope| {
                    let pump = scope.spawn(|| {
                        for n in 0..30 {
                            if n == 8 {
                                fs::write(root.join("facts.json"), &facts).unwrap();
                            }
                            let _ = take(&rt).pump();
                            thread::sleep(Duration::from_micros(500));
                        }
                    });
                    // Long before, just as, or just after the slot becomes free.
                    let written = || root.join("facts.json").exists();
                    while i % 4 > 0 && !written() && !pump.is_finished() {
                        thread::yield_now();
                    }
                    while i % 4 > 1 && written() {
                        thread::yield_now();
                    }
                    let command = Command {
                        v: 1,
                        command_id: format!("x{i}"),
                        action: "cancel_queue".into(),
                        target: json!({"session_id":next}),
                        payload: json!({}),
                    };
                    let outcome = take(&rt).command("parent", command);
                    pump.join().unwrap();
                    outcome
                })
            };
            match outcome {
                Ok(v) => {
                    assert_eq!(v["state"], "cancelled");
                    cancelled += 1;
                    assert_eq!(r.kinds(&next), ["spawn_queued", "queue_cancelled"]);
                    assert!(!r
                        .dir
                        .join("runs")
                        .join(&r.session(&next).binding.session_instance)
                        .exists());
                    sid = r.spawn(&format!("r{i}"), json!({}));
                }
                Err(e) => {
                    assert_eq!(e, Error(409, "not_queued"));
                    started += 1;
                    sid = next;
                }
            }
            r.running(&sid);
            assert!(r.times(&sid, "started") == 1 && r.times(&sid, "dequeued") <= 1);
        }
        eprintln!("cancel race: {started} started, {cancelled} cancelled");
        assert_eq!(started + cancelled, 12);
    });
}

#[test]
fn limits_stack_and_a_blocked_head_holds_up_only_its_own_slot() {
    let mut c = config();
    c["concurrency"] = json!({"default":3,"max_queue":2,"model_groups":{"script":{"a":1}}});
    c["profiles"]["x"]["max_concurrency"] = json!(1);
    rig(c, |r| {
        let one = r.spawn("1", json!({}));
        let same = r.spawn("2", json!({"model":"a/two"}));
        let b = r.spawn("3", json!({"model":"b/one"}));
        let x = r.spawn("4", json!({"agent_type":"x","model":"b/one"}));
        let full = r.spawn("5", json!({"agent_type":"x","model":"b/one"}));
        for sid in [&one, &b, &x] {
            r.running(sid);
        }
        for sid in [&same, &full] {
            assert_eq!(r.session(sid).status, Status::Queued);
        }
        let more = r.call("parent", "6", "spawn_subagent", None, task(json!({})));
        assert_eq!(more, Err(Error(503, "queue_full")));
        // A refusal leaves no receipt, so the same command may be repeated.
        assert!(r.rt.store.receipt("parent", "6", None).unwrap().is_none());
        r.finish(&x, "X");
        r.running(&full);
        assert_eq!(r.session(&same).status, Status::Queued);
        r.finish(&one, "1");
        r.running(&same);
    });
}

#[test]
fn a_message_waits_for_its_turn_and_old_evidence_cannot_end_it() {
    rig(config(), |r| {
        let sid = r.spawn("a", json!({}));
        r.running(&sid);
        let first = r.session(&sid).binding;
        assert_eq!(
            r.say("m1", "send_to_subagent", &sid, "more").unwrap()["state"],
            "queued"
        );
        assert_eq!(
            r.say("m2", "send_to_subagent", &sid, "last").unwrap()["state"],
            "queued"
        );
        let turn = first.turn_id.clone();
        r.report(&sid, json!({"native_session":"n","final_response":"one"}));
        r.until("the second turn", |r| {
            r.receipt("m1")["state"] == "accepted"
        });
        let s = r.session(&sid);
        assert_eq!(
            (s.binding.session_instance, s.final_response),
            (first.session_instance, None)
        );
        assert_ne!(s.binding.turn_id, turn);
        assert_eq!(r.receipt("m2")["state"], "queued");
        // Evidence of the first turn arrives late.
        r.report(&sid, json!({"turn_id":turn,"final_response":"stale"}));
        assert_eq!(r.session(&sid).status, Status::Running);
        assert_eq!(
            r.act("collect", "collect_and_terminate", &sid),
            Err(Error(409, "still_running"))
        );
        assert_eq!(
            r.act("drop", "cancel_queue", &sid).unwrap()["state"],
            "cancelled"
        );
        assert_eq!(r.receipt("m2")["state"], "cancelled");
        r.finish(&sid, "two");
        let wait =
            r.rt.store
                .wait("parent", &r.session(&sid).wait_handle)
                .unwrap();
        assert_eq!(
            (&wait["state"], &wait["final_response"]),
            (&json!("done"), &json!("two"))
        );
        // Closed, its conversation goes on in a new terminal under the same handle.
        r.act("close", "collect_and_terminate", &sid).unwrap();
        r.until("closed", |r| {
            r.receipt("close")["state"] == "closed" && r.rt.workers.is_empty()
        });
        let old = r.session(&sid);
        assert_eq!(
            r.say("dead", "send_to_subagent", &sid, "x"),
            Err(Error(409, "already_archived"))
        );
        r.say("m3", "resume_subagent", &sid, "again").unwrap();
        r.running(&sid);
        let s = r.session(&sid);
        assert_ne!(s.binding.session_instance, old.binding.session_instance);
        assert_eq!(
            (s.wait_handle, s.native_session.clone()),
            (old.wait_handle, old.native_session)
        );
        let root = r.dir.join("runs").join(&s.binding.session_instance);
        let spawn: Value =
            serde_json::from_slice(&fs::read(root.join("spawn.json")).unwrap()).unwrap();
        assert_eq!(
            (&spawn["task"], &spawn["native_session"]),
            (&json!("again"), &json!(s.native_session))
        );
        assert_eq!(
            spawn["native_instance"],
            json!(old.binding.session_instance)
        );
        // Another conversation on the resumed terminal is a broken chain.
        r.report(
            &sid,
            json!({"native_session":"foreign","final_response":"no"}),
        );
        assert_eq!(
            r.session(&sid).error.as_deref(),
            Some("invalid_engine_record")
        );
    });
}

#[test]
fn an_open_approval_outranks_a_finished_member() {
    let mut c = config();
    c["concurrency"]["default"] = json!(2);
    rig(c, |r| {
        let batch = json!({"tasks":[task(json!({})),task(json!({}))],"mode":"any"});
        let v = r
            .call("parent", "g", "spawn_subagents", None, batch.clone())
            .unwrap();
        // A repetition finds the same workers, also through their own receipts.
        assert_eq!(
            r.call("parent", "g", "spawn_subagents", None, batch)
                .unwrap(),
            v
        );
        let sids = [0, 1].map(|i| v["members"][i]["session_id"].as_str().unwrap().to_owned());
        assert_eq!(r.receipt("g.1")["session_id"], sids[1]);
        let group = v["wait_handle"].as_str().unwrap().to_owned();
        let wait = |r: &Rig| r.rt.store.wait("parent", &group).unwrap();
        for sid in &sids {
            r.running(sid);
        }
        assert_eq!(wait(r)["state"], "waiting");
        r.finish(&sids[0], "first");
        assert_eq!(wait(r)["state"], "done");
        r.report(&sids[1], card("c1", "echo"));
        for _ in 0..2 {
            let v = wait(r);
            assert_eq!(
                (&v["state"], v["requests"].as_array().unwrap().len()),
                (&json!("ask"), 1)
            );
            assert_eq!(v["requests"][0]["session_id"], sids[1]);
        }
        assert_eq!(r.rt.store.wait("other", &group), Err(UNKNOWN));
        let all = json!({"handles":[group],"mode":"all"});
        assert_eq!(
            r.call("other", "h", "create_wait_group", None, all.clone()),
            Err(UNKNOWN)
        );
        let all = r
            .call("parent", "h", "create_wait_group", None, all)
            .unwrap();
        assert_eq!(all["members"].as_array().unwrap().len(), 2);
        let all = all["wait_handle"].as_str().unwrap().to_owned();
        assert_eq!(r.rt.store.wait("parent", &all).unwrap()["state"], "ask");
        // The end of a turn withdraws its open card.
        r.finish(&sids[1], "second");
        assert_eq!(r.rt.store.wait("parent", &all).unwrap()["state"], "done");
    });
}

#[test]
fn only_the_open_complete_card_of_this_session_can_be_approved() {
    let mut c = config();
    c["concurrency"]["default"] = json!(2);
    rig(c, |r| {
        let (a, b) = (r.spawn("a", json!({})), r.spawn("b", json!({})));
        r.running(&a);
        r.running(&b);
        r.report(&a, card("c1", "one"));
        r.report(&b, card("c9", "nine"));
        let rid = |r: &Rig, sid: &str| r.session(sid).request.unwrap().request_id;
        let answer = |r: &mut Rig, actor: &str, cid: &str, sid: &str, rid: &str, payload: Value| {
            let command = Command {
                v: 1,
                command_id: cid.into(),
                action: "respond_to_subagent".into(),
                target: json!({"session_id":sid,"request_id":rid}),
                payload,
            };
            r.rt.command(actor, command)
        };
        let yes = || json!({"decision":"approve"});
        let old = rid(r, &a);
        let foreign = rid(r, &b);
        assert_eq!(answer(r, "parent", "1", &a, &foreign, yes()), Err(STALE));
        assert_eq!(answer(r, "other", "1", &a, &old, yes()), Err(UNKNOWN));
        assert_eq!(
            answer(
                r,
                "parent",
                "1",
                &a,
                &old,
                json!({"decision":"approve_session"})
            ),
            Err(INVALID)
        );
        // The engine moved on by itself: its next call replaces the card.
        r.report(&a, card("c2", "two"));
        assert_eq!(answer(r, "parent", "1", &a, &old, yes()), Err(STALE));
        // A cut command cannot be approved, whatever its adapter offers.
        let mut cut = card("c3", "three");
        cut["request"]["incomplete_command"] = json!(true);
        r.report(&a, cut);
        let now = rid(r, &a);
        assert_eq!(r.session(&a).request.unwrap().options, ["deny"]);
        assert_eq!(
            answer(r, "parent", "1", &a, &now, yes()),
            Err(Error(403, "incomplete_command_cannot_approve"))
        );
        assert_eq!(r.session(&a).input_count, 0);
        let no = json!({"decision":"deny","deny_reason":"unreadable command"});
        let v = answer(r, "parent", "1", &a, &now, no).unwrap();
        assert_eq!(
            (&v["state"], r.session(&a).input_count),
            (&json!("unconfirmed"), 0)
        );
        assert_eq!(
            answer(r, "parent", "2", &a, &now, yes()),
            Err(Error(409, "already_resolved"))
        );
        assert_eq!(
            r.act("i", "interrupt_subagent", &a),
            Err(Error(409, "answer_required"))
        );
        // Only the native record of this very call confirms it.
        r.report(&a, json!({"resolved":{"call_id":"c1","approved":false}}));
        assert_eq!(r.receipt("1")["state"], "unconfirmed");
        r.report(&a, json!({"resolved":{"call_id":"c3","approved":false}}));
        assert_eq!(
            (&r.receipt("1")["state"], &r.receipt("1")["input_count"]),
            (&json!("confirmed"), &json!(1))
        );
        // An adapter that finds the card gone proves that nothing was typed.
        r.report(&a, card("c4", "gone"));
        let now = rid(r, &a);
        let v = answer(r, "parent", "3", &a, &now, yes()).unwrap();
        assert_eq!(
            (&v["state"], r.session(&a).input_count),
            (&json!("failed"), 1)
        );
        assert!(r.session(&a).request.unwrap().claim.is_none());
        // The desktop answers for a client under its own receipt.
        assert_eq!(
            answer(r, "desktop", "3", &b, &foreign, yes()).unwrap()["state"],
            "unconfirmed"
        );
        r.report(
            &b,
            json!({"resolved":{"call_id":"c9","approved":true},"final_response":"ok"}),
        );
        assert_eq!(
            r.rt.store.receipt("desktop", "3", None).unwrap().unwrap()["state"],
            "confirmed"
        );
    });
}

#[test]
fn a_restart_keeps_the_queue_and_never_repeats_a_start() {
    within(|dir| {
        let mut rt = start(&config(), dir);
        let mut r = Rig { rt: &mut rt, dir };
        let a = r.spawn("a", json!({}));
        let b = r.spawn("b", json!({}));
        r.running(&a);
        let busy = r.call("desktop", "r", "restart", None, json!({}));
        assert_eq!(busy, Err(Error(409, "restart_unsupervised")));
        r.rt.supervised = true;
        assert_eq!(
            r.call("desktop", "r", "restart", None, json!({})),
            Err(Error(409, "busy"))
        );
        assert_eq!(
            r.call("parent", "r", "restart", None, json!({})),
            Err(Error(403, "owner_only"))
        );
        r.finish(&a, "A");
        r.running(&b);
        let c = r.spawn("c", json!({}));
        rt.shutdown().unwrap();
        drop(rt);
        let mut rt = start(&config(), dir);
        let mut r = Rig { rt: &mut rt, dir };
        assert_eq!(r.session(&b).error.as_deref(), Some("interrupted"));
        assert_eq!(r.receipt("c")["state"], "queued");
        r.running(&c);
        assert_eq!(r.kinds(&c), ["spawn_queued", "dequeued", "started"]);
        assert_eq!(r.times(&a, "started") + r.times(&b, "started"), 2);
        // The new process counts on from the old tickets.
        let d = r.spawn("d", json!({}));
        assert!(r.session(&d).ticket > Some(2));
        r.finish(&c, "C");
        r.running(&d);
        r.finish(&d, "D");
        r.rt.supervised = true;
        assert_eq!(
            r.call("desktop", "again", "restart", None, json!({}))
                .unwrap()["state"],
            "restarting"
        );
        assert_eq!(r.say("late", "resume_subagent", &a, "x"), Err(UNAVAILABLE));
        rt.shutdown().unwrap();
        drop(rt);
        let rt = start(&config(), dir);
        assert_eq!(
            rt.store.receipt("desktop", "again", None).unwrap().unwrap()["state"],
            "restarted"
        );
    });
}

#[test]
fn the_owner_alone_switches_profiles_and_opens_a_shell() {
    rig(config(), |r| {
        let shell = json!({"agent_type":"shell","leaf_worker":false,"task":""});
        assert_eq!(
            r.call("parent", "s", "spawn_subagent", None, shell),
            Err(Error(403, "owner_only"))
        );
        let profiles = |r: &Rig, actor| r.rt.profiles(actor, None).unwrap().to_string();
        assert!(!profiles(r, "parent").contains("shell"));
        let profiles = profiles(r, "desktop");
        assert!(profiles.contains("shell") && profiles.contains("cmd.exe"));
        let bypass = task(json!({"approval_mode":"bypass"}));
        assert_eq!(
            r.call("parent", "s", "spawn_subagent", None, bypass),
            Err(Error(403, "bypass_not_allowed"))
        );
        for bad in [
            json!({"env":{"A":"b"}}),
            json!({"cwd":"C:/"}),
            json!({"model":"c/x"}),
            json!({"agent_type":"none"}),
        ] {
            let v = r.call("parent", "s", "spawn_subagent", None, task(bad));
            assert_eq!(v.unwrap_err().0, 400);
        }
        let a = r.spawn("a", json!({}));
        let b = r.spawn("b", json!({}));
        r.running(&a);
        let off = json!({"profiles":{"w":{"enabled":false}}});
        assert_eq!(
            r.call("parent", "off", "configure", None, off.clone()),
            Err(Error(403, "owner_only"))
        );
        let bad = json!({"profiles":{"w":{"executable":"relative.exe"}}});
        assert_eq!(
            r.call("desktop", "bad", "configure", None, bad),
            Err(INVALID)
        );
        r.call("desktop", "off", "configure", None, off).unwrap();
        r.until("the queue to be cancelled", |r| r.session(&b).archived);
        assert_eq!(r.receipt("b")["state"], "cancelled");
        assert_eq!(r.session(&a).status, Status::Running);
        let v = r.call("parent", "c", "spawn_subagent", None, task(json!({})));
        assert_eq!(v, Err(Error(409, "profile_disabled")));
        assert_eq!(
            r.rt.store.settings().unwrap()["profiles"]["w"]["enabled"],
            false
        );
    });
}

#[test]
fn a_refused_start_and_an_exit_free_their_slot() {
    rig(config(), |r| {
        let a = r.spawn("a", json!({"task":"refuse"}));
        r.until("the refusal", |r| r.session(&a).archived);
        assert_eq!(
            (&r.receipt("a")["state"], &r.receipt("a")["accepted"]),
            (&json!("failed"), &json!(false))
        );
        let b = r.spawn("b", json!({}));
        r.running(&b);
        let c = r.spawn("c", json!({}));
        r.say("m", "send_to_subagent", &b, "never").unwrap();
        r.rt.core
            .write(&r.session(&b).binding.session_instance, b"exit 3\r", INPUT)
            .unwrap();
        r.until("the exit", |r| r.session(&b).settled());
        let s = r.session(&b);
        assert_eq!(
            (s.error.as_deref(), s.exit_code),
            (Some("engine_exited"), Some(3))
        );
        assert_eq!(r.receipt("m")["state"], "cancelled");
        r.running(&c);
        r.act("kill", "terminate_subagent", &c).unwrap();
        r.until("the end", |r| {
            r.receipt("kill")["state"] == "closed" && r.rt.workers.is_empty()
        });
        r.act("close", "terminate_subagent", &b).unwrap();
        r.until("the close", |r| r.receipt("close")["state"] == "closed");
    });
}

#[test]
fn a_caller_adds_servers_by_address_and_only_what_the_engine_honours() {
    rig(config(), |r| {
        let web = json!({"web":{"url":"http://127.0.0.1:9/mcp","headers":{"x-key":"k"}}});
        let sid = r.spawn("a", json!({"mcp_servers":web,"strict_mcp_config":false}));
        r.running(&sid);
        let s = r.session(&sid);
        let run = r.dir.join("runs").join(&s.binding.session_instance);
        let seen: Value =
            serde_json::from_slice(&fs::read(run.join("spawn.json")).unwrap()).unwrap();
        assert_eq!(
            (&seen["mcp_servers"], &seen["strict_mcp_config"]),
            (&web, &Value::Null)
        );
        for (n, (extra, code)) in [
            (
                json!({"mcp_servers":{"x":{"command":"evil.exe"}}}),
                "invalid",
            ),
            (
                json!({"mcp_servers":{"x":{"url":"http://a","args":["x"]}}}),
                "invalid",
            ),
            (json!({"mcp_servers":{"x":{"url":"file:///a"}}}), "invalid"),
            (
                json!({"mcp_servers":{"x":{"url":"http://a","headers":{"a":"b\r\nc: d"}}}}),
                "invalid",
            ),
            (json!({"mcp_servers":{"a b":{"url":"http://a"}}}), "invalid"),
            (
                json!({"compaction_threshold":{"unit":"tokens","value":0}}),
                "invalid",
            ),
            (json!({"strict_mcp_config":true}), "setting_unsupported"),
            (
                json!({"disabled_mcp_servers":["web"]}),
                "setting_unsupported",
            ),
            (json!({"extra_roots":["C:/"]}), "cwd_not_allowed"),
        ]
        .into_iter()
        .enumerate()
        {
            let got = r.call(
                "parent",
                &format!("b{n}"),
                "spawn_subagent",
                None,
                task(extra),
            );
            assert_eq!(got.unwrap_err().1, code, "{n}");
        }
    });
}

#[test]
fn r2_2_terminal_and_recovery_projection_failures_recover_via_runtime_owner() {
    // Part A: Real Runtime + Worker exit/retirement path with transcript_items blocked.
    rig(config(), |r| {
        let sid = r.spawn("s1", json!({}));
        r.running(&sid);
        let inst = r.session(&sid).binding.session_instance.clone();
        let root = r.dir.join("runs").join(&inst);

        // Block ONLY transcript_items inserts (normal sessions/events stay writable).
        let raw = rusqlite::Connection::open(r.dir.join("runtime.db")).unwrap();
        raw.execute_batch(
            "CREATE TRIGGER block_tx_r2_2 BEFORE INSERT ON transcript_items
             BEGIN SELECT RAISE(ABORT, 'injected_r2_2'); END;",
        )
        .unwrap();

        // Deliver a tool delta alongside final_response and immediately exit the process.
        let delta = crate::insights::feed::delta_tool_call(
            "c_term",
            "Bash",
            &json!({"command": "echo terminal"}),
            1000,
            "",
        );
        fs::write(root.join("feed.json"), json!([delta]).to_string()).unwrap();
        r.finish(&sid, "final ok");
        let settled_rev = r.session(&sid).revision;

        // Archive and wait until the worker has fully retired and been removed from `rt.workers`.
        r.act("arch1", "collect_and_terminate", &sid).unwrap();
        r.until("worker retired and removed", |r| r.rt.workers.is_empty());
        assert!(r.session(&sid).archived);
        let archived_rev = r.session(&sid).revision;
        assert!(archived_rev > settled_rev);

        // Unresolved batch MUST now live in Runtime's own retry owner with a future backoff deadline.
        assert_eq!(r.rt.feed_retries.pending.len(), 1);
        assert!(r.rt.feed_retries.due.is_some());

        // Restore projection storage. Pumping BEFORE backoff deadline must respect backoff!
        raw.execute_batch("DROP TRIGGER block_tx_r2_2;").unwrap();
        r.rt.feed_retries.due = Some(Instant::now() + Duration::from_secs(30));
        r.rt.pump().unwrap();
        assert_eq!(
            r.rt.feed_retries.pending.len(),
            1,
            "ordinary pump before deadline must not bypass retry backoff"
        );

        // Once backoff deadline arrives, normal Runtime::pump() drains and persists the item!
        r.rt.feed_retries.due = Some(Instant::now() - Duration::from_millis(1));
        r.rt.pump().unwrap();
        assert!(r.rt.feed_retries.pending.is_empty());
        assert_eq!(r.session(&sid).revision, archived_rev);

        let feed = r.rt.store.feed("parent", &sid, 80, None).unwrap();
        let tools: Vec<&Value> = feed["entries"]
            .as_array()
            .unwrap()
            .iter()
            .filter(|e| e["kind"] == "tool")
            .collect();
        assert_eq!(tools.len(), 1);
        assert_eq!(tools[0]["tool"]["call_id"], "c_term");
        drop(raw);
    });

    // Part B: Startup Runtime::open recovery with transcript_items blocked adopts unresolved
    // backlog from temporary recovery workers into Runtime::feed_retries and recovers via pump().
    within(|dir| {
        let cfg = config();
        let (sid, inst) = {
            let mut rt = start(&cfg, dir);
            let mut r = Rig { rt: &mut rt, dir };
            let sid = r.spawn("s2", json!({}));
            r.running(&sid);
            let inst = r.session(&sid).binding.session_instance.clone();
            // Simulate abrupt Hub crash without clean shutdown (drop without retiring session).
            rt.core.kill_all(Duration::from_secs(2)).unwrap();
            (sid, inst)
        };
        // Write recovery evidence (facts + feed) and block transcript_items before reopening Runtime.
        let root = dir.join("runs").join(&inst);
        let rec_delta = crate::insights::feed::delta_tool_call(
            "c_rec",
            "Read",
            &json!({"file_path": "src/recovered.rs"}),
            2000,
            "",
        );
        fs::write(root.join("feed.json"), json!([rec_delta]).to_string()).unwrap();
        fs::write(
            root.join("facts.json"),
            json!({"final_response": "recovered answer"}).to_string(),
        )
        .unwrap();
        let raw = rusqlite::Connection::open(dir.join("runtime.db")).unwrap();
        raw.execute_batch(
            "CREATE TRIGGER block_tx_rec BEFORE INSERT ON transcript_items
             BEGIN SELECT RAISE(ABORT, 'injected_rec'); END;",
        )
        .unwrap();

        let mut rt = start(&cfg, dir);
        assert_eq!(rt.store.session("parent", &sid).unwrap().archived, true);
        assert_eq!(
            rt.store
                .session("parent", &sid)
                .unwrap()
                .final_response
                .as_deref(),
            Some("recovered answer")
        );
        assert_eq!(rt.feed_retries.pending.len(), 1);
        let rev_after_rec = rt.store.session("parent", &sid).unwrap().revision;

        raw.execute_batch("DROP TRIGGER block_tx_rec;").unwrap();
        rt.feed_retries.due = Some(Instant::now() - Duration::from_millis(1));
        rt.pump().unwrap();
        assert!(rt.feed_retries.pending.is_empty());
        assert_eq!(
            rt.store.session("parent", &sid).unwrap().revision,
            rev_after_rec
        );
        let feed = rt.store.feed("parent", &sid, 80, None).unwrap();
        let tools: Vec<&Value> = feed["entries"]
            .as_array()
            .unwrap()
            .iter()
            .filter(|e| e["kind"] == "tool")
            .collect();
        assert_eq!(tools.len(), 1);
        assert_eq!(tools[0]["tool"]["call_id"], "c_rec");
        drop(raw);
    });
}

#[test]
fn b7_real_runtime_resume_accepted_and_queued_persists_prompts() {
    rig(config(), |r| {
        // 1. Complete and archive session A with native_session so it is resumable.
        let a = r.spawn("a1", task(json!({"task": "first task"})));
        r.running(&a);
        r.finish(&a, "answer 1");
        r.act("arch-a", "collect_and_terminate", &a).unwrap();
        r.until("a worker gone", |r| r.rt.workers.is_empty());

        // 2. Immediate resume (`resume_accepted`) carries payload.text into feed!
        r.say("res-imm", "resume_subagent", &a, "immediate resume prompt")
            .unwrap();
        r.running(&a);
        r.finish(&a, "answer 2");
        r.act("arch-a2", "collect_and_terminate", &a).unwrap();
        r.until("a2 worker gone", |r| r.rt.workers.is_empty());

        // 3. Occupy the single concurrency slot with session B, then resume A (`resume_queued`)!
        let b = r.spawn("b1", task(json!({"task": "blocker"})));
        r.running(&b);
        let queued = r
            .say("res-q", "resume_subagent", &a, "queued resume prompt")
            .unwrap();
        assert_eq!(queued["state"], "queued");

        let feed = r.rt.store.feed("parent", &a, 80, None).unwrap();
        let prompts: Vec<&str> = feed["entries"]
            .as_array()
            .unwrap()
            .iter()
            .filter(|e| e["kind"] == "parent")
            .filter_map(|e| e["text"].as_str())
            .collect();
        assert_eq!(
            prompts,
            vec!["immediate resume prompt", "queued resume prompt"]
        );
        r.finish(&b, "b done");
    });
}
