//! What a start may use: the guide that its caller reads, the models that are
//! on, and the login that pays. What the engines reported lies in the database
//! as `Quota` rows. Everything here is worked out from those and the settings.
use crate::{
    config::{
        accounts::{self, Usage},
        group, layout,
    },
    contract::*,
    engines,
};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::{
    collections::{BTreeMap, BTreeSet},
    path::PathBuf,
};

/// The login of the profile itself, as a member of a pool.
pub const DEFAULT: &str = "default";
const MINUTE: i64 = 60_000;
type PerEngine<T> = BTreeMap<String, BTreeMap<String, T>>;

/// An engine that said a login has run out.
#[derive(Clone, Default, Deserialize)]
#[serde(default)]
pub struct Quota {
    pub at_ms: i64,
    pub engine: String,
    pub model: Option<String>,
    pub account: String,
    /// The guide that led there, unless it was already the spare one.
    pub preset: Option<String>,
    pub revision: i64,
    /// When the old Hub expected it back. Ours counts the cooldown instead.
    pub until_ms: Option<i64>,
}
/// Whether an engine failed because its login has run out. A refused login and
/// a passing rate limit are something else.
pub fn exhausted(error: &str, detail: &str) -> bool {
    const LOGIN: [&str; 8] = [
        "authentication",
        "unauthorized",
        "forbidden",
        "invalid api key",
        "invalid x-api-key",
        "not logged in",
        "not signed in",
        "/login",
    ];
    const QUOTA: [&str; 10] = [
        "quota",
        "usage limit",
        "usage_limit",
        "usagelimit",
        "billing",
        "credit balance",
        "out of credits",
        "payment required",
        "额度",
        "余额",
    ];
    let said = format!("{error} {detail}").to_lowercase();
    let code = |code: &str| said.split(|c: char| !c.is_ascii_digit()).any(|n| n == code);
    let any = |words: &[&str]| words.iter().any(|word| said.contains(word));
    !code("401") && !code("403") && !any(&LOGIN) && (code("402") || any(&QUOTA))
}

// ---- models ----

#[derive(Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields, default)]
pub struct Engine {
    pub enabled: bool,
    pub disabled_models: Vec<String>,
    /// These stay on although their group is off.
    pub enabled_models: Vec<String>,
    pub disabled_model_groups: Vec<String>,
    pub model_notes: BTreeMap<String, String>,
}
impl Default for Engine {
    fn default() -> Self {
        Self {
            enabled: true,
            disabled_models: vec![],
            enabled_models: vec![],
            disabled_model_groups: vec![],
            model_notes: BTreeMap::new(),
        }
    }
}
impl Engine {
    pub fn offers(&self, model: &str) -> bool {
        let named = |list: &[String]| list.iter().any(|m| m == model);
        let whole = group(Some(model));
        let off = self
            .disabled_model_groups
            .iter()
            .any(|g| Some(&**g) == whole);
        !named(&self.disabled_models) && (!off || named(&self.enabled_models))
    }
}

// ---- logins ----

#[derive(Clone, Default, Deserialize, Serialize)]
#[serde(deny_unknown_fields, default)]
pub struct Accounts {
    pub accounts: BTreeMap<String, Account>,
    /// Engine and model, then the one login for it.
    pub bindings: PerEngine<String>,
    pub pools: BTreeMap<String, Vec<String>>,
    /// Engine and model, then how its pool is shared out.
    pub policies: PerEngine<Share>,
    pub weights: PerEngine<u32>,
    pub cooldown_minutes: Minutes,
    /// Private metadata belongs to the owner overlay, not the profile file.
    #[serde(skip)]
    pub managed: BTreeMap<String, bool>,
    #[serde(skip)]
    pub cleared: PerEngine<BTreeMap<String, i64>>,
    #[serde(skip)]
    pub usage: Usage,
}
#[derive(Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Account {
    pub engine: String,
    #[serde(default)]
    pub name: String,
    #[serde(default = "yes")]
    pub enabled: bool,
    /// Only the configuration file can say where a login lies.
    #[serde(default)]
    pub home: Option<PathBuf>,
}
fn yes() -> bool {
    true
}
#[derive(Clone, Copy, PartialEq, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum Share {
    RoundRobin,
    WeightedRandom,
    /// Rotate when even one candidate lacks a fresh, comparable reading.
    UsageBalanced,
}
/// Up to a week.
#[derive(Clone, Copy, Deserialize, Serialize)]
#[serde(try_from = "u32")]
pub struct Minutes(u32);
impl Default for Minutes {
    fn default() -> Self {
        Self(15)
    }
}
impl TryFrom<u32> for Minutes {
    type Error = &'static str;
    fn try_from(n: u32) -> std::result::Result<Self, &'static str> {
        let known = (1..=10080).contains(&n);
        known.then_some(Self(n)).ok_or("from 1 to 10080 minutes")
    }
}
impl Minutes {
    pub fn ms(self) -> i64 {
        i64::from(self.0) * MINUTE
    }
}

impl Accounts {
    pub fn known(&self, engine: &str, id: &str) -> bool {
        id == DEFAULT || self.accounts.get(id).is_some_and(|a| a.engine == engine)
    }
    pub fn valid(&self) -> bool {
        let supported = |engine: &str| engines::sign_in(engine, &mut json!({}), "".as_ref());
        let homes = self
            .accounts
            .values()
            .filter_map(|a| a.home.as_ref())
            .collect::<Vec<_>>();
        self.accounts
            .iter()
            .all(|(id, a)| key(id) && id != DEFAULT && supported(&a.engine))
            && homes.iter().all(|home| home.is_absolute())
            && homes
                .iter()
                .map(|home| home.to_string_lossy().replace('/', "\\").to_lowercase())
                .collect::<BTreeSet<_>>()
                .len()
                == homes.len()
            && self.bindings.iter().all(|(engine, all)| {
                supported(engine)
                    && all
                        .iter()
                        .all(|(model, id)| accounts::model(model) && self.known(engine, id))
            })
            && self.policies.iter().all(|(engine, all)| {
                supported(engine)
                    && all.keys().all(|model| {
                        accounts::model(model)
                            && self.bound(engine, Some(model)).is_none()
                            && self.pools.get(engine).is_some_and(|p| !p.is_empty())
                    })
            })
            && self.pools.iter().all(|(engine, pool)| {
                supported(engine)
                    && pool.len() <= 64
                    && pool.iter().collect::<BTreeSet<_>>().len() == pool.len()
                    && pool.iter().all(|id| self.known(engine, id))
            })
            && self.weights.iter().all(|(engine, all)| {
                supported(engine)
                    && all.iter().all(|(id, n)| {
                        *n <= 100 && self.pools.get(engine).is_some_and(|p| p.contains(id))
                    })
            })
    }
    /// Pausing an existing pool member keeps its place. A new member must
    /// already be usable. Check the final state, so unbind + disable is atomic.
    pub fn check_edit(&self, before: &Self) -> Result<()> {
        for (id, a) in &self.accounts {
            if before
                .accounts
                .get(id)
                .is_some_and(|old| old.name != a.name)
            {
                accounts::name(self, &a.engine, &a.name, Some(id))?;
            }
            if !a.enabled
                && before.accounts.get(id).is_some_and(|old| old.enabled)
                && self
                    .bindings
                    .get(&a.engine)
                    .is_some_and(|all| all.values().any(|v| v == id))
            {
                return Err(Error(409, "account_bound"));
            }
        }
        for (engine, pool) in &self.pools {
            for id in pool {
                if !before.pools.get(engine).is_some_and(|p| p.contains(id)) {
                    self.home(Some(id))?;
                }
            }
        }
        for (engine, all) in &self.bindings {
            for (model, id) in all {
                if before.bound(engine, Some(model)) != Some(id) {
                    self.home(Some(id))?;
                }
            }
        }
        for (engine, all) in &self.policies {
            for (model, policy) in all {
                if before.policies.get(engine).and_then(|p| p.get(model)) == Some(policy) {
                    continue;
                }
                if !self.pools[engine].iter().any(|id| {
                    self.home(Some(id)).is_ok()
                        && (*policy != Share::WeightedRandom || self.weight(engine, id) != 0)
                }) {
                    return Err(Error(409, "account_unavailable"));
                }
            }
        }
        Ok(())
    }
    fn weight(&self, engine: &str, id: &str) -> u32 {
        self.weights
            .get(engine)
            .and_then(|all| all.get(id))
            .copied()
            .unwrap_or(1)
    }
    pub fn state(&self, id: &str) -> &'static str {
        let Some(a) = self.accounts.get(id) else {
            return "home_undeclared";
        };
        if !a.enabled {
            return "disabled";
        }
        let Some(home) = &a.home else {
            return "home_undeclared";
        };
        let managed = self.managed.get(id);
        if managed.is_some() && a.engine == "codex" && layout::control_socket(home).is_err() {
            return "home_too_long";
        }
        if managed == Some(&false) {
            return "login_required";
        }
        match accounts::safe(home) {
            Err(_) => return "home_unsafe",
            Ok(false) => return "home_missing",
            Ok(true) if !home.is_dir() => return "home_unsafe",
            _ => {}
        }
        if matches!(a.engine.as_str(), "agy" | "codex") {
            match accounts::ready(home, &a.engine, managed.map(|_| id)) {
                Ok(false) if self.managed.contains_key(id) => return "login_required",
                Ok(_) => {}
                Err(_) => return "home_unsafe",
            }
        }
        "ready"
    }
    /// The home of a login that may be used now. `None` is the profile's own.
    pub fn home(&self, id: Option<&str>) -> Result<Option<&PathBuf>> {
        let Some(id) = id.filter(|id| *id != DEFAULT) else {
            return Ok(None);
        };
        match self.state(id) {
            "ready" => Ok(self.accounts[id].home.as_ref()),
            "home_unsafe" => Err(Error(409, "account_home_unsafe")),
            "home_too_long" => Err(Error(409, "account_home_too_long")),
            _ => Err(Error(409, "account_unavailable")),
        }
    }
    /// Until when a login rests after it ran out.
    pub fn rests(&self, engine: &str, model: Option<&str>, id: &str, quotas: &[Quota]) -> i64 {
        let same = |q: &&Quota| {
            // Antigravity counts each model on its own, whatever its effort.
            let all = engine != "agy" || q.model.is_none();
            let scope = all || base(q.model.as_deref()) == base(model);
            q.engine == engine && q.account == id && scope
        };
        let until = quotas.iter().filter(same).map(|q| self.until(q));
        until.max().unwrap_or(0)
    }
    pub fn until(&self, q: &Quota) -> i64 {
        // Only an explicit legacy deadline can stand for an entire AGY login.
        if q.engine == "agy"
            && q.until_ms.is_none()
            && q.model.as_deref().is_none_or(|m| m.trim().is_empty())
        {
            return 0;
        }
        if let Some(all) = self.cleared.get(&q.engine).and_then(|e| e.get(&q.account)) {
            let name = base(q.model.as_deref());
            if ["", &name]
                .iter()
                .any(|k| all.get(*k).is_some_and(|t| q.at_ms <= *t))
            {
                return 0;
            }
        }
        q.until_ms
            .unwrap_or_else(|| q.at_ms.saturating_add(self.cooldown_minutes.ms()))
    }
    pub fn bound(&self, engine: &str, model: Option<&str>) -> Option<&String> {
        rule(self.bindings.get(engine)?, engine, model)
    }
    /// The login for a new session, `None` for the profile's own. A model that is bound
    /// to one never moves to another, and a pool never falls back to a login outside it.
    pub fn choose(
        &self,
        engine: &str,
        model: Option<&str>,
        last: Option<&str>,
        quotas: &[Quota],
        busy: impl Fn(&str) -> usize,
    ) -> Result<Option<String>> {
        if let Some(id) = self.bound(engine, model) {
            self.home(Some(id))?;
            return Ok(Some(id.clone()));
        }
        let Some(share) = self
            .policies
            .get(engine)
            .and_then(|all| rule(all, engine, model))
        else {
            return Ok(None);
        };
        let pool = self.pools.get(engine).map_or(&[][..], |pool| pool);
        let after = pool.iter().position(|id| Some(&**id) == last);
        let turn = pool
            .iter()
            .cycle()
            .skip(after.map_or(0, |i| i + 1))
            .take(pool.len());
        let mut usable = Vec::new();
        for id in turn {
            match self.home(Some(id)) {
                Ok(_) if *share != Share::WeightedRandom || self.weight(engine, id) > 0 => {
                    usable.push(id)
                }
                Err(e @ Error(_, "account_home_unsafe" | "account_home_too_long")) => {
                    return Err(e)
                }
                _ => {}
            }
        }
        if usable.is_empty() {
            return Err(Error(503, "accounts_exhausted"));
        }
        let now = now_ms();
        let mut ready = usable
            .into_iter()
            .filter(|id| self.rests(engine, model, id, quotas) <= now);
        let picked = match share {
            Share::RoundRobin => ready.next(),
            Share::UsageBalanced => self.usage.balance(engine, ready.collect(), now, busy),
            Share::WeightedRandom => {
                let weigh = |id: &String| self.weight(engine, id) as u128;
                let ready = ready.collect::<Vec<_>>();
                let all = ready.iter().map(|id| weigh(id)).sum::<u128>();
                let mut at = uuid::Uuid::new_v4().as_u128() % all.max(1);
                ready.into_iter().find(|id| {
                    let here = at < weigh(id);
                    at = at.saturating_sub(weigh(id));
                    here
                })
            }
        };
        let picked = picked.ok_or(Error(503, "accounts_exhausted"))?;
        Ok(Some(picked.clone()))
    }
}
/// A model name without the effort that some engines append.
pub(crate) fn base(model: Option<&str>) -> String {
    let model = model.unwrap_or_default().trim().to_lowercase();
    let effort = ["low", "medium", "high", "xhigh", "minimal", "max"];
    match model.rsplit_once('-') {
        Some((base, last)) if !base.is_empty() && effort.contains(&last) => base.to_owned(),
        _ => model,
    }
}

/// CLI effort suffixes. Legacy cooldown scopes also included minimal and max.
pub(crate) fn agy_effort(model: &str) -> Option<(&str, &str)> {
    model
        .rsplit_once('-')
        .filter(|(m, l)| !m.is_empty() && matches!(*l, "low" | "medium" | "high" | "xhigh"))
}

fn rule<'a, T>(map: &'a BTreeMap<String, T>, engine: &str, model: Option<&str>) -> Option<&'a T> {
    let model = model?;
    map.get(model).or_else(|| {
        if engine != "agy" {
            return None;
        }
        let normal = model.trim().to_lowercase();
        let (name, _) = agy_effort(&normal)?;
        map.get(name)
    })
}

// ---- guides ----

/// Guides for whoever hands out work. The Hub never rewrites a given model.
#[derive(Clone, Default, Deserialize, Serialize)]
#[serde(deny_unknown_fields, default)]
pub struct Routing {
    /// Every change counts it up. An edit must name the one it is based on.
    pub revision: i64,
    pub active: Option<String>,
    pub previous: Option<String>,
    pub items: Vec<Preset>,
    pub policy: Policy,
    pub temporary: Option<Temporary>,
}
#[derive(Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Preset {
    pub id: String,
    pub name: String,
    #[serde(default)]
    pub description: String,
    #[serde(default)]
    pub version: i64,
    pub instructions: String,
}
#[derive(Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields, default)]
pub struct Policy {
    /// Directory, then the guide for everything below it.
    pub projects: BTreeMap<String, String>,
    /// The spare guide after an engine ran out. It applies once, never in a chain.
    pub fallbacks: BTreeMap<String, String>,
    pub fallback_minutes: Minutes,
}
impl Default for Policy {
    fn default() -> Self {
        Self {
            projects: BTreeMap::new(),
            fallbacks: BTreeMap::new(),
            fallback_minutes: Minutes(60),
        }
    }
}
#[derive(Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Temporary {
    pub id: String,
    pub until_ms: i64,
}
/// A directory in one spelling. It is compared by name only, nothing is opened.
pub fn place(path: &str) -> Option<String> {
    let path = path.replace('/', "\\").to_lowercase();
    let plain = !path.split('\\').any(|part| part == "..") && path.as_bytes().get(1) == Some(&b':');
    plain.then(|| path.trim_end_matches('\\').to_owned())
}
impl Routing {
    /// Old settings may hold one text instead of a list.
    pub fn single(text: &str) -> Value {
        json!({"revision":1,"active":DEFAULT,"items":[{"id":DEFAULT,"name":DEFAULT,"instructions":text}]})
    }
    pub fn check(&self) -> Result<()> {
        let ids = self.items.iter().map(|p| &p.id).collect::<BTreeSet<_>>();
        let named = |p: &Preset| key(&p.id) && !p.name.trim().is_empty();
        let places = self.policy.projects.keys().map(|dir| place(dir));
        let places = places.collect::<Option<BTreeSet<_>>>().ok_or(INVALID)?;
        let policy = &self.policy;
        if ids.len() != self.items.len()
            || !self.items.iter().all(named)
            || places.len() != policy.projects.len()
            || policy.fallbacks.iter().any(|(from, to)| from == to)
            || self.active.is_none() != self.items.is_empty()
        {
            return Err(INVALID);
        }
        let mut used = self
            .active
            .iter()
            .chain(self.temporary.iter().map(|t| &t.id))
            .chain(policy.projects.values())
            .chain(policy.fallbacks.iter().flat_map(|(from, to)| [from, to]));
        if used.all(|id| ids.contains(id)) {
            Ok(())
        } else {
            Err(Error(409, "preset_in_use"))
        }
    }
    // Only work sent under this revision counts, so an edit ends the detour.
    fn active_fallback(&self, id: &str, quotas: &[Quota], now: i64) -> Option<(&String, i64)> {
        let spare = self.policy.fallbacks.get(id)?;
        let until = quotas
            .iter()
            .filter(|q| q.preset.as_deref() == Some(id) && q.revision == self.revision)
            .map(|q| q.at_ms.saturating_add(self.policy.fallback_minutes.ms()))
            .max()?;
        (until > now).then_some((spare, until))
    }

    pub(crate) fn failovers(&self, quotas: &[Quota]) -> Value {
        let now = now_ms();
        let mut active = json!({});
        for source in self.policy.fallbacks.keys() {
            if let Some((id, until)) = self.active_fallback(source, quotas, now) {
                active[source] = json!({"id":id,"until_ms":until});
            }
        }
        active
    }

    /// The guide for work in `cwd` at this moment.
    pub fn effective(&self, cwd: Option<&str>, quotas: &[Quota]) -> Value {
        let Some(mut id) = self.active.as_ref() else {
            return Value::Null;
        };
        let now = now_ms();
        let (mut source, mut until) = ("global", None);
        if let Some(t) = self.temporary.as_ref().filter(|t| t.until_ms > now) {
            (id, source, until) = (&t.id, "temporary", Some(t.until_ms));
        }
        let cwd = cwd.and_then(place);
        let above = |root: &str| {
            let rest = cwd.as_deref().and_then(|cwd| cwd.strip_prefix(root));
            rest.is_some_and(|rest| rest.is_empty() || rest.starts_with('\\'))
        };
        let projects = self.policy.projects.iter();
        let nearest = projects
            .filter_map(|(dir, id)| Some((place(dir)?, id)))
            .filter(|(dir, _)| above(dir))
            .max_by_key(|(dir, _)| dir.len());
        if let Some((_, bound)) = nearest {
            (id, source, until) = (bound, "project", None);
        }
        if let Some((spare, end)) = self.active_fallback(id, quotas, now) {
            (id, source, until) = (spare, "fallback", Some(end));
        }
        let Some(preset) = self.items.iter().find(|p| &p.id == id) else {
            return Value::Null;
        };
        json!({"id":id,"name":preset.name,"source":source,"revision":self.revision,
            "until_ms":until,"instructions":preset.instructions.trim()})
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn ran_out(account: &str, model: &str, preset: Option<&str>, ago: i64) -> Quota {
        Quota {
            at_ms: now_ms() - ago * MINUTE,
            engine: "codex".into(),
            model: Some(model.into()),
            account: account.into(),
            preset: preset.map(String::from),
            revision: 3,
            until_ms: None,
        }
    }
    #[test]
    fn only_an_empty_login_counts_as_exhausted() {
        for (error, detail) in [
            ("usageLimitExceeded: You've hit your usage limit", ""),
            ("quota_exhausted: Antigravity reached its quota limit", ""),
            ("engine_error", "HTTP 402"),
            ("engine_error", "您的额度不足"),
        ] {
            assert!(exhausted(error, detail), "{error} {detail}");
        }
        for (error, detail) in [
            ("engine_error", "429 rate limit exceeded"),
            ("engine_error", "401 quota"),
            ("engine_error", "context has 14020 tokens"),
            ("Antigravity is not signed in", "billing"),
            ("interrupted", ""),
        ] {
            assert!(!exhausted(error, detail), "{error} {detail}");
        }
    }
    #[test]
    fn a_group_switch_spares_the_models_that_were_kept() {
        let engine: Engine = serde_json::from_value(json!({"disabled_models":["a/one"],
            "disabled_model_groups":["b"],"enabled_models":["b/kept"]}))
        .unwrap();
        let on = ["a/one", "a/two", "b/one", "b/kept"].map(|m| engine.offers(m));
        assert_eq!(on, [false, true, false, true]);
        assert!(engine.enabled);
    }
    #[test]
    fn a_login_is_bound_shared_out_or_refused_but_never_replaced() {
        let dir = env!("CARGO_MANIFEST_DIR");
        let accounts = |change: Value| {
            let mut all = json!({"accounts":{
                    "a":{"engine":"codex","home":dir},"b":{"engine":"codex","home":format!("{dir}/src")},
                    "off":{"engine":"codex","enabled":false,"home":"C:/none"},"gone":{"engine":"codex"}},
                "bindings":{"codex":{"fixed":"a","lost":"gone"}},
                "pools":{"codex":["a","off","b","default"]},
                "policies":{"codex":{"turn":"round_robin","load":"usage_balanced","luck":"weighted_random"}},
                "weights":{"codex":{"a":0,"b":7,"default":0}}});
            crate::config::merge(&mut all, &change);
            serde_json::from_value::<Accounts>(all).unwrap()
        };
        let all = accounts(json!({}));
        assert!(all.valid());
        let busy = |id: &str| usize::from(id != "b");
        let pick = |all: &Accounts, model: &str, last: Option<&str>, quotas: &[Quota]| {
            all.choose("codex", Some(model), last, quotas, busy)
        };
        let some = |id: &str| Ok(Some(id.to_owned()));
        assert_eq!(pick(&all, "other", None, &[]), Ok(None));
        // The one login of a model is used even while it rests.
        assert_eq!(
            pick(&all, "fixed", None, &[ran_out("a", "x", None, 1)]),
            some("a")
        );
        let lost = Err(Error(409, "account_unavailable"));
        assert_eq!(pick(&all, "lost", None, &[]), lost);
        for (last, next) in [
            (None, "a"),
            (Some("a"), "b"),
            (Some("b"), "default"),
            (Some("default"), "a"),
        ] {
            assert_eq!(pick(&all, "turn", last, &[]), some(next));
        }
        // Missing measurements rotate even when another login is less busy.
        assert_eq!(pick(&all, "load", None, &[]), some("a"));
        assert_eq!(pick(&all, "luck", None, &[]), some("b"));
        let tired = [ran_out("a", "x", None, 1), ran_out("b", "x", None, 20)];
        assert_eq!(pick(&all, "turn", None, &tired), some("b"));
        let tired = ["a", "b", "default"].map(|id| ran_out(id, "x", None, 1));
        assert_eq!(
            pick(&all, "turn", None, &tired),
            Err(Error(503, "accounts_exhausted"))
        );
        let empty = accounts(json!({"pools":{"codex":["off"]}}));
        let exhausted = pick(&empty, "turn", None, &[]).unwrap_err();
        assert_eq!(exhausted, Error(503, "accounts_exhausted"));
        assert_eq!(exhausted.body()["retryable"], true);
        for bad in [
            json!({"pools":{"codex":["nobody"]}}),
            json!({"pools":{"codex":["a","a"]}}),
            json!({"accounts":{"a":{"engine":"claude"}},"bindings":null}),
            json!({"accounts":{"b":{"home":dir}}}),
            json!({"weights":{"codex":{"a":101}}}),
        ] {
            assert!(!accounts(bad.clone()).valid(), "{bad}");
        }
        // Antigravity limits each model on its own.
        let mut quota = ran_out("a", "opus-high", None, 1);
        quota.engine = "agy".into();
        let rests =
            |model| all.rests("agy", Some(model), "a", std::slice::from_ref(&quota)) > now_ms();
        assert!(rests("opus-low") && !rests("neon"));
    }
    #[test]
    fn the_nearest_project_leads_and_a_spare_guide_applies_once() {
        let preset = |id: &str| json!({"id":id,"name":id,"instructions":format!(" use {id} ")});
        let mut all = json!({"revision":3,"active":"a","items":[preset("a"),preset("b"),preset("c")],
            "policy":{"projects":{"W:/work":"b","W:\\work\\deep\\":"c"},"fallbacks":{"a":"b","b":"c"}}});
        let read = |all: &Value| serde_json::from_value::<Routing>(all.clone()).unwrap();
        let routing = read(&all);
        assert_eq!(routing.check(), Ok(()));
        let route = |routing: &Routing, cwd: &str, quotas: &[Quota]| {
            let v = routing.effective(Some(cwd), quotas);
            format!(
                "{} {}",
                v["id"].as_str().unwrap(),
                v["source"].as_str().unwrap()
            )
        };
        for (cwd, expected) in [
            ("w:\\WORK\\x", "b project"),
            ("W:/work", "b project"),
            ("W:/work/deep/er", "c project"),
            ("W:/workshop", "a global"),
            ("W:/work/../other", "a global"),
        ] {
            assert_eq!(route(&routing, cwd, &[]), expected);
        }
        assert_eq!(routing.effective(None, &[])["instructions"], "use a");
        let out = |ago| [ran_out("default", "x", Some("a"), ago)];
        assert_eq!(route(&routing, "C:/", &out(1)), "b fallback");
        assert_eq!(route(&routing, "C:/", &out(61)), "a global");
        let both = [
            ran_out("a", "x", Some("a"), 1),
            ran_out("a", "x", Some("b"), 1),
        ];
        assert_eq!(route(&routing, "C:/", &both), "b fallback");
        all["temporary"] = json!({"id":"c","until_ms":now_ms() + MINUTE});
        assert_eq!(route(&read(&all), "C:/", &out(1)), "c temporary");
        assert_eq!(route(&read(&all), "W:/work", &[]), "b project");
        all["revision"] = json!(4);
        all["temporary"]["until_ms"] = json!(1);
        assert_eq!(route(&read(&all), "C:/", &out(1)), "a global");
        all["items"].as_array_mut().unwrap().pop();
        assert_eq!(read(&all).check(), Err(Error(409, "preset_in_use")));
        assert!(Routing::default().effective(None, &[]).is_null());
        assert_eq!(read(&Routing::single("text")).check(), Ok(()));
    }
}
