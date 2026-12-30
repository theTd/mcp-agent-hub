//! The only shared piece of routing and approval review. Endpoint and credentials
//! are fixed at construction, never taken from a dispatch or a probe request.
use crate::contract::{digest, parse_object, Result, INVALID};
use reqwest::{header, redirect, retry, Client, Url};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::{sync::Arc, time::Duration};
use tokio::{
    sync::Semaphore,
    time::{timeout_at, Instant},
};

pub(super) type Reply<T> = std::result::Result<T, &'static str>;
const MAX_RESPONSE: usize = 512 * 1024;

// The transport error may carry the private endpoint. Never format or forward it.
fn transport(error: reqwest::Error) -> &'static str {
    if error.is_timeout() {
        "timeout"
    } else {
        "network_error"
    }
}

pub(super) fn sensitive(s: &str) -> bool {
    let s = s.to_ascii_lowercase();
    [
        "rtok_",
        "bearer ",
        "ghp_",
        "-----begin ",
        "api_key=",
        "password=",
        "authorization:",
    ]
    .iter()
    .any(|x| s.contains(x))
        || s.split(|c: char| !c.is_ascii_alphanumeric() && c != '-')
            .any(|w| w.starts_with("sk-") || (w.starts_with("akia") && w.len() >= 20))
}

#[derive(Deserialize, Serialize)]
#[serde(default, deny_unknown_fields)]
struct Options {
    enabled: bool,
    base_url: String,
    model: String,
    protocol: String,
    reasoning_effort: Option<String>,
    timeout_sec: f64,
    max_concurrency: usize,
    max_input_chars: usize,
    max_output_tokens: usize,
}
impl Default for Options {
    fn default() -> Self {
        Self {
            enabled: false,
            base_url: String::new(),
            model: String::new(),
            protocol: "chat_completions".into(),
            reasoning_effort: None,
            timeout_sec: 15.,
            max_concurrency: 6,
            max_input_chars: 24000,
            max_output_tokens: 2048,
        }
    }
}

struct Provider {
    options: Options,
    url: Url,
    bearer: Option<String>,
    permits: Semaphore,
    client: Client,
}
#[derive(Clone)]
pub(crate) struct Backend(Arc<Provider>);

impl Backend {
    pub fn new(raw: &Value, bearer: Option<String>) -> Result<Self> {
        let o: Options = serde_json::from_value(raw.clone()).map_err(|_| INVALID)?;
        let base = &o.base_url;
        let url = Url::parse(base).map_err(|_| INVALID)?;
        let secure = url.scheme() == "https";
        let local = matches!(url.host_str(), Some("127.0.0.1" | "[::1]"));
        let valid_key = |s: &String| {
            (8..=4096).contains(&s.len())
                && s.bytes()
                    .all(|b| b.is_ascii_alphanumeric() || b"-._~+/=".contains(&b))
        };
        if !(secure || (url.scheme() == "http" && local && bearer.is_none()))
            || !base.starts_with(&format!("{}://", url.scheme()))
            || !base.is_ascii()
            || base.len() > 512
            || url.port_or_known_default().unwrap_or(0) == 0
            || base.contains(|c: char| c.is_control() || c.is_whitespace() || "@?#\\%".contains(c))
            || !url
                .path()
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b"/-._~".contains(&b))
            || !bearer.as_ref().is_none_or(valid_key)
            || o.model.trim().is_empty()
            || o.model.len() > 256
            || o.model.contains(char::is_control)
            || !matches!(
                o.reasoning_effort.as_deref(),
                None | Some("none" | "minimal" | "low" | "medium" | "high")
            )
            || !(0.5..=30.).contains(&o.timeout_sec)
            || !(1..=16).contains(&o.max_concurrency)
            || !(4096..=65536).contains(&o.max_input_chars)
            || !(128..=8192).contains(&o.max_output_tokens)
        {
            return Err(INVALID);
        }
        let suffix = match o.protocol.as_str() {
            "responses" => "/responses",
            "chat_completions" => "/chat/completions",
            _ => return Err(INVALID),
        };
        let path = url.path().trim_end_matches('/');
        let path = path
            .strip_suffix("/responses")
            .or_else(|| path.strip_suffix("/chat/completions"))
            .unwrap_or(path);
        let endpoint = format!("{path}{suffix}");
        let mut url = url;
        url.set_path(&endpoint);
        // No cookie store. One pool per trusted backend, shared by probes and reviews.
        let client = Client::builder()
            .use_native_tls()
            .https_only(secure)
            .no_proxy()
            .redirect(redirect::Policy::none())
            .retry(retry::never())
            .build()
            .map_err(|_| INVALID)?;
        let backend = Self(Arc::new(Provider {
            permits: Semaphore::new(o.max_concurrency),
            options: o,
            url,
            bearer,
            client,
        }));
        if backend.sensitive(&raw.to_string()) || sensitive(&backend.0.options.model) {
            return Err(INVALID);
        }
        Ok(backend)
    }

    /// Only the trusted profile can select a recipient for work or a credential.
    /// An incompatible import remains in not_applied for explicit owner review.
    pub fn adopt(&self, imported: &Value) -> Result<Self> {
        let mut options = json!(self.0.options);
        for (name, value) in imported.as_object().ok_or(INVALID)? {
            match name.as_str() {
                "enabled" if value == false || self.enabled() => options[name] = value.clone(),
                "timeout_sec" | "max_concurrency" | "max_input_chars" | "max_output_tokens"
                | "reasoning_effort" => options[name] = value.clone(),
                "base_url" | "protocol" | "model" if options[name] == *value => {}
                "api_key_env" if value == "HUB_ROUTING_CRITIC_API_KEY" => {}
                "extra_headers" if value.as_object().is_some_and(|o| o.is_empty()) => {}
                "use_env_proxy" if value == false => {}
                _ => return Err(INVALID),
            }
        }
        Self::new(&options, self.0.bearer.clone())
    }

    pub(super) fn sensitive(&self, text: &str) -> bool {
        self.0
            .bearer
            .as_ref()
            .is_some_and(|s| text.to_ascii_lowercase().contains(&s.to_ascii_lowercase()))
    }
    pub(super) fn limit(&self) -> usize {
        self.0.options.max_input_chars
    }
    pub(crate) fn enabled(&self) -> bool {
        self.0.options.enabled
    }
    pub(super) fn identity(&self) -> String {
        digest(&self.0.options)
    }
    pub(crate) fn settings(&self) -> Value {
        let mut v = json!(self.0.options);
        v.as_object_mut().unwrap().remove("base_url");
        v["has_key"] = json!(self.0.bearer.is_some());
        v
    }

    pub(crate) fn summary(&self) -> Value {
        let mut v = json!(self.0.options);
        v["configured"] = json!(true);
        v["api_key_configured"] = json!(self.0.bearer.is_some());
        for k in ["base_url", "model"] {
            if v[k].as_str().is_some_and(|s| self.sensitive(s)) {
                v[k] = Value::Null;
            }
        }
        v
    }
    pub async fn probe(&self) -> Value {
        match self.request("", "Reply with OK.", true).await {
            Ok(_) => json!({"ok":true}),
            Err(code) => json!({"ok":false,"reason_code":code}),
        }
    }
    pub async fn ask(&self, system: &str, user: &str) -> Reply<String> {
        self.request(system, user, false).await
    }

    async fn request(&self, system: &str, user: &str, probe: bool) -> Reply<String> {
        let end = Instant::now() + Duration::from_secs_f64(self.0.options.timeout_sec);
        // Dropping this future cancels the send/body stream and releases its permit.
        let result = timeout_at(end, self.exchange(system, user, probe, end)).await;
        if Instant::now() >= end {
            return Err("timeout");
        }
        result.map_err(|_| "timeout")?
    }

    async fn exchange(&self, system: &str, user: &str, probe: bool, end: Instant) -> Reply<String> {
        let p = &self.0;
        let o = &p.options;
        if system.chars().count() + user.chars().count() > o.max_input_chars {
            return Err("input_too_large");
        }
        if p.url.scheme() == "https" && p.bearer.is_none() {
            return Err("missing_key");
        }
        let _permit = p.permits.acquire().await.map_err(|_| "unavailable")?;
        let responses = o.protocol == "responses";
        let mut messages = Vec::new();
        if !probe {
            messages.push(json!({"role":"system","content":system}));
        }
        messages.push(json!({"role":"user","content":user}));
        let mut body = json!({"model":o.model,"store":false});
        body[if responses { "input" } else { "messages" }] = json!(messages);
        if !probe {
            if responses {
                body["text"] = json!({"format":{"type":"json_object"}});
                body["max_output_tokens"] = json!(o.max_output_tokens);
                if let Some(e) = &o.reasoning_effort {
                    body["reasoning"] = json!({"effort":e});
                }
            } else {
                body["response_format"] = json!({"type":"json_object"});
                body["max_completion_tokens"] = json!(o.max_output_tokens);
                if let Some(e) = &o.reasoning_effort {
                    body["reasoning_effort"] = json!(e);
                }
            }
        }
        let body = body.to_string();
        if self.sensitive(&body) || sensitive(&body) {
            return Err("unsafe_input");
        }
        let mut request = p
            .client
            .post(p.url.clone())
            .header(header::CONTENT_TYPE, "application/json")
            .header(header::ACCEPT_ENCODING, "identity")
            .body(body);
        if let Some(key) = &p.bearer {
            request = request.bearer_auth(key);
        }
        // A just-released permit can win the race with a ready timer. Never send late.
        if Instant::now() >= end {
            return Err("timeout");
        }
        let mut response = request.send().await.map_err(transport)?;
        match response.status().as_u16() {
            200 => {}
            401 | 403 => return Err("auth_error"),
            402 | 429 => return Err("quota_exhausted"),
            _ => return Err("http_error"),
        }
        if response
            .content_length()
            .is_some_and(|n| n > MAX_RESPONSE as u64)
        {
            return Err("response_too_large");
        }
        let mut raw = Vec::new();
        while let Some(chunk) = response.chunk().await.map_err(transport)? {
            if Instant::now() >= end {
                return Err("timeout");
            }
            if chunk.len() > MAX_RESPONSE - raw.len() {
                return Err("response_too_large");
            }
            raw.extend_from_slice(&chunk);
        }
        let v = parse_object(&raw).map_err(|_| "invalid_json")?;
        let text = answer(&v, responses).ok_or("invalid_schema")?;
        if self.sensitive(&text) {
            return Err("unsafe_output");
        }
        if !probe {
            let decoded = parse_object(text.as_bytes())
                .map_err(|_| "invalid_json")?
                .to_string();
            if self.sensitive(&decoded) || sensitive(&decoded) || decoded.contains(&o.base_url) {
                return Err("unsafe_output");
            }
        }
        Ok(text)
    }
}

fn plain(v: &Value) -> bool {
    v["refusal"].is_null()
        && v["tool_call"].is_null()
        && v["function_call"].is_null()
        && (v["tool_calls"].is_null() || v["tool_calls"].as_array().is_some_and(Vec::is_empty))
}
fn content(v: &Value) -> Option<String> {
    if let Some(s) = v.as_str() {
        return Some(s.into());
    }
    v.as_array()?
        .iter()
        .map(|p| {
            if !plain(p) || !matches!(p["type"].as_str(), Some("output_text" | "text")) {
                return None;
            }
            p["text"].as_str()
        })
        .collect()
}
fn answer(v: &Value, responses: bool) -> Option<String> {
    if !plain(v) || !v["error"].is_null() {
        return None;
    }
    let text = if responses {
        if !v["status"].is_null() && v["status"] != "completed" {
            return None;
        }
        let mut answer = None;
        if let Some(output) = v.get("output") {
            for item in output.as_array()? {
                if !plain(item) {
                    return None;
                }
                match item["type"].as_str()? {
                    "reasoning" => continue,
                    "message" if answer.is_none() => answer = Some(content(&item["content"])?),
                    _ => return None,
                }
            }
        }
        if let Some(top) = v.get("output_text") {
            if answer.as_ref().is_some_and(|s| top != s) {
                return None;
            }
            answer = Some(top.as_str()?.into());
        }
        answer?
    } else {
        let [choice] = v["choices"].as_array()?.as_slice() else {
            return None;
        };
        let msg = &choice["message"];
        if !plain(choice)
            || !plain(msg)
            || (!choice["finish_reason"].is_null() && choice["finish_reason"] != "stop")
        {
            return None;
        }
        content(&msg["content"])?
    };
    (!text.trim().is_empty()).then_some(text)
}
