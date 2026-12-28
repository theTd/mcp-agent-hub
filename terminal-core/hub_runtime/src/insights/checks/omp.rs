use super::*;

#[test]
fn matching_prompt_and_logger_are_both_required() {
    let dir = env::temp_dir().join(crate::contract::id("insights-"));
    fs::create_dir(&dir).unwrap();
    let b = Binding::new("omp");
    let mut o = Omp {
        sessions: dir.clone(),
        root: dir.clone(),
        native_id: Some("id".into()),
        ..Default::default()
    };
    o.begin(&b, "task");
    let usage =
        |n| json!({"type":"message","message":{"role":"assistant","usage":{"totalTokens":n}}});
    o.record(usage(900)).unwrap();
    o.record(json!({"type":"message","message":{"role":"user","content":"task"}}))
        .unwrap();
    o.logger = Some(1);
    assert!(o.observe(&b, 1, "").unwrap()["insights"].is_null());
    o.logger = None;
    o.record(usage(17)).unwrap();
    assert!(o.observe(&b, 1, "").unwrap()["insights"].is_null());
    o.logger = Some(1);
    let facts = o.observe(&b, 1, "").unwrap();
    fs::remove_dir(&dir).unwrap();
    assert_eq!(facts["insights"]["context_window"]["used_tokens"], 17);
    assert_eq!(facts["insights"]["turn_id"], b.turn_id);
    assert!(facts["final_response"].is_null());
}
