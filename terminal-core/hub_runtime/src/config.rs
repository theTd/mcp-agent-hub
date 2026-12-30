//! Trusted profile defaults and the validated owner settings overlay.
#[path = "accounts.rs"]
pub mod accounts;
#[path = "accounts/layout.rs"]
pub(crate) mod layout;
use crate::{
    contract::*,
    engines,
    routing::{place, Accounts, Engine, Minutes, Quota, Routing},
};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::{
    collections::BTreeMap,
    path::{Component, Path, PathBuf},
};

pub struct Config {
    pub actor: String,
    token: String,
    clients: Vec<Client>,
    pub limits: Limits,
    /// As the file and an import left them.
    pub set: Switches,
    /// Imported settings that have no effect here.
    pub unused: Vec<&'static str>,
    /// The logins that had run out in the old Hub.
    pub resting: Vec<Quota>,
    /// Protected data directory, set at open, never by configure or import.
    pub account_root: Option<PathBuf>,
    /// Trusted destinations stay separate from imported or editable settings.
    pub routing_critic: Value,
    pub review_backend: Value,
}
/// The part of the file that nothing changes at runtime.
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Head {
    v: u8,
    actor: String,
    token: String,
    #[serde(default)]
    clients: Vec<Client>,
    /// The stage 2 layout: one OMP profile with the fixed fixture arguments.
    #[serde(default)]
    omp: Option<Legacy>,
    #[serde(default)]
    limits: Limits,
}
/// The rest of the file, below the imported settings and those of the owner.
#[derive(Clone, Default, Deserialize, Serialize)]
#[serde(deny_unknown_fields, default)]
pub struct Switches {
    pub profiles: BTreeMap<String, Profile>,
    #[serde(skip)]
    pub templates: BTreeMap<String, String>,
    pub concurrency: Concurrency,
    pub approval: Approval,
    pub engines: BTreeMap<String, Engine>,
    pub accounts: Accounts,
    pub routing: Routing,
    /// Settled sessions are closed after this long. 0 keeps them.
    pub idle_timeout_minutes: u64,
}
/// The bounds of answers that nobody is asked for. See `policy/README.md`.
#[derive(Clone, Default, Deserialize, Serialize)]
#[serde(deny_unknown_fields, default)]
pub struct Approval {
    pub review: Value,
    /// The profile whose model reviews. It should offer no tools. Without one
    /// a person decides.
    pub agent: Option<String>,
}
impl Approval {
    fn valid(&self, profiles: &BTreeMap<String, Profile>) -> bool {
        let fields = [
            "enabled",
            "default_enabled",
            "engines",
            "review_timeout_sec",
            "queue_wait_sec",
            "max_inflight_total",
            "max_auto_approvals_per_session",
            "min_confidence",
            "gate_mode",
            "require_parent_principle",
            "max_low_risk_auto_per_session",
        ];
        let object = self.review.is_null() || only(&self.review, &fields);
        let known = |id: &String| {
            let engine = profiles.get(id).map(|p| engines::features(&p.engine));
            engine.is_some_and(|f| !f.interactive)
        };
        object
            && ["enabled", "default_enabled", "require_parent_principle"]
                .iter()
                .all(|k| self.review.get(*k).is_none_or(Value::is_boolean))
            && self.review.get("engines").is_none_or(|v| {
                v.as_object()
                    .is_some_and(|map| map.values().all(Value::is_boolean))
            })
            && crate::policy::review::limits(&self.review).is_some()
            && self.agent.as_ref().is_none_or(known)
    }
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Client {
    actor: String,
    token: String,
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Legacy {
    #[serde(alias = "path")]
    executable: PathBuf,
    cwd: PathBuf,
    home: PathBuf,
    model: String,
    loopback_proxy: Option<String>,
}

#[derive(Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Profile {
    pub engine: String,
    #[serde(default = "yes")]
    pub enabled: bool,
    pub executable: PathBuf,
    /// The default working directory. A caller may choose another below `roots`.
    pub cwd: PathBuf,
    #[serde(default)]
    pub roots: Vec<PathBuf>,
    pub home: PathBuf,
    #[serde(default)]
    pub model: Option<String>,
    #[serde(default)]
    pub models: Vec<String>,
    #[serde(default)]
    pub path: Vec<PathBuf>,
    #[serde(default)]
    pub env: BTreeMap<String, String>,
    #[serde(default)]
    pub args: Vec<String>,
    #[serde(default)]
    pub loopback_proxy: Option<String>,
    #[serde(default)]
    pub max_concurrency: Option<usize>,
    #[serde(default)]
    pub bypass_approvals: bool,
    #[serde(default)]
    pub thinking_level: Option<String>,
    #[serde(default)]
    pub disabled_models: Vec<String>,
    /// For whoever chooses a profile.
    #[serde(default)]
    pub name: String,
    #[serde(default)]
    pub description: String,
    #[serde(default)]
    pub when_to_use: String,
    /// Servers of every session: `url` and `headers`, or `command`, `args` and `env`.
    #[serde(default)]
    pub mcp_servers: BTreeMap<String, Value>,
}
fn yes() -> bool {
    true
}

#[derive(Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields, default)]
pub struct Concurrency {
    /// Open turns per engine, unless `engines` names it. `None` = unlimited.
    pub default: Option<usize>,
    pub max_queue: usize,
    /// 0 waits without a limit.
    pub queue_timeout_sec: u64,
    pub engines: BTreeMap<String, usize>,
    /// Engine, then the provider in front of `/` in a model name.
    pub model_groups: BTreeMap<String, BTreeMap<String, usize>>,
}
impl Default for Concurrency {
    fn default() -> Self {
        Self {
            default: None,
            max_queue: 100,
            queue_timeout_sec: 0,
            engines: BTreeMap::new(),
            model_groups: BTreeMap::new(),
        }
    }
}
#[derive(Clone, Copy, Deserialize)]
#[serde(deny_unknown_fields, default)]
pub struct Limits {
    pub terminals: usize,
    pub requests: usize,
    pub waiters: usize,
}
impl Default for Limits {
    fn default() -> Self {
        Self {
            terminals: 128,
            requests: 256,
            waiters: 128,
        }
    }
}

/// These decide who approves and which conversation is continued. They belong
/// to the adapter, so no profile may restate them.
const RESERVED: [&str; 12] = [
    "approv",
    "permission",
    "sandbox",
    "danger",
    "yolo",
    "bypass",
    "trust",
    "resume",
    "continue",
    "session",
    "hook",
    "settings",
];

const PROFILE: [&str; 19] = [
    "engine",
    "executable",
    "cwd",
    "home",
    "roots",
    "models",
    "env",
    "args",
    "bypass_approvals",
    "mcp_servers",
    "loopback_proxy",
    "enabled",
    "model",
    "thinking_level",
    "disabled_models",
    "max_concurrency",
    "name",
    "description",
    "when_to_use",
];
/// Sections that a change of the owner replaces as a whole, so that it can also
/// remove what the file or an import put there.
const SHARED: [&str; 5] = [
    "bindings",
    "pools",
    "policies",
    "weights",
    "cooldown_minutes",
];

impl Config {
    pub fn parse(raw: &[u8]) -> Result<Self> {
        let (mut head, mut rest) = (json!({}), parse_object(raw)?);
        for name in ["v", "actor", "token", "clients", "omp", "limits"] {
            if let Some(value) = rest.as_object_mut().and_then(|all| all.remove(name)) {
                head[name] = value;
            }
        }
        let mut head: Head = serde_json::from_value(head).map_err(|_| INVALID)?;
        let backend = |v: &mut Value, field: &str| {
            let raw = v
                .as_object_mut()
                .and_then(|m| m.remove(field))
                .unwrap_or_default();
            if raw.is_null() || raw.is_object() {
                Ok(raw)
            } else {
                Err(INVALID)
            }
        };
        let routing_critic = backend(&mut rest, "routing_critic")?;
        let review_backend = if let Some(v) = rest.pointer_mut("/approval/review") {
            backend(v, "backend")?
        } else {
            Value::Null
        };
        let mut set: Switches = serde_json::from_value(rest).map_err(|_| INVALID)?;
        if let Some(old) = head.omp.take() {
            let profile = json!({"engine":"omp","executable":old.executable,"cwd":old.cwd,"home":old.home,
                "model":old.model,"args":crate::omp::FIXTURE,"loopback_proxy":old.loopback_proxy});
            let profile: Profile = serde_json::from_value(profile).map_err(|_| INVALID)?;
            // The old layout never started without its engine.
            if profile.missing().is_some() || set.profiles.insert("omp".into(), profile).is_some() {
                return Err(INVALID);
            }
        }
        let mut clients = head.clients;
        clients.push(Client {
            actor: head.actor.clone(),
            token: head.token.clone(),
        });
        let distinct = clients.iter().enumerate().all(|(i, client)| {
            key(&client.actor)
                && client.actor != REVIEWER
                && client.token.len() >= 16
                && client.token.bytes().all(|b| b.is_ascii_graphic())
                && clients[..i]
                    .iter()
                    .all(|p| p.token != client.token && p.actor != client.actor)
        });
        let limits = head.limits;
        let sized = [limits.terminals, limits.requests, limits.waiters]
            .iter()
            .all(|n| (1..=4096).contains(n));
        if head.v != 1 || !distinct || !sized || set.check().is_err() {
            return Err(INVALID);
        }
        set.accounts.usage = set.accounts.usage.scoped(&set.accounts);
        Ok(Self {
            actor: head.actor,
            token: head.token,
            clients,
            limits,
            set,
            unused: vec![],
            resting: vec![],
            account_root: None,
            routing_critic,
            review_backend,
        })
    }
    /// Credentials come only from the protected file. Require an explicit
    /// binding to the destination, even when editing a previously trusted URL.
    pub fn provider(mut raw: Value) -> Result<Option<crate::critic::Backend>> {
        if raw.is_null() || raw == json!({}) {
            return Ok(None);
        }
        let auth = raw.as_object_mut().ok_or(INVALID)?.remove("authorization");
        let key = match auth {
            None => None,
            Some(v)
                if v.as_object().is_some_and(|o| o.len() == 3)
                    && v["base_url"] == raw["base_url"]
                    && v["protocol"].is_string()
                    && v["protocol"] == raw["protocol"] =>
            {
                Some(v["bearer"].as_str().ok_or(INVALID)?.to_owned())
            }
            _ => return Err(INVALID),
        };
        crate::critic::Backend::new(&raw, key).map(Some)
    }
    /// The bearer of every caller, for the listener alone.
    pub fn credentials(&mut self) -> Vec<(String, String)> {
        self.token.clear();
        self.clients
            .iter_mut()
            .filter(|c| !c.token.is_empty())
            .map(|c| (c.actor.clone(), std::mem::take(&mut c.token)))
            .collect()
    }
    pub fn known(&self, actor: &str) -> bool {
        self.clients.iter().any(|c| c.actor == actor)
    }
    pub fn actors(&self) -> Vec<String> {
        self.clients.iter().map(|c| c.actor.clone()).collect()
    }
    /// The settings of an imported Hub go over the file. They never add a
    /// profile or the home of a login, because only the file knows its folders.
    pub fn adopt(&mut self, imported: &Value) -> Result<()> {
        for (id, change) in imported["profiles"].as_object().into_iter().flatten() {
            let Some(profile) = self.set.profiles.get_mut(id) else {
                continue;
            };
            if change["engine"] != profile.engine {
                continue;
            }
            let mut all = json!(profile);
            merge(&mut all, change);
            merge(&mut all, &imported["profile_info"][id]);
            let mut new: Profile = serde_json::from_value(all).map_err(|_| INVALID)?;
            if !new.executable.is_file() {
                new.executable = profile.executable.clone();
            }
            if new.valid() {
                *profile = new;
            }
        }
        let mut accounts = pick(&imported["accounts"], &["accounts"]);
        merge(&mut accounts, &pick(&imported["accounts"], &SHARED));
        if let Some(all) = accounts["accounts"].as_object_mut() {
            // The same name for a login of another engine is another login.
            let own = &self.set.accounts.accounts;
            all.retain(|id, a| own.get(id).is_none_or(|own| a["engine"] == own.engine));
        }
        for (id, account) in accounts["accounts"].as_object_mut().into_iter().flatten() {
            let fields: &[&str] = match self.set.accounts.accounts.get(id) {
                Some(_) => &["name", "enabled"],
                None => &["engine", "name", "enabled"],
            };
            *account = pick(account, fields);
        }
        let old = &imported["routing"];
        let mut routing = pick(old, &["revision", "active", "previous", "policy"]);
        if let Some(items) = old["items"].as_array() {
            let fields = ["id", "name", "description", "version", "instructions"];
            routing["items"] = items.iter().map(|item| pick(item, &fields)).collect();
        } else if let Some(text) = old["instructions"].as_str().filter(|t| !t.is_empty()) {
            routing = Routing::single(text);
        }
        // A folder of another machine guides nothing here.
        if let Some(projects) = routing["policy"]["projects"].as_object_mut() {
            let all = projects.len();
            projects.retain(|dir, _| place(dir).is_some());
            if projects.len() < all {
                self.unused.push("routing.policy.projects");
            }
        }
        let mut review = json!({"review":imported["approval"]["review"]});
        if let Some(obj) = review["review"].as_object_mut() {
            obj.remove("backend");
        }
        let idle = &imported["idle_timeout_minutes"];
        for (name, refusal, change) in [
            (
                "concurrency",
                "imported_concurrency_invalid",
                &imported["concurrency"],
            ),
            ("approval", "imported_approval_invalid", &review),
            (
                "engines",
                "imported_engines_invalid",
                &imported["engine_policies"],
            ),
            ("accounts", "imported_accounts_invalid", &accounts),
            ("routing", "imported_routing_invalid", &routing),
            (
                "idle_timeout_minutes",
                "imported_idle_timeout_invalid",
                idle,
            ),
        ] {
            let mut all = json!(self.set);
            if name == "concurrency"
                && change
                    .as_object()
                    .is_some_and(|obj| !obj.contains_key("default"))
            {
                if let Some(base) = all[name].as_object_mut() {
                    base.remove("default");
                }
            }
            merge(&mut all[name], change);
            self.set = serde_json::from_value::<Switches>(all)
                .ok()
                .filter(|set| set.check().is_ok())
                .ok_or(Error(400, refusal))?;
        }
        let resting = imported["usage"]["cooldowns"].as_array();
        let resting = resting.into_iter().flatten();
        self.resting = resting
            .filter_map(|row| Quota::deserialize(row).ok())
            .collect();
        let accounts = &mut self.set.accounts;
        accounts.usage = accounts.usage.scoped(accounts);
        accounts.usage.import(&imported["usage"]["rate_limits"]);
        for (name, used) in [
            (
                "approval.review.backend",
                &imported["approval"]["review"]["backend"],
            ),
            ("routing_critic", &imported["routing_critic"]["enabled"]),
        ] {
            if !used.is_null() && used != false {
                self.unused.push(name);
            }
        }
        Ok(())
    }
    /// What holds with the stored switches of the owner. A profile or login
    /// that has left the file keeps its switch without an effect.
    pub fn overlay(&self, settings: &Value) -> Result<Switches> {
        self.overlay_profiles(settings, false)
    }
    /// A saved template whose identity no longer agrees with the trusted
    /// program must not disable the whole service, or lend its grants to a
    /// namesake. Keep only the reference so the owner can remove it.
    pub(crate) fn load_settings(&self, settings: &Value) -> Result<Switches> {
        self.overlay_profiles(settings, true)
    }
    fn overlay_profiles(&self, settings: &Value, recovering: bool) -> Result<Switches> {
        for field in ["profiles", "templates", "retired", "accounts", "cleared"] {
            if settings.get(field).is_some_and(|v| !v.is_object()) {
                return Err(INVALID);
            }
        }
        let mut all = json!(self.set);
        let overlay = |all: &mut Value, changes: &Value, fields: &[&str]| -> Result<()> {
            for (id, change) in changes.as_object().into_iter().flatten() {
                if !only(change, fields) {
                    return Err(INVALID);
                }
                if let Some(known) = all.get_mut(id) {
                    merge(known, change);
                }
            }
            Ok(())
        };
        for (id, _) in settings["retired"].as_object().into_iter().flatten() {
            all["profiles"].as_object_mut().ok_or(INVALID)?.remove(id);
        }
        let mut changes = settings["profiles"].clone();
        for (id, edit) in changes.as_object_mut().into_iter().flatten() {
            if !only(edit, &PROFILE) {
                return Err(INVALID);
            }
            if settings["templates"].get(id).is_some() {
                all["profiles"].as_object_mut().ok_or(INVALID)?.remove(id);
                continue;
            }
            if let (Some(source), Some(model)) = (self.set.profiles.get(id), edit["model"].as_str())
            {
                if source.model(Some(model)).is_err() {
                    edit.as_object_mut().ok_or(INVALID)?.remove("model");
                    edit["enabled"] = json!(false);
                }
            }
        }
        overlay(&mut all["profiles"], &changes, &PROFILE)?;
        let mut templates = BTreeMap::new();
        for (id, reference) in settings["templates"].as_object().into_iter().flatten() {
            let source = reference["profile"].as_str().ok_or(INVALID)?;
            templates.insert(id.clone(), source.to_owned());
            if settings["templates"].get(source).is_some()
                || settings["retired"].get(source).is_some()
                || !self
                    .set
                    .profiles
                    .get(source)
                    .is_some_and(|p| reference["engine"] == p.engine)
                || self.set.profiles.contains_key(id)
                || settings["retired"].get(id).is_some()
            {
                if !recovering {
                    return Err(Error(409, "profile_template_conflict"));
                }
                all["profiles"].as_object_mut().ok_or(INVALID)?.remove(id);
                continue;
            }
            let mut profile = all["profiles"][source].clone();
            let enabled = profile["enabled"] == true;
            merge(&mut profile, &settings["profiles"][id]);
            if profile["model"]
                .as_str()
                .is_some_and(|m| self.set.profiles[source].model(Some(m)).is_err())
            {
                profile["model"] = all["profiles"][source]["model"].clone();
                profile["enabled"] = json!(false);
            }
            if !enabled {
                profile["enabled"] = json!(false);
            }
            all["profiles"][id] = profile;
        }
        // Owner patches replace individual fields (including empty maps and null options).
        for (id, patch) in settings["owner_profiles"].as_object().into_iter().flatten() {
            if !only(patch, &PROFILE) {
                return Err(INVALID);
            }
            let mut profile = all["profiles"][id].clone();
            if settings["created"][id] == true {
                if self.set.profiles.contains_key(id) {
                    return Err(Error(409, "profile_exists"));
                }
                profile = json!({});
            }
            if !profile.is_object() {
                continue;
            }
            profile
                .as_object_mut()
                .unwrap()
                .extend(patch.as_object().unwrap().clone());
            let parsed: Profile = serde_json::from_value(profile.clone()).map_err(|_| INVALID)?;
            if parsed.engine == "codex" && parsed.args.iter().any(|a| codex_transport(a)) {
                return Err(INVALID);
            }
            if parsed
                .model
                .iter()
                .chain(&parsed.models)
                .any(|m| m.starts_with('-'))
                || engines::create(&parsed.engine).is_none()
                || !parsed
                    .mcp_servers
                    .iter()
                    .all(|(k, v)| valid_server(k, v, true))
            {
                return Err(INVALID);
            }
            all["profiles"][id] = profile;
        }
        let accounts = &settings["accounts"];
        let managed = accounts::install(
            &mut all["accounts"]["accounts"],
            settings,
            self.account_root
                .as_ref()
                .map(|root| root.join("accounts"))
                .as_deref(),
        )?;
        overlay(
            &mut all["accounts"]["accounts"],
            &accounts["accounts"],
            &["name", "enabled"],
        )?;
        for name in ["concurrency", "approval"] {
            merge(&mut all[name], &settings[name]);
        }
        let replace = |base: &mut Value, name: &str, new: &Value| {
            if !new.is_null() {
                base[name] = new.clone();
            }
        };
        for name in ["engines", "routing", "idle_timeout_minutes"] {
            replace(&mut all, name, &settings[name]);
        }
        for name in SHARED {
            replace(&mut all["accounts"], name, &accounts[name]);
        }
        let mut set: Switches = serde_json::from_value(all).map_err(|_| INVALID)?;
        if recovering
            && set.approval.agent.as_ref().is_some_and(|id| {
                !set.profiles.contains_key(id)
                    && (templates.contains_key(id) || settings["retired"].get(id).is_some())
            })
        {
            set.approval.agent = None;
        }
        set.templates = templates;
        set.accounts.usage = self.set.accounts.usage.scoped(&set.accounts);
        set.accounts.managed = managed;
        for id in set.accounts.managed.keys() {
            let account = set.accounts.accounts.get_mut(id).ok_or(INVALID)?;
            if account.engine == "codex" {
                account.home = Some(layout::home(self.account_root.as_deref(), id)?);
            }
        }
        if let Some(v) = settings.get("cleared") {
            set.accounts.cleared = serde_json::from_value(v.clone()).map_err(|_| INVALID)?;
        }
        set.check()?;
        Ok(set)
    }
    /// The stored switches after a change of the owner. `now` is what holds before it.
    pub fn amend(&self, now: &Switches, settings: &Value, change: &Value) -> Result<Value> {
        let mut next = settings.clone();
        if let Some(action) = change
            .pointer("/accounts/delete")
            .or_else(|| change.pointer("/accounts/verify"))
        {
            let verify = change["accounts"].get("verify").is_some();
            if !only(change, &["accounts"])
                || !only(
                    &change["accounts"],
                    &[if verify { "verify" } else { "delete" }],
                )
                || !only(action, &["engine", "account"])
            {
                return Err(INVALID);
            }
            let id = action["account"].as_str().ok_or(INVALID)?;
            let engine = action["engine"].as_str().ok_or(INVALID)?;
            let a = &now.accounts;
            if !a.managed.contains_key(id)
                || !matches!(engine, "codex" | "agy")
                || a.accounts.get(id).is_none_or(|v| v.engine != engine)
            {
                return Err(Error(409, "account_not_managed"));
            }
            if verify {
                let home = a.accounts[id]
                    .home
                    .as_deref()
                    .ok_or(Error(409, "account_home_unsafe"))?;
                if !accounts::safe(home)? || !accounts::ready(home, engine, Some(id))? {
                    return Err(Error(409, "login_failed"));
                }
                next["managed_accounts"][id]["verified"] = json!(true);
                return Ok(next);
            }
            if a.bindings.values().any(|b| b.values().any(|v| v == id)) {
                return Err(Error(409, "account_bound"));
            }
            if a.pools.values().any(|b| b.iter().any(|v| v == id)) {
                return Err(Error(409, "account_conflict"));
            }
            for path in [
                "/managed_accounts",
                "/accounts/accounts",
                &format!("/accounts/weights/{engine}"),
                &format!("/cleared/{engine}"),
            ] {
                if let Some(m) = next.pointer_mut(path).and_then(Value::as_object_mut) {
                    m.remove(id);
                }
            }
            return Ok(next);
        }
        if let Some(create) = change.get("create_profile") {
            if !only(change, &["create_profile"])
                || !only(create, &[&["id", "template"][..], &PROFILE].concat())
            {
                return Err(INVALID);
            }
            // Room for the '-' and 32 hex digits of a session id. Imported
            // history and wait groups already own their prefixes.
            let id = create["id"]
                .as_str()
                .filter(|id| {
                    key(id)
                        && id.len() <= 95
                        && !id.contains(':')
                        && !id.starts_with("legacy_")
                        && !id.starts_with(GROUP)
                        && !matches!(*id, "__proto__" | "constructor" | "prototype")
                })
                .ok_or(INVALID)?;
            if id.ends_with('.') {
                return Err(INVALID);
            }
            if let Some(retired) = next.get_mut("retired").and_then(Value::as_object_mut) {
                retired.remove(id);
            }
            if now.profiles.contains_key(id)
                || now.templates.contains_key(id)
                || settings["profiles"].get(id).is_some()
            {
                return Err(Error(409, "profile_exists"));
            }
            if create.get("template").is_none_or(Value::is_null) {
                let mut patch = pick(create, &PROFILE);
                if patch["home"].is_null() {
                    patch["home"] = json!(self
                        .account_root
                        .as_ref()
                        .ok_or(INVALID)?
                        .join("engine-homes")
                        .join(id));
                }
                next["owner_profiles"][id] = patch;
                next["created"][id] = json!(true);
                self.overlay(&next)?;
                return Ok(next);
            }
            let source = create["template"].as_str().ok_or(INVALID)?;
            let template = now
                .profiles
                .get(source)
                .filter(|p| {
                    p.enabled
                        && !now.templates.contains_key(source)
                        && engines::create(&p.engine).is_some()
                })
                .ok_or(Error(400, "profile_template_invalid"))?;

            // The original template registry references trusted file profiles only.
            // Snapshot owner-defined sources so the copy survives deletion of the original.
            if settings["owner_profiles"].get(source).is_some() {
                let mut copy = pick(&json!(template), &PROFILE);
                copy.as_object_mut()
                    .unwrap()
                    .extend(pick(create, &PROFILE).as_object().unwrap().clone());
                next["owner_profiles"][id] = copy;
                next["created"][id] = json!(true);
                self.overlay(&next)?;
                return Ok(next);
            }
            next["templates"][id] = json!({"profile":source,"engine":template.engine});
            let mut patch = pick(create, &PROFILE);
            if let Some(model) = patch["model"]
                .as_str()
                .filter(|m| template.model(Some(m)).is_ok())
            {
                next["profiles"][id]["model"] = json!(model);
                patch.as_object_mut().unwrap().remove("model");
            }
            next["owner_profiles"][id] = patch;
            self.overlay(&next)?;
            return Ok(next);
        }
        if let Some(remove) = change.get("remove_profile") {
            let id = remove.as_str().ok_or(INVALID)?;
            if !only(change, &["remove_profile"])
                || (!now.templates.contains_key(id) && settings["created"][id] != true)
            {
                return Err(Error(400, "profile_not_derived"));
            }
            if next["approval"]["agent"] == id && !now.profiles.contains_key(id) {
                next["approval"]["agent"] = Value::Null;
            }
            if now.approval.agent.as_deref() == Some(id) {
                return Err(Error(409, "profile_in_use"));
            }
            for field in ["templates", "profiles", "created", "owner_profiles"] {
                if let Some(map) = next.get_mut(field).and_then(Value::as_object_mut) {
                    map.remove(id);
                }
            }
            next["retired"][id] = json!(true);
            return Ok(next);
        }
        if change.get("routing_critic").is_some()
            || change.pointer("/approval/review/backend").is_some()
        {
            return Err(Error(400, "setting_unsupported"));
        }
        if let Some(action) = change
            .get("accounts")
            .filter(|v| v.get("add").is_some() || v.get("clear_cooldown").is_some())
        {
            if !only(change, &["accounts"]) {
                return Err(INVALID);
            }
            if action.get("add").is_some() {
                layout::add(now, action, &mut next, self.account_root.as_deref())?;
            } else {
                accounts::edit(now, action, &mut next)?;
            }
            return Ok(next);
        }
        let named = |all: &Value, fields: &[&str], known: &dyn Fn(&String) -> bool| {
            all.is_null()
                || all.as_object().is_some_and(|all| {
                    all.iter()
                        .all(|(id, change)| known(id) && (change.is_null() || only(change, fields)))
                })
        };
        let sections = [
            "profiles",
            "concurrency",
            "approval",
            "engines",
            "accounts",
            "routing",
            "idle_timeout_minutes",
        ];
        let accounts = &change["accounts"];
        let parts = [&["accounts"], &SHARED[..]].concat();
        let (profiles, logins) = (&now.profiles, &now.accounts.accounts);
        if !only(change, &sections)
            || !named(&change["profiles"], &PROFILE, &|id| {
                profiles.contains_key(id)
            })
            || !(accounts.is_null() || only(accounts, &parts))
            || !named(&accounts["accounts"], &["name", "enabled"], &|id| {
                logins.contains_key(id)
            })
        {
            return Err(INVALID);
        }
        for (id, edit) in change["profiles"].as_object().into_iter().flatten() {
            if edit.is_null() {
                return Err(INVALID);
            }
            for (field, value) in edit.as_object().ok_or(INVALID)? {
                if let Some(old) = next
                    .get_mut("profiles")
                    .and_then(|m| m.get_mut(id))
                    .and_then(Value::as_object_mut)
                {
                    old.remove(field);
                }
                let inherit = value.is_null()
                    && !matches!(
                        field.as_str(),
                        "model" | "thinking_level" | "max_concurrency" | "loopback_proxy"
                    );
                if (inherit || field == "enabled") && settings["created"][id] != true {
                    if let Some(m) = next
                        .get_mut("owner_profiles")
                        .and_then(|m| m.get_mut(id))
                        .and_then(Value::as_object_mut)
                    {
                        m.remove(field);
                    }
                    if !inherit {
                        next["profiles"][id][field] = value.clone();
                    }
                } else {
                    next["owner_profiles"][id][field] = value.clone();
                }
            }
        }
        merge(&mut next["approval"], &change["approval"]);
        if let Some(change) = change.get("concurrency") {
            merge_overlay(&mut next["concurrency"], change);
        }
        if let Some(minutes) = change.get("idle_timeout_minutes") {
            merge(&mut next, &json!({"idle_timeout_minutes":minutes}));
        }
        if let Some(change) = change.get("engines") {
            next["engines"] = json!(now.engines);
            merge(&mut next["engines"], change);
        }
        for (name, change) in accounts.as_object().into_iter().flatten() {
            if name != "accounts" {
                next["accounts"][name] = json!(now.accounts)[name].clone();
            }
            merge(&mut next["accounts"][name], change);
        }
        if !accounts.is_null() {
            let after = self.overlay(&next)?;
            after.accounts.check_edit(&now.accounts)?;
        }
        if let Some(change) = change.get("routing") {
            next["routing"] = reroute(&now.routing, change)?;
        }
        if change.get("profiles").is_some() {
            self.load_settings(&next)?;
        }
        Ok(next)
    }
}
/// The guides after an edit that is based on the current revision.
fn reroute(now: &Routing, change: &Value) -> Result<Value> {
    if !only(
        change,
        &[
            "revision",
            "active",
            "items",
            "policy",
            "temporary",
            "restore_fallback",
            "restore_id",
        ],
    ) {
        return Err(INVALID);
    }
    if change["revision"] != now.revision {
        return Err(Error(409, "revision_conflict"));
    }
    let mut next = json!(now);
    if change.get("restore_fallback").is_some() || change.get("restore_id").is_some() {
        if !only(change, &["revision", "restore_fallback", "restore_id"])
            || change["restore_fallback"] != true
            || change
                .get("restore_id")
                .is_some_and(|id| !now.items.iter().any(|p| id == &p.id))
        {
            return Err(INVALID);
        }
        // Quota triggers are scoped to the routing revision. Keep account cooldowns.
        next["revision"] = json!(now.revision + 1);
        return Ok(next);
    }
    let mut change = change.clone();
    let switched = change.get("active").is_some_and(|id| *id != next["active"]);
    if switched
        || now
            .temporary
            .as_ref()
            .is_some_and(|t| t.until_ms <= now_ms())
    {
        next["temporary"] = Value::Null;
    }
    if switched {
        next["previous"] = next["active"].take();
    }
    if let Some(wanted) = change.get_mut("temporary").filter(|t| !t.is_null()) {
        if !only(wanted, &["id", "minutes"]) {
            return Err(INVALID);
        }
        let minutes = serde_json::from_value::<Minutes>(wanted["minutes"].take());
        let until = now_ms() + minutes.map_err(|_| INVALID)?.ms();
        *wanted = json!({"id":wanted["id"],"until_ms":until});
    }
    merge(&mut next, &change);
    next["revision"] = json!(now.revision + 1);
    Ok(next)
}
fn only(v: &Value, fields: &[&str]) -> bool {
    v.as_object()
        .is_some_and(|all| all.keys().all(|k| fields.contains(&k.as_str())))
}
/// The named fields that are set.
fn pick(v: &Value, fields: &[&str]) -> Value {
    let all = v.as_object().into_iter().flatten();
    all.filter(|(name, v)| fields.contains(&name.as_str()) && !v.is_null())
        .map(|(name, v)| (name.clone(), v.clone()))
        .collect::<serde_json::Map<_, _>>()
        .into()
}

impl Switches {
    fn check(&self) -> Result<()> {
        if !self.concurrency.valid()
            || !self.approval.valid(&self.profiles)
            || !self.profiles.iter().all(|(id, p)| key(id) && p.valid())
            || !self.engines.keys().all(|id| engines::create(id).is_some())
            || !self.accounts.valid()
        {
            return Err(INVALID);
        }
        self.routing.check()
    }
    /// Why nothing may start with these choices now, however they were made.
    pub fn refuses(
        &self,
        id: &str,
        model: Option<&str>,
        account: Option<&str>,
    ) -> Option<&'static str> {
        let Some(profile) = self.profiles.get(id).filter(|p| p.enabled) else {
            return Some("profile_disabled");
        };
        let engine = self.engines.get(&profile.engine);
        if engine.is_some_and(|e| !e.enabled) {
            return Some("engine_disabled");
        }
        if model.is_some_and(|model| !self.offers(profile, model)) {
            return Some("model_disabled");
        }
        if account.is_some_and(|a| !self.accounts.known(&profile.engine, a)) {
            return Some("account_unavailable");
        }
        self.accounts.home(account).err().map(|e| e.1)
    }
    pub fn offers(&self, profile: &Profile, model: &str) -> bool {
        let engine = self.engines.get(&profile.engine);
        !profile.disabled_models.iter().any(|m| m == model)
            && engine.is_none_or(|e| e.offers(model))
    }
    /// The profile as its adapter reads it, with the login of the session.
    pub fn signed_in(&self, id: &str, account: Option<&str>) -> Option<Value> {
        let profile = self.profiles.get(id)?;
        let mut v = json!(profile);
        if let Some(home) = self.accounts.home(account).ok()? {
            let login = self.accounts.accounts.get(account?)?;
            if login.engine != profile.engine {
                return None;
            }
            accounts::isolate(&mut v, &profile.engine)?;
            if self.accounts.managed.contains_key(account?) {
                v["home"] = json!(home);
            }
            engines::sign_in(&profile.engine, &mut v, home).then_some(())?;
        }
        Some(v)
    }
    /// Check overrides in isolation so they cannot redirect a selected account
    /// or replace the credentials and home established by signed_in.
    pub(crate) fn launch_profile(
        &self,
        id: &str,
        account: Option<&str>,
        spawn: &Value,
    ) -> Option<Value> {
        let mut profile = self.signed_in(id, account)?;
        let env = spawn["env"].as_object();
        let args = spawn["extra_args"].as_array();
        if self.accounts.home(account).ok()?.is_some() && (env.is_some() || args.is_some()) {
            let mut overrides = json!({
                "args": args.cloned().unwrap_or_default(),
                "env": env.cloned().unwrap_or_default()
            });
            accounts::isolate(&mut overrides, profile["engine"].as_str()?)?;
            if env.is_some_and(|vars| overrides["env"].as_object() != Some(vars)) {
                return None;
            }
        }
        if let Some(env) = env {
            profile["env"].as_object_mut()?.extend(env.clone());
        }
        if let Some(args) = args {
            if profile["engine"] == "codex"
                && args.iter().filter_map(Value::as_str).any(codex_transport)
            {
                return None;
            }
            profile["args"].as_array_mut()?.extend(args.clone());
        }
        Some(profile)
    }
    /// Directories that hold logins. No engine is let into those of another.
    pub fn logins(&self) -> impl Iterator<Item = &PathBuf> {
        let accounts = self.accounts.accounts.values();
        accounts.filter_map(|a| a.home.as_ref())
    }
    /// Everything the owner can set and what it amounts to, without a path,
    /// argument, environment value or address.
    pub fn view(&self, quotas: &[Quota]) -> Value {
        let mut v = json!(self);
        for (id, template) in &self.templates {
            if !self.profiles.contains_key(id) {
                v["profiles"][id] = json!({"template":template,"enabled":false,"error":"profile_template_conflict"});
            }
        }
        let fields = [
            "engine",
            "models",
            "bypass_approvals",
            "enabled",
            "model",
            "thinking_level",
            "disabled_models",
            "max_concurrency",
            "name",
            "description",
            "when_to_use",
        ];
        for (id, profile) in v["profiles"].as_object_mut().into_iter().flatten() {
            if !self.profiles.contains_key(id) {
                continue;
            }
            *profile = pick(profile, &fields);
            if let Some(source) = self.templates.get(id) {
                profile["template"] = json!(source);
            }
        }
        if let Some(review) = v["approval"]["review"].as_object_mut() {
            review.remove("backend");
        }
        for (id, account) in &self.accounts.accounts {
            let state = self.accounts.state(id);
            v["accounts"]["accounts"][id] = json!({"engine":account.engine,"name":account.name,
                "enabled":account.enabled,"state":state});
            if self.accounts.managed.contains_key(id) {
                v["accounts"]["accounts"][id]["managed"] = json!(true);
                v["accounts"]["accounts"][id]["status"] = json!(state);
            }
        }
        v["accounts"]["usage"] = self.accounts.usage.view(&self.accounts);
        let resting = quotas.iter().filter_map(|q| {
            let engine = engines::sign_in(&q.engine, &mut json!({}), "".as_ref());
            let until = self.accounts.until(q);
            (engine && until > now_ms()).then(
                || json!({"engine":q.engine,"account":q.account,"model":q.model,"until_ms":until}),
            )
        });
        v["accounts"]["resting"] = resting.collect();
        v["routing"]["failovers"] = self.routing.failovers(quotas);
        v
    }
}
/// Object members merge, null removes a member, anything else replaces.
pub fn merge(base: &mut Value, change: &Value) {
    match change {
        Value::Null => {}
        Value::Object(fields) => {
            if !base.is_object() {
                *base = json!({});
            }
            for (name, value) in fields {
                if value.is_null() {
                    base.as_object_mut().unwrap().remove(name);
                } else {
                    merge(&mut base[name], value);
                }
            }
        }
        other => *base = other.clone(),
    }
}

/// Like `merge`, but preserves `null` leaf tombstones in stored overlays so clearing
/// an option (e.g. `concurrency.default = null`) still overrides a value set in the base file.
fn merge_overlay(base: &mut Value, change: &Value) {
    match change {
        Value::Null => {}
        Value::Object(fields) => {
            if !base.is_object() {
                *base = json!({});
            }
            for (name, value) in fields {
                if value.is_null() {
                    base.as_object_mut()
                        .unwrap()
                        .insert(name.clone(), Value::Null);
                } else {
                    merge_overlay(&mut base[name], value);
                }
            }
        }
        other => *base = other.clone(),
    }
}

impl Concurrency {
    fn valid(&self) -> bool {
        let limits = self
            .engines
            .values()
            .chain(self.model_groups.values().flat_map(BTreeMap::values));
        limits
            .chain(self.default.as_ref())
            .all(|n| (1..=1024).contains(n))
            && self.max_queue <= 10_000
    }
    pub fn engine(&self, engine: &str) -> Option<usize> {
        self.engines.get(engine).copied().or(self.default)
    }
}

/// Only trusted file profiles may select a Codex daemon and its credentials.
pub(crate) fn codex_transport(arg: &str) -> bool {
    let flag = arg.split_once('=').map_or(arg, |(f, _)| f);
    matches!(flag, "--remote" | "--remote-auth-token-env")
}

pub(crate) fn reserved_arg(engine: &str, arg: &str) -> bool {
    let lower = arg.to_ascii_lowercase();
    let name = lower.split('=').next().unwrap_or_default();
    let flags = engines::features(engine).reserved;
    // Kimi accepts short options. Keep attached values and clusters from
    // hiding the adapter's session selector behind a single dash.
    if engine == "kimi" && name.starts_with('-') && !name.starts_with("--") {
        let short = arg.split('=').next().unwrap_or_default();
        if short.contains(['S', 'V'])
            || flags
                .iter()
                .any(|f| f.len() == 2 && (short.starts_with(f) || short.eq_ignore_ascii_case(f)))
        {
            return true;
        }
    }
    (matches!(engine, "agy" | "kimi")
        && name.starts_with('-')
        && name.trim_start_matches('-').replace('_', "-") == "add-dir")
        || RESERVED.iter().any(|word| lower.contains(word))
        || flags.contains(&name)
}

impl Profile {
    pub(crate) fn valid_level(&self, value: Option<&str>) -> bool {
        value.is_none_or(|name| match self.engine.as_str() {
            "agy" => matches!(name, "low" | "medium" | "high" | "xhigh"),
            _ => level(name),
        })
    }

    fn valid(&self) -> bool {
        let plain = |s: &String| !s.is_empty() && !s.chars().any(char::is_control);
        key(&self.engine)
            && [&self.executable, &self.cwd, &self.home]
                .into_iter()
                .chain(&self.roots)
                .chain(&self.path)
                .all(|p| p.is_absolute() && !p.to_string_lossy().contains(char::is_control) && !p.to_string_lossy().contains([';', '"']))
            && self.model.iter().chain(&self.models).all(plain)
            && self.args.iter().all(|arg| plain(arg) && !reserved_arg(&self.engine, arg))
            && self
                .env
                .iter()
                .all(|(k, v)| engines::settable(k) && !v.chars().any(char::is_control))
            && self.max_concurrency != Some(0)
            && self.valid_level(self.thinking_level.as_deref())
            && [&self.name, &self.description, &self.when_to_use]
                .iter()
                .all(|text| text.len() <= 4096)
            // The other engines read their servers from `home`.
            && (self.mcp_servers.is_empty() || matches!(&*self.engine, "claude" | "doubao" | "codex" | "script"))
            && self.mcp_servers.iter().all(|(id, v)| key(id) && v.is_object())
            && self.loopback_proxy.as_deref().is_none_or(|url| {
                url.strip_prefix("http://127.0.0.1:")
                    .and_then(|port| port.parse::<u16>().ok())
                    .is_some_and(|p| p != 0 && url == format!("http://127.0.0.1:{p}"))
            })
    }
    /// Why this profile cannot start now.
    pub fn missing(&self) -> Option<&'static str> {
        if engines::create(&self.engine).is_none() {
            Some("engine_unavailable")
        } else if !self.executable.is_file() {
            Some("executable_missing")
        } else if !self.cwd.is_dir() {
            Some("cwd_missing")
        } else if !self.home.is_dir() {
            Some("home_missing")
        } else {
            None
        }
    }
    pub fn model(&self, wanted: Option<&str>) -> Result<Option<String>> {
        let wanted = if self.engine == "agy" {
            wanted.map(|m| {
                crate::routing::agy_effort(m)
                    .filter(|(base, _)| {
                        self.model
                            .iter()
                            .chain(&self.models)
                            .any(|known| known == base)
                    })
                    .map_or(m, |(base, _)| base)
            })
        } else {
            wanted
        };
        match wanted {
            None => Ok(self.model.clone()),
            Some(m)
                if self
                    .model
                    .iter()
                    .chain(&self.models)
                    .any(|known| known == m) =>
            {
                Ok(Some(m.into()))
            }
            _ => Err(Error(400, "model_not_allowed")),
        }
    }
    /// The directory is resolved first, so neither `..` nor a link leaves the roots.
    pub fn directory(&self, wanted: Option<&str>) -> Result<PathBuf> {
        let wanted = wanted.map(Path::new).unwrap_or(&self.cwd);
        fn plain(dir: &Path) -> bool {
            #[cfg(windows)]
            use std::os::windows::fs::MetadataExt;
            #[cfg(windows)]
            for part in dir.ancestors().collect::<Vec<_>>().into_iter().rev() {
                let valid = part
                    .symlink_metadata()
                    .is_ok_and(|m| m.is_dir() && m.file_attributes() & 0x400 == 0);
                if !valid {
                    return false;
                }
            }
            true
        }
        let refused = Error(400, "cwd_not_allowed");
        if !wanted.is_absolute()
            || wanted.components().any(|c| c == Component::ParentDir)
            || !plain(wanted)
        {
            return Err(refused);
        }
        let real = wanted.canonicalize().map_err(|_| refused)?;
        let inside = |root: &PathBuf| {
            plain(root) && root.canonicalize().is_ok_and(|root| real.starts_with(root))
        };
        if !real.is_dir() || ![&self.cwd].into_iter().chain(&self.roots).any(inside) {
            return Err(refused);
        }
        Ok(wanted.into())
    }
}

pub fn level(name: &str) -> bool {
    (1..=16).contains(&name.len()) && name.bytes().all(|b| b.is_ascii_lowercase())
}
/// Models of one provider share its rate limit.
pub fn group(model: Option<&str>) -> Option<&str> {
    model.map(|m| m.split_once('/').map_or(m, |(provider, _)| provider))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn config(profile: Value) -> Value {
        json!({"v":1,"actor":"desktop","token":"0123456789abcdef","profiles":{"shell":profile}})
    }
    fn parse(v: &Value) -> Result<Config> {
        Config::parse(v.to_string().as_bytes())
    }

    #[test]
    fn imported_settings_change_only_what_the_file_already_has() {
        let dir = env!("CARGO_MANIFEST_DIR");
        let shell = json!({"engine":"omp","executable":format!("{dir}/Cargo.toml"),"cwd":dir,"home":dir,"model":"a/x"});
        let mut c = parse(&config(shell)).unwrap();
        c.adopt(&json!({"v":1,"profiles":{
                "shell":{"engine":"omp","enabled":false,"bypass_approvals":true,"model":"b/y","executable":"C:/gone.exe"},
                "unknown":{"engine":"omp","enabled":true}},
            "concurrency":{"default":2,"max_queue":7,"queue_timeout_sec":0,"engines":{"omp":3},"model_groups":{}},
            "approval":{"review":{"enabled":true,"backend":{"url":"x"}}},"routing":{}}))
            .unwrap();
        let p = &c.set.profiles["shell"];
        assert_eq!(
            (c.set.profiles.len(), p.enabled, p.bypass_approvals),
            (1, false, true)
        );
        assert_eq!(p.model.as_deref(), Some("b/y"));
        assert!(p.executable.is_file() && p.cwd == Path::new(dir));
        assert_eq!(
            (c.set.concurrency.default, c.set.concurrency.engines["omp"]),
            (Some(2), 3)
        );
        assert_eq!(c.set.approval.review["enabled"], true);
        // Another engine under the same name is another profile.
        c.adopt(&json!({"profiles":{"shell":{"engine":"kimi","enabled":true}}}))
            .unwrap();
        assert!(!c.set.profiles["shell"].enabled);
        let bad = c.adopt(&json!({"concurrency":{"default":0}}));
        assert_eq!(bad, Err(Error(400, "imported_concurrency_invalid")));
    }
    /// What `hub import` makes of the settings of an old Hub.
    #[test]
    fn a_whole_import_applies_and_names_what_does_not() {
        let dir = env!("CARGO_MANIFEST_DIR");
        let codex =
            json!({"engine":"codex","executable":format!("{dir}/Cargo.toml"),"cwd":dir,"home":dir});
        let mut c = parse(&config(codex)).unwrap();
        let guide =
            |id: &str| json!({"id":id,"name":id,"description":"","version":1,"instructions":id});
        c.adopt(&json!({"v":1,
            "accounts":{"version":1,"accounts":{
                    "a":{"enabled":true,"engine":"codex","name":"主号","verified":true},
                    "b":{"enabled":false,"engine":"agy","name":"","verified":false}},
                "bindings":{"agy":{},"codex":{"gpt-x":"a"}},"policies":{"codex":{"gpt-y":"weighted_random"}},
                "pools":{"agy":[],"codex":["default","a"]},"weights":{"codex":{"a":2}}},
            "approval":{"review":{"enabled":true,"gate_mode":"layered","backend":{"model":"r"}}},
            "concurrency":{"engines":{"codex":64,"kimi":2},"max_queue":50,"model_groups":{"codex":{"openai":3}},"queue_timeout_sec":0},
            "deleted_profiles":["agy"],"engine_policies":{"codex":{"enabled":true,"disabled_models":["m1"]}},
            "idle_timeout_minutes":30,"profile_info":{"shell":{"thinking_level":"high","when_to_use":"难题"}},
            "usage":{"v":1,"totals":[],"rate_limits":[],"cooldowns":[
                {"engine":"codex","account":"default","model":null,"until_ms":now_ms() + 60_000,"at_ms":1},
                {"engine":"agy","account":"b","model":null,"until_ms":now_ms() + 60_000,"at_ms":1},
                {"engine":"agy","account":"default","model":"g-high","until_ms":now_ms() + 60_000,"at_ms":1}]},
            "profiles":{"shell":{"engine":"codex","enabled":true,"model":"gpt-x"}},
            "routing":{"version":1,"revision":3,"active":"p1","previous":"p0","items":[guide("p0"),guide("p1")],
                "policy":{"fallback_minutes":5,"fallbacks":{"p1":"p0"},"projects":{"/srv/x":"p0","w:\\synthetic":"p0"}}},
            "routing_critic":{}}))
        .unwrap();
        assert_eq!(
            c.unused,
            ["routing.policy.projects", "approval.review.backend"]
        );
        let set = &c.set;
        assert_eq!(
            set.routing.effective(Some("W:/synthetic/a"), &[])["id"],
            "p0"
        );
        assert_eq!(
            (set.idle_timeout_minutes, set.concurrency.max_queue),
            (30, 50)
        );
        assert_eq!(
            set.profiles["shell"].thinking_level.as_deref(),
            Some("high")
        );
        // Who had run out in the old Hub goes on resting, for one model or for all.
        let rests = |engine: &str, model: &str, id: &str| {
            set.accounts.rests(engine, Some(model), id, &c.resting) > now_ms()
        };
        assert!(rests("codex", "gpt-y", "default") && rests("agy", "g", "b"));
        assert!(rests("agy", "g-low", "default") && !rests("agy", "x", "default"));
        let none = set
            .accounts
            .choose("codex", Some("gpt-y"), None, &c.resting, |_| 0);
        assert_eq!(none, Err(Error(503, "accounts_exhausted")));
        // Its login has no home in the file yet, so nothing may start with it.
        assert_eq!(
            set.refuses("shell", None, Some("a")),
            Some("account_unavailable")
        );
    }
    #[test]
    fn an_imported_login_never_switches_one_of_another_engine() {
        let dir = env!("CARGO_MANIFEST_DIR");
        let adopt = |accounts: Value| {
            let mut file =
                config(json!({"engine":"omp","executable":"C:/none.exe","cwd":dir,"home":dir}));
            file["accounts"] =
                json!({"accounts":{"a":{"engine":"agy","name":"mine","enabled":false,"home":dir}}});
            let mut c = parse(&file).unwrap();
            c.adopt(&json!({"v":1,"accounts":accounts}))
                .map(|()| json!(c.set.accounts.accounts["a"]))
        };
        let old = json!({"a":{"engine":"codex","name":"theirs","enabled":true}});
        let kept = adopt(json!({"accounts":old})).unwrap();
        assert_eq!(
            (&kept["name"], &kept["enabled"]),
            (&json!("mine"), &json!(false))
        );
        // Work of that engine cannot go to it either.
        assert_eq!(
            adopt(json!({"accounts":old,"pools":{"codex":["a"]}})),
            Err(Error(400, "imported_accounts_invalid"))
        );
        let same = json!({"a":{"engine":"agy","name":"new","enabled":true}});
        assert_eq!(adopt(json!({"accounts":same})).unwrap()["name"], "new");
    }
    #[test]
    fn identity_boundary_profile_args_and_effort() {
        let dir = env!("CARGO_MANIFEST_DIR");
        let mut p =
            json!({"engine":"kimi","executable":format!("{dir}/Cargo.toml"),"cwd":dir,"home":dir});
        for arg in [
            "-S",
            "-s",
            "-v",
            "-Sother",
            "-S=other",
            "-V",
            "-ySother",
            "-xSother",
            "-Vh",
            "--SeSsIoN=other",
            "--AuTo",
        ] {
            p["args"] = json!([arg]);
            assert_eq!(parse(&config(p.clone())).err(), Some(INVALID), "{arg}");
        }
        p["args"] = json!(["--thinking=high", "--foo=S", "-x", "-x=Value"]);
        p["thinking_level"] = json!("max");
        assert!(parse(&config(p.clone())).is_ok());
        p["engine"] = json!("agy");
        p["args"] = json!([]);
        assert_eq!(parse(&config(p)).err(), Some(INVALID));
    }

    #[test]
    fn a_profile_cannot_take_over_approvals_or_the_environment() {
        let dir = env!("CARGO_MANIFEST_DIR");
        let good = json!({"engine":"omp","executable":"C:/none.exe","cwd":format!("{dir}/src"),
            "home":dir,"model":"a/x","models":["b/y"],"args":["--thinking=high"],"env":{"LANG":"C"}});
        let parsed = parse(&config(good.clone())).unwrap();
        let p = &parsed.set.profiles["shell"];
        assert_eq!(p.missing(), Some("executable_missing"));
        assert_eq!(p.model(None).unwrap().as_deref(), Some("a/x"));
        assert_eq!(p.model(Some("b/y")).unwrap().as_deref(), Some("b/y"));
        assert_eq!(p.model(Some("c/z")), Err(Error(400, "model_not_allowed")));
        assert_eq!(group(Some("b/y")), Some("b"));
        assert_eq!(p.directory(None).unwrap(), p.cwd);
        assert!(p.directory(Some(&format!("{dir}/src/runtime"))).is_ok());
        for outside in [
            dir,
            "src",
            &format!("{dir}/src/../src"),
            &format!("{dir}/none"),
        ] {
            assert_eq!(
                p.directory(Some(outside)),
                Err(Error(400, "cwd_not_allowed"))
            );
        }
        for (field, bad) in [
            ("args", json!(["--auto-approve"])),
            ("args", json!(["--approval-mode=yolo"])),
            ("args", json!(["--session-dir=C:/other"])),
            ("args", json!(["--config=C:/other.yml"])),
            ("args", json!(["--extension", "x.ts"])),
            ("env", json!({"HUB_TOKEN":"x"})),
            ("env", json!({"Path":"C:/other"})),
            ("env", json!({"A=B":"x"})),
            ("cwd", json!("relative")),
            ("path", json!(["C:/a;C:/b"])),
            ("loopback_proxy", json!("http://10.0.0.1:80")),
            ("max_concurrency", json!(0)),
            (
                "mcp_servers",
                json!({"web":{"url":"http://127.0.0.1:1/mcp"}}),
            ),
            ("unknown", json!(1)),
        ] {
            let mut p = good.clone();
            p[field] = bad;
            assert_eq!(parse(&config(p)).err(), Some(INVALID), "{field}");
        }
    }

    #[test]
    fn a_retired_template_model_is_quarantined_until_repaired() {
        let dir = env!("CARGO_MANIFEST_DIR");
        let c = parse(&config(json!({"engine":"omp","executable":"C:/none.exe","cwd":dir,"home":dir,"model":"allowed"}))).unwrap();
        let saved = json!({"templates":{"copy":{"profile":"shell","engine":"omp"}},"profiles":{"copy":{"enabled":true,"model":"retired"}}});
        let mut changed = saved.clone();
        changed["templates"]["copy"]["engine"] = json!("agy");
        let quarantined = c.load_settings(&changed).unwrap();
        assert!(!quarantined.profiles.contains_key("copy"));
        assert!(quarantined.templates.contains_key("copy"));
        let mut collision = changed.clone();
        collision["templates"]["shell"] = json!({"profile":"copy","engine":"omp"});
        collision["profiles"]["shell"] = json!({"enabled":true});
        assert!(c.load_settings(&collision).unwrap().profiles.is_empty());
        let now = c.overlay(&saved).unwrap();
        assert_eq!(now.refuses("copy", None, None), Some("profile_disabled"));
        assert!(now.profiles["shell"].enabled);
        let repaired = c
            .amend(
                &now,
                &saved,
                &json!({"profiles":{"copy":{"model":"allowed"}}}),
            )
            .unwrap();
        let repaired = c.overlay(&repaired).unwrap();
        assert!(repaired.profiles["copy"].enabled);
        let gone = c
            .amend(&now, &saved, &json!({"remove_profile":"copy"}))
            .unwrap();
        assert!(!c.overlay(&gone).unwrap().profiles.contains_key("copy"));
    }
    #[test]
    fn owner_switches_are_checked_and_never_add_a_program() {
        let dir = env!("CARGO_MANIFEST_DIR");
        let c = parse(&config(
            json!({"engine":"pwsh","executable":"C:/none.exe","cwd":dir,"home":dir}),
        ))
        .unwrap();
        let set = c
            .overlay(
                &json!({"profiles":{"shell":{"enabled":false},"gone":{"enabled":true}},
                "concurrency":{"engines":{"omp":2}}}),
            )
            .unwrap();
        let limits = &set.concurrency;
        assert!(!set.profiles["shell"].enabled && set.profiles.len() == 1);
        assert_eq!(
            (limits.default, limits.engine("omp"), limits.engine("codex")),
            (None, Some(2), None)
        );
        // Clearing default or an engine cap to null overrides values in the base file.
        let mut with_base = config(
            json!({"engine":"pwsh","executable":"C:/none.exe","cwd":dir,"home":dir}),
        );
        with_base["concurrency"] =
            json!({"default": 128, "engines": {"codex": 25, "doubao": 15}});
        let cb = parse(&with_base).unwrap();
        assert_eq!(
            (
                cb.set.concurrency.default,
                cb.set.concurrency.engine("agy"),
                cb.set.concurrency.engine("codex")
            ),
            (Some(128), Some(128), Some(25))
        );
        let cleared = cb
            .amend(&cb.set, &json!({}), &json!({"concurrency":{"default":null}}))
            .unwrap();
        let after = cb.overlay(&cleared).unwrap();
        assert_eq!(
            (
                after.concurrency.default,
                after.concurrency.engine("agy"),
                after.concurrency.engine("codex"),
                after.concurrency.engine("doubao")
            ),
            (None, None, Some(25), Some(15))
        );
        let cleared_codex = cb
            .amend(
                &after,
                &cleared,
                &json!({"concurrency":{"engines":{"codex":null}}}),
            )
            .unwrap();
        let after_codex = cb.overlay(&cleared_codex).unwrap();
        assert_eq!(
            (
                after_codex.concurrency.engine("codex"),
                after_codex.concurrency.engine("doubao")
            ),
            (None, Some(15))
        );
        for bad in [
            json!({"profiles":{"shell":{"executable":"relative.exe"}}}),
            json!({"profiles":{"other":{"enabled":true}}}),
            json!({"accounts":{"accounts":{"x":{"name":"x"}}}}),
            json!({"accounts":{"pools":{"codex":["x"]}}}),
            json!({"engines":{"other":{"enabled":false}}}),
            json!({"routing":{"active":"x"}}),
            json!({"token":"0123456789abcdef"}),
            json!({"concurrency":{"default":0}}),
            json!({"concurrency":{"other":1}}),
            json!({"approval":{"review":{"review_timeout_sec":0}}}),
            json!({"approval":{"review":[]}}),
            json!({"approval":{"agent":"nobody"}}),
        ] {
            let next = c.amend(&c.set, &json!({}), &bad);
            assert!(next.and_then(|next| c.overlay(&next)).is_err(), "{bad}");
        }
        let mut base = json!({"a":{"b":1,"c":2}});
        merge(&mut base, &json!({"a":{"b":null,"d":3}}));
        assert_eq!(base, json!({"a":{"c":2,"d":3}}));
    }

    #[test]
    fn imported_routes_models_and_logins_hold_until_the_owner_changes_them() {
        let dir = env!("CARGO_MANIFEST_DIR");
        let (id, lost) = ("a".repeat(20), "b".repeat(20));
        let mut file = config(
            json!({"engine":"codex","executable":format!("{dir}/Cargo.toml"),
            "cwd":dir,"home":dir,"model":"m"}),
        );
        file["accounts"] =
            json!({"accounts":{id.clone():{"engine":"codex","home":format!("{dir}/src")}}});
        let mut c = parse(&file).unwrap();
        c.adopt(&json!({"v":1,
            "profiles":{"shell":{"engine":"codex","enabled":true}},
            "profile_info":{"shell":{"name":"Shell","description":null,"thinking_level":"high","disabled_models":["old"]}},
            "engine_policies":{"codex":{"enabled":true,"disabled_models":["bad"],"model_notes":{"m":"good"}}},
            "routing":{"version":2,"revision":3,"active":"p1","previous":null,
                "items":[{"id":"p1","name":"One","description":"","version":1,"instructions":"use m","updated_at":1}],
                "policy":{"projects":{"w:\\x":"p1"},"fallbacks":{},"fallback_minutes":60}},
            "accounts":{"version":4,"accounts":{
                    id.clone():{"engine":"codex","name":"Main","enabled":true,"verified":true},
                    lost.clone():{"engine":"codex","name":"Other","enabled":true,"verified":true}},
                "bindings":{"codex":{"m":id}},"pools":{"codex":[id,lost,"default"]},"policies":{"codex":{}},"weights":{}},
            "idle_timeout_minutes":30,"routing_critic":{"enabled":true},
            "approval":{"review":{"enabled":true,"backend":{"url":"http://x"}}}}))
            .unwrap();
        assert_eq!(c.unused, ["approval.review.backend", "routing_critic"]);
        let set = &c.set;
        assert_eq!(set.idle_timeout_minutes, 30);
        assert_eq!(set.refuses("shell", Some("m"), Some(&id)), None);
        assert_eq!(
            set.refuses("shell", Some("m"), Some(&lost)),
            Some("account_unavailable")
        );
        for off in ["bad", "old"] {
            assert_eq!(
                set.refuses("shell", Some(off), None),
                Some("model_disabled")
            );
        }
        let launch = set.signed_in("shell", Some(&id)).unwrap();
        assert_eq!(
            (&launch["env"]["CODEX_HOME"], &launch["home"]),
            (&json!(format!("{dir}/src")), &json!(dir))
        );
        assert!(set.signed_in("shell", Some(&lost)).is_none());
        let seen = set.view(&[]);
        assert_eq!(
            seen["accounts"]["accounts"][&id],
            json!({"engine":"codex","name":"Main","enabled":true,"state":"ready"})
        );
        assert_eq!(
            seen["accounts"]["accounts"][&lost]["state"],
            "home_undeclared"
        );
        assert_eq!(seen["profiles"]["shell"]["thinking_level"], "high");
        for hidden in ["Cargo.toml", "backend", "\"home\"", "\"env\""] {
            assert!(!seen.to_string().contains(hidden), "{hidden}");
        }
        let edit = |set: &Switches, change: Value| c.amend(set, &json!({}), &change);
        let stale = edit(set, json!({"routing":{"revision":2,"active":"p1"}}));
        assert_eq!(stale.err(), Some(Error(409, "revision_conflict")));
        let next = edit(
            set,
            json!({
            "accounts":{"accounts":{id.clone():{"enabled":false}},"bindings":{"codex":{"m":null}}},
            "engines":{"codex":{"enabled":false,"model_notes":{"m":null}}},
            "routing":{"revision":3,"active":"p2","items":[
                {"id":"p1","name":"One","instructions":"x"},{"id":"p2","name":"Two","instructions":"y"}]}}),
        );
        let set = c.overlay(&next.unwrap()).unwrap();
        let routing = &set.routing;
        assert_eq!(
            (routing.revision, routing.previous.as_deref()),
            (4, Some("p1"))
        );
        assert_eq!(
            set.refuses("shell", Some("m"), Some(&id)),
            Some("engine_disabled")
        );
        assert!(set.accounts.bindings["codex"].is_empty() && !set.accounts.accounts[&id].enabled);
        assert!(set.engines["codex"].model_notes.is_empty());
        // A guide that a project still names cannot go.
        let gone = edit(
            &set,
            json!({"routing":{"revision":4,"items":[{"id":"p2","name":"Two","instructions":"y"}]}}),
        );
        assert_eq!(
            c.overlay(&gone.unwrap()).err(),
            Some(Error(409, "preset_in_use"))
        );
    }
}
