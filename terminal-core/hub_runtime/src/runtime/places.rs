//! Where an engine may work. Its folders come from the profile, never from the
//! caller alone, and hold nothing that belongs to the Hub or to another login.
use super::*;
use std::env;

const REFUSED: Error = Error(400, "cwd_not_allowed");
/// Folders of a home that hold logins or the state of a program.
const PRIVATE: [&str; 16] = [
    ".hub-accounts",
    ".ssh",
    ".gnupg",
    ".aws",
    ".azure",
    ".kube",
    ".docker",
    ".config",
    ".codex",
    ".claude",
    ".kimi",
    ".kimi-code",
    ".omp",
    ".gemini",
    ".antigravity",
    "AppData",
];
const SYSTEM: [&str; 7] = [
    "SystemRoot",
    "ProgramFiles",
    "ProgramFiles(x86)",
    "ProgramW6432",
    "ProgramData",
    "APPDATA",
    "LOCALAPPDATA",
];

/// The folder itself instead of a link to it, spelled as engines expect it.
fn real(path: &Path) -> PathBuf {
    let Ok(real) = path.canonicalize() else {
        return path.into();
    };
    let plain = real.to_str().and_then(|real| real.strip_prefix(r"\\?\"));
    let plain = plain.filter(|plain| plain.as_bytes().get(1) == Some(&b':'));
    plain.map_or_else(|| real.clone(), PathBuf::from)
}
/// `X:\…` and nothing that another program may read in another way.
fn local(path: &str) -> bool {
    let drive = path.as_bytes();
    drive.len() > 3
        && drive[0].is_ascii_alphabetic()
        && drive[1] == b':'
        && matches!(drive[2], b'\\' | b'/')
        && !path[2..].contains([':', '*', '?', '"', '<', '>', '|'])
        && !path.contains(char::is_control)
}

impl Runtime {
    /// A working directory of the profile, outside what belongs to the Hub.
    pub(super) fn directory(&self, profile: &Profile, wanted: Option<&str>) -> Result<PathBuf> {
        let dir = profile.directory(wanted)?;
        let at = real(&dir);
        let hidden = self.secret.as_deref().map(real);
        if self.own().any(|own| at.starts_with(own)) || hidden.is_some_and(|f| f.starts_with(&at)) {
            return Err(REFUSED);
        }
        Ok(dir)
    }
    /// One extra root as it really is. An engine may write anywhere below it, so
    /// it neither lies in a protected folder nor holds one.
    pub(super) fn root(&self, profile: &Profile, wanted: &str) -> Result<PathBuf> {
        if !local(wanted) {
            return Err(REFUSED);
        }
        let dir = real(&profile.directory(Some(wanted))?);
        let homes = [
            Some(profile.home.clone()),
            env::var_os("USERPROFILE").map(PathBuf::from),
        ];
        let homes = homes.into_iter().flatten().map(|home| real(&home));
        let homes = homes.collect::<Vec<_>>();
        let private = homes
            .iter()
            .flat_map(|home| PRIVATE.map(|name| real(&home.join(name))));
        let system = SYSTEM.iter().filter_map(env::var_os);
        let system = system.map(|dir| real(Path::new(&dir)));
        let mut kept = self.own().chain(private).chain(system);
        if dir.parent().is_none()
            || homes.iter().any(|home| home.starts_with(&dir))
            || self.secret.iter().any(|file| real(file).starts_with(&dir))
            || kept.any(|kept| dir.starts_with(&kept) || kept.starts_with(&dir))
        {
            return Err(REFUSED);
        }
        Ok(dir)
    }
    /// Each folder once, without the one that the session has anyway.
    pub(super) fn roots(
        &self,
        profile: &Profile,
        cwd: &Path,
        all: &[String],
    ) -> Result<Vec<PathBuf>> {
        let mut seen = vec![real(cwd)];
        for wanted in all {
            let dir = self.root(profile, wanted)?;
            if !seen.contains(&dir) {
                seen.push(dir);
            }
        }
        Ok(seen.split_off(1))
    }
    /// Whatever a start was planned with has to hold when it begins. A folder
    /// may have become a link meanwhile, and a profile may have lost a right.
    /// A session that left the mode to its profile follows it again.
    pub(super) fn revalidate(&self, s: &mut Session, launch: bool) -> Result<()> {
        let profile = self.set.profiles.get(&s.agent_type).ok_or(INVALID)?;
        if profile.engine != s.engine {
            return Err(Error(409, "profile_changed"));
        }
        if !s
            .model
            .as_deref()
            .is_some_and(|m| self.store.admin(&s.owner) && crate::discovery::known(profile, m))
        {
            profile.model(s.model.as_deref())?;
        }
        self.directory(profile, s.spawn["cwd"].as_str())?;
        for root in engines::strings(&s.spawn["extra_roots"]) {
            if self.root(profile, root)? != Path::new(root) {
                return Err(REFUSED);
            }
        }
        self.usable(s)?;
        if self
            .set
            .signed_in(&s.agent_type, s.account.as_deref())
            .is_none()
        {
            return Err(Error(409, "account_profile_incompatible"));
        }
        if !launch {
            return Ok(());
        }
        let named = s.spawn["mode_source"] != "profile" && s.spawn["approval_mode"] == "bypass";
        if named && !profile.bypass_approvals {
            return Err(Error(403, "bypass_not_allowed"));
        }
        let left = s.spawn["mode_source"] == "profile" || s.spawn["approval_mode"].is_null();
        let mode = engines::mode(&s.engine, None, profile.bypass_approvals);
        if left && s.spawn["approval_mode"] != mode {
            s.spawn["approval_mode"] = json!(mode);
            s.spawn["mode_source"] = json!("profile");
            let set = Audit::Configure(json!({"approval_mode":mode}));
            s.audit.push((judge::context(s, None, &self.data), set));
        }
        Ok(())
    }
    /// The data of the Hub and the folders of every login.
    fn own(&self) -> impl Iterator<Item = PathBuf> + '_ {
        self.set.logins().chain([&self.data]).map(|own| real(own))
    }
}
