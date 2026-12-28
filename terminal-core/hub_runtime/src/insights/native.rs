//! Feed only rows already attributed by the adapter to this main turn.
use super::{json, Evidence, Value};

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

impl Evidence {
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

    pub(crate) fn observe(&mut self, engine: &str, row: &Value) {
        let kind = row["type"].as_str().unwrap_or_default();
        let msg = &row["message"];
        let usage = &msg["usage"];
        match engine {
            "codex" => self.codex(row),
            "kimi" => self.kimi(row),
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
                if let Some(at) = row["step_index"].as_u64() {
                    for (i, c) in row["tool_calls"]
                        .as_array()
                        .into_iter()
                        .flatten()
                        .enumerate()
                    {
                        if let Some(id) = at.checked_add(i as u64 + 1) {
                            self.action(&json!(id.to_string()), &c["name"], &c["args"]);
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
                    self.result(
                        &json!(id.to_string()),
                        if failed(row) {
                            field(row, &["error", "content"])
                        } else {
                            &row["content"]
                        },
                        failed(row),
                    );
                }
            }
            "omp" if kind == "compaction" => self.usage(
                "compaction",
                row["tokensAfter"].as_u64(),
                &Value::Null,
                true,
            ),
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
                self.parts(row, false);
            }
            "omp" if kind == "message" && msg["role"] == "toolResult" => {
                if !msg["toolCallId"].as_str().is_some_and(super::identifier) {
                    self.missing_id();
                } else if self
                    .actions
                    .iter()
                    .any(|a| a["call_id"] == msg["toolCallId"] && a["tool"] == msg["toolName"])
                {
                    self.result(&msg["toolCallId"], &msg["content"], failed(msg));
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
                // Claude can repeat usage on each block of a single response.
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
                self.parts(row, false);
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
            "claude" if kind == "user" => self.parts(row, true),
            "doubao" if row["role"] == "assistant" => {
                for c in row["tool_calls"].as_array().into_iter().flatten() {
                    let f = c.get("function").unwrap_or(c);
                    self.action(
                        field(c, &["id", "tool_call_id"]),
                        &f["name"],
                        &f["arguments"],
                    );
                }
            }
            "doubao" if row["role"] == "tool" => self.result(
                field(row, &["tool_call_id", "id"]),
                &row["content"],
                failed(row),
            ),
            _ => {}
        }
    }

    fn parts(&mut self, row: &Value, results: bool) {
        for part in row["message"]["content"].as_array().into_iter().flatten() {
            match part["type"].as_str() {
                Some("toolCall" | "tool_use") if !results => self.action(
                    &part["id"],
                    &part["name"],
                    field(part, &["arguments", "input"]),
                ),
                Some("tool_result") if results => self.result(
                    &part["tool_use_id"],
                    &part["content"],
                    failed(part) || !row["toolDenialKind"].is_null(),
                ),
                _ => {}
            }
        }
    }

    fn codex(&mut self, row: &Value) {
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
            None if row["type"] == "compacted" => self.usage("compacted", None, &Value::Null, true),
            _ => {}
        }
    }

    /// Both the live stream and reconnect already pass through Thread::item.
    pub(crate) fn codex_item(&mut self, i: &Value, done: bool) {
        match i["type"].as_str() {
            Some("contextCompaction") if done => {
                return self.usage("compacted", None, &Value::Null, true)
            }
            Some("commandExecution" | "fileChange" | "mcpToolCall") => {}
            _ => return,
        }
        self.action(
            &i["id"],
            field(i, &["tool", "type"]),
            field(i, &["command", "arguments", "changes"]),
        );
        if done {
            self.result(
                &i["id"],
                field(i, &["aggregatedOutput", "error", "result", "status"]),
                failed(i),
            );
        }
    }

    fn kimi(&mut self, row: &Value) {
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
            Some("tool.call") => self.action(id, &p["name"], &p["args"]),
            Some("tool.result") => self.result(id, field(p, &["output", "result"]), failed(p)),
            _ => {}
        }
    }
}
