//! Feed only rows already attributed by the adapter to this main turn.
use super::{feed, json, Evidence, Value};

fn field<'a>(v: &'a Value, names: &[&str]) -> &'a Value {
    names
        .iter()
        .find_map(|k| v.get(*k).filter(|f| !f.is_null()))
        .unwrap_or(&Value::Null)
}

fn sum(v: &Value, input: &str, other: &[&str]) -> Option<u64> {
    other.iter().try_fold(v[input].as_u64()?, |n, k| {
        n.checked_add(v.get(*k).map_or(Some(0), Value::as_u64)?)
    })
}

fn failed(v: &Value) -> bool {
    v["is_error"] == true
        || v["isError"] == true
        || v["ok"] == false
        || v["result"]["isError"] == true
        || !v["error"].is_null() && v["error"] != "" && v["error"] != false
        || field(v, &["exitCode", "exit_code"])
            .as_i64()
            .is_some_and(|n| n != 0)
        || matches!(
            v["status"].as_str(),
            Some("failed" | "declined" | "error" | "CANCELED" | "ERROR" | "FAILED")
        )
}

fn text_of(v: &Value) -> String {
    if let Some(s) = v.as_str() {
        return s.to_owned();
    }
    if let Some(arr) = v.as_array() {
        return arr
            .iter()
            .filter_map(|p| {
                p.as_str()
                    .or_else(|| p.get("text").and_then(Value::as_str))
            })
            .collect::<Vec<_>>()
            .join("\n");
    }
    String::new()
}

fn agy_user_text(raw: &str) -> &str {
    raw.split_once("<USER_REQUEST>")
        .and_then(|(_, rest)| rest.rsplit_once("</USER_REQUEST>"))
        .map_or(raw, |(inner, _)| inner)
}

impl Evidence {
    fn safe_key(&mut self, candidate: Option<&str>) -> String {
        if let Some(s) = candidate.filter(|s| super::identifier(s)) {
            return s.to_owned();
        }
        self.row_seq += 1;
        format!("r{}", self.row_seq)
    }

    fn usage(&mut self, source: &str, used: Option<u64>, window: &Value, compact: bool) {
        if used.is_none() && !compact {
            return;
        }
        let next = json!({"source":source,"used_tokens":used,
            "window_tokens":window.as_u64().filter(|n| *n>0),
            "compacted":compact || self.context["compacted"]==true,
            "awaiting_post_compact":compact && used.is_none()});
        self.dirty |= self.context != next;
        self.context = next;
    }

    fn feed_tool_call(
        &mut self,
        id: &Value,
        name: &Value,
        input: &Value,
        at_ms: i64,
        explicit_title: &str,
    ) {
        let Some(cid) = id.as_str().filter(|s| super::identifier(s)) else {
            return;
        };
        let tname = name.as_str().unwrap_or("tool");
        self.push_feed(feed::delta_tool_call(
            cid,
            tname,
            input,
            at_ms,
            explicit_title,
        ));
    }

    fn feed_tool_result(
        &mut self,
        id: &Value,
        name: &str,
        output: &Value,
        meta: Option<&Value>,
        is_failed: bool,
        at_ms: i64,
    ) {
        let Some(cid) = id.as_str().filter(|s| super::identifier(s)) else {
            return;
        };
        self.push_feed(feed::delta_tool_result(
            cid, name, output, meta, is_failed, at_ms,
        ));
    }

    /// Record a native user message that the adapter already proved is external direct TUI
    /// input (not a Hub prompt echo), exempting it from Hub echo deduplication (R3-2).
    pub(crate) fn observe_direct_user(&mut self, engine: &str, row: &Value) {
        let at_ms = feed::row_ts_ms(row);
        match engine {
            "kimi" => {
                let key = row["turnId"]
                    .as_i64()
                    .map(|n| format!("t{n}"))
                    .unwrap_or_else(|| self.safe_key(row["turnId"].as_str()));
                let text = text_of(&row["input"]);
                if let Some(d) = feed::delta_user_with_origin(&key, &text, at_ms, true) {
                    self.push_feed(d);
                }
            }
            "agy" => {
                let step_key = row["step_index"]
                    .as_u64()
                    .map(|n| n.to_string())
                    .unwrap_or_else(|| self.safe_key(None));
                if let Some(raw) = row["content"].as_str() {
                    if let Some(d) =
                        feed::delta_user_with_origin(&step_key, agy_user_text(raw), at_ms, true)
                    {
                        self.push_feed(d);
                    }
                }
            }
            "omp" => {
                let key = self.safe_key(row["id"].as_str());
                let text = text_of(&row["message"]["content"]);
                if let Some(d) = feed::delta_user_with_origin(&key, &text, at_ms, true) {
                    self.push_feed(d);
                }
            }
            "claude" => {
                if row["isMeta"] != true {
                    let msg = &row["message"];
                    let user_text = match &msg["content"] {
                        Value::String(s) => s.clone(),
                        Value::Array(parts) => parts
                            .iter()
                            .filter(|p| p["type"] == "text")
                            .filter_map(|p| p["text"].as_str())
                            .collect::<Vec<_>>()
                            .join("\n"),
                        _ => String::new(),
                    };
                    if !user_text.trim().is_empty() {
                        let key =
                            self.safe_key(row["uuid"].as_str().or_else(|| msg["id"].as_str()));
                        if let Some(d) = feed::delta_user_with_origin(&key, &user_text, at_ms, true)
                        {
                            self.push_feed(d);
                        }
                    }
                }
            }
            "doubao" => {
                let key = self.safe_key(row["id"].as_str());
                let text = text_of(&row["content"]);
                if let Some(d) = feed::delta_user_with_origin(&key, &text, at_ms, true) {
                    self.push_feed(d);
                }
            }
            _ => {}
        }
    }

    pub(crate) fn codex_user_message(&mut self, i: &Value, direct: bool) {
        let at_ms = feed::row_ts_ms(i);
        let key = self.safe_key(i["id"].as_str().or_else(|| i["clientId"].as_str()));
        let text = text_of(field(i, &["content", "text"]));
        if let Some(d) = feed::delta_user_with_origin(&key, &text, at_ms, direct) {
            self.push_feed(d);
        }
    }

    pub(crate) fn observe(&mut self, engine: &str, row: &Value) {
        let kind = row["type"].as_str().unwrap_or_default();
        let msg = &row["message"];
        let usage = &msg["usage"];
        let at_ms = feed::row_ts_ms(row);
        match engine {
            "codex" => self.codex(row, at_ms),
            "kimi" => self.kimi(row, at_ms),
            "agy" if kind == "USER_INPUT" => {
                let step_key = row["step_index"]
                    .as_u64()
                    .map(|n| n.to_string())
                    .unwrap_or_else(|| self.safe_key(None));
                if let Some(raw) = row["content"].as_str() {
                    if let Some(d) = feed::delta_user(&step_key, agy_user_text(raw), at_ms) {
                        self.push_feed(d);
                    }
                }
            }
            "agy" if kind == "CHECKPOINT" && row["status"] == "DONE" => {
                self.usage("checkpoint", None, &Value::Null, true)
            }
            "agy" if kind == "PLANNER_RESPONSE" && row["status"] == "DONE" => {
                let u = if row.get("input_tokens").is_some() {
                    row
                } else {
                    &row["usage"]
                };
                self.usage(
                    "planner_response",
                    sum(u, "input_tokens", &["cache_read_tokens", "output_tokens"]),
                    &Value::Null,
                    false,
                );
                let step_key = row["step_index"]
                    .as_u64()
                    .map(|n| n.to_string())
                    .unwrap_or_else(|| self.safe_key(None));
                if let Some(thinking) = row["thinking"].as_str() {
                    if let Some(d) = feed::delta_thinking(&step_key, thinking, at_ms) {
                        self.push_feed(d);
                    }
                }
                if let Some(content) = row["content"].as_str() {
                    if let Some(d) = feed::delta_assistant(&step_key, content, at_ms) {
                        self.push_feed(d);
                    }
                }
                let parsed_calls;
                let calls: &[Value] = if let Some(arr) = row["tool_calls"].as_array() {
                    arr.as_slice()
                } else if let Some(raw) = row["tool_calls"].as_str().filter(|s| !s.trim().is_empty())
                {
                    parsed_calls = serde_json::from_str::<Vec<Value>>(raw).unwrap_or_default();
                    parsed_calls.as_slice()
                } else {
                    &[]
                };
                if let Some(at) = row["step_index"].as_u64() {
                    for (i, c) in calls.iter().enumerate() {
                        if let Some(id) = at.checked_add(i as u64 + 1) {
                            let id_val = json!(id.to_string());
                            let name = field(c, &["name", "tool_name"]);
                            let args = field(c, &["args", "arguments"]);
                            self.action(&id_val, name, args);
                            self.feed_tool_call(&id_val, name, args, at_ms, "");
                        }
                    }
                }
            }
            "agy"
                if kind == "GENERIC"
                    && row["status"]
                        .as_str()
                        .is_some_and(|s| s == "DONE" || failed(row)) =>
            {
                if let Some(id) = row["step_index"].as_u64() {
                    let id_val = json!(id.to_string());
                    let is_err = failed(row);
                    let out = if is_err {
                        field(row, &["error", "content"])
                    } else {
                        &row["content"]
                    };
                    self.result(&id_val, out, is_err);
                    self.feed_tool_result(&id_val, "", out, Some(row), is_err, at_ms);
                }
            }
            "omp" if kind == "compaction" => self.usage(
                "compaction",
                row["tokensAfter"].as_u64(),
                &Value::Null,
                true,
            ),
            "omp" if kind == "message" && msg["role"] == "user" => {
                let key = self.safe_key(row["id"].as_str());
                let text = text_of(&msg["content"]);
                if let Some(d) = feed::delta_user(&key, &text, at_ms) {
                    self.push_feed(d);
                }
            }
            "omp"
                if kind == "message"
                    && msg["role"] == "assistant"
                    && !matches!(msg["stopReason"].as_str(), Some("aborted" | "error")) =>
            {
                let used = if let Some(n) = usage.get("contextTokens") {
                    n.as_u64()
                } else if let Some(n) = usage.get("totalTokens") {
                    n.as_u64().and_then(|n| {
                        n.checked_sub(usage.get("orchestration").map_or(Some(0), Value::as_u64)?)
                    })
                } else {
                    sum(usage, "input", &["cacheRead", "cacheWrite", "output"])
                };
                self.usage("assistant_usage", used, &msg["contextWindow"], false);
                for part in msg["content"].as_array().into_iter().flatten() {
                    if matches!(part["type"].as_str(), Some("toolCall" | "tool_use")) {
                        if let (Some(cid), Some(tname)) = (
                            part["id"].as_str().filter(|s| super::identifier(s)),
                            part["name"].as_str(),
                        ) {
                            self.omp_calls.insert(cid.to_owned(), tname.to_owned());
                        }
                    }
                }
                self.parts("omp", row, false, at_ms);
            }
            "omp" if kind == "message" && msg["role"] == "toolResult" => {
                if !msg["toolCallId"].as_str().is_some_and(super::identifier) {
                    self.missing_id();
                } else {
                    let cid = msg["toolCallId"].as_str().unwrap_or_default();
                    let tname = msg["toolName"].as_str().unwrap_or_default();
                    let matched_action = self
                        .actions
                        .iter()
                        .any(|a| a["call_id"] == cid && a["tool"] == tname);
                    let matched_omp = self
                        .omp_calls
                        .get(cid)
                        .is_some_and(|known| known == tname);
                    if matched_action {
                        self.result(&msg["toolCallId"], &msg["content"], failed(msg));
                    }
                    if matched_action || matched_omp {
                        self.feed_tool_result(
                            &msg["toolCallId"],
                            tname,
                            &msg["content"],
                            Some(msg),
                            failed(msg),
                            at_ms,
                        );
                    }
                }
            }
            "claude" if row["isSidechain"] == true || row["isApiErrorMessage"] == true => {}
            "claude" if kind == "system" && row["subtype"] == "compact_boundary" => {
                self.usage("compact_boundary", None, &Value::Null, true)
            }
            "claude"
                if kind == "assistant"
                    && !msg["model"].as_str().is_some_and(|m| m.starts_with('<')) =>
            {
                let used = sum(
                    usage,
                    "input_tokens",
                    &[
                        "cache_creation_input_tokens",
                        "cache_read_input_tokens",
                        "output_tokens",
                    ],
                );
                if let Some(n) = used {
                    let model = msg["model"].as_str().filter(|s| super::identifier(s));
                    let same = self.context["model"].as_str() == model;
                    if !same || self.context["used_tokens"] != n {
                        let window = if same {
                            self.context["window_tokens"].take()
                        } else {
                            Value::Null
                        };
                        self.usage("assistant_usage", Some(n), &window, false);
                        self.context["model"] = json!(model);
                    }
                }
                self.parts("claude", row, false, at_ms);
            }
            "claude" if kind == "result" => {
                if let Some(model) = self.context["model"].as_str() {
                    if let Some(n) = row["modelUsage"][model]["contextWindow"]
                        .as_u64()
                        .filter(|n| *n > 0)
                    {
                        self.dirty |= self.context["window_tokens"] != n;
                        self.context["window_tokens"] = json!(n);
                    }
                }
            }
            "claude" if kind == "user" => {
                self.parts("claude", row, true, at_ms);
                if row["isMeta"] != true {
                    let user_text = match &msg["content"] {
                        Value::String(s) => s.clone(),
                        Value::Array(parts) => parts
                            .iter()
                            .filter(|p| p["type"] == "text")
                            .filter_map(|p| p["text"].as_str())
                            .collect::<Vec<_>>()
                            .join("\n"),
                        _ => String::new(),
                    };
                    if !user_text.trim().is_empty() {
                        let key = self.safe_key(
                            row["uuid"]
                                .as_str()
                                .or_else(|| msg["id"].as_str()),
                        );
                        if let Some(d) = feed::delta_user(&key, &user_text, at_ms) {
                            self.push_feed(d);
                        }
                    }
                }
            }
            "doubao" if row["role"] == "user" => {
                let key = self.safe_key(row["id"].as_str());
                let text = text_of(&row["content"]);
                if let Some(d) = feed::delta_user(&key, &text, at_ms) {
                    self.push_feed(d);
                }
            }
            "doubao" if row["role"] == "assistant" => {
                let row_key = self.safe_key(row["id"].as_str());
                if let Some(reasoning) = field(row, &["reasoning_content", "reasoning"]).as_str() {
                    if let Some(d) = feed::delta_thinking(&row_key, reasoning, at_ms) {
                        self.push_feed(d);
                    }
                }
                let content_text = text_of(&row["content"]);
                if !content_text.trim().is_empty() {
                    if let Some(d) = feed::delta_assistant(&row_key, &content_text, at_ms) {
                        self.push_feed(d);
                    }
                }
                for c in row["tool_calls"].as_array().into_iter().flatten() {
                    let f = c.get("function").unwrap_or(c);
                    let id = field(c, &["id", "tool_call_id"]);
                    self.action(id, &f["name"], &f["arguments"]);
                    self.feed_tool_call(id, &f["name"], &f["arguments"], at_ms, "");
                }
            }
            "doubao" if row["role"] == "tool" => {
                let id = field(row, &["tool_call_id", "id"]);
                let is_err = failed(row);
                self.result(id, &row["content"], is_err);
                self.feed_tool_result(
                    id,
                    row["name"].as_str().unwrap_or_default(),
                    &row["content"],
                    Some(row),
                    is_err,
                    at_ms,
                );
            }
            _ => {}
        }
    }

    fn parts(&mut self, engine: &str, row: &Value, results: bool, at_ms: i64) {
        // R2-3: Claude splits a single assistant message across multiple JSONL rows sharing
        // `message.id` (one row per content block). Aggregate thinking/text blocks per safe
        // `message.id` so sibling rows never overwrite each other and multi-block finals match
        // `final_response` cleanly.
        let claude_grouped = engine == "claude" && !results;
        let claude_msg_key = if claude_grouped {
            row["message"]["id"]
                .as_str()
                .filter(|s| super::identifier(s))
                .map(str::to_owned)
        } else {
            None
        };
        let row_uuid = row["uuid"].as_str().filter(|s| !s.is_empty());
        let mut skip_claude_text = false;
        if let Some(ref mid) = claude_msg_key {
            if self.claude_msg_id != *mid {
                self.claude_msg_id = mid.clone();
                self.claude_think.clear();
                self.claude_text.clear();
                self.claude_seen_uuids.clear();
            }
            if let Some(u) = row_uuid {
                if !self.claude_seen_uuids.insert(u.to_owned()) {
                    skip_claude_text = true;
                }
            }
        }
        let fallback_key = if claude_msg_key.is_none() {
            Some(self.safe_key(
                row["uuid"]
                    .as_str()
                    .or_else(|| row["id"].as_str())
                    .or_else(|| row["message"]["id"].as_str()),
            ))
        } else {
            None
        };
        for (idx, part) in row["message"]["content"]
            .as_array()
            .into_iter()
            .flatten()
            .enumerate()
        {
            match part["type"].as_str() {
                Some("thinking") if !results => {
                    if let Some(t) = field(part, &["thinking", "text"]).as_str() {
                        if let Some(ref mid) = claude_msg_key {
                            if !skip_claude_text
                                && self.claude_think.push("\n\n", t, feed::THINKING_LIMIT + 128)
                            {
                                if let Some(d) =
                                    feed::delta_thinking_bounded(mid, &self.claude_think, at_ms)
                                {
                                    self.push_feed(d);
                                }
                            }
                        } else if let Some(ref key) = fallback_key {
                            if let Some(d) =
                                feed::delta_thinking(&format!("{key}:{idx}"), t, at_ms)
                            {
                                self.push_feed(d);
                            }
                        }
                    }
                }
                Some("text") if !results => {
                    if let Some(t) = part["text"].as_str() {
                        if let Some(ref mid) = claude_msg_key {
                            if !skip_claude_text
                                && self.claude_text.push("\n", t, feed::ASSISTANT_LIMIT + 128)
                            {
                                if let Some(d) =
                                    feed::delta_assistant_bounded(mid, &self.claude_text, at_ms)
                                {
                                    self.push_feed(d);
                                }
                            }
                        } else if let Some(ref key) = fallback_key {
                            if let Some(d) =
                                feed::delta_assistant(&format!("{key}:{idx}"), t, at_ms)
                            {
                                self.push_feed(d);
                            }
                        }
                    }
                }
                Some("toolCall" | "tool_use") if !results => {
                    let args = field(part, &["arguments", "input"]);
                    self.action(&part["id"], &part["name"], args);
                    self.feed_tool_call(&part["id"], &part["name"], args, at_ms, "");
                }
                Some("tool_result") if results => {
                    let is_err = failed(part) || !row["toolDenialKind"].is_null();
                    self.result(&part["tool_use_id"], &part["content"], is_err);
                    let meta = row
                        .get("toolUseResult")
                        .filter(|v| v.is_object())
                        .or(Some(part));
                    self.feed_tool_result(
                        &part["tool_use_id"],
                        "",
                        &part["content"],
                        meta,
                        is_err,
                        at_ms,
                    );
                }
                _ => {}
            }
        }
    }

    fn codex(&mut self, row: &Value, at_ms: i64) {
        let p = &row["params"];
        let payload = &row["payload"];
        match row["method"].as_str() {
            Some("thread/tokenUsage/updated") => {
                let u = &p["tokenUsage"];
                self.usage(
                    "token_count",
                    u["last"]["totalTokens"].as_u64(),
                    &u["modelContextWindow"],
                    false,
                );
            }
            None if row["type"] == "event_msg" && payload["type"] == "token_count" => {
                let info = &payload["info"];
                let u = &info["last_token_usage"];
                let n = u["total_tokens"]
                    .as_u64()
                    .or_else(|| sum(u, "input_tokens", &["output_tokens"]));
                self.usage("token_count", n, &info["model_context_window"], false);
            }
            None if row["type"] == "event_msg" && payload["type"] == "agent_reasoning" => {
                if let Some(t) = payload["text"].as_str() {
                    let key = self.safe_key(None);
                    if let Some(d) = feed::delta_thinking(&key, t, at_ms) {
                        self.push_feed(d);
                    }
                }
            }
            None if row["type"] == "event_msg" && payload["type"] == "agent_message" => {
                if let Some(t) = payload["message"]
                    .as_str()
                    .or_else(|| payload["text"].as_str())
                {
                    let key = self.safe_key(None);
                    if let Some(d) = feed::delta_assistant(&key, t, at_ms) {
                        self.push_feed(d);
                    }
                }
            }
            None if row["type"] == "event_msg" && payload["type"] == "user_message" => {
                if let Some(t) = payload["message"]
                    .as_str()
                    .or_else(|| payload["text"].as_str())
                {
                    let key = self.safe_key(None);
                    if let Some(d) = feed::delta_user(&key, t, at_ms) {
                        self.push_feed(d);
                    }
                }
            }
            None if row["type"] == "compacted" => self.usage("compacted", None, &Value::Null, true),
            _ => {}
        }
    }

    /// Both the live stream and reconnect already pass through Thread::item.
    pub(crate) fn codex_item(&mut self, i: &Value, done: bool) {
        let at_ms = feed::row_ts_ms(i);
        match i["type"].as_str() {
            Some("contextCompaction") if done => {
                return self.usage("compacted", None, &Value::Null, true)
            }
            Some("userMessage") => {
                let key = self.safe_key(i["id"].as_str().or_else(|| i["clientId"].as_str()));
                let text = text_of(field(i, &["content", "text"]));
                if let Some(d) = feed::delta_user(&key, &text, at_ms) {
                    self.push_feed(d);
                }
                return;
            }
            Some("agentMessage") if done && i["delivery"] != "async" => {
                let key = self.safe_key(i["id"].as_str());
                if let Some(t) = i["text"].as_str() {
                    if let Some(d) = feed::delta_assistant(&key, t, at_ms) {
                        self.push_feed(d);
                    }
                }
                return;
            }
            Some("reasoning") => {
                let key = self.safe_key(i["id"].as_str());
                let text = text_of(field(i, &["summary", "content", "text"]));
                if let Some(d) = feed::delta_thinking(&key, &text, at_ms) {
                    self.push_feed(d);
                }
                return;
            }
            Some("commandExecution" | "fileChange" | "mcpToolCall") => {}
            _ => return,
        }
        let name = field(i, &["tool", "type"]);
        let input = field(i, &["command", "arguments", "changes"]);
        self.action(&i["id"], name, input);
        let feed_name = if i["type"] == "mcpToolCall" {
            match (i["server"].as_str(), i["tool"].as_str()) {
                (Some(s), Some(t)) if !s.is_empty() && !t.is_empty() => json!(format!("{s} · {t}")),
                _ => name.clone(),
            }
        } else {
            name.clone()
        };
        self.feed_tool_call(&i["id"], &feed_name, input, at_ms, "");
        if done {
            let out = field(i, &["aggregatedOutput", "error", "result", "status"]);
            let is_err = failed(i);
            self.result(&i["id"], out, is_err);
            self.feed_tool_result(
                &i["id"],
                feed_name.as_str().unwrap_or_default(),
                out,
                Some(i),
                is_err,
                at_ms,
            );
        }
    }

    fn kimi(&mut self, row: &Value, at_ms: i64) {
        if row["type"] == "turn.prompt" && row["origin"]["kind"] == "user" {
            let key = row["turnId"]
                .as_i64()
                .map(|n| format!("t{n}"))
                .unwrap_or_else(|| self.safe_key(row["turnId"].as_str()));
            let text = text_of(&row["input"]);
            if let Some(d) = feed::delta_user(&key, &text, at_ms) {
                self.push_feed(d);
            }
            return;
        }
        let msg = if row["type"] == "context.append_loop_event" {
            &row["event"]
        } else {
            row.get("message").unwrap_or(row)
        };
        let p = msg.get("payload").unwrap_or(msg);
        if [row, msg, p].iter().any(|v| {
            ["agentId", "agent_id"]
                .iter()
                .any(|k| v.get(*k).is_some_and(|id| id != "main"))
        }) {
            return;
        }
        let turn_tag = msg["turnId"]
            .as_str()
            .filter(|s| super::identifier(s))
            .map(str::to_owned)
            .or_else(|| msg["turnId"].as_i64().map(|n| n.to_string()))
            .unwrap_or_default();
        if !turn_tag.is_empty() && turn_tag != self.kimi_turn {
            self.kimi_turn = turn_tag;
            self.kimi_step = 0;
            self.kimi_think.clear();
            self.kimi_text.clear();
        }
        let id = field(p, &["call_id", "tool_call_id", "toolCallId", "id"]);
        match msg["type"].as_str() {
            Some("token_counting.measured") => self.usage(
                "measured",
                field(p, &["tokens", "tokenCount", "contextTokens"]).as_u64(),
                &p["maxContextSize"],
                false,
            ),
            Some("context.apply_compaction") => self.usage(
                "compaction",
                field(p, &["tokensAfter", "afterTokens"]).as_u64(),
                &Value::Null,
                true,
            ),
            Some("step.begin") => {
                self.kimi_step += 1;
                self.kimi_think.clear();
                self.kimi_text.clear();
            }
            Some("content.part") => {
                let part = &p["part"];
                let step_key = format!("t{}:s{}", self.kimi_turn, self.kimi_step);
                match part["type"].as_str() {
                    Some("think") => {
                        // NB-2: bound single-chunk append and track exact original char total.
                        if let Some(chunk) = part["think"].as_str().filter(|s| !s.is_empty()) {
                            if self.kimi_think.push("", chunk, feed::THINKING_LIMIT + 128) {
                                if let Some(d) = feed::delta_thinking_bounded(
                                    &step_key,
                                    &self.kimi_think,
                                    at_ms,
                                ) {
                                    self.push_feed(d);
                                }
                            }
                        }
                    }
                    Some("text") => {
                        if let Some(chunk) = part["text"].as_str().filter(|s| !s.is_empty()) {
                            if self.kimi_text.push("", chunk, feed::ASSISTANT_LIMIT + 128) {
                                if let Some(d) = feed::delta_assistant_bounded(
                                    &step_key,
                                    &self.kimi_text,
                                    at_ms,
                                ) {
                                    self.push_feed(d);
                                }
                            }
                        }
                    }
                    _ => {}
                }
            }
            Some("tool.call") => {
                self.action(id, &p["name"], &p["args"]);
                self.feed_tool_call(id, &p["name"], &p["args"], at_ms, "");
            }
            Some("tool.result") => {
                let out = field(p, &["output", "result"]);
                let is_err = failed(p);
                self.result(id, out, is_err);
                self.feed_tool_result(
                    id,
                    p["name"].as_str().unwrap_or_default(),
                    out,
                    Some(p),
                    is_err,
                    at_ms,
                );
            }
            _ => {}
        }
    }
}
