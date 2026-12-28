use super::*;
use crate::engines::Adapter;

#[test]
fn active_main_wire_only() {
    let b = Binding::new("kimi");
    let mut k = Kimi {
        instance: b.session_instance.clone(),
        ..Kimi::default()
    };
    k.mark.turn = b.turn_id.clone();
    k.mark.text = "go".into();
    k.row(
        "main",
        &json!({"type":"turn.prompt","turnId":1,"input":[{"text":"go"}],"origin":{"kind":"user"}}),
    )
    .unwrap();
    for (agent, id, n) in [("main", "1", 12), ("helper", "1", 99), ("main", "0", 97)] {
        k.row(agent,&json!({"type":"context.append_loop_event","event":{"type":"token_counting.measured","turnId":id,"tokens":n}})).unwrap();
    }
    let v = k.observe(&b, 0, "").unwrap();
    assert_eq!(v["insights"]["context_window"]["used_tokens"], 12);
    assert!(v["insights"]["context_window"]["window_tokens"].is_null());
    assert_eq!(k.observe(&b, 0, "").unwrap(), json!({}));
    k.row(
        "main",
        &json!({"type":"turn.ended","turnId":1,"reason":"completed","continuation":"background"}),
    )
    .unwrap();
    k.row(
        "main",
        &json!({"type":"turn.prompt","turnId":2,"origin":{"kind":"task"}}),
    )
    .unwrap();
    k.row(
        "main",
        &json!({"type":"token_counting.measured","turnId":1,"tokens":83}),
    )
    .unwrap();
    let reset = k.observe(&b, 0, "").unwrap();
    assert!(reset["insights"].is_object());
    assert!(reset["insights"]["context_window"].is_null());
    k.row(
        "main",
        &json!({"type":"tool.call","turnId":2,"call_id":"a","name":"read"}),
    )
    .unwrap();
    k.row(
        "main",
        &json!({"type":"tool.result","turnId":2,"call_id":"a","output":"ok"}),
    )
    .unwrap();
    let v = k.observe(&b, 0, "").unwrap();
    assert_eq!(v["insights"]["recent_actions"][0]["output"], "ok");
}
