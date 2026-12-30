//! Rows and screens below were recorded from Kimi Code 2.11.0.
use super::*;
use crate::engines::records::tests::{append, Dir};
use crate::engines::Adapter;

const SID: &str = "session_80d11adf-b424-4f4e-991f-c00f5fb4b30d";
const RULE: &str = "──────────────────────────────────────────────────────────────────────";
const READY: &str = " │  ▐█▛█▛█▌  Welcome to Kimi Code!  │
 ╭──────────────────────────────╮
 │ >                            │
 ╰──────────────────────────────╯
 Ask When Needed  hub-stub  …/work";

struct Run {
    dir: Dir,
    b: Binding,
    kimi: Kimi,
    pid: u32,
}
impl Run {
    fn new(task: &str) -> Self {
        let dir = Dir::new();
        let b = Binding::new("kimi");
        let mut kimi = Kimi::default();
        let request = kimi
            .launch(
                &profile(&dir),
                &json!({"task":task,"leaf_worker":true}),
                &dir.0,
                &b,
            )
            .unwrap();
        assert_eq!(request.session_id, b.session_instance);
        assert_eq!(request.argv[1..], ["-m", "stub"]);
        assert_eq!(request.env["KIMI_DISABLE_TELEMETRY"], "1");
        let pid = std::process::id();
        Self { dir, b, kimi, pid }
    }
    fn wire(&self, agent: &str) -> PathBuf {
        self.dir.0.join(format!(
            ".kimi-code/sessions/wd_x/{SID}/agents/{agent}/wire.jsonl"
        ))
    }
    fn row(&self, agent: &str, row: Value) {
        append(&self.wire(agent), &format!("{row}\n"));
    }
    fn lock(&self) {
        let lock = json!({"version":1,"pid":self.pid,"startedAt":now_ms()});
        append(
            &self
                .dir
                .0
                .join(format!(".kimi-code/locks/sessions/{SID}.lock")),
            &lock.to_string(),
        );
    }
    fn prompt(&self, turn: i64, text: &str) {
        self.row("main", json!({"type":"turn.prompt","input":[{"type":"text","text":text}],"origin":{"kind":"user"},"turnId":turn}));
    }
    fn say(&self, turn: i64, text: &str) {
        let event = |event| json!({"type":"context.append_loop_event","event":event});
        self.row(
            "main",
            event(json!({"type":"step.begin","turnId":turn.to_string()})),
        );
        self.row("main", event(json!({"type":"content.part","turnId":turn.to_string(),"part":{"type":"text","text":text}})));
    }
    fn end(&self, turn: i64, reason: &str, then: &str) {
        self.row(
            "main",
            json!({"type":"turn.ended","turnId":turn,"reason":reason,"continuation":then}),
        );
    }
    fn ask(&self, agent: &str, id: &str, command: &str) {
        if agent != "main" && !self.wire(agent).exists() {
            self.row(agent, json!({"type":"turn.prompt","turnId":0}));
        }
        self.row(agent, json!({"type":"interaction.request","id":id,"kind":"approval","request":{"turnId":0,"toolName":"Bash","display":{"kind":"command","command":command,"cwd":"W:\\work"}}}));
    }
    fn see(&mut self, screen: &str) -> Value {
        self.kimi.observe(&self.b, self.pid, screen).unwrap()
    }
    /// Up to the accepted prompt.
    fn begun(task: &str) -> Self {
        let mut run = Self::new(task);
        run.lock();
        run.prompt(0, &run.kimi.mark.text);
        let first = run.see(READY);
        assert_eq!(first["native_session"], SID);
        assert_eq!(first["turn_id"], run.b.turn_id);
        run
    }
}
fn profile(dir: &Dir) -> Value {
    json!({"executable":"X:/kimi.exe","home":dir.0,"cwd":"X:/work","model":"stub"})
}
/// Kimi's list of modes, which has the place of the composer.
fn modes(current: &str) -> String {
    let row = |name: &str| match name == current {
        true => format!("   ❯ {name} ← current\n     What it does.\n"),
        false => format!("     {name}\n     What it does.\n"),
    };
    let rows = ["Always Ask", "Ask When Needed", "Never Ask"].map(row);
    format!(
        " │  Welcome to Kimi Code!  │\n ╰──────────────────────────────╯\n{RULE}
  Select permission mode\n  ↑↓ navigate · Enter select · Esc cancel\n{}{RULE}\n hub-stub  …/work",
        rows.concat()
    )
}
const ASKS: &str = "\u{1b}[200~/permission\u{1b}[201~\r";
fn pause() {
    std::thread::sleep(Duration::from_millis(520));
}

#[test]
fn asks_unless_told_otherwise() {
    let dir = Dir::new();
    let work = dir.0.join("work");
    fs::create_dir_all(work.join("deep")).unwrap();
    let start = |mode: Value, permits: bool| {
        let mut profile = profile(&dir);
        profile["bypass_approvals"] = json!(permits);
        profile["cwd"] = json!(work.join("deep"));
        let b = Binding {
            session_instance: crate::contract::id("instance-"),
            ..Binding::new("kimi")
        };
        let spawn = json!({"task":"x","approval_mode":mode});
        let mut kimi = Kimi::default();
        let request = kimi.launch(&profile, &spawn, &dir.0, &b)?;
        let trusted = request.env.contains_key("KIMI_CODE_TRUST_WORKSPACE");
        assert!(!request.argv.iter().any(|a| a == "-y"));
        let auto = request.argv.contains(&"--auto".into());
        assert_eq!(auto, !kimi.asking);
        io::Result::Ok((auto, trusted))
    };
    assert_eq!(start(Value::Null, false).unwrap(), (false, true));
    assert_eq!(start(Value::Null, true).unwrap(), (true, true));
    assert_eq!(start(json!("ask"), true).unwrap(), (false, true));
    assert_eq!(start(json!("auto"), true).unwrap(), (false, true));
    assert_eq!(start(json!("bypass"), true).unwrap(), (true, true));
    assert!(start(json!("bypass"), false).is_err());
    // Give this fixture an explicit repo boundary, independent of TEMP.
    fs::create_dir(work.join(".git")).unwrap();
    append(&work.join("deep/.kimi-code/local.toml"), "x");
    assert_eq!(start(Value::Null, false).unwrap(), (false, false));
    fs::rename(work.join("deep/.kimi-code"), work.join(".kimi-code")).unwrap();
    assert_eq!(start(Value::Null, false).unwrap(), (false, false));
    assert_eq!(start(Value::Null, true).unwrap(), (true, true));
    // Kimi then asks whether to trust it, unless its user did so before.
    let mut run = Run::new("x");
    let asked =
        format!("{RULE}\n  Trust this project?\n   ❯ Trust and continue\n     Exit\n{RULE}");
    assert_eq!(run.see(&format!("Trust this project?\n{READY}")), json!({}));
    let error = run.see(&asked)["trace"]["message"].clone();
    assert!(error.as_str().unwrap().contains("local.toml"), "{error}");
}

#[test]
fn types_only_after_the_mode_is_proven() {
    // The status row can be configured, and is not evidence.
    let ready = READY.replace("Ask When Needed", "");
    for (mode, keys) in [
        ("Always Ask", "\u{1b}"),
        ("Ask When Needed", "\u{1b}[A\r"),
        ("Never Ask", "\u{1b}[A\u{1b}[A\r"),
    ] {
        let mut run = Run::new("x");
        assert_eq!(run.see(&modes(mode)), json!({}));
        run.see(&ready);
        pause();
        assert_eq!(run.see(&ready)["input"], ASKS);
        assert_eq!(run.see(&modes(mode))["input"], keys);
        assert_eq!(run.kimi.asks, mode == "Always Ask");
        // Kimi refused, or did not get the keys.
        run.see(&format!("  Failed to set permission mode: x\n{ready}"));
        assert_eq!(run.kimi.asks, mode == "Always Ask");
        run.see(&format!(
            "  Permission mode: Always Ask\n  Permission mode: Never Ask\n{ready}"
        ));
        assert_eq!(run.kimi.asks, mode == "Always Ask");
        run.see(&format!("  Permission mode: Always Ask\n{ready}"));
        assert!(run.kimi.asks);
    }
    // Text of the conversation that looks like the list, above the composer.
    let mut run = Run::new("x");
    run.see(&format!("{}\n{READY}", modes("Always Ask")));
    assert!(!run.kimi.asks);
}

#[test]
fn a_record_of_another_mode_ends_the_turn_and_the_process() {
    let set = |run: &Run, agent: &str, mode: &str| {
        run.row(agent, json!({"type":"permission.set_mode","mode":mode}))
    };
    let mut run = Run::new("x");
    run.lock();
    // The configured mode comes first, and a helper begins with it as well.
    set(&run, "main", "yolo");
    set(&run, "agent-0", "yolo");
    assert!(run.see(READY)["error"].is_null());
    set(&run, "main", "manual");
    run.prompt(0, &run.kimi.mark.text);
    assert!(run.see(READY)["error"].is_null());
    set(&run, "main", "auto");
    let out = run.see(READY);
    assert_eq!(
        (&out["error"], &out["draft"]),
        (&json!("not_asking"), &json!(true))
    );

    // Without approvals any mode will do.
    let mut run = Run::new("x");
    run.kimi.asking = false;
    run.lock();
    set(&run, "main", "auto");
    run.prompt(0, &run.kimi.mark.text);
    assert!(run.see(READY)["error"].is_null());

    // A conversation goes on in its old mode until the record has the new one.
    run.end(0, "cancelled", "none");
    let lock = format!(".kimi-code/locks/sessions/{SID}.lock");
    fs::remove_file(run.dir.0.join(lock)).unwrap();
    let next = Binding {
        session_instance: "instance-2".into(),
        turn_id: "turn-2".into(),
        ..run.b.clone()
    };
    let spawn =
        json!({"task":"go on","native_session":SID,"native_instance":run.b.session_instance});
    let mut kimi = Kimi::default();
    kimi.launch(&profile(&run.dir), &spawn, &run.dir.0, &next)
        .unwrap();
    run.lock();
    let told = format!("  Permission mode: Always Ask\n{READY}");
    kimi.observe(&next, run.pid, &told).unwrap();
    assert!(!kimi.asks);
    set(&run, "main", "manual");
    kimi.observe(&next, run.pid, &told).unwrap();
    assert!(!kimi.asks);
    pause();
    assert_eq!(kimi.observe(&next, run.pid, READY).unwrap()["input"], ASKS);
    assert_eq!(
        kimi.observe(&next, run.pid, &modes("Always Ask")).unwrap()["input"],
        "\u{1b}"
    );
    assert!(kimi.asks);
}

fn panel(body: &str) -> String {
    format!(
        "{RULE}
   ▶ Run this command?

   cwd: W:\\work
   Dangerous: recursive delete
{body}

   ▶ 1. Approve once
     2. Approve for this session
     3. Reject
     4. Reject with feedback

   ↑/↓ select · 1/2/3/4 choose · ↵ confirm
 {RULE}
 Ask When Needed  hub-stub"
    )
}

#[test]
fn types_once_and_reports_the_answer_of_its_own_turn() {
    let mut run = Run::new("do it\r\nnow 雪");
    // The composer alone comes too early.
    assert_eq!(run.see(&READY.replace("Welcome", "")), json!({}));
    assert_eq!(run.see(READY), json!({}));
    run.kimi.asks = true;
    assert_eq!(run.see(READY), json!({}));
    pause();
    let input = run.see(READY)["input"].as_str().unwrap().to_owned();
    let text = run.kimi.mark.text.clone();
    assert!(text.starts_with("[Hub Session: session_id=kimi-") && text.ends_with("do it\nnow 雪"));
    assert_eq!(input, format!("\u{1b}[200~{text}\u{1b}[201~\r"));
    assert_eq!(run.see(READY), json!({}));

    run.lock();
    run.prompt(0, &text);
    run.say(0, "thinking aloud");
    run.say(0, "waiting");
    run.end(0, "completed", "background");
    let out = run.see("");
    assert_eq!(out["native_session"], SID);
    assert!(out["final_response"].is_null());
    let stop = json!({"action":"interrupt","screen":"working"});
    assert!(run.kimi.extra(&run.b, &stop).is_err());
    // The callback of the background task is a new native turn.
    run.row(
        "main",
        json!({"type":"turn.prompt","input":[],"origin":{"kind":"task"},"turnId":1}),
    );
    assert_eq!(run.kimi.extra(&run.b, &stop).is_err(), true);
    run.see("");
    assert_eq!(
        run.kimi.extra(&run.b, &stop).unwrap(),
        json!({"input":"\u{1b}"})
    );
    run.say(1, "HUB_");
    run.row("main", json!({"type":"context.append_loop_event","event":{"type":"content.part","turnId":"1","part":{"type":"text","text":"OK 雪"}}}));
    run.end(1, "completed", "none");
    assert_eq!(run.see("")["final_response"], "HUB_OK 雪");
    assert_eq!(run.see(""), json!({}));

    // A follow-up with the same words as before binds to its own prompt only.
    let old = run.b.clone();
    run.b.turn_id = "turn-2".into();
    assert_eq!(run.kimi.follow_up(&run.b, &text).unwrap(), b"");
    assert!(run.kimi.observe(&old, run.pid, "").is_err());
    run.end(1, "completed", "none");
    assert_eq!(run.see(""), json!({}));
    run.prompt(2, &text);
    run.row("main", json!({"type":"turn.ended","turnId":2,"reason":"failed","error":{"code":"provider.api_error","message":"stub refused"}}));
    let error = run.see("");
    assert_eq!(error["error"], "provider.api_error");
    assert_eq!(error["trace"]["message"], "stub refused");
}

#[test]
fn refused_mode_input_is_not_retried_on_a_card() {
    let mut run = Run::new("x");
    let ready = READY.replace("Ask When Needed", "");
    run.see(&ready);
    pause();
    assert_eq!(run.see(&ready)["input"], ASKS);
    let refused = json!({"action":"input_refused","input":ASKS});
    assert!(run.kimi.extra(&Binding::new("kimi"), &refused).is_err());
    assert!(run
        .kimi
        .extra(&run.b, &json!({"action":"input_refused"}))
        .is_err());
    run.kimi.extra(&run.b, &refused).unwrap();
    assert!(run.kimi.extra(&run.b, &refused).is_err());
    let failed = run.see(&panel("   $ other"));
    assert_eq!(failed["error"], "follow_up_failed");
    assert!(failed["input"].is_null() && failed["draft"] == true);
}

#[test]
fn inline_reasons_need_an_echo_and_only_plain_rejections_use_a_follow_up() {
    for (inline, echo) in [(true, "not now"), (true, "other"), (false, "")] {
        let mut run = Run::begun("x");
        run.ask("main", "approval_a", "echo x");
        let mut shown = panel("   $ echo x");
        if !inline {
            shown = shown.replace("     4. Reject with feedback\n", "");
        }
        let mut card = run.see(&shown)["request"].clone();
        card["claim"] = json!({"deny_reason":"not now"});
        let keys = run.kimi.respond(&run.b, &card, "deny", &shown).unwrap();
        assert_eq!(keys[0], if inline { b'4' } else { b'3' });
        let resolved = json!({"type":"interaction.resolved","id":"approval_a","response":{"decision":"rejected","feedback":echo}});
        run.kimi.row("helper", &resolved).unwrap();
        assert!(run.kimi.closed.is_none());
        run.row("main", resolved);
        let fact = run.see("")["resolved"].clone();
        assert_eq!(fact["approved"], false);
        if inline {
            assert_eq!(
                fact["feedback"],
                if echo == "not now" {
                    "delivered"
                } else {
                    "unconfirmed"
                }
            );
            assert!(fact["feedback_text"].is_null());
        } else {
            assert!(fact["feedback_text"].as_str().unwrap().contains("not now"));
        }
    }
}

#[test]
fn approval_needs_the_record_and_its_panel() {
    let mut run = Run::begun("x");
    let shown = panel("   $ rm -rf two-a");
    assert_eq!(run.see(&shown), json!({}));
    run.ask("main", "approval_a", "rm -rf two-a");
    run.ask("main", "approval_b", "rm -rf two-b");
    assert_eq!(run.see(""), json!({}));
    let card = run.see(&shown)["request"].clone();
    assert_eq!(card["call_id"], "approval_a");
    assert_eq!(card["command"], "rm -rf two-a");
    assert_eq!(card["options"], json!(["approve", "deny"]));
    assert_eq!(card["root_pid"], run.pid);
    let respond = |run: &mut Run, card: &Value, decision: &str, screen: &str| {
        run.kimi.respond(&run.b, card, decision, screen)
    };
    assert_eq!(respond(&mut run, &card, "approve", &shown).unwrap(), b"1");
    let mut denied = card.clone();
    denied["claim"] = json!({"deny_reason":"not in\nthis folder"});
    assert_eq!(
        respond(&mut run, &denied, "deny", &shown).unwrap(),
        b"4\x1b[200~not in this folder\x1b[201~\r"
    );
    // Another box, or an answer that was already recorded.
    assert!(respond(&mut run, &card, "approve", &panel("   $ rm -rf two-b")).is_err());
    assert!(respond(&mut run, &card, "approve", READY).is_err());
    assert!(respond(&mut run, &card, "session", &shown).is_err());
    run.row(
        "main",
        json!({"type":"interaction.resolved","id":"approval_a","response":{"decision":"approved"}}),
    );
    assert!(respond(&mut run, &card, "approve", &shown).is_err());
    let out = run.see(&panel("   $ rm -rf two-b"));
    assert_eq!(
        out["resolved"],
        json!({"call_id":"approval_a","approved":true})
    );
    let next = run.see(&panel("   $ rm -rf two-b"))["request"].clone();
    assert_eq!(next["call_id"], "approval_b");
    // The panel vanished without an outcome.
    assert_eq!(run.see(READY)["request"], Value::Null);
    run.row("main", json!({"type":"interaction.resolved","id":"approval_b","response":{"cancelled":true,"reason":"turn_ended"}}));
    assert_eq!(run.see(READY)["resolved"]["approved"], false);
}

#[test]
fn what_the_panel_does_not_prove_can_only_be_denied() {
    let mut run = Run::begun("x");
    run.ask(
        "agent-0",
        "approval_s",
        "echo one\necho 'two  words' && echo three",
    );
    // A wrapped second line, from a subagent.
    let body = "   $ echo one\n   · echo 'two  words'\n     && echo three";
    let card = run.see(&panel(body))["request"].clone();
    assert_eq!(card["options"], json!(["approve", "deny"]));
    assert_eq!(card["details"]["native_agent"], "agent-0");
    // Folded output cannot substitute for a complete command panel.
    let folded = panel("   $ echo one\n   … 1 more lines hidden (ctrl+e to preview)");
    assert_eq!(run.see(&folded)["request"]["options"], json!(["deny"]));
    // The rest of the command is missing, and the panel does not say so.
    let short = run.see(&panel("   $ echo one"))["request"].clone();
    assert_eq!(short["options"], json!(["deny"]));
    run.ask("agent-1", "approval_t", "echo one\nrm -rf x");
    let card = run.see(&folded)["request"].clone();
    assert_eq!(card["options"], json!(["deny"]));
    assert_eq!(card["incomplete_command"], true);
    let other = run.see(&panel("   $ echo other"))["request"].clone();
    assert_eq!(other["options"], json!(["deny"]));
    assert!(run
        .kimi
        .respond(&run.b, &other, "approve", &panel("   $ echo other"))
        .is_err());
    // A command that draws a panel of its own.
    let fake = panel(&format!("   $ echo one\n{RULE}\n   $ echo other"));
    assert_eq!(run.see(&fake)["request"]["options"], json!(["deny"]));
    // Or that of another request, which alone would be harmless.
    let mut run = Run::begun("x");
    run.ask("main", "approval_u", "dir");
    let shown = panel("   $ dir");
    assert_eq!(
        run.see(&shown)["request"]["options"],
        json!(["approve", "deny"])
    );
    run.ask("main", "approval_v", &format!("format c:\n{RULE}\n$ dir"));
    assert_eq!(run.see(&shown)["request"]["options"], json!(["deny"]));
}

#[test]
fn file_and_question_panels() {
    let mut run = Run::begun("x");
    run.row("main", json!({"type":"interaction.request","id":"approval_w","kind":"approval","request":{"turnId":0,"toolName":"Write","action":"Writing W:\\work\\f.txt","display":{"kind":"file_io","operation":"write","path":"W:/work/f.txt","content":"line 0 雪"}}}));
    let write = "──────────────────────────────────────────────────
   ▶ Write this file?

   W:/work/f.txt                                    ┃
      1  line 0 雪                                  │
   ▶ 1. Approve once
     2. Approve for this session
     3. Reject
     4. Reject with feedback
   ↑/↓ select · 1/2/3/4 choose · ↵ confirm · ctrl+e preview · shift+↑/↓ scroll
 ──────────────────────────────────────────────────";
    let other = run.see(&write.replace("f.txt ", "f.txt.bak "))["request"].clone();
    assert_eq!(other["options"], json!(["deny"]));
    let card = run.see(write)["request"].clone();
    assert_eq!(card["tool"], "Write");
    assert_eq!(card["details"]["path"], "W:/work/f.txt");
    assert_eq!(card["command"], "Writing W:\\work\\f.txt\nline 0 雪");
    assert_eq!(card["options"], json!(["approve", "deny"]));
    run.row(
        "main",
        json!({"type":"interaction.resolved","id":"approval_w","response":{"decision":"rejected"}}),
    );
    assert_eq!(run.see(write)["resolved"]["approved"], false);
    // An edit counts its lines in front of the path.
    run.row("main", json!({"type":"interaction.request","id":"approval_e","kind":"approval","request":{"turnId":0,"toolName":"Edit","action":"Editing W:\\work\\f.txt","display":{"kind":"file_io","operation":"edit","path":"W:/work/f.txt","before":"a","after":"b"}}}));
    let edit = write.replace("Write this file?", "Apply these edits?");
    let edit = edit.replace("   W:/work/f.txt   ", "   +1 -1 W:/work/f.txt   ");
    assert_eq!(
        run.see(&edit)["request"]["options"],
        json!(["approve", "deny"])
    );
    let other = edit.replace("f.txt ", "g.txt ");
    assert_eq!(run.see(&other)["request"]["options"], json!(["deny"]));
    run.row(
        "main",
        json!({"type":"interaction.resolved","id":"approval_e","response":{"decision":"rejected"}}),
    );
    run.see(&edit);

    let ask = |multi: bool| json!({"question":"Which one?","options":[{"label":"Alpha"},{"label":"Beta"}],"multiSelect":multi});
    let row = |id: &str, questions: Value| json!({"type":"interaction.request","id":id,"kind":"question","request":{"turnId":0,"questions":questions}});
    run.row("main", row("question_1", json!([ask(false)])));
    let shown = "──────────────────────────────────────────────────
  question
   Pick    Submit
  ? Which one?
   → [1] Alpha
         a
     [2] Beta
         b
     [3] Other

   ↑↓ select  1-3 / ↵ choose  ←/→/tab switch  esc cancel
 ──────────────────────────────────────────────────";
    let mut card = run.see(shown)["request"].clone();
    assert_eq!(card["options"], json!(["Alpha", "Beta", "answer", "deny"]));
    assert_eq!(card["command"], "Which one?");
    let mut keys = |decision: &str, text: Value| {
        card["claim"] = json!({"text":text});
        let keys = run.kimi.respond(&run.b, &card, decision, shown);
        keys.map(|k| String::from_utf8(k).unwrap()).ok()
    };
    assert_eq!(keys("Beta", Value::Null).unwrap(), "2\r");
    assert_eq!(keys("answer", json!("Beta")).unwrap(), "2\r");
    assert_eq!(
        keys("answer", json!("free 雪")).unwrap(),
        "3\u{1b}[200~free 雪\u{1b}[201~\r\r"
    );
    assert_eq!(keys("answer", json!(" ")), None);
    assert_eq!(keys("deny", Value::Null).unwrap(), "\u{1b}");
    assert_eq!(keys("Beta", Value::Null).unwrap(), "2\r");
    run.row("main", json!({"type":"interaction.resolved","id":"question_1","response":{"answers":{"Which one?":"Beta"},"method":"number_key"}}));
    assert_eq!(run.see(shown)["resolved"]["approved"], true);
    run.row("main", row("question_2", json!([ask(true)])));
    assert_eq!(run.see(shown)["request"]["options"], json!(["deny"]));
}

#[test]
fn a_finished_turn_survives_the_process_and_only_its_owner_resumes() {
    let mut run = Run::begun("x");
    run.ask("main", "approval_a", "rm -rf a");
    run.see(&panel("   $ rm -rf a"));
    let saved = json!({"request":{"call_id":"approval_a"}});
    run.row(
        "main",
        json!({"type":"interaction.resolved","id":"approval_a","response":{"decision":"approved"}}),
    );
    run.say(0, "HUB_OK");
    run.end(0, "completed", "none");
    let mut again = Kimi::default();
    again.recover(&run.dir.0, &run.b, &saved).unwrap();
    let out = again.observe(&run.b, 0, "").unwrap();
    assert_eq!(
        out["resolved"],
        json!({"call_id":"approval_a","approved":true})
    );
    assert_eq!(out["final_response"], "HUB_OK");
    assert_eq!(out["native_session"], SID);
    let late = Binding {
        turn_id: "turn-9".into(),
        ..run.b.clone()
    };
    // Any other error would keep the hub from starting.
    let never = Kimi::default().recover(&run.dir.0, &late, &saved);
    assert_eq!(never.unwrap_err().kind(), NotFound);

    let next = Binding {
        session_instance: "instance-2".into(),
        turn_id: "turn-2".into(),
        ..run.b.clone()
    };
    let spawn = json!({"task":"go on","leaf_worker":false,"native_session":SID,"native_instance":run.b.session_instance});
    let profile = profile(&run.dir);
    // Our own process still holds the conversation.
    let busy = Kimi::default()
        .launch(&profile, &spawn, &run.dir.0, &next)
        .err()
        .unwrap();
    assert_eq!(busy.kind(), ResourceBusy);
    let lock = run
        .dir
        .0
        .join(format!(".kimi-code/locks/sessions/{SID}.lock"));
    fs::remove_file(&lock).unwrap();
    let next = Binding {
        session_instance: "instance-3".into(),
        ..next
    };
    let mut kimi = Kimi::default();
    let request = kimi.launch(&profile, &spawn, &run.dir.0, &next).unwrap();
    assert!(request.argv.ends_with(&["-S".into(), SID.into()]));
    // Not even a ready composer counts before the lock names the new process.
    kimi.observe(&next, run.pid, READY).unwrap();
    std::thread::sleep(Duration::from_millis(520));
    assert_eq!(kimi.observe(&next, run.pid, READY).unwrap(), json!({}));
    run.lock();
    assert_eq!(
        kimi.observe(&next, run.pid, READY).unwrap()["native_session"],
        SID
    );
    let stranger = Binding {
        session_id: "kimi-other".into(),
        session_instance: "instance-4".into(),
        ..next.clone()
    };
    assert!(Kimi::default()
        .launch(&profile, &spawn, &run.dir.0, &stranger)
        .is_err());
    // Compaction after a resume cannot rebind the earlier turn.
    fs::write(run.wire("main"), "").unwrap();
    run.prompt(0, &kimi.mark.text);
    run.say(0, "old");
    run.end(0, "completed", "none");
    assert!(kimi.observe(&next, run.pid, "").unwrap()["final_response"].is_null());
    run.prompt(1, &kimi.mark.text);
    run.say(1, "new");
    run.end(1, "completed", "none");
    assert_eq!(
        kimi.observe(&next, run.pid, "").unwrap()["final_response"],
        "new"
    );
}

#[test]
fn a_rewritten_record_is_read_again() {
    let mut run = Run::begun("x");
    run.say(0, "a long text that a compaction removes");
    run.see("");
    let text = run.kimi.mark.text.clone();
    fs::write(run.wire("main"), "").unwrap();
    run.prompt(0, &text);
    run.say(0, "HUB_OK");
    run.end(0, "completed", "none");
    assert_eq!(run.see("")["final_response"], "HUB_OK");
    // The same words again are another turn, also when all is read again.
    run.b.turn_id = "turn-2".into();
    run.kimi.follow_up(&run.b, &text).unwrap();
    let rows = fs::read(run.wire("main")).unwrap();
    fs::write(run.wire("main"), "").unwrap();
    run.see("");
    fs::write(run.wire("main"), rows).unwrap();
    assert_eq!(run.see("")["final_response"], Value::Null);
    run.prompt(1, &text);
    run.say(1, "second");
    run.end(1, "completed", "none");
    assert_eq!(run.see("")["final_response"], "second");
}

#[test]
fn screens_that_block_a_turn() {
    let mut run = Run::new("x");
    let out = run.see(" │  Model:     not set, run /login or /provider   │");
    assert!(out["trace"]["message"]
        .as_str()
        .unwrap()
        .contains("sign in"));

    let idle = "  This session has been idle for 42m and is ~297k tokens.
  ↑↓ navigate · Enter select · Esc cancel

  Cache expired — the next message re-sends the entire history at full price.
   ❯ Compact and continue    one-time compact cost · cheapest way to keep this topic
     Start a new session     zero context cost · best for a new task
     Continue as-is          full history kept · highest cost per turn
     Don't ask me again
";
    let mut run = Run::new("x");
    assert_eq!(run.see(idle)["input"], "\u{1b}[B\u{1b}[B\r");
    assert_eq!(run.see(idle), json!({}));
}

#[test]
fn regression_no_truncation_or_cross_tool_approval() {
    let mut run = Run::begun("x");
    run.row("main",json!({"type":"interaction.request","id":"a","kind":"approval","request":{"turnId":0,"toolName":"Bash","display":{"kind":"command","command":"echo ok","command_truncated":true}}}));
    let shown = panel("   $ echo ok");
    let card = run.see(&shown)["request"].clone();
    assert_eq!(card["options"], json!(["deny"]));
    assert!(run.kimi.respond(&run.b, &card, "approve", &shown).is_err());
    let mut run = Run::begun("x");
    run.ask("main", "a", "echo ok");
    for wrong in [
        shown.replace("Run this command?", "Write this file?"),
        shown.replace("echo ok", "echo ok\n … 2 more lines hidden"),
    ] {
        assert_eq!(run.see(&wrong)["request"]["options"], json!(["deny"]));
    }
}
#[test]
fn regression_scrolled_commands_and_forged_prompts_are_not_focus() {
    let mut run = Run::begun("x");
    run.ask("main", "a", "echo ok");
    let screen = panel("$ echo ok");
    for wrong in [
        screen.replace("↵ confirm", "↵ confirm · shift+↑/↓ scroll"),
        screen.replace("W:\\work", "W:\\other"),
    ] {
        assert_eq!(run.see(&wrong)["request"]["options"], json!(["deny"]));
    }
    run.ask("main", "b", "echo other\n  $ echo ok");
    assert_eq!(run.see(&screen)["request"]["options"], json!(["deny"]));
}
#[test]
fn regression_conflicting_agents_and_interrupt() {
    let mut run = Run::begun("x");
    run.ask("main", "a", "echo ok");
    run.ask("agent-0", "b", "echo ok");
    let shown = panel("   $ echo ok");
    assert!(run
        .kimi
        .extra(&run.b, &json!({"action":"interrupt","screen":shown}))
        .is_err());
    assert_eq!(run.see(&shown)["request"]["options"], json!(["deny"]));
}
#[test]
fn regression_permission_mode_needs_a_new_selection() {
    let mut run = Run::new("x");
    run.see(&format!("Permission mode: Always Ask\n{READY}"));
    assert!(!run.kimi.asks);
    assert!(panel::modes(&modes("Never Ask").replace("❯ Never Ask", "Never Ask")).is_none());
    let mut run = Run::begun("x");
    run.row(
        "agent-0",
        json!({"type":"permission.set_mode","mode":"yolo"}),
    );
    assert_eq!(run.see("")["draft"], true);
}
#[test]
fn regression_old_callbacks_and_helpers_do_not_own_new_turn() {
    let mut run = Run::new("x");
    run.lock();
    run.ask("agent-0", "old", "echo ok");
    assert!(run.see(&panel("   $ echo ok"))["request"].is_null());
    run.prompt(3, &run.kimi.mark.text);
    run.row(
        "main",
        json!({"type":"turn.prompt","input":[],"origin":{"kind":"task"},"turnId":1}),
    );
    run.say(1, "old");
    run.end(1, "completed", "none");
    assert!(run.see("")["final_response"].is_null());
    run.say(3, "new");
    run.end(3, "completed", "none");
    assert_eq!(run.see("")["final_response"], "new");
}
#[test]
fn regression_cancelled_question_feedback_and_exact_answer() {
    let shown=format!("{RULE}\nquestion\nPick    Submit\n? Which?\n→ [1] A\n[2] B\n[3] Other\n↑↓ select  1-3 / ↵ choose  esc cancel\n{RULE}");
    let request = json!({"turnId":0,"questions":[{"question":"Which?","multi_select":false,"options":[{"label":"A"},{"label":"B"}]}]});
    for decision in ["deny", "B"] {
        let mut run = Run::begun("x");
        run.row(
            "main",
            json!({"type":"interaction.request","id":"q","kind":"question","request":request}),
        );
        let mut card = run.see(&shown)["request"].clone();
        card["claim"] = json!({"deny_reason":"no preference"});
        run.kimi.respond(&run.b, &card, decision, &shown).unwrap();
        let response = if decision == "deny" {
            json!({"cancelled":true})
        } else {
            json!({"answers":{"Which?":"A"}})
        };
        run.row(
            "main",
            json!({"type":"interaction.resolved","id":"q","response":response}),
        );
        let fact = run.see("")["resolved"].clone();
        if decision == "deny" {
            assert!(fact["feedback_text"]
                .as_str()
                .is_some_and(|s| s.contains("no preference")));
        } else {
            assert_ne!(fact["approved"], true);
        }
    }
    let mut multi = request.clone();
    multi["questions"][0]["multi_select"] = json!(true);
    assert!(!panel::read(&shown).unwrap().fits(&multi));
    for bad in [
        shown.replace("Other", "Wrong"),
        shown.replace("? Which?", "? wrong ? Which?"),
    ] {
        assert!(!panel::read(&bad).unwrap().fits(&request));
    }
}

#[test]
fn earlier_helper_and_callbacks_stay_behind_the_watermark() {
    let mut run = Run::begun("first");
    run.ask("agent-0", "prior", "echo old");
    run.row(
        "agent-0",
        json!({"type":"interaction.resolved","id":"prior","response":{"decision":"approved"}}),
    );
    run.say(0, "old");
    run.end(0, "completed", "none");
    assert_eq!(run.see("")["final_response"], "old");
    run.b.turn_id = "second".into();
    run.kimi.follow_up(&run.b, "second").unwrap();
    run.prompt(1, "second");
    run.ask("agent-0", "late", "echo old");
    assert!(run.see(&panel("$ echo old"))["request"].is_null());
    run.say(1, "intermediate");
    run.end(1, "completed", "background");
    run.row(
        "main",
        json!({"type":"turn.prompt","input":[],"origin":{"kind":"task"},"turnId":2}),
    );
    run.say(2, "fresh");
    run.say(1, "late");
    run.end(1, "failed", "none");
    run.end(2, "completed", "none");
    assert_eq!(run.see("")["final_response"], "fresh");
    let mut recovered = Kimi::default();
    let saved = json!({"request":{"call_id":"prior","details":{"native_agent":"agent-0"}}});
    recovered.recover(&run.dir.0, &run.b, &saved).unwrap();
    let out = recovered.observe(&run.b, 0, "").unwrap();
    assert_eq!(out["final_response"], "fresh");
    assert!(out["resolved"].is_null() && out["input"].is_null());
}
#[test]
fn different_directories_do_not_share_a_keyboard_decision() {
    let mut run = Run::begun("x");
    run.ask("main", "a", "echo ok");
    let shown = panel("$ echo ok");
    let before = run.see(&shown)["request"].clone();
    assert_eq!(before["options"], json!(["approve", "deny"]));
    run.row("main",json!({"type":"interaction.request","id":"b","kind":"approval","request":{"turnId":0,"toolName":"Bash","display":{"kind":"command","command":"echo ok","cwd":"W:/elsewhere"}}}));
    assert!(run
        .kimi
        .respond(&run.b, &before, "approve", &shown)
        .is_err());
    assert_eq!(run.see(&shown)["request"]["options"], json!(["deny"]));
}
#[test]
fn identity_boundary_launch_checks_profile_before_creating_a_run() {
    let dir = Dir::new();
    let mut p = profile(&dir);
    let spawn = json!({"task":"x"});
    let b = Binding::new("kimi");
    for args in [
        json!(["-S", "other"]),
        json!(["-Sother"]),
        json!(["-V"]),
        json!(["--AUTO"]),
        json!(["--add_dir=elsewhere"]),
    ] {
        p["args"] = args;
        assert!(
            matches!(Kimi::default().launch(&p, &spawn, &dir.0, &b), Err(e) if e.kind() == InvalidInput)
        );
        assert!(!dir.0.join(&b.session_instance).exists());
    }
    p["args"] = json!(["--thinking=high"]);
    let req = Kimi::default().launch(&p, &spawn, &dir.0, &b).unwrap();
    assert_eq!(req.argv.last().unwrap(), "--thinking=high");
}

#[test]
fn roots_and_thinking_are_session_scoped() {
    let dir = Dir::new();
    let spawn = json!({"task":"x","thinking_level":"high","extra_roots":["X:/a b","X:/more"]});
    let request = Kimi::default()
        .launch(&profile(&dir), &spawn, &dir.0, &Binding::new("kimi"))
        .unwrap();
    assert_eq!(
        request.argv[1..],
        ["--add-dir=X:/a b", "--add-dir=X:/more", "-m", "stub"]
    );
    assert_eq!(request.env["KIMI_MODEL_THINKING_EFFORT"], "high");
}

#[test]
fn regression_recovery_reads_helper_confirmation_even_when_main_has_ended() {
    let mut run = Run::begun("task");
    run.ask("agent-0", "live", "echo ok");
    let mut card = run.see(&panel("$ echo ok"))["request"].clone();
    assert_eq!(card["details"]["native_agent"], "agent-0");
    card["claim"] = json!({"decision":"approve"});
    run.row(
        "agent-0",
        json!({"type":"interaction.resolved","id":"live","response":{"decision":"approved"}}),
    );
    run.say(0, "final");
    run.end(0, "completed", "none");
    let mut k = Kimi::default();
    k.recover(&run.dir.0, &run.b, &json!({"request":card}))
        .unwrap();
    let facts = k.observe(&run.b, 0, "").unwrap();
    assert_eq!(facts["resolved"], json!({"call_id":"live","approved":true}));
    assert_eq!(facts["final_response"], "final");
    assert!(facts["input"].is_null());
}

#[test]
fn r2_4_kimi_background_continuation_preserves_feed_across_batching() {
    let run_scenario = |split_observe: bool| -> (String, Vec<Value>) {
        let mut run = Run::begun("bg task");
        let call = json!({
            "type": "context.append_loop_event",
            "event": {
                "type": "tool.call",
                "turnId": "0",
                "payload": {"call_id": "k_c1", "name": "Bash", "args": {"command": "echo part0"}}
            }
        });
        let res = json!({
            "type": "context.append_loop_event",
            "event": {
                "type": "tool.result",
                "turnId": "0",
                "payload": {"call_id": "k_c1", "name": "Bash", "output": "part0_done"}
            }
        });
        run.row("main", call);
        run.row("main", res);
        run.say(0, "waiting on background job");
        run.end(0, "completed", "background");

        let mut all_feed = Vec::new();
        if split_observe {
            let mid = run.see("");
            assert!(mid["final_response"].is_null());
            all_feed.extend(run.kimi.take_feed());
        }

        // Background callback opens native turn 1 immediately in the wire log.
        run.row(
            "main",
            json!({"type": "turn.prompt", "input": [], "origin": {"kind": "task"}, "turnId": 1}),
        );
        run.say(1, "FINAL_BG_ANSWER");
        run.end(1, "completed", "none");

        let done = run.see("");
        all_feed.extend(run.kimi.take_feed());
        (
            done["final_response"].as_str().unwrap_or_default().to_owned(),
            all_feed,
        )
    };

    let (ans_split, feed_split) = run_scenario(true);
    let (ans_batch, feed_batch) = run_scenario(false);
    assert_eq!(ans_split, "FINAL_BG_ANSWER");
    assert_eq!(ans_batch, "FINAL_BG_ANSWER");

    // Persist both into Store::feed and require identical structured entries!
    let materialize = |deltas: &[Value], final_ans: &str| -> Vec<Value> {
        let dir = std::env::temp_dir().join(crate::contract::id("kimi-r2-4-"));
        std::fs::create_dir_all(&dir).unwrap();
        let mut store =
            crate::store::Store::open(&dir.join("runtime.db"), "owner", Default::default())
                .unwrap();
        let mut s = crate::contract::Session::new("owner", "kimi", "kimi", "bg task");
        s.status = crate::contract::Status::Running;
        let sid = s.binding.session_id.clone();
        let inst = s.binding.session_instance.clone();
        let turn = s.binding.turn_id.clone();
        store
            .save(&mut s, "spawn_accepted", json!({}), None, None)
            .unwrap();
        store.save_feed(&sid, &inst, &turn, deltas).unwrap();
        s.status = crate::contract::Status::Done;
        s.final_response = Some(final_ans.into());
        store
            .save(
                &mut s,
                "turn_ended",
                json!({"error": null, "final_response": final_ans}),
                None,
                None,
            )
            .unwrap();
        let out = store.feed("owner", &sid, 80, None).unwrap();
        let entries: Vec<Value> = out["entries"]
            .as_array()
            .unwrap()
            .iter()
            .map(|e| {
                json!({
                    "kind": e["kind"],
                    "text": e["text"],
                    "call_id": e["tool"]["call_id"],
                    "output": e["tool"]["output"],
                    "status": e["tool"]["status"],
                })
            })
            .collect();
        drop(store);
        let _ = std::fs::remove_dir_all(&dir);
        entries
    };

    let entries_split = materialize(&feed_split, &ans_split);
    let entries_batch = materialize(&feed_batch, &ans_batch);
    assert_eq!(entries_split, entries_batch);
    assert_eq!(
        entries_batch
            .iter()
            .filter_map(|e| e["kind"].as_str())
            .collect::<Vec<_>>(),
        vec!["task", "tool", "assistant", "final"]
    );
    assert_eq!(entries_batch[1]["call_id"], "k_c1");
    assert_eq!(entries_batch[1]["output"], "part0_done");
    assert_eq!(entries_batch[2]["text"], "waiting on background job");
}

#[test]
fn r3_2_kimi_repeated_direct_user_input_survives_hub_echo_suppression() {
    let mut run = Run::begun("check logs");
    // Initial Hub prompt was already matched & bound by Run::begun without emitting a user delta.
    // Now user directly types the EXACT SAME text "check logs" in Kimi TUI!
    run.prompt(1, "check logs");
    let out = run.see("");
    assert_eq!(out["error"], "unexpected_user_input");
    let deltas = run.kimi.take_feed();
    assert_eq!(deltas.len(), 1);
    assert_eq!(deltas[0]["payload"]["direct"], true);

    let dir = std::env::temp_dir().join(crate::contract::id("kimi-r3-2-"));
    std::fs::create_dir_all(&dir).unwrap();
    let mut store =
        crate::store::Store::open(&dir.join("runtime.db"), "owner", Default::default()).unwrap();
    let mut s = crate::contract::Session::new("owner", "kimi", "kimi", "check logs");
    s.status = crate::contract::Status::Running;
    let sid = s.binding.session_id.clone();
    let inst = s.binding.session_instance.clone();
    let turn = s.binding.turn_id.clone();
    store
        .save(&mut s, "spawn_accepted", json!({}), None, None)
        .unwrap();
    store.save_feed(&sid, &inst, &turn, &deltas).unwrap();

    let feed = store.feed("owner", &sid, 80, None).unwrap();
    let entries = feed["entries"].as_array().unwrap();
    let tasks: Vec<&str> = entries
        .iter()
        .filter(|e| e["kind"] == "task")
        .filter_map(|e| e["text"].as_str())
        .collect();
    let direct_users: Vec<(&str, &str)> = entries
        .iter()
        .filter(|e| e["kind"] == "parent")
        .map(|e| {
            (
                e["origin"].as_str().unwrap_or(""),
                e["text"].as_str().unwrap_or(""),
            )
        })
        .collect();
    assert_eq!(tasks, vec!["check logs"]);
    assert_eq!(direct_users, vec![("user", "check logs")]);

    drop(store);
    let _ = std::fs::remove_dir_all(&dir);
}

#[test]
fn r1_steer_keeps_native_completion_and_evidence() {
    let mut run = Run::begun("work");
    crate::engines::steer_note(&mut run.kimi, &run.b, READY);
    run.prompt(1, "mid-turn note");
    run.say(1, "after note");
    run.end(1, "completed", "none");
    let result = run.see("");
    crate::engines::assert_steered(&mut run.kimi, &result);
}

#[test]
fn r1_idle_first_turn_keeps_session_identity() {
    let mut run = Run::new("");
    run.b.turn_id = "turn-one".into();
    assert!(run.kimi.follow_up(&run.b, "hello").unwrap().is_empty());
    let prompt = &run.kimi.mark.text;
    assert!(prompt.starts_with(&format!("[Hub Session: session_id={}]", run.b.session_id)));
    assert!(prompt.contains("leaf worker") && prompt.ends_with("hello"));
    run.lock();
    run.prompt(0, prompt);
    assert_eq!(run.see(READY)["native_session"], SID);
}

#[test]
fn r1_steer_does_not_authorize_refused_or_replayed_input() {
    for replay in [false, true] {
        let mut run = Run::begun("work");
        crate::engines::steer_note(&mut run.kimi, &run.b, READY);
        if replay {
            run.prompt(1, "mid-turn note");
            run.prompt(2, "mid-turn note");
        } else {
            run.prompt(1, "not submitted");
        }
        let out = run.see("");
        assert_eq!(out["error"], "unexpected_user_input");
        assert!(out["final_response"].is_null());
    }
}

#[test]
fn live_steer_continues_across_native_turn_boundary_after_turn_ended() {
    // Reproduces real Kimi Code CLI wire.jsonl: Turn 0 finishes with `turn.ended` (no continuation),
    // and milliseconds later Turn 1 starts with `turn.prompt` carrying our staged mid-turn interjection.
    let mut run = Run::begun("work");
    crate::engines::steer_note(&mut run.kimi, &run.b, READY);
    run.say(0, "initial answer before steer");
    run.end(0, "completed", "none");
    // Even if polled between Turn 0's `turn.ended` and Turn 1's `turn.prompt`, Turn 0 does not
    // prematurely finalize before the staged interjection arrives.
    let mid = run.see("");
    assert!(mid["final_response"].is_null() && mid["error"].is_null(), "{mid}");
    run.prompt(1, "mid-turn note");
    run.say(1, "after note");
    run.end(1, "completed", "none");
    let result = run.see("");
    crate::engines::assert_steered(&mut run.kimi, &result);
}

#[test]
fn terminal_errors_are_never_erased_by_later_staged_interjection() {
    for split in [false, true] {
        // 1. Unrelated user prompt followed by matching staged interjection.
        let mut run = Run::begun("work");
        crate::engines::steer_note(&mut run.kimi, &run.b, READY);
        run.prompt(1, "unrelated direct input");
        if split {
            let mid = run.see("");
            assert_eq!(mid["error"], "unexpected_user_input");
            assert!(mid["final_response"].is_null());
        }
        run.prompt(2, "mid-turn note");
        run.say(2, "should never succeed");
        run.end(2, "completed", "none");
        let out = run.see("");
        if !split {
            assert_eq!(out["error"], "unexpected_user_input");
        }
        assert!(out["final_response"].is_null());

        // 2. Cancelled native turn followed by staged interjection.
        let mut run2 = Run::begun("work");
        crate::engines::steer_note(&mut run2.kimi, &run2.b, READY);
        run2.end(0, "cancelled", "none");
        if split {
            assert_eq!(run2.see("")["error"], "interrupted");
        }
        run2.prompt(1, "mid-turn note");
        run2.say(1, "after cancel");
        run2.end(1, "completed", "none");
        let out2 = run2.see("");
        if !split {
            assert_eq!(out2["error"], "interrupted");
        }
        assert!(out2["final_response"].is_null());

        // 3. Provider failure followed by staged interjection.
        let mut run3 = Run::begun("work");
        crate::engines::steer_note(&mut run3.kimi, &run3.b, READY);
        run3.row(
            "main",
            json!({"type":"turn.ended","turnId":0,"reason":"failed","error":{"code":"provider_error","message":"boom"}}),
        );
        if split {
            assert!(run3.see("")["error"]
                .as_str()
                .is_some_and(|e| e.contains("provider_error")));
        }
        run3.prompt(1, "mid-turn note");
        run3.say(1, "after failure");
        run3.end(1, "completed", "none");
        let out3 = run3.see("");
        if !split {
            assert!(out3["error"]
                .as_str()
                .is_some_and(|e| e.contains("provider_error")));
        }
        assert!(out3["final_response"].is_null());
    }
}

#[test]
fn steer_grace_period_does_not_accept_unrelated_task_callbacks() {
    let mut run = Run::begun("work");
    crate::engines::steer_note(&mut run.kimi, &run.b, READY);
    run.say(0, "turn zero answer");
    run.end(0, "completed", "none");
    let mid = run.see("");
    assert!(mid["final_response"].is_null() && mid["error"].is_null());
    // Inject an unrelated background task callback while waiting for the steer prompt.
    run.row(
        "main",
        json!({"type":"turn.prompt","turnId":1,"origin":{"kind":"task"},"input":[{"type":"text","text":"bg callback"}]}),
    );
    run.say(1, "unrelated callback answer");
    run.end(1, "completed", "none");
    // Observe process exit: must release turn zero's pending answer, never the task callback's.
    let exited = run.kimi.observe(&run.b, 0, "").unwrap();
    assert_eq!(exited["final_response"], "turn zero answer");

    // Interrupt read-time race (B6): if `turn.ended` arrives before `observe()`, calling
    // `extra(interrupt)` discovers the held answer via `self.read()` and MUST refuse with
    // `Unsupported` without emitting Escape.
    let mut run2 = Run::begun("work");
    crate::engines::steer_note(&mut run2.kimi, &run2.b, READY);
    run2.say(0, "done before interrupt");
    run2.end(0, "completed", "none");
    let err = run2
        .kimi
        .extra(&run2.b, &json!({"action":"interrupt","screen":"working..."}))
        .unwrap_err();
    assert_eq!(err.kind(), Unsupported);
}
