//! What the desktop app is asked, what it reports, and what a restart keeps.
use super::*;
use crate::desktop::{Report, Request, State};
use tokio::sync::mpsc::{channel, error::TryRecvError};

fn receipt(r: &Rig, cid: &str) -> Option<Value> {
    r.rt.store.receipt("desktop", cid, None).unwrap()
}
fn ask(r: &mut Rig, cid: &str, payload: Value) -> Result<Value> {
    r.call("desktop", cid, "desktop", None, payload)
}
fn state(r: &Rig, cid: &str) -> Value {
    receipt(r, cid).unwrap()["state"].clone()
}

#[test]
fn a_request_reaches_the_desktop_once_and_only_its_report_settles_it() {
    rig(config(), |r| {
        let restart = json!({"op":"restart"});
        let gone = Err(Error(409, "desktop_unavailable"));
        assert_eq!(ask(r, "a", restart.clone()), gone);
        let (tx, mut rx) = channel::<Request>(1);
        r.rt.desktop = Some(tx);
        assert_eq!(
            r.call("parent", "a", "desktop", None, restart.clone()),
            Err(Error(403, "owner_only"))
        );
        assert_eq!(
            r.call("desktop", "a", "desktop", Some("s"), restart.clone()),
            Err(INVALID)
        );
        assert_eq!(ask(r, "a", json!({"op":"replace"})), Err(INVALID));
        assert_eq!(ask(r, &"x".repeat(121), restart.clone()), Err(INVALID));
        assert!(receipt(r, "a").is_none(), "a refusal leaves no receipt");
        let accepted = json!({"v":1,"command_id":"a","op":"restart","state":"accepted"});
        assert_eq!(ask(r, "a", restart.clone()).unwrap(), accepted);
        // No place is left. That one can be sent again once the desktop has read.
        assert_eq!(ask(r, "b", json!({"op":"preview"})), gone);
        assert!(receipt(r, "b").is_none());
        let sent = rx.try_recv().unwrap();
        assert_eq!(
            (sent.id.as_str(), json!(sent.payload.op)),
            ("a", json!("restart"))
        );
        // The same request, with its defaults written out, is not sent twice.
        let full = json!({"op":"restart","staged":false,"auto_upgrade":true});
        assert_eq!(ask(r, "a", full).unwrap(), accepted);
        assert_eq!(
            ask(r, "a", json!({"op":"restart","auto_upgrade":false})),
            Err(Error(409, "key_reuse"))
        );
        assert_eq!(rx.try_recv().unwrap_err(), TryRecvError::Empty);

        // A report on another command, or by the number of somebody else's, changes nothing.
        let mine = r.call("desktop", "own", "spawn_subagent", None, task(json!({})));
        let before = mine.map(|_| receipt(r, "own")).unwrap();
        r.spawn("theirs", json!({}));
        let theirs = r.receipt("theirs");
        for id in ["own", "theirs", "nobody"] {
            r.rt.store.report(&Report::new(id, State::Failed)).unwrap();
        }
        assert_eq!((receipt(r, "own"), r.receipt("theirs")), (before, theirs));
        assert!(receipt(r, "nobody").is_none());

        let mut done = Report::new("a", State::Refused);
        done.code = Some("busy".into());
        for (report, now) in [
            (Report::new("a", State::Confirming), "confirming"),
            (done, "refused"),
            (Report::new("a", State::Restarted), "refused"),
        ] {
            r.rt.store.report(&report).unwrap();
            assert_eq!(state(r, "a"), now);
        }
        assert_eq!(receipt(r, "a").unwrap()["code"], "busy");
        // While it drains, nothing new goes out, but a repeat still finds its receipt.
        r.rt.restarting = true;
        assert_eq!(ask(r, "c", restart.clone()), Err(UNAVAILABLE));
        assert_eq!(ask(r, "a", restart).unwrap()["state"], "refused");
        r.rt.restarting = false;
    });
}

#[test]
fn a_restart_accounts_for_every_session_and_open_request() {
    within(|dir| {
        let mut config = config();
        config["limits"] = json!({"terminals":1});
        let mut rt = start(&config, dir);
        let (tx, _rx) = channel(8);
        (rt.supervised, rt.desktop) = (true, Some(tx));
        let mut r = Rig { rt: &mut rt, dir };
        let a = r.spawn("a", json!({}));
        r.running(&a);
        r.finish(&a, "A");
        // Only one terminal may exist, so these two wait for the first to leave.
        let [b, c] = ["b", "c"].map(|cid| r.spawn(cid, json!({})));
        for cid in ["open", "asked", "at-work", "over"] {
            ask(&mut r, cid, json!({"op":"restart"})).unwrap();
        }
        for (cid, now) in [
            ("asked", State::Confirming),
            ("at-work", State::Working),
            ("over", State::Cancelled),
        ] {
            r.rt.store.report(&Report::new(cid, now)).unwrap();
        }
        let body = r.call("desktop", "r", "restart", None, json!({})).unwrap();
        let was = |sid: &str, status: &str| json!({"session_id":sid,"status":status});
        assert_eq!(
            body["sessions"],
            json!([was(&a, "done"), was(&b, "queued"), was(&c, "queued")])
        );
        rt.shutdown().unwrap();
        drop(rt);

        // One is lost on the way, and at first the new process cannot start.
        let db = rusqlite::Connection::open(dir.join("runtime.db")).unwrap();
        db.execute(
            "UPDATE sessions SET archived=1,image=json_set(image,'$.status','failed','$.archived',json('true')) WHERE sid=?",
            [&c],
        )
        .unwrap();
        db.execute("INSERT INTO settings VALUES(1,'{\"concurrency\":1}')", [])
            .unwrap();
        let parsed = Config::parse(config.to_string().as_bytes()).unwrap();
        let failed = Runtime::open(parsed, dir, Arc::new(Notify::new()), Signals::default());
        assert!(failed.is_err());
        let raw = "SELECT json_extract(body,'$.state') FROM receipts WHERE cid='r'";
        let now: String = db.query_row(raw, [], |r| r.get(0)).unwrap();
        assert_eq!(now, "restarting", "a start that failed settles nothing");
        db.execute("DELETE FROM settings", []).unwrap();
        drop(db);

        let mut rt = start(&config, dir);
        let r = Rig { rt: &mut rt, dir };
        let is = |sid: &str, state: &str| json!({"session_id":sid,"state":state});
        assert_eq!(
            receipt(&r, "r").unwrap(),
            json!({"v":1,"command_id":"r","accepted":true,"state":"restarted",
                "sessions":[is(&a, "kept"), is(&b, "kept"), is(&c, "lost")]})
        );
        for cid in ["open", "asked", "at-work"] {
            assert_eq!(state(&r, cid), "unconfirmed", "{cid}");
        }
        assert_eq!(state(&r, "over"), "cancelled");
        // The desktop still knows. Its exact result counts, late progress does not.
        for (now, seen) in [
            (State::Working, "unconfirmed"),
            (State::Restarted, "restarted"),
        ] {
            r.rt.store.report(&Report::new("open", now)).unwrap();
            assert_eq!(state(&r, "open"), seen);
        }
    });
}

#[test]
fn the_summary_counts_all_and_shows_only_what_the_owner_must_answer() {
    let mut config = config();
    config["concurrency"] = json!({"default":2});
    rig(config, |r| {
        let secret = json!({"task":"private words","title":"private title"});
        let v = r.call("desktop", "own", "spawn_subagent", None, task(secret));
        let own = v.unwrap()["session_id"].as_str().unwrap().to_owned();
        r.until("start", |r| {
            r.rt.store.session("desktop", &own).unwrap().status == Status::Running
        });
        let theirs = r.spawn("theirs", json!({}));
        r.running(&theirs);
        r.spawn("later", json!({}));
        r.report(&theirs, card("t", "one"));
        let instance = |r: &Rig| {
            let s = r.rt.store.session("desktop", &own).unwrap();
            s.binding.session_instance
        };
        let root = dir_of(r, &instance(r));
        fs::write(root.join("facts.tmp"), card("o", "two").to_string()).unwrap();
        fs::rename(root.join("facts.tmp"), root.join("facts.json")).unwrap();
        r.until("both cards", |r| {
            r.rt.store.summary().unwrap().counts.waiting == 2
        });
        let request = r.rt.store.session("desktop", &own).unwrap().request;
        let events = r.rt.store.sessions("desktop", &Default::default()).unwrap();
        assert_eq!(
            json!(r.rt.store.summary().unwrap()),
            json!({"v":1,"seq":events["seq"],
                "counts":{"live":3,"waiting":2,"running":0,"starting":1},
                "waits":[{"session_id":own,"request_id":request.unwrap().request_id,"kind":"approval"}]})
        );
    });
}
fn dir_of(r: &Rig, instance: &str) -> std::path::PathBuf {
    r.dir.join("runs").join(instance)
}

#[test]
fn a_poll_after_a_restart_sees_at_once_what_it_missed() {
    within(|dir| {
        let mut rt = start(&config(), dir);
        let mut r = Rig { rt: &mut rt, dir };
        let a = r.spawn("a", json!({}));
        r.running(&a);
        let b = r.spawn("b", json!({}));
        rt.shutdown().unwrap();
        drop(rt);
        let changes = Signals::default();
        let parsed = Config::parse(config().to_string().as_bytes()).unwrap();
        let rt = Runtime::open(parsed, dir, Arc::new(Notify::new()), changes.clone()).unwrap();
        assert!(rt.store.session("parent", &b).unwrap().ticket.is_some());
        let seq = rt.store.summary().unwrap().seq;
        assert!(seq > 3 && *changes.seq.borrow() == seq);
    });
}
