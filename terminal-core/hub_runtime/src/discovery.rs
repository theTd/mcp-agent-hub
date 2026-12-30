//! Read only known catalog formats below the configured engine home. Never execute profile commands.
use crate::{cache::Cache, config::Profile};
use serde_json::{json, Value};
use std::{
    collections::BTreeMap,
    fs,
    io::Read,
    path::Path,
    sync::{Arc, LazyLock},
    time::Duration,
};
type Models = BTreeMap<String, Value>;
static CACHE: LazyLock<Cache<Models>> = LazyLock::new(|| Cache::new(scan));

pub fn label(id: &str) -> String {
    id.rsplit('/')
        .next()
        .unwrap_or(id)
        .split(['-', '_'])
        .map(|s| match s {
            "gpt" => "GPT".into(),
            "o1" | "o3" | "o4" => s.into(),
            _ => {
                let mut c = s.chars();
                c.next()
                    .map(|x| format!("{}{}", x.to_uppercase(), c.as_str()))
                    .unwrap_or_default()
            }
        })
        .collect::<Vec<String>>()
        .join(" ")
}
pub(crate) fn levels(engine: &str) -> &'static [&'static str] {
    match engine {
        "codex" => &["low", "medium", "high", "xhigh", "max", "ultra"],
        "claude" => &["low", "medium", "high", "xhigh", "max"],
        "omp" => &[
            "off", "minimal", "low", "medium", "high", "xhigh", "max", "auto",
        ],
        "kimi" => &["low", "high", "max"],
        "agy" => &["low", "medium", "high", "xhigh"],
        "doubao" => &["none", "minimal", "low", "medium", "high", "xhigh", "max"],
        _ => &[],
    }
}
fn detail(engine: &str, id: &str, v: &Value) -> Value {
    let name = ["display_name", "displayName", "label", "name"]
        .iter()
        .find_map(|k| v[*k].as_str())
        .filter(|s| *s != id && s.len() <= 160 && !s.contains(char::is_control))
        .map(String::from)
        .unwrap_or_else(|| label(id));
    let mut efforts = vec![];
    for k in [
        "supported_reasoning_levels",
        "supported_thinking_levels",
        "thinking_levels",
        "efforts",
        "support_efforts",
    ] {
        for e in v[k].as_array().into_iter().flatten() {
            if let Some(s) = e
                .as_str()
                .or_else(|| e["effort"].as_str())
                .filter(|s| levels(engine).contains(s))
            {
                if !efforts.contains(&s) {
                    efforts.push(s)
                }
            }
        }
    }
    if engine == "agy" {
        if let Some((_, level)) = crate::routing::agy_effort(id) {
            efforts = vec![level];
        }
    }
    if efforts.is_empty() {
        efforts.extend_from_slice(levels(engine));
    }
    let window = [
        "context_window",
        "contextWindow",
        "max_context_size",
        "context_window_tokens",
    ]
    .iter()
    .find_map(|k| v[*k].as_u64());
    json!({"id":id,"label":name,"display_name":name,"thinking_levels":efforts,"context_window":window})
}
fn read(path: &Path) -> Option<String> {
    if crate::config::accounts::safe(path) != Ok(true) || !path.is_file() {
        return None;
    }
    let mut raw = String::new();
    fs::File::open(path)
        .ok()?
        .take(1048577)
        .read_to_string(&mut raw)
        .ok()?;
    (raw.len() <= 1048576).then_some(raw)
}
fn scan(key: &str) -> Models {
    let mut out = Models::new();
    let Some((engine, home)) = key.split_once('\n') else {
        return out;
    };
    let home = Path::new(home);
    let mut add = |id: &str, v: &Value| {
        if out.len() < 256
            && !id.starts_with('-')
            && !id.is_empty()
            && id.len() <= 160
            && id
                .chars()
                .all(|c| c.is_alphanumeric() || "._-:/+[]".contains(c))
            && matches!(v["visibility"].as_str(), None | Some("" | "list"))
        {
            out.insert(id.into(), detail(engine, id, v));
        }
    };
    let mut paths = vec![home.join("models.json")];
    match engine {
        "codex" => {
            paths.extend(["models_cache.json", ".codex/models_cache.json"].map(|p| home.join(p)))
        }
        "claude" => {
            for dir in ["cache/model-catalog", ".claude/cache/model-catalog"] {
                let dir = home.join(dir);
                if crate::config::accounts::safe(&dir) == Ok(true) {
                    paths.extend(
                        fs::read_dir(dir)
                            .into_iter()
                            .flatten()
                            .take(8)
                            .flatten()
                            .map(|e| e.path())
                            .filter(|p| p.extension().is_some_and(|e| e == "json")),
                    );
                }
            }
        }
        "omp" | "kimi" => {
            let names = if engine == "omp" {
                ["agent/models.yml", ".omp/agent/models.yml"]
            } else {
                ["config.toml", ".kimi-code/config.toml"]
            };
            for path in names {
                let Some(raw) = read(&home.join(path)) else {
                    continue;
                };
                let mut provider = "";
                let mut provider_indent = None;
                let mut providers_indent = None;
                let mut current = String::new();
                let mut model = json!({});
                for line in raw.lines() {
                    let s = line.trim();
                    let clean = |s: &str| s.trim().trim_matches(['\'', '"']).to_string();
                    if engine == "omp" {
                        if s.is_empty() || s.starts_with('#') {
                            continue;
                        }
                        let indent = line.len() - line.trim_start().len();
                        if s == "providers:" {
                            providers_indent = Some(indent);
                            provider_indent = None;
                            provider = "";
                            continue;
                        }
                        if providers_indent.is_some_and(|n| indent <= n) {
                            providers_indent = None;
                            provider = "";
                        }
                        if providers_indent.is_none() {
                            continue;
                        }
                        // Only direct children of providers are provider IDs.
                        // Nested headers, compat and cost maps belong to that provider.
                        if s.ends_with(':') && *provider_indent.get_or_insert(indent) == indent {
                            add(&current, &model);
                            current.clear();
                            model = json!({});
                            provider = s.trim_end_matches(':').trim_matches(['\'', '"']);
                        }
                    }
                    let next = if engine == "omp" {
                        s.strip_prefix("- id:")
                            .map(|id| format!("{provider}/{}", clean(id)))
                    } else {
                        s.strip_prefix("[models.")
                            .and_then(|s| s.strip_suffix(']'))
                            .map(clean)
                            .or_else(|| s.starts_with('[').then(String::new))
                    };
                    if let Some(id) = next {
                        add(&current, &model);
                        current = id;
                        model = json!({});
                        continue;
                    }
                    if let Some((k, v)) = s.split_once(if engine == "omp" { ':' } else { '=' }) {
                        let key = match k.trim() {
                            "display_name" | "name" => "display_name",
                            "max_context_size" | "contextWindow" => "context_window",
                            "thinking" | "support_efforts" => "thinking_levels",
                            _ => continue,
                        };
                        model[key] =
                            serde_json::from_str(v.trim()).unwrap_or_else(|_| json!(clean(v)));
                    }
                }
                add(&current, &model);
            }
        }
        "agy" | "doubao" => paths.push(home.join(format!(".{engine}/models.json"))),
        _ => return out,
    }
    for path in paths {
        let Some(v) = read(&path).and_then(|s| serde_json::from_str::<Value>(&s).ok()) else {
            continue;
        };
        let models = v
            .get("models")
            .or_else(|| v.pointer("/data/models"))
            .or_else(|| v.pointer("/catalog/config/models"))
            .unwrap_or(&v);
        for m in models.as_array().into_iter().flatten() {
            if m["disabled"] == true || m["section"] == "deprecated" {
                continue;
            }
            if let Some(id) = m["slug"]
                .as_str()
                .or_else(|| m["id"].as_str())
                .or_else(|| m.as_str())
            {
                add(id, m)
            }
        }
        for (id, m) in models
            .as_object()
            .into_iter()
            .flatten()
            .filter(|(_, m)| m.is_object())
        {
            add(id, m)
        }
    }
    out
}
pub(crate) fn key(p: &Profile) -> String {
    format!("{}\n{}", p.engine, p.home.display())
}
fn cached(p: &Profile) -> Arc<Models> {
    CACHE.get(&key(p), Duration::from_secs(300)).0
}
pub fn refresh(profiles: Vec<Profile>) {
    let keys: Vec<_> = profiles
        .iter()
        .filter(|p| !levels(&p.engine).is_empty())
        .take(64)
        .map(key)
        .collect();
    for k in &keys {
        CACHE.get(k, Duration::ZERO);
    }
    let until = std::time::Instant::now() + Duration::from_secs(2);
    while std::time::Instant::now() < until
        && keys.iter().any(|k| CACHE.get(k, Duration::from_secs(5)).1)
    {
        std::thread::sleep(Duration::from_millis(10));
    }
}
pub fn display(key: &str, id: &str) -> Option<String> {
    CACHE.get(key, Duration::from_secs(300)).0.get(id)?["display_name"]
        .as_str()
        .map(String::from)
}
pub fn known(p: &Profile, id: &str) -> bool {
    !levels(&p.engine).is_empty() && cached(p).contains_key(id)
}
pub fn attach(row: &mut Value, p: &Profile, allowed: impl Fn(&str) -> bool) {
    let mut models = if levels(&p.engine).is_empty() {
        Models::new()
    } else {
        (*cached(p)).clone()
    };
    for id in p.model.iter().chain(&p.models) {
        models
            .entry(id.clone())
            .or_insert_with(|| detail(&p.engine, id, &Value::Null));
    }
    models.retain(|id, _| allowed(id));
    row["model_details"] = json!(models.into_values().collect::<Vec<_>>());
    row["thinking_levels"] = json!(levels(&p.engine));
}
