use super::*;
use serde_json::{json, Value};
use std::{
    io::{BufRead, BufReader, Read, Write},
    net::TcpListener,
    thread,
    time::Duration,
};

fn fixture(protocol: &str, timeout: f64) -> (Backend, TcpListener) {
    let server = TcpListener::bind("127.0.0.1:0").unwrap();
    let url = format!("http://{}/v1", server.local_addr().unwrap());
    let settings = json!({"enabled":true,"protocol":protocol,"base_url":url,
        "timeout_sec":timeout,"max_concurrency":1,"model":"fixture"});
    let backend = Backend::new(&settings, None).unwrap();
    let actual = backend.settings();
    assert_eq!(actual["has_key"], false);
    assert!(actual.get("base_url").is_none());
    for (k, v) in settings.as_object().unwrap() {
        if k != "base_url" {
            assert_eq!(actual[k], *v);
        }
    }
    (backend, server)
}

fn read_post(input: &mut BufReader<std::net::TcpStream>, path: &str) -> Value {
    let mut line = String::new();
    input.read_line(&mut line).unwrap();
    assert_eq!(line.trim(), format!("POST {path} HTTP/1.1"));
    let mut n = 0;
    let mut identity = false;
    loop {
        line.clear();
        assert!(input.read_line(&mut line).unwrap() > 0);
        if line.trim().is_empty() {
            break;
        }
        let line = line.to_ascii_lowercase();
        assert!(!line.contains("authorization") && !line.starts_with("cookie:"));
        identity |= line.trim() == "accept-encoding: identity";
        if let Some(len) = line.strip_prefix("content-length:") {
            n = len.trim().parse().unwrap()
        }
    }
    assert!(identity);
    let mut body = vec![0; n];
    input.read_exact(&mut body).unwrap();
    let body: Value = serde_json::from_slice(&body).unwrap();
    assert_eq!(body["model"], "fixture");
    assert_eq!(body["store"], false);
    assert!(body.get("tools").is_none() && body.get("functions").is_none());
    body
}

pub(crate) fn provider(
    protocol: &str,
    responses: Vec<(u16, String)>,
) -> (Backend, thread::JoinHandle<Vec<Value>>) {
    let (backend, server) = fixture(protocol, 2.0);
    let url = format!("http://{}/v1", server.local_addr().unwrap());
    let path = if protocol == "responses" {
        "/v1/responses"
    } else {
        "/v1/chat/completions"
    };
    let worker = thread::spawn(move || {
        let mut seen = vec![];
        let (mut stream, _) = server.accept().unwrap();
        stream
            .set_read_timeout(Some(Duration::from_secs(5)))
            .unwrap();
        let mut input = BufReader::new(stream.try_clone().unwrap());
        for (status, reply) in responses {
            seen.push(read_post(&mut input, path));
            // A declared oversize must be rejected before reading a single byte.
            let n = reply.len();
            let body = if n > 512 * 1024 { "" } else { &reply };
            write!(stream,"HTTP/1.1 {status} Stub\r\nContent-Length: {n}\r\nSet-Cookie: stub=unused\r\nLocation: {url}/redirect\r\n\r\n{body}").unwrap();
        }
        seen
    });
    (backend, worker)
}
fn chat(text: &str) -> (u16, String) {
    (
        200,
        json!({"choices":[{"message":{"content":text},"finish_reason":"stop"}]}).to_string(),
    )
}

#[tokio::test]
async fn zero_tool_transport() {
    for protocol in ["chat_completions", "responses"] {
        let (reply, tools) = if protocol == "responses" {
            ((200,json!({"status":"completed","output":[{"type":"reasoning"},{"type":"message","content":[{"type":"output_text","text":"{}"}]}]}).to_string()),
             json!({"output":[{"type":"function_call"}],"output_text":"{}"}))
        } else {
            (
                chat("{}"),
                json!({"choices":[{"message":{"tool_calls":[{}],"content":"{}"}}]}),
            )
        };
        let (backend, worker) = provider(
            protocol,
            vec![
                reply.clone(),
                reply,
                (200, tools.to_string()),
                (307, "".into()),
            ],
        );
        assert_eq!(backend.probe().await, json!({"ok":true}));
        assert_eq!(backend.ask("json", "sample").await.unwrap(), "{}");
        assert_eq!(backend.ask("json", "sample").await, Err("invalid_schema"));
        assert_eq!(backend.ask("json", "sample").await, Err("http_error"));
        assert_eq!(worker.join().unwrap().len(), 4);
    }
}

fn plan(actor: &str, task: &str) -> Session {
    let mut s = Session::new(actor, "writer", "codex", task);
    s.model = Some("chosen".into());
    s.route = json!({"id":"project","revision":7});
    s.spawn = json!({"cwd":"D:\\isolated","thinking_level":"high","extra_roots":["D:\\root"]});
    s
}
fn spec(s: &Session, p: &Value) -> Spec {
    Spec::new(s, p, 7, "Use the selected model only for a narrow review.").unwrap()
}
pub(crate) fn decision(verdict: &str) -> (u16, String) {
    let mut d = json!({"verdict":verdict,"reason":"","recommendation":"","basis":""});
    if verdict != "MATCH" {
        d["reason"] = json!("Model capacity mismatch");
    }
    if matches!(verdict, "WARNING" | "HIGH_RISK") {
        d["recommendation"] = json!("Use the larger model");
    }
    if verdict == "OVERRIDE" {
        d["basis"] = json!("reasonable_exception");
    }
    chat(&d.to_string())
}
async fn check(g: &mut Gate, db: &mut Connection, plans: &[(&Session, Value)]) -> Outcome {
    let specs = || plans.iter().map(|(s, v)| spec(s, v)).collect();
    let actor = &plans[0].0.owner;
    let checked = g.begin(db, actor, specs()).unwrap().review().await;
    g.finish(db, actor, specs(), checked).unwrap()
}
fn blocked(out: Outcome) -> Value {
    let Outcome::Rejected(v) = out else {
        panic!("expected whole batch refusal")
    };
    assert_eq!(v["error"], "routing_audit_rejected");
    v["rejected_specs"][0].clone()
}
fn allowed(out: Outcome) -> Vec<Option<Permit>> {
    let Outcome::Admit(ps) = out else {
        panic!("expected admission")
    };
    ps
}
fn record(db: &mut Connection, p: &Permit, s: &Session) -> Result<()> {
    let tx = db.transaction()?;
    p.record(&tx, s)?;
    tx.commit()?;
    Ok(())
}
fn row(db: &Connection, actor: &str, s: &Session) -> Option<Value> {
    lookup(
        db,
        actor,
        "owner",
        &s.binding.session_id,
        &s.binding.turn_id,
    )
    .unwrap()
}
fn kept(v: &Value) -> Value {
    json!({"review_token":v["review_token"],"routing_override_reason":"用户明确要求保留该分层"})
}

// The final probe ends this counting stub irrespective of cache hits.
async fn repeat_dispatch(tasks: &[&str]) {
    let (backend, server) = fixture("chat_completions", 2.0);
    let worker = thread::spawn(move || {
        let mut input = BufReader::new(server.accept().unwrap().0);
        input
            .get_ref()
            .set_read_timeout(Some(Duration::from_secs(5)))
            .unwrap();
        let reply = decision("MATCH").1;
        for count in 0.. {
            let body = read_post(&mut input, "/v1/chat/completions");
            write!(
                input.get_mut(),
                "HTTP/1.1 200 OK\r\nContent-Length: {}\r\n\r\n{reply}",
                reply.len()
            )
            .unwrap();
            if body["messages"][0]["role"] == "user" {
                return count;
            }
        }
        unreachable!()
    });
    let mut db = Connection::open_in_memory().unwrap();
    let mut gate = Gate::open(&db, "owner", Some(backend)).unwrap();
    for command in ["first", "second"] {
        let sessions: Vec<_> = tasks.iter().map(|task| plan("parent", task)).collect();
        let plans: Vec<_> = sessions.iter().map(|s| (s, json!({}))).collect();
        let permits = allowed(check(&mut gate, &mut db, &plans).await);
        for (i, (mut s, p)) in sessions.into_iter().zip(permits).enumerate() {
            s.launching = Some(crate::contract::Origin {
                actor: s.owner.clone(),
                command_id: format!("{command}.{i}"),
            });
            record(&mut db, &p.unwrap(), &s).unwrap();
            let r = row(&db, "parent", &s).unwrap();
            assert_eq!(r["verdict"], "MATCH");
            assert_eq!(r["session_id"], s.binding.session_id);
            assert_eq!(r["turn_id"], s.binding.turn_id);
        }
    }
    assert_eq!(gate.probe("owner").unwrap().probe().await["ok"], true);
    assert_eq!(worker.join().unwrap(), tasks.len());
}

#[tokio::test]
async fn pass_cache_single_dispatch() {
    repeat_dispatch(&["one"]).await;
}

#[tokio::test]
async fn pass_cache_fully_admitted_batch() {
    repeat_dispatch(&["one", "two"]).await;
}

#[tokio::test]
async fn pass_cache_binds_actor_route_and_launch_and_does_not_renew() {
    let (backend, worker) = provider("chat_completions", vec![decision("OVERRIDE")]);
    let mut db = Connection::open_in_memory().unwrap();
    let mut gate = Gate::open(&db, "owner", Some(backend)).unwrap();
    let s = plan("parent", "work");
    let payload = json!({});
    allowed(check(&mut gate, &mut db, &[(&s, payload.clone())]).await);
    assert_eq!(worker.join().unwrap().len(), 1);
    let hit = |spec: Spec| {
        gate.begin(&db, &spec.actor.clone(), vec![spec])
            .unwrap()
            .local()
    };
    assert!(hit(spec(&s, &payload)));
    assert!(!hit(spec(&plan("other", "work"), &payload)));
    assert!(!hit(spec(&s, &json!({"brief_markdown":"different"}))));
    assert!(!hit(Spec::new(&s, &payload, 7, "other guidance").unwrap()));
    assert!(!hit(Spec::new(
        &s,
        &payload,
        8,
        "Use the selected model only for a narrow review."
    )
    .unwrap()));
    let mut changed = s.clone();
    changed.spawn["cwd"] = json!("D:\\other");
    assert!(!hit(spec(&changed, &payload)));
    gate.passes.values_mut().next().unwrap().0 -= Duration::from_secs(60);
    let stored = gate.passes.values().next().unwrap().0;
    let specs = || vec![spec(&s, &payload)];
    let cached = gate
        .begin(&db, "parent", specs())
        .unwrap()
        .checked()
        .unwrap();
    allowed(gate.finish(&mut db, "parent", specs(), cached).unwrap());
    assert_eq!(gate.passes.values().next().unwrap().0, stored);
    let pending = gate
        .begin(&db, "parent", specs())
        .unwrap()
        .checked()
        .unwrap();
    gate.passes.values_mut().next().unwrap().0 -= PASS_TTL;
    assert!(matches!(
        gate.finish(&mut db, "parent", specs(), pending),
        Err(STALE)
    ));
    gate.enable(&db, "owner", false).unwrap();
    gate.enable(&db, "owner", true).unwrap();
    assert!(gate.passes.is_empty());
    assert!(!gate.begin(&db, "parent", specs()).unwrap().local());
}

#[tokio::test]
async fn pass_cache_does_not_publish_after_later_refusal_or_rollback() {
    let (backend, worker) = provider(
        "chat_completions",
        vec![
            decision("MATCH"),
            decision("WARNING"),
            decision("HIGH_RISK"),
            decision("MATCH"),
            decision("WARNING"),
        ],
    );
    let mut db = Connection::open_in_memory().unwrap();
    let mut gate = Gate::open(&db, "owner", Some(backend)).unwrap();
    let a = plan("parent", "a");
    let b = plan("parent", "b");
    let pair = || vec![spec(&a, &json!({})), spec(&b, &json!({}))];
    let older = gate.begin(&db, "parent", pair()).unwrap().review().await;
    blocked(check(&mut gate, &mut db, &[(&a, json!({}))]).await);
    blocked(gate.finish(&mut db, "parent", pair(), older).unwrap());
    assert!(!gate
        .begin(&db, "parent", vec![spec(&a, &json!({}))])
        .unwrap()
        .local());
    let more = gate.begin(&db, "parent", pair()).unwrap().review().await;
    let result = gate.finish_with(&mut db, "parent", pair(), more, |_, _| Err(STALE));
    assert!(matches!(result, Err(STALE)));
    assert!(gate.passes.is_empty());
    assert_eq!(worker.join().unwrap().len(), 5);
}

#[tokio::test]
async fn batch_cache_claim_rollback_and_refund() {
    let (backend, worker) = provider(
        "chat_completions",
        vec![
            decision("MATCH"),
            decision("WARNING"),
            decision("HIGH_RISK"),
        ],
    );
    let mut db = Connection::open_in_memory().unwrap();
    let mut gate = Gate::open(&db, "owner", Some(backend.clone())).unwrap();
    let a = plan("parent", "accepted");
    let b = plan("parent", "refused");
    let c = plan("parent", "different");
    let refused = blocked(check(&mut gate, &mut db, &[(&a, json!({})), (&b, json!({}))]).await);
    assert_eq!(refused["index"], 1);
    assert_eq!(refused["verdict"], "WARNING");
    assert_eq!(gate.passes.len(), 1);
    assert!(gate
        .begin(&db, "parent", vec![spec(&a, &json!({}))])
        .unwrap()
        .local());
    assert!(!gate
        .begin(&db, "parent", vec![spec(&b, &json!({}))])
        .unwrap()
        .local());
    assert!(row(&db, "owner", &a).is_none() && row(&db, "owner", &b).is_none());
    let pre = refused["review_id"].as_str().unwrap();
    assert!(lookup(&db, "other", "owner", pre, "gate")
        .unwrap()
        .is_none());
    let stored = lookup(&db, "parent", "owner", pre, "gate")
        .unwrap()
        .unwrap();
    assert!(!stored.to_string().contains("rtok_"));
    assert_eq!(stored["selected"]["effective_model"], "chosen");
    let k = kept(&refused);
    let high = blocked(
        check(
            &mut gate,
            &mut db,
            &[(&a, json!({})), (&b, k.clone()), (&c, json!({}))],
        )
        .await,
    );
    assert_eq!(high["index"], 2);
    assert_eq!(high["verdict"], "HIGH_RISK");
    let ps = allowed(check(&mut gate, &mut db, &[(&a, json!({})), (&b, k.clone())]).await);
    assert!(!gate
        .begin(&db, "parent", vec![spec(&b, &json!({}))])
        .unwrap()
        .local());
    record(&mut db, ps[0].as_ref().unwrap(), &a).unwrap();
    let p = ps[1].as_ref().unwrap();
    let mut altered = b.clone();
    altered.account = Some("another".into());
    assert_eq!(record(&mut db, p, &altered), Err(STALE));
    {
        let tx = db.transaction().unwrap();
        p.record(&tx, &b).unwrap();
        tx.rollback().unwrap();
    }
    // Two permits can race. Only one successful admission can consume the token.
    let b2 = plan("parent", "refused");
    let ps2 = allowed(check(&mut gate, &mut db, &[(&b2, k.clone())]).await);
    let p2 = ps2[0].as_ref().unwrap();
    record(&mut db, p, &b).unwrap();
    assert_eq!(record(&mut db, p2, &b2), Err(BAD_TOKEN));
    assert!(row(&db, "owner", &b2).is_none());
    assert!(gate.begin(&db, "parent", vec![spec(&b2, &k)]).is_err());
    let tx = db.transaction().unwrap();
    refund(&tx, &b2.binding).unwrap();
    let mut late = b.binding.clone();
    late.session_instance = id("foreign-");
    refund(&tx, &late).unwrap();
    tx.commit().unwrap();
    assert!(gate.begin(&db, "parent", vec![spec(&b2, &k)]).is_err());
    let tx = db.transaction().unwrap();
    refund(&tx, &b.binding).unwrap();
    tx.commit().unwrap();
    let ps2 = allowed(check(&mut gate, &mut db, &[(&b2, k.clone())]).await);
    record(&mut db, ps2[0].as_ref().unwrap(), &b2).unwrap();
    let refusal = lookup(&db, "owner", "owner", pre, "gate").unwrap().unwrap();
    assert_eq!(refusal["launched_session_id"], b2.binding.session_id);
    assert_eq!(
        refusal["disposition"]["reason"],
        k["routing_override_reason"]
    );
    assert!(row(&db, "other", &b2).is_none());
    assert!(
        lookup(&db, "parent", "owner", &b2.binding.session_id, "other-turn")
            .unwrap()
            .is_none()
    );
    let reopened = Gate::open(&db, "owner", Some(backend)).unwrap();
    assert!(reopened.begin(&db, "parent", vec![spec(&b2, &k)]).is_err());
    assert_eq!(row(&db, "parent", &b2).unwrap()["overridden"], true);
    let requests = worker.join().unwrap();
    assert_eq!(requests.len(), 3);
    let prompt = requests[0]["messages"][1]["content"].as_str().unwrap();
    assert!(prompt.contains("chosen") && prompt.contains("high") && !prompt.contains("isolated"));
}

#[tokio::test]
async fn validate_before_calls_and_bind_effective_fields() {
    let (backend, worker) = provider("chat_completions", vec![decision("WARNING")]);
    let mut db = Connection::open_in_memory().unwrap();
    let mut g = Gate::open(&db, "owner", Some(backend)).unwrap();
    let s = plan("parent", "work");
    let refusal = blocked(check(&mut g, &mut db, &[(&s, json!({}))]).await);
    let p = kept(&refusal);
    for reason in [
        "",
        " ",
        "!",
        "n/a",
        "ok",
        "a\nb",
        "<script>",
        "Bearer synthetic",
        "rtok_x",
        &"x".repeat(301),
    ] {
        let mut bad = p.clone();
        bad["routing_override_reason"] = json!(reason);
        assert!(Spec::new(&s, &bad, 7, "").is_err());
    }
    assert!(Spec::new(&s, &json!({"routing_override_reason":"why"}), 7, "").is_err());
    let invalid = |bad| {
        g.begin(&db, "parent", vec![spec(&s, &json!({})), bad])
            .is_err()
    };
    assert!(invalid(
        Spec::new(
            &s,
            &p,
            8,
            "Use the selected model only for a narrow review."
        )
        .unwrap()
    ));
    assert!(invalid(Spec::new(&s, &p, 7, "other guide").unwrap()));
    for (field, value) in [
        ("brief_markdown", json!("new")),
        ("routing_reason", json!("new")),
        ("user_directive", json!("new")),
        ("extra_args", json!(["override"])),
        ("approval_reviewer", json!(true)),
        ("auto_approve_once_prefixes", json!(["git status"])),
    ] {
        let mut changed = p.clone();
        changed[field] = value;
        assert!(invalid(spec(&s, &changed)));
    }
    let other = plan("other", "work");
    assert!(g.begin(&db, "other", vec![spec(&other, &p)]).is_err());
    assert!(invalid(spec(&plan("parent", "changed"), &p)));
    for field in ["cwd", "thinking_level", "extra_roots"] {
        let mut changed = s.clone();
        changed.spawn[field] = json!("new");
        assert!(invalid(spec(&changed, &p)));
    }
    let mut changed = s.clone();
    changed.model = Some("new".into());
    assert!(invalid(spec(&changed, &p)));
    assert!(g
        .begin(&db, "parent", vec![spec(&s, &p), spec(&s, &p)])
        .is_err());
    let checked = g
        .begin(&db, "parent", vec![spec(&s, &p)])
        .unwrap()
        .review()
        .await;
    assert!(matches!(
        g.finish(&mut db, "parent", vec![spec(&changed, &p)], checked),
        Err(STALE)
    ));
    db.execute("UPDATE routing_reviews SET expires=0", [])
        .unwrap();
    assert!(g.begin(&db, "parent", vec![spec(&s, &p)]).is_err());
    assert_eq!(worker.join().unwrap().len(), 1);
}

#[tokio::test]
async fn scope_and_configuration_changes() {
    let (backend, worker) = provider(
        "chat_completions",
        vec![decision("WARNING"), decision("WARNING")],
    );
    let mut db = Connection::open_in_memory().unwrap();
    let mut g = Gate::open(&db, "owner", Some(backend.clone())).unwrap();
    assert!(
        g.settings("parent").is_err()
            && g.probe("parent").is_err()
            && g.enable(&db, "parent", false).is_err()
    );
    let settings = g.settings("owner").unwrap();
    assert_eq!(settings["enabled"], true);
    assert!(settings.get("base_url").is_none());
    for s in [
        plan("owner", "work"),
        plan(REVIEWER, "work"),
        plan("parent", "   "),
    ] {
        assert!(allowed(check(&mut g, &mut db, &[(&s, json!({}))]).await)[0].is_none());
    }
    let s = plan("parent", "work");
    let denied = blocked(check(&mut g, &mut db, &[(&s, json!({}))]).await);
    let k = kept(&denied);
    let specs = || vec![spec(&s, &json!({}))];
    let checked = g.begin(&db, "parent", specs()).unwrap().review().await;
    g.enable(&db, "owner", false).unwrap();
    let p = allowed(g.finish(&mut db, "parent", specs(), checked).unwrap());
    record(&mut db, p[0].as_ref().unwrap(), &s).unwrap();
    assert_eq!(
        row(&db, "parent", &s).unwrap()["reason_code"],
        "disabled_during_review"
    );
    assert!(g.begin(&db, "parent", vec![spec(&s, &k)]).is_err());
    let mut g = Gate::open(&db, "owner", Some(backend)).unwrap();
    assert_eq!(g.settings("owner").unwrap()["enabled"], false);
    let old = g.begin(&db, "parent", specs()).unwrap().review().await;
    g.enable(&db, "owner", true).unwrap();
    assert!(matches!(
        g.finish(&mut db, "parent", specs(), old),
        Err(STALE)
    ));
    assert!(g.begin(&db, "parent", vec![spec(&s, &k)]).is_err());
    assert_eq!(worker.join().unwrap().len(), 2);
}

#[test]
fn locked_down_configuration() {
    let raw = json!({"model":"fixture","base_url":"https://unit.invalid/v1"});
    let backend = Backend::new(&raw, None).unwrap();
    assert_eq!(backend.settings()["has_key"], false);
    let imported = backend
        .adopt(
            &json!({"timeout_sec":3.0,"extra_headers":{},"use_env_proxy":false,
        "api_key_env":"HUB_ROUTING_CRITIC_API_KEY","base_url":"https://unit.invalid/v1"}),
        )
        .unwrap();
    assert_eq!(imported.settings()["timeout_sec"], 3.);
    for change in [
        json!({"enabled":true}),
        json!({"base_url":"https://other.invalid"}),
        json!({"api_key_env":"other"}),
        json!({"model":"other"}),
        json!({"extra_headers":{"X":{"env":"other"}}}),
    ] {
        assert!(backend.adopt(&change).is_err());
    }
    for url in [
        "http://unit.invalid",
        "http://localhost",
        "http://127.0.0.1.unit.invalid",
        "https://a@unit.invalid",
        "https://unit.invalid?p",
        "https://unit.invalid/#f",
        "https://unit.invalid/%00",
        "file:///D:/a",
        "https://unit.invalid:0",
        "https://unit.invalid\r\nx",
    ] {
        assert!(Backend::new(&json!({"base_url":url,"model":"fixture"}), None).is_err());
    }
    for (name, value) in [
        ("cwd", json!("D:\\work")),
        ("protocol", json!("unknown")),
        ("api_key_env", json!("OTHER")),
        ("extra_headers", json!({"X":"test"})),
        ("use_env_proxy", json!(true)),
        ("timeout_sec", json!(0)),
        ("max_concurrency", json!(17)),
        ("max_input_chars", json!(4095)),
        ("max_output_tokens", json!(8193)),
    ] {
        let mut r = raw.clone();
        r[name] = value;
        assert!(Backend::new(&r, None).is_err());
    }
}

#[tokio::test]
async fn fail_open_only_with_sanitized_evidence() {
    let bad = chat(
        r#"{"verdict":"OVERRIDE","reason":"clear","recommendation":"","basis":"parent_relayed"}"#,
    );
    let echo = chat(
        r#"{"verdict":"UNCERTAIN","reason":"private synthetic assignment","recommendation":"","basis":""}"#,
    );
    let secret = chat(
        r#"{"verdict":"WARNING","reason":"Bearer synthetic","recommendation":"new","basis":""}"#,
    );
    let cases = [
        ((401, "".into()), "auth_error"),
        ((429, "".into()), "quota_exhausted"),
        ((500, "".into()), "http_error"),
        ((200, "malformed".into()), "invalid_json"),
        ((200, r#"{"a":1,"\u0061":2}"#.into()), "invalid_json"),
        (chat(r#"{"a":1,"a":2}"#), "invalid_json"),
        (decision("UNKNOWN"), "invalid_schema"),
        (bad, "invalid_schema"),
        (echo, "unsafe_output"),
        (secret, "unsafe_output"),
        ((200, "x".repeat(512 * 1024 + 1)), "response_too_large"),
    ];
    let (backend, worker) = provider(
        "chat_completions",
        cases.iter().map(|(r, _)| r.clone()).collect(),
    );
    let mut db = Connection::open_in_memory().unwrap();
    let mut g = Gate::open(&db, "owner", Some(backend)).unwrap();
    for (_, code) in cases {
        let s = plan("parent", "private synthetic assignment");
        let ps = allowed(check(&mut g, &mut db, &[(&s, json!({}))]).await);
        record(&mut db, ps[0].as_ref().unwrap(), &s).unwrap();
        let r = row(&db, "parent", &s).unwrap();
        assert_eq!(r["status"], "unreviewed");
        assert_eq!(r["reason_code"], code);
        assert!(!r.to_string().contains("synthetic"));
    }
    assert!(g.passes.is_empty());
    worker.join().unwrap();
}

#[tokio::test]
async fn bounded_prompt_cache_expiry_and_pass_verdicts() {
    let (backend, worker) = provider(
        "chat_completions",
        vec![
            decision("UNCERTAIN"),
            decision("WARNING"),
            decision("OVERRIDE"),
        ],
    );
    let mut db = Connection::open_in_memory().unwrap();
    let mut gate = Gate::open(&db, "owner", Some(backend)).unwrap();
    let a = plan("parent", &"中文\n\"".repeat(10000));
    let b = plan("parent", "second");
    blocked(check(&mut gate, &mut db, &[(&a, json!({})), (&b, json!({}))]).await);
    assert_eq!(gate.passes.len(), 1);
    gate.passes.values_mut().next().unwrap().0 -= PASS_TTL;
    let ps = allowed(check(&mut gate, &mut db, &[(&a, json!({}))]).await);
    record(&mut db, ps[0].as_ref().unwrap(), &a).unwrap();
    assert_eq!(row(&db, "parent", &a).unwrap()["verdict"], "OVERRIDE");
    let requests = worker.join().unwrap();
    let m = &requests[0]["messages"];
    let user = m[1]["content"].as_str().unwrap();
    assert!(user.contains("truncated"));
    assert!(m[0]["content"].as_str().unwrap().chars().count() + user.chars().count() <= 24000);
}

const CHUNKED: &str = "HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n";

#[tokio::test]
async fn chunked_limit_counts_bytes_without_a_declared_length() {
    let (backend, server) = fixture("chat_completions", 2.0);
    let worker = thread::spawn(move || {
        let mut input = BufReader::new(server.accept().unwrap().0);
        input
            .get_ref()
            .set_read_timeout(Some(Duration::from_secs(5)))
            .unwrap();
        let body = chat("{}").1;
        let padding = " ".repeat(512 * 1024 - body.len());
        for tail in ["0\r\n\r\n", "1\r\nx\r\n"] {
            read_post(&mut input, "/v1/chat/completions");
            write!(
                input.get_mut(),
                "{CHUNKED}{:x}\r\n{body}\r\n{:x}\r\n{padding}\r\n{tail}",
                body.len(),
                padding.len()
            )
            .unwrap();
        }
    });
    assert_eq!(backend.ask("json", "exact").await.unwrap(), "{}");
    assert_eq!(backend.ask("json", "over").await, Err("response_too_large"));
    worker.join().unwrap();
}

#[tokio::test]
async fn lost_response_does_not_repeat_a_post() {
    let (backend, server) = fixture("chat_completions", 2.0);
    let worker = thread::spawn(move || {
        let mut input = BufReader::new(server.accept().unwrap().0);
        input
            .get_ref()
            .set_read_timeout(Some(Duration::from_secs(5)))
            .unwrap();
        read_post(&mut input, "/v1/chat/completions");
        // Drop the accepted stream after the POST but leave the listener open.
        server
    });
    assert_eq!(backend.ask("json", "once").await, Err("network_error"));
    let server = worker.join().unwrap();
    server.set_nonblocking(true).unwrap();
    assert_eq!(
        server.accept().unwrap_err().kind(),
        std::io::ErrorKind::WouldBlock
    );
}

#[tokio::test]
async fn time_budget_includes_queueing() {
    let (backend, server) = fixture("chat_completions", 0.5);
    let mut db = Connection::open_in_memory().unwrap();
    let mut g = Gate::open(&db, "owner", Some(backend)).unwrap();
    let a = plan("parent", "one");
    let b = plan("parent", "two");
    let now = Instant::now();
    let ps = allowed(check(&mut g, &mut db, &[(&a, json!({})), (&b, json!({}))]).await);
    assert!(now.elapsed() < Duration::from_secs(4));
    server.set_nonblocking(true).unwrap();
    let _one = server.accept().unwrap();
    assert_eq!(
        server.accept().unwrap_err().kind(),
        std::io::ErrorKind::WouldBlock
    );
    for (s, p) in [&a, &b].into_iter().zip(ps) {
        record(&mut db, &p.unwrap(), s).unwrap();
        assert_eq!(row(&db, "parent", s).unwrap()["reason_code"], "timeout");
    }
}

#[tokio::test]
async fn timeout_and_caller_cancellation_close_the_unfinished_response() {
    use tokio::{sync::oneshot, time::timeout};
    for cancel in [false, true] {
        let (backend, server) = fixture("chat_completions", if cancel { 15.0 } else { 0.5 });
        let (start, ready) = oneshot::channel();
        let (done, closed) = oneshot::channel();
        let worker = thread::spawn(move || {
            let mut input = BufReader::new(server.accept().unwrap().0);
            input
                .get_ref()
                .set_read_timeout(Some(Duration::from_secs(4)))
                .unwrap();
            read_post(&mut input, "/v1/chat/completions");
            write!(input.get_mut(), "{CHUNKED}1\r\n{{\r\n").unwrap();
            start.send(()).unwrap();
            match input.read(&mut [0]) {
                Ok(0) => {}
                Err(e) if e.kind() == std::io::ErrorKind::ConnectionReset => {}
                other => panic!("expected peer to close: {other:?}"),
            }
            done.send(()).unwrap();
        });
        if cancel {
            tokio::select! {
                r = backend.ask("json","cancel") => panic!("completed before cancellation: {r:?}"),
                r = ready => r.unwrap()
            }
        } else {
            assert_eq!(backend.ask("json", "timeout").await, Err("timeout"));
            timeout(Duration::from_secs(3), ready)
                .await
                .unwrap()
                .unwrap();
        }
        timeout(Duration::from_secs(3), closed)
            .await
            .unwrap()
            .unwrap();
        worker.join().unwrap();
    }
}

#[tokio::test]
async fn duplicate_specs_and_late_configuration_switch() {
    let (backend, worker) = provider(
        "chat_completions",
        vec![decision("WARNING"), (500, String::new())],
    );
    let mut db = Connection::open_in_memory().unwrap();
    let mut g = Gate::open(&db, "owner", Some(backend)).unwrap();
    let a = plan("parent", "same");
    let b = plan("parent", "same");
    let c = plan("parent", "other");
    let out = check(
        &mut g,
        &mut db,
        &[(&a, json!({})), (&b, json!({})), (&c, json!({}))],
    )
    .await;
    let Outcome::Rejected(body) = out else {
        panic!("expected refusal")
    };
    assert_eq!(body["rejected_count"], 2);
    assert_eq!(body["next_actions"], NEXT_ACTIONS_BATCH);
    assert_eq!(body["rejected_specs"][0]["override_allowed"], true);
    assert_eq!(body["rejected_specs"][1]["override_allowed"], true);
    assert_ne!(
        body["rejected_specs"][0]["review_token"],
        body["rejected_specs"][1]["review_token"]
    );
    let errors: i64 = db
        .query_row(
            "SELECT count(*) FROM routing_reviews WHERE credential IS NULL
        AND json_extract(body,'$.reason_code')='http_error'",
            [],
            |r| r.get(0),
        )
        .unwrap();
    assert_eq!(errors, 1);
    let specs = || vec![spec(&c, &json!({}))];
    let batch = g.begin(&db, "parent", specs()).unwrap();
    g.enable(&db, "owner", false).unwrap();
    let checked = batch.review().await;
    let permits = allowed(g.finish(&mut db, "parent", specs(), checked).unwrap());
    g.enable(&db, "owner", true).unwrap();
    assert_eq!(
        record(&mut db, permits[0].as_ref().unwrap(), &c),
        Err(STALE)
    );
    assert_eq!(worker.join().unwrap().len(), 2);
}
