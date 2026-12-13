//! Durable metadata and file ownership for portable updates.
#![allow(dead_code)] // Called by the desktop update coordinator in Wave 2A.

use std::cmp::Ordering;
use std::collections::{BTreeMap, HashSet};
use std::ffi::OsString;
use std::fs::{self, File, Metadata, OpenOptions};
use std::io::{self, Read, Write};
use std::os::windows::ffi::{OsStrExt, OsStringExt};
use std::os::windows::fs::{MetadataExt, OpenOptionsExt};
use std::os::windows::io::AsRawHandle;
use std::path::{Component, Path, PathBuf, Prefix};
use std::sync::atomic::{AtomicU64, Ordering as AtomicOrdering};
use std::sync::Arc;
use std::time::{Duration, Instant, SystemTime};

use semver::{BuildMetadata, Version};
use serde::{de::DeserializeOwned, Deserialize, Serialize};
use sha2::{Digest, Sha256};
use windows_sys::Win32::Storage::FileSystem::{
    GetDriveTypeW, GetFileInformationByHandle, GetFinalPathNameByHandleW, MoveFileExW,
    BY_HANDLE_FILE_INFORMATION, FILE_ATTRIBUTE_REPARSE_POINT, FILE_FLAG_BACKUP_SEMANTICS,
    FILE_FLAG_OPEN_REPARSE_POINT, MOVEFILE_REPLACE_EXISTING, MOVEFILE_WRITE_THROUGH,
};

use crate::{
    update_helper::RestartPlanV2,
    windows_process::{random_token, ProcessIdentity},
};

pub const MAX_EXE_BYTES: u64 = 512 * 1024 * 1024;
pub const MAX_MANIFEST_BYTES: usize = 32 * 1024;
pub const MAX_API_BYTES: usize = 2 * 1024 * 1024;
const WEEK: Duration = Duration::from_secs(7 * 24 * 3600);
const DAY: Duration = Duration::from_secs(24 * 3600);
const MAX_STATE_BYTES: usize = 4 * 1024 * 1024;

#[derive(Debug, Default, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum UpdateChannel {
    #[default]
    Stable,
    Prerelease,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ManifestExe {
    pub name: String,
    pub url: String,
    pub bytes: u64,
    pub sha256: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ManifestV1 {
    pub schema_version: u32,
    pub version: String,
    pub tag: String,
    pub channel: UpdateChannel,
    pub platform: String,
    pub published_at: String,
    pub exe: ManifestExe,
}

impl ManifestV1 {
    pub fn parse(body: &str) -> Result<Self, String> {
        if body.len() > MAX_MANIFEST_BYTES {
            return Err("manifest_too_large".into());
        }
        let manifest: Self = serde_json::from_str(body).map_err(|_| "invalid_manifest_json")?;
        manifest.validate()?;
        Ok(manifest)
    }

    /// Validate schema fields; the feed policy separately validates the exact asset URL.
    pub fn validate(&self) -> Result<Version, String> {
        let version = Version::parse(&self.version).map_err(|_| "invalid_manifest_version")?;
        let channel = if version.pre.is_empty() {
            UpdateChannel::Stable
        } else {
            UpdateChannel::Prerelease
        };
        if self.schema_version != 1
            || self.tag != format!("v{version}")
            || self.channel != channel
            || self.platform != "windows-x64-portable"
            || timestamp_seconds(&self.published_at).is_none()
            || self.exe.name != format!("mcp-agent-hub-{version}-windows-x64-portable.exe")
            || !(1..=MAX_EXE_BYTES).contains(&self.exe.bytes)
            || !is_digest(&self.exe.sha256)
        {
            return Err("invalid_manifest_fields".into());
        }
        Ok(version)
    }
}

pub fn new_update_id() -> Result<String, String> {
    let token = random_token().map_err(io_error)?;
    Ok(token[..32].to_owned())
}

pub fn is_id(value: &str) -> bool {
    lower_hex(value, 32)
}

pub fn is_digest(value: &str) -> bool {
    lower_hex(value, 64)
}

fn lower_hex(value: &str, len: usize) -> bool {
    value.len() == len
        && value
            .bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
}

pub fn strip_build_metadata(version: &Version) -> String {
    let mut version = version.clone();
    version.build = BuildMetadata::EMPTY;
    version.to_string()
}

pub fn version_key(value: &str) -> Option<String> {
    let value = value.trim_matches(|c: char| c.is_ascii_whitespace() || c == '\x0b');
    let value = value.strip_prefix('v').unwrap_or(value);
    if value.len() > 256 {
        return None;
    }
    Version::parse(value).ok().map(|v| strip_build_metadata(&v))
}

fn normalize_skipped_versions(versions: &mut Vec<String>) {
    let mut seen = HashSet::new();
    let mut keys: Vec<_> = versions
        .iter()
        .rev()
        .filter_map(|version| version_key(version))
        .filter(|key| seen.insert(key.clone()))
        .take(64)
        .collect();
    keys.reverse();
    *versions = keys;
}

pub fn is_excluded(
    version: &Version,
    failed: &BTreeMap<String, FailedVersionRecord>,
    skipped: &[String],
) -> bool {
    let key = strip_build_metadata(version);
    failed.contains_key(&key)
        || skipped
            .iter()
            .any(|value| version_key(value).as_deref() == Some(key.as_str()))
}

pub fn is_eligible(
    remote: &Version,
    current: &Version,
    channel: UpdateChannel,
    failed: &BTreeMap<String, FailedVersionRecord>,
    skipped: &[String],
) -> bool {
    remote.cmp_precedence(current) == Ordering::Greater
        && (channel == UpdateChannel::Prerelease || remote.pre.is_empty())
        && !is_excluded(remote, failed, skipped)
}

#[derive(Debug, Default, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum UpdateActivity {
    #[default]
    Idle,
    Checking,
    Available,
    Downloading,
    Verifying,
    Staged,
    Applying,
    Backoff,
    Failed,
    RolledBack,
    RecoveryRequired,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct StagedUpdate {
    pub id: String,
    pub manifest: ManifestV1,
    pub verified_at: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct DownloadProgress {
    pub received_bytes: u64,
    pub total_bytes: u64,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct UpdateErrorRecord {
    pub code: String,
    pub at: String,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum UpdateOutcome {
    Committed,
    Failed,
    RolledBack,
    RecoveryRequired,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct UpdateOutcomeRecord {
    pub restart_id: String,
    pub outcome: UpdateOutcome,
    pub from_version: String,
    pub to_version: String,
    pub at: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct FailedVersionRecord {
    pub sha256: String,
    pub code: String,
    pub restart_id: Option<String>,
    pub failed_at: String,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum CheckResult {
    Available,
    UpToDate,
    Failed,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct UpdateState {
    pub schema_version: u32,
    pub activity: UpdateActivity,
    pub discovered: Option<ManifestV1>,
    pub staged: Option<StagedUpdate>,
    pub progress: Option<DownloadProgress>,
    pub last_check_at: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub last_check_result: Option<CheckResult>,
    pub next_check_at: Option<String>,
    pub consecutive_failures: u32,
    pub last_error: Option<UpdateErrorRecord>,
    pub active_attempt: Option<String>,
    pub last_result: Option<UpdateOutcomeRecord>,
    pub failed_versions: BTreeMap<String, FailedVersionRecord>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub skipped_versions: Vec<String>,
}

impl Default for UpdateState {
    fn default() -> Self {
        Self {
            schema_version: 1,
            activity: UpdateActivity::Idle,
            discovered: None,
            staged: None,
            progress: None,
            last_check_at: None,
            last_check_result: None,
            next_check_at: None,
            consecutive_failures: 0,
            last_error: None,
            active_attempt: None,
            last_result: None,
            failed_versions: BTreeMap::new(),
            skipped_versions: Vec::new(),
        }
    }
}

impl UpdateState {
    fn validate(&self) -> Result<(), String> {
        if self.schema_version != 1
            || self.active_attempt.as_deref().is_some_and(|id| !is_id(id))
            || self
                .progress
                .as_ref()
                .is_some_and(|p| p.received_bytes > p.total_bytes || p.total_bytes > MAX_EXE_BYTES)
            || self
                .staged
                .as_ref()
                .is_some_and(|s| !is_id(&s.id) || timestamp_seconds(&s.verified_at).is_none())
            || self
                .last_result
                .as_ref()
                .is_some_and(|r| !is_id(&r.restart_id))
            || self.failed_versions.iter().any(|(key, failure)| {
                !Version::parse(key).is_ok_and(|v| v.build.is_empty())
                    || !is_digest(&failure.sha256)
                    || failure.restart_id.as_deref().is_some_and(|id| !is_id(id))
            })
        {
            return Err("invalid_update_state".into());
        }
        if let Some(s) = &self.staged {
            s.manifest.validate()?;
        }
        if let Some(m) = &self.discovered {
            m.validate()?;
        }
        Ok(())
    }

    pub fn status_fields(
        &self,
        bridge_id: &str,
        current_version: &str,
        available: Option<&str>,
        staged: Option<&StagedUpdate>,
        auto_apply: bool,
    ) -> serde_json::Value {
        let checked_at = self
            .last_check_at
            .as_deref()
            .filter(|at| timestamp_seconds(at).is_some());
        serde_json::json!({
            "schema_version": 1,
            "bridge_id": bridge_id,
            "supported": true,
            "current_version": current_version,
            "activity": self.activity,
            "available_version": available,
            "staged_version": staged.map(|s| &s.manifest.version),
            "stage_id": staged.map(|s| &s.id),
            "received_bytes": self.progress.as_ref().map_or(0, |p| p.received_bytes),
            "total_bytes": self.progress.as_ref().map_or(0, |p| p.total_bytes),
            "auto_apply_eligible": auto_apply && staged.is_some() && self.can_auto_apply(),
            "checked_at": checked_at,
            "last_check_result": checked_at.and(self.last_check_result),
            "skipped_versions": self.skipped_versions,
            "error_code": self.last_error.as_ref().map(|e| e.code.as_str()).filter(|code| {
                code.as_bytes().first().is_some_and(u8::is_ascii_lowercase)
                    && code.len() <= 64 && !is_id(code) && !is_digest(code)
                    && code.bytes().all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'_')
            }),
            "last_result": self.last_result.as_ref().filter(|r| {
                Version::parse(&r.from_version).is_ok() && Version::parse(&r.to_version).is_ok()
                    && timestamp_seconds(&r.at).is_some()
            }).map(|r| serde_json::json!({
                "outcome": r.outcome, "from_version": r.from_version, "to_version": r.to_version, "at": r.at,
            })),
        })
    }

    pub fn can_auto_apply(&self) -> bool {
        self.staged.as_ref().is_some_and(|stage| {
            Version::parse(&stage.manifest.version).is_ok_and(|version| {
                !is_excluded(&version, &self.failed_versions, &self.skipped_versions)
            })
        }) && self.active_attempt.is_none()
            && self.activity != UpdateActivity::RecoveryRequired
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct CacheEntry {
    pub schema_version: u32,
    pub url: String,
    pub etag: Option<String>,
    pub body: String,
    pub next_url: Option<String>,
    pub stored_at: String,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum AttemptPhase {
    Prepared,
    Authorized,
    Swapping,
    Booting,
    Committed,
    RollingBack,
    RolledBack,
    Failed,
    RecoveryRequired,
}

impl AttemptPhase {
    fn completed(self) -> bool {
        matches!(self, Self::Committed | Self::RolledBack | Self::Failed)
    }
}

// Keep the Win32 identity type shared with the supervisor, with a local serde representation.
#[derive(Serialize, Deserialize)]
#[serde(remote = "ProcessIdentity", deny_unknown_fields)]
struct IdentityDef {
    pid: u32,
    creation_time: u64,
}

mod optional_identity {
    use super::{IdentityDef, ProcessIdentity};
    use serde::{Deserialize, Deserializer, Serialize, Serializer};

    #[derive(Serialize, Deserialize)]
    #[serde(transparent)]
    struct Identity(#[serde(with = "IdentityDef")] ProcessIdentity);

    pub fn serialize<S: Serializer>(
        value: &Option<ProcessIdentity>,
        serializer: S,
    ) -> Result<S::Ok, S::Error> {
        value.map(Identity).serialize(serializer)
    }

    pub fn deserialize<'de, D: Deserializer<'de>>(
        deserializer: D,
    ) -> Result<Option<ProcessIdentity>, D::Error> {
        Option::<Identity>::deserialize(deserializer).map(|value| value.map(|identity| identity.0))
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct AttemptJournal {
    pub schema_version: u32,
    pub restart_id: String,
    pub phase: AttemptPhase,
    pub plan: RestartPlanV2,
    #[serde(default, with = "optional_identity")]
    pub helper: Option<ProcessIdentity>,
    #[serde(default, with = "optional_identity")]
    pub replacement: Option<ProcessIdentity>,
    pub updated_at: String,
    pub error: Option<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ReadyReceipt {
    pub schema_version: u32,
    pub restart_id: String,
    #[serde(with = "IdentityDef")]
    pub app: ProcessIdentity,
    #[serde(with = "IdentityDef")]
    pub hub: ProcessIdentity,
    pub version: String,
    pub exe_sha256: String,
    pub payload_id: String,
    pub port: u16,
    pub ready_at: String,
}

#[derive(Debug, Clone)]
pub struct UpdateStore {
    root: PathBuf,
    revision: Arc<AtomicU64>,
}

impl UpdateStore {
    pub fn new(portable_root: &Path) -> Result<Self, String> {
        Ok(Self::from_resolved_root(&resolve_real_root(portable_root)?))
    }

    /// The portable root has already been resolved, and updates remains subject to reparse checks.
    pub fn from_resolved_root(portable_root: &Path) -> Self {
        Self {
            root: portable_root.join("updates"),
            revision: Arc::new(AtomicU64::new(0)),
        }
    }

    pub fn portable_root(&self) -> &Path {
        self.root.parent().expect("resolved portable root")
    }

    pub fn updates_dir(&self) -> &Path {
        &self.root
    }

    pub fn lock_apply(&self) -> Result<File, String> {
        self.lock_apply_for(Duration::ZERO)
    }

    pub fn lock_apply_for(&self, wait: Duration) -> Result<File, String> {
        lock_exclusive(&self.root.join("apply.lock"), wait)
    }

    pub fn load_state(&self) -> Result<UpdateState, String> {
        let mut state = read_json::<UpdateState>(&self.root.join("state.json"), MAX_STATE_BYTES)?
            .unwrap_or_default();
        state.validate()?;
        normalize_skipped_versions(&mut state.skipped_versions);
        Ok(state)
    }

    /// Revisions cover writes through this store and its clones in the current process.
    pub fn revision(&self) -> u64 {
        self.revision.load(AtomicOrdering::Acquire)
    }

    pub fn modify_state<T>(
        &self,
        change: impl FnOnce(&mut UpdateState) -> Result<T, String>,
    ) -> Result<T, String> {
        self.modify_state_then(
            |state| change(state).map(|value| (value, true)),
            |value| value,
        )
    }

    /// Run cleanup after the durable state write, with the state lock still held.
    pub fn modify_state_then<T, R>(
        &self,
        change: impl FnOnce(&mut UpdateState) -> Result<(T, bool), String>,
        committed: impl FnOnce(T) -> R,
    ) -> Result<R, String> {
        let _lock = lock_exclusive(&self.root.join("state.lock"), Duration::from_secs(2))?;
        let mut state = self.load_state()?;
        let (result, changed) = change(&mut state)?;
        if changed {
            normalize_skipped_versions(&mut state.skipped_versions);
            state.validate()?;
            write_json(&self.root.join("state.json"), &state)?;
            self.revision.fetch_add(1, AtomicOrdering::Release);
        }
        Ok(committed(result))
    }

    pub fn status_state(&self) -> UpdateState {
        self.load_state().unwrap_or_else(|_| UpdateState {
            activity: UpdateActivity::RecoveryRequired,
            last_error: Some(UpdateErrorRecord {
                code: "invalid_update_state".into(),
                at: now_timestamp(),
            }),
            ..UpdateState::default()
        })
    }

    pub fn write_status(&self, status: &serde_json::Value) -> Result<(), String> {
        if !status["bridge_id"].as_str().is_some_and(is_id)
            || !status["current_version"]
                .as_str()
                .is_some_and(|version| Version::parse(version).is_ok())
        {
            return Err("invalid_status_identity".into());
        }
        let _lock = lock_exclusive(&self.root.join("state.lock"), Duration::from_secs(2))?;
        write_json(&self.root.join("status.json"), status)
    }

    fn cache_path(&self, key: &str) -> PathBuf {
        self.root
            .join("cache")
            .join(format!("{:x}.json", Sha256::digest(key.as_bytes())))
    }

    pub fn load_cache(&self, url: &str, cap: usize) -> Option<CacheEntry> {
        let entry =
            read_json::<CacheEntry>(&self.cache_path(url), cache_file_limit(cap)).ok()??;
        let age = epoch_seconds().checked_sub(timestamp_seconds(&entry.stored_at)?)?;
        (entry.schema_version == 1
            && entry.url == url
            && entry.body.len() <= cap
            && (0..=WEEK.as_secs() as i64).contains(&age))
        .then_some(entry)
    }

    pub fn write_cache(&self, entry: &CacheEntry, cap: usize) -> Result<(), String> {
        if entry.schema_version != 1 || entry.body.len() > cap || cap > MAX_API_BYTES {
            return Err("invalid_update_cache".into());
        }
        let _lock = lock_exclusive(&self.root.join("cache.lock"), Duration::from_secs(2))?;
        write_json(&self.cache_path(&entry.url), entry)?;
        self.prune_cache()
    }

    fn prune_cache(&self) -> Result<(), String> {
        let mut entries = Vec::new();
        for (path, meta) in directory_entries(&self.root.join("cache"))? {
            if !meta.is_file() || !has_hex_stem(&path, "json", 64) {
                continue;
            }
            if older_than(&meta, WEEK) {
                fs::remove_file(path).map_err(io_error)?;
            } else {
                entries.push((meta.modified().map_err(io_error)?, path));
            }
        }
        entries.sort_unstable();
        let excess = entries.len().saturating_sub(32);
        for (_, path) in entries.into_iter().take(excess) {
            fs::remove_file(path).map_err(io_error)?;
        }
        Ok(())
    }

    pub fn download_paths(&self, id: &str) -> Result<(PathBuf, PathBuf), String> {
        let exe = self.staged_exe_path(id)?;
        ensure_dir(exe.parent().expect("download directory"))?;
        Ok((exe.with_extension("part"), exe))
    }

    pub fn staged_exe_path(&self, id: &str) -> Result<PathBuf, String> {
        if !is_id(id) {
            return Err("invalid_stage_id".into());
        }
        Ok(self.root.join("downloads").join(format!("{id}.exe")))
    }

    pub fn stage_matches_size(&self, stage: &StagedUpdate) -> Result<bool, String> {
        Ok(safe_metadata(&self.staged_exe_path(&stage.id)?)?
            .is_some_and(|meta| meta.is_file() && meta.len() == stage.manifest.exe.bytes))
    }

    /// Remove a detached stage after its state change has committed, under the download lock.
    pub fn remove_staged_download(&self, id: &str) -> Result<(), String> {
        let path = self.staged_exe_path(id)?;
        let Some(meta) = safe_metadata(&path)? else {
            return Ok(());
        };
        if !meta.is_file() {
            return Err("invalid_stage_file".into());
        }
        file_identity(&path)?;
        match fs::remove_file(path) {
            Ok(()) => Ok(()),
            Err(error) if error.kind() == io::ErrorKind::NotFound => Ok(()),
            Err(error) => Err(io_error(error)),
        }
    }

    pub fn promote_download(&self, id: &str, manifest: ManifestV1) -> Result<StagedUpdate, String> {
        let (part, exe) = self.download_paths(id)?;
        file_identity(&part)?;
        let staged = StagedUpdate {
            id: id.into(),
            manifest,
            verified_at: now_timestamp(),
        };
        self.modify_state(|state| {
            let version = staged.manifest.validate()?;
            if state.active_attempt.is_some()
                || state.activity == UpdateActivity::RecoveryRequired
                || is_excluded(&version, &state.failed_versions, &state.skipped_versions)
            {
                return Err("staging_no_longer_eligible".into());
            }
            if let Some(current) = &state.staged {
                let previous = current.manifest.validate()?;
                if !is_excluded(&previous, &state.failed_versions, &state.skipped_versions)
                    && version.cmp_precedence(&previous) != Ordering::Greater
                {
                    return Err("staging_no_longer_eligible".into());
                }
            }
            move_file(&part, &exe, false)?;
            state.staged = Some(staged.clone());
            state.progress = None;
            state.last_error = None;
            state.consecutive_failures = 0;
            state.activity = UpdateActivity::Staged;
            Ok(())
        })?;
        Ok(staged)
    }

    pub fn attempt_dir(&self, restart_id: &str) -> Result<PathBuf, String> {
        if !is_id(restart_id) {
            return Err("invalid_restart_id".into());
        }
        Ok(self.root.join("attempts").join(restart_id))
    }

    pub fn read_journal(&self, id: &str) -> Result<Option<AttemptJournal>, String> {
        let journal = read_json::<AttemptJournal>(
            &self.attempt_dir(id)?.join("journal.json"),
            MAX_MANIFEST_BYTES,
        )?;
        if let Some(j) = &journal {
            validate_journal(id, j)?;
        }
        Ok(journal)
    }

    pub fn write_journal(&self, journal: &AttemptJournal) -> Result<(), String> {
        validate_journal(&journal.restart_id, journal)?;
        write_json(
            &self.attempt_dir(&journal.restart_id)?.join("journal.json"),
            journal,
        )
    }

    pub fn read_ready(&self, id: &str) -> Result<Option<ReadyReceipt>, String> {
        let receipt = read_json::<ReadyReceipt>(
            &self.attempt_dir(id)?.join("ready.json"),
            MAX_MANIFEST_BYTES,
        )?;
        if receipt
            .as_ref()
            .is_some_and(|r| r.schema_version != 1 || r.restart_id != id)
        {
            return Err("invalid_ready_receipt".into());
        }
        Ok(receipt)
    }

    pub fn write_ready(&self, ready: &ReadyReceipt) -> Result<(), String> {
        if ready.schema_version != 1 {
            return Err("invalid_ready_receipt".into());
        }
        write_json(
            &self.attempt_dir(&ready.restart_id)?.join("ready.json"),
            ready,
        )
    }

    /// Use at startup. Keep all download and attempt evidence if state cannot be reconciled.
    pub fn startup_hygiene(&self) -> Result<(), String> {
        let _apply = self.lock_apply()?;
        let _download = self.lock_download()?;
        let _state = lock_exclusive(&self.root.join("state.lock"), Duration::from_secs(2))?;
        let state = self.load_state()?;
        let protected_stage = state.staged.as_ref().map(|s| s.id.as_str());
        let active_stage = if let Some(attempt) = &state.active_attempt {
            self.read_journal(attempt)?
                .ok_or("missing_update_journal")?
                .plan
                .stage_id
        } else {
            None
        };
        for (path, meta) in directory_entries(&self.root.join("downloads"))? {
            let id = path
                .file_stem()
                .and_then(|s| s.to_str())
                .unwrap_or_default();
            if meta.is_file()
                && is_id(id)
                && Some(id) != protected_stage
                && active_stage.as_deref() != Some(id)
                && matches!(
                    path.extension().and_then(|s| s.to_str()),
                    Some("part" | "exe")
                )
                && older_than(&meta, DAY)
            {
                fs::remove_file(path).map_err(io_error)?;
            }
        }
        for (path, meta) in directory_entries(&self.root.join("attempts"))? {
            let id = path
                .file_name()
                .and_then(|s| s.to_str())
                .unwrap_or_default();
            if !meta.is_dir() || !is_id(id) || state.active_attempt.as_deref() == Some(id) {
                continue;
            }
            if let Ok(Some(journal)) = self.read_journal(id) {
                if journal.phase.completed()
                    && epoch_seconds()
                        .saturating_sub(timestamp_seconds(&journal.updated_at).unwrap_or(i64::MAX))
                        > WEEK.as_secs() as i64
                    && journal
                        .plan
                        .backup_exe
                        .as_deref()
                        .is_some_and(|backup| matches!(safe_metadata(backup), Ok(None)))
                {
                    // Remove only known files. Unexpected contents, including reparse points,
                    // keep the directory around for inspection.
                    for (file, file_meta) in directory_entries(&path)? {
                        if file_meta.is_file()
                            && matches!(
                                file.file_name().and_then(|s| s.to_str()),
                                Some("ready.json" | "journal.json" | "bootstrap-progress.json")
                            )
                        {
                            fs::remove_file(file).map_err(io_error)?;
                        }
                    }
                    let _ = fs::remove_dir(path);
                }
            }
        }
        // CLI receipts use a separate directory from the attempt journal.
        for (path, meta) in directory_entries(&self.root.join("cli"))? {
            let id = path
                .file_name()
                .and_then(|name| name.to_str())
                .and_then(|name| name.strip_suffix(".result.json"));
            if meta.is_file()
                && id.is_some_and(|id| {
                    (8..=64).contains(&id.len())
                        && id
                            .bytes()
                            .all(|b| b.is_ascii_alphanumeric() || b == b'_' || b == b'-')
                })
                && id != state.active_attempt.as_deref()
                && older_than(&meta, WEEK)
            {
                fs::remove_file(path).map_err(io_error)?;
            }
        }
        let _cache = lock_exclusive(&self.root.join("cache.lock"), Duration::from_secs(2))?;
        self.prune_cache()
    }

    pub fn lock_download(&self) -> Result<File, String> {
        lock_exclusive(&self.root.join("download.lock"), Duration::ZERO)
    }
}

fn validate_journal(id: &str, journal: &AttemptJournal) -> Result<(), String> {
    if journal.schema_version != 1
        || journal.restart_id != id
        || journal.plan.restart_id != id
        || journal.plan.version != 2
        || journal.plan.mode != "replace-exe"
        || timestamp_seconds(&journal.updated_at).is_none()
    {
        return Err("invalid_update_journal".into());
    }
    Ok(())
}

fn cache_file_limit(cap: usize) -> usize {
    // JSON can escape a byte as six ASCII bytes, plus envelope metadata.
    cap * 6 + 16 * 1024
}

fn has_hex_stem(path: &Path, extension: &str, length: usize) -> bool {
    path.extension().and_then(|s| s.to_str()) == Some(extension)
        && path
            .file_stem()
            .and_then(|s| s.to_str())
            .is_some_and(|s| lower_hex(s, length))
}

fn older_than(meta: &Metadata, age: Duration) -> bool {
    meta.modified()
        .ok()
        .and_then(|t| t.elapsed().ok())
        .is_some_and(|elapsed| elapsed > age)
}

fn directory_entries(path: &Path) -> Result<Vec<(PathBuf, Metadata)>, String> {
    if safe_metadata(path)?.is_none() {
        return Ok(Vec::new());
    }
    let mut entries = Vec::new();
    for entry in fs::read_dir(path).map_err(io_error)? {
        let path = entry.map_err(io_error)?.path();
        let meta = fs::symlink_metadata(&path).map_err(io_error)?;
        if !is_reparse(&meta) {
            entries.push((path, meta));
        }
    }
    Ok(entries)
}

fn is_reparse(meta: &Metadata) -> bool {
    meta.file_attributes() & FILE_ATTRIBUTE_REPARSE_POINT != 0
}

/// Resolve a trusted installation directory, which may have been relocated via a junction.
pub fn resolve_real_root(path: &Path) -> Result<PathBuf, String> {
    let open_root = |path: &Path, flags| {
        OpenOptions::new()
            .access_mode(0)
            .custom_flags(FILE_FLAG_BACKUP_SEMANTICS | flags)
            .open(path)
    };
    let directory = match open_root(path, 0) {
        Ok(directory) => directory,
        Err(error) if error.kind() == io::ErrorKind::NotFound => {
            let parent = path.parent().ok_or("invalid_update_root")?;
            let name = path.file_name().ok_or("invalid_update_root")?;
            let path = resolve_real_root(parent)?.join(name);
            ensure_dir(&path)?;
            open_root(&path, FILE_FLAG_OPEN_REPARSE_POINT).map_err(io_error)?
        }
        Err(error) => return Err(io_error(error)),
    };
    let metadata = directory.metadata().map_err(io_error)?;
    if !metadata.is_dir() || is_reparse(&metadata) {
        return Err("unsafe_update_directory".into());
    }
    let mut buffer = vec![0u16; 260];
    let path = loop {
        // Zero flags request a normalized path with a DOS volume name.
        let len = unsafe {
            GetFinalPathNameByHandleW(
                directory.as_raw_handle(),
                buffer.as_mut_ptr(),
                buffer.len() as u32,
                0,
            )
        } as usize;
        if len == 0 {
            return Err(io_error(io::Error::last_os_error()));
        }
        if len < buffer.len() {
            let prefix = [b'\\' as u16, b'\\' as u16, b'?' as u16, b'\\' as u16];
            let path = buffer[..len]
                .strip_prefix(&prefix)
                .ok_or("nonlocal_update_path")?;
            break PathBuf::from(OsString::from_wide(path));
        }
        buffer.resize(len + 1, 0);
    };
    let Some(Component::Prefix(prefix)) = path.components().next() else {
        return Err("nonlocal_update_path".into());
    };
    let Prefix::Disk(letter) = prefix.kind() else {
        return Err("nonlocal_update_path".into());
    };
    if !path.is_absolute() {
        return Err("nonlocal_update_path".into());
    }
    let drive = [u16::from(letter), b':' as u16, b'\\' as u16, 0];
    if !matches!(unsafe { GetDriveTypeW(drive.as_ptr()) }, 2 | 3 | 6) {
        return Err("nonlocal_update_volume".into());
    }
    if !safe_metadata(&path)?.is_some_and(|meta| meta.is_dir()) {
        return Err("unsafe_update_directory".into());
    }
    Ok(path)
}

pub fn safe_metadata(path: &Path) -> Result<Option<Metadata>, String> {
    let ancestors: Vec<_> = path.ancestors().skip(1).collect();
    for component in ancestors.into_iter().rev() {
        if component.as_os_str().is_empty() {
            continue;
        }
        // Path::ancestors yields "C:\" followed by "C:"; the latter is drive-relative.
        if !component.has_root()
            && component.components().count() == 1
            && matches!(
                component.components().next(),
                Some(std::path::Component::Prefix(_))
            )
        {
            continue;
        }
        match fs::symlink_metadata(component) {
            Ok(meta) if is_reparse(&meta) || !meta.is_dir() => {
                return Err("unsafe_update_parent".into())
            }
            Ok(_) => {}
            Err(e) if e.kind() == io::ErrorKind::NotFound => return Ok(None),
            Err(e) => return Err(io_error(e)),
        }
    }
    match fs::symlink_metadata(path) {
        Ok(meta) if is_reparse(&meta) => Err("unsafe_update_reparse_point".into()),
        Ok(meta) => Ok(Some(meta)),
        Err(e) if e.kind() == io::ErrorKind::NotFound => Ok(None),
        Err(e) => Err(io_error(e)),
    }
}

pub(crate) fn ensure_dir(path: &Path) -> Result<(), String> {
    if path.as_os_str().is_empty() {
        return Ok(());
    }
    if let Some(meta) = safe_metadata(path)? {
        return if meta.is_dir() {
            Ok(())
        } else {
            Err("unsafe_update_directory".into())
        };
    }
    if let Some(parent) = path.parent() {
        ensure_dir(parent)?;
    }
    match fs::create_dir(path) {
        Ok(()) => Ok(()),
        Err(e)
            if e.kind() == io::ErrorKind::AlreadyExists
                && safe_metadata(path)?.is_some_and(|m| m.is_dir()) =>
        {
            Ok(())
        }
        Err(e) => Err(io_error(e)),
    }
}

pub fn lock_exclusive(path: &Path, wait: Duration) -> Result<File, String> {
    if let Some(parent) = path.parent() {
        ensure_dir(parent)?;
    }
    safe_metadata(path)?;
    let file = OpenOptions::new()
        .read(true)
        .write(true)
        .create(true)
        .truncate(false)
        .custom_flags(FILE_FLAG_OPEN_REPARSE_POINT)
        .open(path)
        .map_err(io_error)?;
    checked_identity(&file)?;
    let deadline = Instant::now() + wait;
    loop {
        match file.try_lock() {
            Ok(()) => return Ok(file),
            Err(std::fs::TryLockError::WouldBlock) if Instant::now() < deadline => {
                std::thread::sleep(Duration::from_millis(20));
            }
            Err(std::fs::TryLockError::WouldBlock) => return Err("update_lock_busy".into()),
            Err(std::fs::TryLockError::Error(e)) => return Err(io_error(e)),
        }
    }
}

pub fn file_identity(path: &Path) -> Result<(u32, u32, u32), String> {
    checked_identity(&open_regular(path, false)?)
}

pub fn open_regular(path: &Path, write: bool) -> Result<File, String> {
    if !safe_metadata(path)?.is_some_and(|meta| meta.is_file()) {
        return Err("missing_update_file".into());
    }
    let file = OpenOptions::new()
        .read(true)
        .write(write)
        .custom_flags(FILE_FLAG_OPEN_REPARSE_POINT)
        .open(path)
        .map_err(io_error)?;
    checked_identity(&file)?;
    Ok(file)
}

fn checked_identity(file: &File) -> Result<(u32, u32, u32), String> {
    let mut info = BY_HANDLE_FILE_INFORMATION::default();
    if unsafe { GetFileInformationByHandle(file.as_raw_handle(), &mut info) } == 0 {
        return Err(io_error(io::Error::last_os_error()));
    }
    if info.nNumberOfLinks != 1 || info.dwFileAttributes & FILE_ATTRIBUTE_REPARSE_POINT != 0 {
        return Err("unsafe_update_file_identity".into());
    }
    Ok((
        info.dwVolumeSerialNumber,
        info.nFileIndexHigh,
        info.nFileIndexLow,
    ))
}

pub fn wide_path(path: &Path) -> Vec<u16> {
    path.as_os_str()
        .encode_wide()
        .chain(std::iter::once(0))
        .collect()
}

pub fn move_file(from: &Path, to: &Path, replace: bool) -> Result<(), String> {
    let flags = MOVEFILE_WRITE_THROUGH
        | if replace {
            MOVEFILE_REPLACE_EXISTING
        } else {
            0
        };
    let from = wide_path(from);
    let to = wide_path(to);
    move_with_retry(replace, || {
        if unsafe { MoveFileExW(from.as_ptr(), to.as_ptr(), flags) } == 0 {
            Err(io::Error::last_os_error())
        } else {
            Ok(())
        }
    })
    .map_err(io_error)
}

pub(crate) fn is_transient_file_error(error: &io::Error) -> bool {
    matches!(error.raw_os_error(), Some(5 | 32 | 33))
}

fn move_with_retry(replace: bool, mut move_once: impl FnMut() -> io::Result<()>) -> io::Result<()> {
    const STEP: Duration = Duration::from_millis(25);
    let deadline = Instant::now() + Duration::from_secs(1);
    loop {
        match move_once() {
            Err(error) if replace && is_transient_file_error(&error) => {
                let left = deadline.saturating_duration_since(Instant::now());
                if left.is_zero() {
                    return Err(error);
                }
                std::thread::sleep(STEP.min(left));
                if Instant::now() >= deadline {
                    return Err(error);
                }
            }
            result => return result,
        }
    }
}

pub fn write_atomic(path: &Path, bytes: &[u8]) -> Result<(), String> {
    let parent = path.parent().ok_or("invalid_update_path")?;
    ensure_dir(parent)?;
    safe_metadata(path)?;
    let temp = parent.join(format!(".update-{}.tmp", random_token().map_err(io_error)?));
    let mut file = OpenOptions::new()
        .create_new(true)
        .write(true)
        .open(&temp)
        .map_err(io_error)?;
    let result = file
        .write_all(bytes)
        .and_then(|()| file.sync_all())
        .map_err(io_error);
    drop(file);
    let result = result.and_then(|()| move_file(&temp, path, true));
    if result.is_err() {
        let _ = fs::remove_file(&temp);
    }
    result
}

pub fn write_json<T: Serialize>(path: &Path, value: &T) -> Result<(), String> {
    let bytes = serde_json::to_vec(value).map_err(|_| "update_json_encode_failed")?;
    write_atomic(path, &bytes)
}

pub fn read_json<T: DeserializeOwned>(path: &Path, limit: usize) -> Result<Option<T>, String> {
    if safe_metadata(path)?.is_none() {
        return Ok(None);
    }
    let file = open_regular(path, false)?;
    let mut bytes = Vec::new();
    file.take(limit as u64 + 1)
        .read_to_end(&mut bytes)
        .map_err(io_error)?;
    if bytes.len() > limit {
        return Err("update_json_too_large".into());
    }
    serde_json::from_slice(&bytes)
        .map(Some)
        .map_err(|_| "invalid_update_json".into())
}

fn io_error(error: io::Error) -> String {
    format!("update_io_{}", error.raw_os_error().unwrap_or_default())
}

fn epoch_seconds() -> i64 {
    SystemTime::now()
        .duration_since(SystemTime::UNIX_EPOCH)
        .unwrap_or_default()
        .as_secs() as i64
}

pub fn now_timestamp() -> String {
    timestamp_after(Duration::ZERO)
}

pub fn timestamp_after(delay: Duration) -> String {
    let epoch = epoch_seconds().saturating_add(delay.as_secs().min(i64::MAX as u64) as i64);
    format_timestamp(epoch)
}

fn format_timestamp(epoch: i64) -> String {
    let days = (epoch.div_euclid(86_400) + 719_162).clamp(0, days_before_year(10_000) - 1);
    let mut low = 1;
    let mut high = 10_000;
    while high - low > 1 {
        let middle = (low + high) / 2;
        if days_before_year(middle) <= days {
            low = middle;
        } else {
            high = middle;
        }
    }
    let year = low;
    let mut day = days - days_before_year(year);
    let mut month = 1;
    for length in month_lengths(year) {
        if day < length {
            break;
        }
        day -= length;
        month += 1;
    }
    let day = day + 1;
    let seconds = epoch.rem_euclid(86_400);
    let (hour, minute, second) = (seconds / 3_600, seconds / 60 % 60, seconds % 60);
    format!("{year:04}-{month:02}-{day:02}T{hour:02}:{minute:02}:{second:02}Z")
}

fn days_before_year(year: i64) -> i64 {
    let years = year - 1;
    years * 365 + years / 4 - years / 100 + years / 400
}

fn month_lengths(year: i64) -> [i64; 12] {
    let leap = year % 4 == 0 && (year % 100 != 0 || year % 400 == 0);
    [
        31,
        if leap { 29 } else { 28 },
        31,
        30,
        31,
        30,
        31,
        31,
        30,
        31,
        30,
        31,
    ]
}

pub fn timestamp_seconds(text: &str) -> Option<i64> {
    let core = text.strip_suffix('Z')?;
    let prefix = core.get(..19)?;
    if &prefix.as_bytes()[4..5] != b"-"
        || &prefix.as_bytes()[7..8] != b"-"
        || &prefix.as_bytes()[10..11] != b"T"
        || &prefix.as_bytes()[13..14] != b":"
        || &prefix.as_bytes()[16..17] != b":"
    {
        return None;
    }
    let fraction = core.get(19..)?;
    if !fraction.is_empty()
        && !fraction
            .strip_prefix('.')
            .is_some_and(|f| !f.is_empty() && f.bytes().all(|b| b.is_ascii_digit()))
    {
        return None;
    }
    let number = |start, end| -> Option<i64> {
        let value = prefix.get(start..end)?;
        value
            .bytes()
            .all(|b| b.is_ascii_digit())
            .then(|| value.parse().ok())
            .flatten()
    };
    let (year, month, day) = (number(0, 4)?, number(5, 7)?, number(8, 10)?);
    let (hour, minute, second) = (number(11, 13)?, number(14, 16)?, number(17, 19)?);
    let days_in_month = month_lengths(year);
    if year == 0
        || !(1..=12).contains(&month)
        || !(1..=days_in_month[month as usize - 1]).contains(&day)
        || hour > 23
        || minute > 59
        || second > 59
    {
        return None;
    }
    let days = days_before_year(year) - 719_162
        + days_in_month[..month as usize - 1].iter().sum::<i64>()
        + day
        - 1;
    Some(((days * 24 + hour) * 60 + minute) * 60 + second)
}

pub fn timestamp_millis(text: &str) -> Option<i64> {
    let seconds = timestamp_seconds(text)?;
    let fraction = text.strip_suffix('Z')?.get(20..).unwrap_or_default();
    let millis = fraction
        .bytes()
        .chain(std::iter::repeat(b'0'))
        .take(3)
        .fold(0, |value, digit| value * 10 + i64::from(digit - b'0'));
    Some(seconds * 1000 + millis)
}

#[cfg(test)]
mod tests {
    use super::*;
    const STAGE_ID: &str = "0123456789abcdef0123456789abcdef";

    fn manifest(version: &str) -> ManifestV1 {
        let tag = format!("v{version}");
        let name = format!("mcp-agent-hub-{version}-windows-x64-portable.exe");
        ManifestV1 {
            schema_version: 1,
            version: version.into(),
            tag: tag.clone(),
            channel: if Version::parse(version).unwrap().pre.is_empty() {
                UpdateChannel::Stable
            } else {
                UpdateChannel::Prerelease
            },
            platform: "windows-x64-portable".into(),
            published_at: "2026-12-08T00:00:00.123Z".into(),
            exe: ManifestExe {
                url: format!(
                    "https://github.com/theTd/mcp-agent-hub/releases/download/{tag}/{name}"
                ),
                name,
                bytes: 3,
                sha256: "0".repeat(64),
            },
        }
    }

    #[test]
    fn manifest_schema_rejects_duplicate_unknown_and_inconsistent_fields() {
        let original = serde_json::to_string(&manifest("2.0.0")).unwrap();
        assert!(ManifestV1::parse(&original).is_ok());
        for bad in [
            original.replacen('{', "{\"unknown\":0,", 1),
            original.replacen('{', "{\"schema_version\":1,", 1),
            original.replace("\"bytes\":3", "\"bytes\":3,\"bytes\":3"),
            original.replace("\"bytes\":3", "\"bytes\":536870913"),
            original.replace("2026-12-08", "2026-02-29"),
            original.replace("00.123Z", "00+00:00"),
            original.replace("\"stable\"", "\"prerelease\""),
            original.replace("2.0.0", "02.0.0"),
        ] {
            assert!(ManifestV1::parse(&bad).is_err(), "{bad}");
        }
    }

    #[test]
    fn semver_precedence_channels_and_failed_version_keys_do_not_use_build_metadata() {
        let version = |version: &str| Version::parse(version).unwrap();
        let mut failures = BTreeMap::new();
        let current = version("2.1.0+old");
        assert!(!is_eligible(
            &version("2.1.0+new"),
            &current,
            UpdateChannel::Stable,
            &failures,
            &[],
        ));
        assert!(!is_eligible(
            &version("2.1.0-rc.5"),
            &current,
            UpdateChannel::Prerelease,
            &failures,
            &[],
        ));
        assert!(!is_eligible(
            &version("2.2.0-rc.1"),
            &current,
            UpdateChannel::Stable,
            &failures,
            &[],
        ));
        assert!(is_eligible(
            &version("2.2.0-rc.1"),
            &current,
            UpdateChannel::Prerelease,
            &failures,
            &[],
        ));
        assert!(is_eligible(
            &version("2.2.0"),
            &current,
            UpdateChannel::Prerelease,
            &failures,
            &[],
        ));
        let remote = version("2.2.0-rc.1+old");
        failures.insert(
            strip_build_metadata(&remote),
            FailedVersionRecord {
                sha256: "0".repeat(64),
                code: "trial_failed".into(),
                restart_id: None,
                failed_at: now_timestamp(),
            },
        );
        assert!(!is_eligible(
            &version("2.2.0-rc.1+new"),
            &current,
            UpdateChannel::Prerelease,
            &failures,
            &[],
        ));
        assert!(is_eligible(
            &version("2.2.0-rc.2"),
            &current,
            UpdateChannel::Prerelease,
            &failures,
            &[],
        ));
    }

    #[test]
    fn timestamp_round_trips_with_calendar_and_fraction_validation() {
        for stamp in [
            "1970-01-01T00:00:00Z",
            "1969-12-31T23:59:59Z",
            "2000-02-29T03:04:05Z",
            "2100-03-01T00:00:00Z",
        ] {
            assert_eq!(format_timestamp(timestamp_seconds(stamp).unwrap()), stamp);
        }
        assert_eq!(timestamp_seconds("1970-01-01T00:00:00.123Z"), Some(0));
        assert_eq!(timestamp_seconds("2100-02-29T03:04:05Z"), None);
        assert_eq!(timestamp_seconds("2026-12-01T24:00:00Z"), None);
    }

    #[test]
    fn apply_lock_excludes_another_handle_without_blocking_state_updates() {
        let dir = tempfile::tempdir().unwrap();
        let a = UpdateStore::new(dir.path()).unwrap();
        let b = UpdateStore::new(dir.path()).unwrap();
        let lock = a.lock_apply().unwrap();
        assert_eq!(b.lock_apply().unwrap_err(), "update_lock_busy");
        b.modify_state(|state| {
            state.consecutive_failures = 2;
            Ok(())
        })
        .unwrap();
        assert_eq!(a.load_state().unwrap().consecutive_failures, 2);
        drop(lock);
        assert!(b.lock_apply().is_ok());
    }

    fn create_junction(junction: &Path, target: &Path) {
        let output = std::process::Command::new("cmd.exe")
            .args(["/D", "/C", "mklink", "/J"])
            .arg(junction)
            .arg(target)
            .output()
            .unwrap();
        assert!(output.status.success(), "{output:?}");
    }

    #[test]
    fn relocated_update_store_accepts_its_parent_junction_and_rejects_inner_junctions() {
        let dir = tempfile::tempdir().unwrap();
        let target = dir.path().join("relocated");
        fs::create_dir(&target).unwrap();
        let alias = dir.path().join("portable-base");
        create_junction(&alias, &target);
        let store = UpdateStore::new(&alias.join("portable")).unwrap();
        assert_eq!(
            store.portable_root(),
            resolve_real_root(&target).unwrap().join("portable")
        );
        let _lock = store.lock_apply().unwrap();
        let state_path = store.updates_dir().join("state.json");
        write_atomic(&state_path, b"1").unwrap();
        write_atomic(&state_path, b"2").unwrap();
        assert_eq!(read_json::<u8>(&state_path, 32).unwrap(), Some(2));

        let inner = store.updates_dir().join("downloads");
        create_junction(&inner, &target);
        assert_eq!(
            lock_exclusive(&inner.join("download.lock"), Duration::ZERO).unwrap_err(),
            "unsafe_update_reparse_point"
        );
        assert_eq!(
            read_json::<u8>(&inner.join("state.json"), 32).unwrap_err(),
            "unsafe_update_parent"
        );
        assert_eq!(
            write_atomic(&inner.join("state.json"), b"3").unwrap_err(),
            "unsafe_update_reparse_point"
        );
        assert!(!target.join("state.json").exists());
        fs::remove_dir(inner).unwrap();
        fs::remove_dir(alias).unwrap();
    }

    #[test]
    fn replacing_move_retries_access_sharing_and_lock_errors() {
        for code in [5, 32, 33] {
            let mut attempts = 0;
            move_with_retry(true, || {
                attempts += 1;
                if attempts == 1 {
                    return Err(io::Error::from_raw_os_error(code));
                }
                Ok(())
            })
            .unwrap();
            assert_eq!(attempts, 2);

            let error =
                move_with_retry(false, || Err(io::Error::from_raw_os_error(code))).unwrap_err();
            assert_eq!(error.raw_os_error(), Some(code));
        }
        let mut attempts = 0;
        let error = move_with_retry(true, || {
            attempts += 1;
            Err(io::Error::from_raw_os_error(2))
        })
        .unwrap_err();
        assert_eq!(error.raw_os_error(), Some(2));
        assert_eq!(attempts, 1);
    }

    #[test]
    fn atomic_write_replaces_a_file_after_a_reader_releases_it() {
        use windows_sys::Win32::Storage::FileSystem::{FILE_SHARE_READ, FILE_SHARE_WRITE};
        let dir = tempfile::tempdir().unwrap();
        let store = UpdateStore::new(dir.path()).unwrap();
        let path = store.updates_dir().join("state.json");
        write_atomic(&path, b"1").unwrap();
        let reader = OpenOptions::new()
            .read(true)
            .share_mode(FILE_SHARE_READ | FILE_SHARE_WRITE)
            .open(&path)
            .unwrap();
        let release = std::thread::spawn(move || {
            std::thread::sleep(Duration::from_millis(150));
            drop(reader);
        });
        let result = write_atomic(&path, b"2");
        release.join().unwrap();
        result.unwrap();
        assert_eq!(read_json::<u8>(&path, 32).unwrap(), Some(2));
    }

    #[test]
    fn skipped_versions_migrate_and_keep_the_latest_distinct_keys() {
        let dir = tempfile::tempdir().unwrap();
        let store = UpdateStore::new(dir.path()).unwrap();
        let path = store.updates_dir().join("state.json");
        let mut state = serde_json::to_value(UpdateState::default()).unwrap();
        assert!(state.get("skipped_versions").is_none());
        let mut history: Vec<_> = (0..70).map(|n| format!("{n}.0.0")).collect();
        history.extend([
            " v2.3.4-RC.1+build.8 ".into(),
            "2.3.4-rc.1".into(),
            "v0.0.0".into(),
            "2.3.4-RC.1+again".into(),
            "vv2.3.4".into(),
            "18446744073709551616.0.0".into(),
            format!("2.3.4-{}", "a".repeat(251)),
        ]);
        state["skipped_versions"] = serde_json::json!(history);
        write_json(&path, &state).unwrap();
        let loaded = store.load_state().unwrap();
        assert_eq!(loaded.skipped_versions.len(), 64);
        assert_eq!(loaded.skipped_versions.first().unwrap(), "9.0.0");
        assert_eq!(
            loaded.skipped_versions[61..],
            ["2.3.4-rc.1", "0.0.0", "2.3.4-RC.1"]
        );
        assert!(!is_eligible(
            &Version::parse("2.3.4-RC.1+another").unwrap(),
            &Version::new(1, 0, 0),
            UpdateChannel::Prerelease,
            &loaded.failed_versions,
            &loaded.skipped_versions,
        ));
        store.modify_state(|_| Ok(())).unwrap();
        let written = read_json::<UpdateState>(&path, MAX_STATE_BYTES)
            .unwrap()
            .unwrap();
        assert_eq!(written.skipped_versions, loaded.skipped_versions);

        state["skipped_versions"] = serde_json::json!("2.3.4");
        write_json(&path, &state).unwrap();
        assert!(store.load_state().is_err());
    }

    #[test]
    fn promotion_rechecks_skip_before_moving_the_download() {
        let dir = tempfile::tempdir().unwrap();
        let store = UpdateStore::new(dir.path()).unwrap();
        let (part, exe) = store.download_paths(STAGE_ID).unwrap();
        fs::write(&part, b"candidate").unwrap();
        store
            .modify_state(|state| {
                state.skipped_versions.push("v2.0.0+older".into());
                Ok(())
            })
            .unwrap();
        assert_eq!(
            store.promote_download(STAGE_ID, manifest("2.0.0")),
            Err("staging_no_longer_eligible".into())
        );
        assert!(part.is_file());
        assert!(!exe.exists());
    }

    #[test]
    fn status_projection_has_only_bridge_fields_and_disables_apply_on_corrupt_state() {
        let dir = tempfile::tempdir().unwrap();
        let store = UpdateStore::new(dir.path()).unwrap();
        store
            .modify_state(|state| {
                state.discovered = Some(manifest("2.0.0"));
                state.staged = Some(StagedUpdate {
                    id: STAGE_ID.into(),
                    manifest: manifest("2.0.0"),
                    verified_at: now_timestamp(),
                });
                state.last_error = Some(UpdateErrorRecord {
                    code: "https://invalid/path?token=secret".into(),
                    at: now_timestamp(),
                });
                Ok(())
            })
            .unwrap();
        let status = || {
            let state = store.status_state();
            store
                .write_status(&state.status_fields(
                    STAGE_ID,
                    "1.0.0",
                    state.discovered.as_ref().map(|m| m.version.as_str()),
                    state.staged.as_ref(),
                    true,
                ))
                .unwrap();
        };
        status();
        let path = store.updates_dir().join("status.json");
        let read = || {
            read_json::<serde_json::Value>(&path, 16384)
                .unwrap()
                .unwrap()
        };
        let value = read();
        assert_eq!(value["skipped_versions"], serde_json::json!([]));
        assert_eq!(value["available_version"], "2.0.0");
        assert_eq!(value["stage_id"], STAGE_ID);
        assert_eq!(value["auto_apply_eligible"], true);
        assert_eq!(value["error_code"], serde_json::Value::Null);
        assert!(!value.to_string().contains("secret"));
        fs::write(
            store.updates_dir().join("state.json"),
            r#"{"schema_version":17}"#,
        )
        .unwrap();
        assert!(store.load_state().is_err());
        assert!(store.modify_state(|_| Ok(())).is_err());
        status();
        let value = read();
        assert_eq!(value["activity"], "recovery_required");
        assert_eq!(value["auto_apply_eligible"], false);
        assert!(store.startup_hygiene().is_err());
    }

    #[test]
    fn cache_caps_age_and_number_of_entries() {
        let dir = tempfile::tempdir().unwrap();
        let store = UpdateStore::new(dir.path()).unwrap();
        let mut entry = CacheEntry {
            schema_version: 1,
            url: "https://github.com/example".into(),
            etag: None,
            body: "{}".into(),
            next_url: None,
            stored_at: "1970-01-01T00:00:00Z".into(),
        };
        store.write_cache(&entry, MAX_MANIFEST_BYTES).unwrap();
        assert!(store.load_cache(&entry.url, MAX_MANIFEST_BYTES).is_none());
        entry.stored_at = now_timestamp();
        entry.body = " ".repeat(MAX_MANIFEST_BYTES + 1);
        assert!(store.write_cache(&entry, MAX_MANIFEST_BYTES).is_err());
        entry.body = "{}".into();
        for page in 1..=34 {
            entry.url = format!("https://api.github.com/releases?page={page}");
            store.write_cache(&entry, MAX_API_BYTES).unwrap();
        }
        assert_eq!(
            fs::read_dir(store.updates_dir().join("cache"))
                .unwrap()
                .count(),
            32
        );
        assert!(store.load_cache(&entry.url, MAX_API_BYTES).is_some());
    }

    #[test]
    fn hygiene_skips_reparse_points_and_keeps_the_active_stage() {
        let dir = tempfile::tempdir().unwrap();
        let store = UpdateStore::new(dir.path()).unwrap();
        let (active, exe) = store.download_paths(STAGE_ID).unwrap();
        fs::write(active, b"app").unwrap();
        store.promote_download(STAGE_ID, manifest("2.0.0")).unwrap();
        let old = "f".repeat(32);
        let (old, _) = store.download_paths(&old).unwrap();
        fs::write(&old, b"old").unwrap();
        let age =
            fs::FileTimes::new().set_modified(SystemTime::now() - DAY - Duration::from_secs(60));
        File::options()
            .write(true)
            .open(&old)
            .unwrap()
            .set_times(age)
            .unwrap();
        File::options()
            .write(true)
            .open(&exe)
            .unwrap()
            .set_times(age)
            .unwrap();

        let outside = dir.path().join("outside");
        let junction = store.updates_dir().join("downloads").join("elsewhere");
        fs::create_dir(&outside).unwrap();
        fs::write(outside.join("keep.exe"), b"keep").unwrap();
        create_junction(&junction, &outside);
        assert!(safe_metadata(&junction.join("keep.exe")).is_err());

        store.startup_hygiene().unwrap();
        assert!(exe.is_file());
        assert!(!old.exists());
        assert!(outside.join("keep.exe").is_file());
        fs::remove_dir(junction).unwrap();
    }
}
