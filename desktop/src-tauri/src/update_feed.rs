//! HTTPS-only discovery and verification for portable desktop releases.
#![allow(dead_code)] // Called by the desktop update coordinator in Wave 2A.

use std::collections::{BTreeMap, HashSet};
use std::io::Read;
use std::path::Path;
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

use reqwest::header::{
    HeaderMap, ACCEPT, ACCEPT_ENCODING, CONTENT_LENGTH, ETAG, IF_NONE_MATCH, LINK, LOCATION,
    RETRY_AFTER,
};
use reqwest::{Client, Response, StatusCode, Url};
use semver::Version;
use serde::Deserialize;
use sha2::{Digest, Sha256};
use tokio::io::AsyncWriteExt;

use crate::update_helper::PinnedExe;
use crate::update_store::{
    is_eligible, is_excluded, new_update_id, now_timestamp, strip_build_metadata, timestamp_after,
    timestamp_seconds, wide_path, CacheEntry, CheckResult, DownloadProgress, FailedVersionRecord,
    ManifestV1, StagedUpdate, UpdateActivity, UpdateChannel, UpdateErrorRecord, UpdateState,
    UpdateStore, MAX_API_BYTES, MAX_EXE_BYTES, MAX_MANIFEST_BYTES,
};
use crate::windows_process::{self, HubJob};

const RELEASES: &str = "/theTd/mcp-agent-hub/releases";
const RELEASES_API: &str = "/repos/theTd/mcp-agent-hub/releases";
const STABLE_ALIAS: &str = "/theTd/mcp-agent-hub/releases/latest/download/latest.json";
const MAX_REDIRECTS: usize = 5;
const MAX_PAGES: usize = 100;
const DISK_RESERVE: u64 = 64 * 1024 * 1024;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct FeedError {
    pub code: &'static str,
    pub transient: bool,
    pub retry_after: Option<Duration>,
    trust_failure: bool,
}

impl FeedError {
    fn permanent(code: &'static str) -> Self {
        Self {
            code,
            transient: false,
            retry_after: None,
            trust_failure: false,
        }
    }

    fn transient(code: &'static str) -> Self {
        Self {
            transient: true,
            ..Self::permanent(code)
        }
    }

    fn trust(code: &'static str) -> Self {
        Self {
            trust_failure: true,
            ..Self::permanent(code)
        }
    }

    fn local(error: String) -> Self {
        Self::permanent(match error.as_str() {
            "update_lock_busy" => "update_lock_busy",
            "update_check_suspended" => "update_check_suspended",
            "download_no_longer_eligible" => "download_no_longer_eligible",
            "staging_no_longer_eligible" => "staging_no_longer_eligible",
            _ => "update_store_failed",
        })
    }
}

impl std::fmt::Display for FeedError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(self.code)
    }
}

impl std::error::Error for FeedError {}

#[derive(Debug, Clone, Default)]
pub struct FeedPolicy {
    #[cfg(test)]
    loopback: Option<Url>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum Role {
    StableAlias,
    Manifest,
    Api,
    Exe,
}

impl FeedPolicy {
    pub fn production() -> Self {
        Self::default()
    }

    #[cfg(test)]
    pub fn loopback_for_test(port: u16) -> Self {
        Self {
            loopback: Some(Url::parse(&format!("http://127.0.0.1:{port}")).unwrap()),
        }
    }

    fn url(&self, host: &str, path: &str) -> Url {
        #[cfg(test)]
        if let Some(loopback) = &self.loopback {
            return loopback.join(path).expect("constant release URL path");
        }
        Url::parse(&format!("https://{host}{path}")).expect("constant release URL origin")
    }

    fn stable_url(&self) -> Url {
        self.url("github.com", STABLE_ALIAS)
    }

    fn tag_url(&self, tag: &str, file: &str) -> Url {
        // The publisher percent-encodes SemVer's build metadata separator.
        self.url(
            "github.com",
            &format!(
                "{RELEASES}/download/{}/{}",
                tag.replace('+', "%2B"),
                file.replace('+', "%2B")
            ),
        )
    }

    fn api_url(&self) -> Url {
        self.url(
            "api.github.com",
            &format!("{RELEASES_API}?per_page=100&page=1"),
        )
    }

    fn accepts_origin(&self, url: &Url, host: &str) -> bool {
        #[cfg(test)]
        if let Some(loopback) = &self.loopback {
            return url.origin() == loopback.origin();
        }
        url.scheme() == "https"
            && url.port_or_known_default() == Some(443)
            && url.host_str() == Some(host)
    }

    fn is_cdn(&self, url: &Url) -> bool {
        #[cfg(test)]
        if self.loopback.is_some() {
            return self.accepts_origin(url, "") && url.path().starts_with("/cdn/");
        }
        self.accepts_origin(url, "release-assets.githubusercontent.com")
            || self.accepts_origin(url, "objects.githubusercontent.com")
    }

    pub fn validate_manifest_url(&self, raw: &str) -> Result<Url, FeedError> {
        let url = parse_url(raw)?;
        self.validate(&url, Role::Manifest)?;
        let canonical = if url.path() == STABLE_ALIAS {
            self.stable_url()
        } else {
            self.tag_url(
                &tag_from_path(url.path()).ok_or_else(unsafe_url)?,
                "latest.json",
            )
        };
        if raw != canonical.as_str() {
            return Err(unsafe_url());
        }
        Ok(url)
    }

    fn validate(&self, url: &Url, role: Role) -> Result<(), FeedError> {
        if !url.username().is_empty() || url.password().is_some() || url.fragment().is_some() {
            return Err(unsafe_url());
        }
        let allowed = match role {
            Role::Api => self.accepts_origin(url, "api.github.com") && valid_api_page(url),
            Role::StableAlias => {
                self.accepts_origin(url, "github.com")
                    && url.path() == STABLE_ALIAS
                    && url.query().is_none()
            }
            Role::Manifest => {
                self.accepts_origin(url, "github.com")
                    && url.query().is_none()
                    && (url.path() == STABLE_ALIAS
                        || tag_from_path(url.path()).is_some_and(|tag| {
                            self.tag_url(&tag, "latest.json").path() == url.path()
                        }))
            }
            Role::Exe => {
                self.accepts_origin(url, "github.com")
                    && url.query().is_none()
                    && tag_download(url.path()).is_some_and(|(tag, file)| {
                        self.tag_url(
                            &tag,
                            &format!("mcp-agent-hub-{}-windows-x64-portable.exe", &tag[1..]),
                        )
                        .path()
                            == url.path()
                            && file.ends_with(".exe")
                    })
            }
        };
        if allowed {
            Ok(())
        } else {
            Err(unsafe_url())
        }
    }

    fn validate_manifest_asset(&self, manifest: &ManifestV1) -> Result<Url, FeedError> {
        let canonical = self.tag_url(&manifest.tag, &manifest.exe.name);
        if manifest.exe.url != canonical.as_str() {
            return Err(unsafe_url());
        }
        Ok(canonical)
    }
}

fn unsafe_url() -> FeedError {
    FeedError::permanent("unsafe_update_url")
}

fn parse_url(text: &str) -> Result<Url, FeedError> {
    // URL normalisation can erase empty userinfo and path dot segments. Reject raw authority
    // userinfo before parsing, including an empty user name.
    let (_, authority_and_path) = text.split_once("://").ok_or_else(unsafe_url)?;
    let authority = authority_and_path
        .split(['/', '?', '#'])
        .next()
        .unwrap_or_default();
    if authority.contains('@')
        || text.contains('\\')
        || text
            .bytes()
            .any(|b| b.is_ascii_whitespace() || b.is_ascii_control())
    {
        return Err(unsafe_url());
    }
    Url::parse(text).map_err(|_| unsafe_url())
}

fn tag_download(path: &str) -> Option<(String, &str)> {
    let (tag, file) = path
        .strip_prefix(RELEASES)?
        .strip_prefix("/download/")?
        .split_once('/')?;
    let tag = tag.replace("%2B", "+");
    Version::parse(tag.strip_prefix('v')?).ok()?;
    Some((tag, file))
}

fn tag_from_path(path: &str) -> Option<String> {
    tag_download(path)
        .filter(|(_, file)| *file == "latest.json")
        .map(|(tag, _)| tag)
}

fn api_page(url: &Url) -> Option<u32> {
    if url.path() != RELEASES_API {
        return None;
    }
    let mut page = None;
    let mut per_page = false;
    for (key, value) in url.query_pairs() {
        match key.as_ref() {
            "page" if page.is_none() => {
                page = Some(
                    value
                        .parse::<u32>()
                        .ok()
                        .filter(|page| *page > 0 && page.to_string() == value)?,
                );
            }
            "per_page" if !per_page && value == "100" => per_page = true,
            _ => return None,
        }
    }
    page.filter(|_| per_page)
}

fn valid_api_page(url: &Url) -> bool {
    api_page(url).is_some()
}

pub struct UpdateFeed {
    client: Client,
    policy: FeedPolicy,
}

impl UpdateFeed {
    pub fn new(policy: FeedPolicy) -> Result<Self, FeedError> {
        let builder = Client::builder()
            .use_native_tls()
            .min_tls_version(reqwest::tls::Version::TLS_1_2)
            .connect_timeout(Duration::from_secs(10))
            .read_timeout(Duration::from_secs(20))
            .user_agent(concat!("mcp-agent-hub/", env!("CARGO_PKG_VERSION")))
            .redirect(reqwest::redirect::Policy::none());
        #[cfg(test)]
        let builder = if policy.loopback.is_some() {
            builder.proxy(reqwest::Proxy::custom(|_| None::<Url>))
        } else {
            builder
        };
        let client = builder
            .build()
            .map_err(|_| FeedError::permanent("update_client_failed"))?;
        Ok(Self { client, policy })
    }

    /// Run a discovery cycle and record its schedule and manual-check feedback.
    pub async fn check_for_updates(
        &self,
        store: &UpdateStore,
        current: &Version,
        config: &crate::hub_config::UpdaterConfig,
        manual: bool,
        usable_stage: impl Fn(&UpdateState) -> Result<bool, String>,
        log_cleanup_error: impl Fn(String),
    ) -> Result<Option<ManifestV1>, FeedError> {
        let _apply = store.lock_apply().map_err(FeedError::local)?;
        let _download = store.lock_download().map_err(FeedError::local)?;
        let take_unusable = |state: &mut UpdateState| {
            // A failed metadata read leaves the stage in place for the next check.
            if state.staged.is_some() && matches!(usable_stage(state), Ok(false)) {
                state.staged.take().map(|stage| stage.id)
            } else {
                None
            }
        };
        let unlink = |id: Option<String>| {
            if let Some(id) = id {
                if let Err(error) = store.remove_staged_download(&id) {
                    log_cleanup_error(error);
                }
            }
        };
        let (failed, skipped) = store
            .modify_state_then(
                |state| {
                    if state.active_attempt.is_some()
                        || state.activity == UpdateActivity::RecoveryRequired
                    {
                        return Err("update_check_suspended".into());
                    }
                    let detached = take_unusable(state);
                    state.activity = UpdateActivity::Checking;
                    state.progress = None;
                    state.last_check_result = None;
                    Ok((
                        (
                            state.failed_versions.clone(),
                            state.skipped_versions.clone(),
                            detached,
                        ),
                        true,
                    ))
                },
                |(failed, skipped, detached)| {
                    unlink(detached);
                    (failed, skipped)
                },
            )
            .map_err(FeedError::local)?;
        let result = self
            .discover(
                store,
                current,
                config.update_channel,
                &failed,
                &skipped,
                config.update_feed_url.as_deref(),
            )
            .await;
        store
            .modify_state_then(
                |state| {
                    if state.active_attempt.is_some()
                        || state.activity == UpdateActivity::RecoveryRequired
                    {
                        return Ok((None, false));
                    }
                    let interval =
                        Duration::from_secs(u64::from(config.update_check_interval_minutes) * 60);
                    state.last_check_at = Some(now_timestamp());
                    let mut detached = None;
                    let delay = match &result {
                        Ok(candidate) => {
                            detached = take_unusable(state);
                            state.discovered.clone_from(candidate);
                            state.last_check_result = if candidate.is_some() {
                                Some(CheckResult::Available)
                            } else if manual && state.staged.is_none() {
                                Some(CheckResult::UpToDate)
                            } else {
                                None
                            };
                            state.consecutive_failures = 0;
                            state.last_error = None;
                            state.activity = if state.staged.is_some() {
                                UpdateActivity::Staged
                            } else if candidate.is_some() {
                                UpdateActivity::Available
                            } else {
                                UpdateActivity::Idle
                            };
                            interval
                        }
                        Err(error) => {
                            state.last_check_result = Some(CheckResult::Failed);
                            state.last_error = Some(UpdateErrorRecord {
                                code: error.code.into(),
                                at: now_timestamp(),
                            });
                            if error.transient {
                                state.activity = UpdateActivity::Backoff;
                                state.consecutive_failures =
                                    state.consecutive_failures.saturating_add(1);
                                backoff_delay(state.consecutive_failures)
                                    .max(error.retry_after.unwrap_or_default())
                            } else {
                                state.activity = UpdateActivity::Failed;
                                interval
                            }
                        }
                    };
                    state.next_check_at = Some(timestamp_after(delay));
                    Ok((detached, true))
                },
                unlink,
            )
            .map_err(FeedError::local)?;
        result
    }

    pub async fn discover(
        &self,
        store: &UpdateStore,
        current: &Version,
        channel: UpdateChannel,
        failed: &BTreeMap<String, FailedVersionRecord>,
        skipped: &[String],
        override_url: Option<&str>,
    ) -> Result<Option<ManifestV1>, FeedError> {
        let stable = self.policy.stable_url();
        let override_url = override_url
            .map(|raw| self.policy.validate_manifest_url(raw))
            .transpose()?;
        let mut best = None;
        if let Some(url) = override_url.as_ref().filter(|url| **url != stable) {
            if let Some(candidate) = self.fetch_manifest(store, url.clone()).await? {
                if channel == UpdateChannel::Prerelease
                    || candidate.channel == UpdateChannel::Stable
                {
                    consider(&mut best, candidate, current, channel, failed, skipped)?;
                } else {
                    return Err(FeedError::permanent("invalid_manifest_channel"));
                }
            }
        }
        if override_url.as_ref().is_none_or(|url| *url == stable)
            || channel == UpdateChannel::Prerelease
        {
            if let Some(candidate) = self.fetch_manifest(store, stable).await? {
                if candidate.channel != UpdateChannel::Stable {
                    return Err(FeedError::permanent("invalid_manifest_channel"));
                }
                consider(&mut best, candidate, current, channel, failed, skipped)?;
            }
        }
        if channel == UpdateChannel::Prerelease {
            let mut next = Some(self.policy.api_url());
            let mut seen = HashSet::new();
            let mut tags = HashSet::new();
            while let Some(page) = next {
                if seen.len() == MAX_PAGES || !seen.insert(page.clone()) {
                    return Err(FeedError::permanent("invalid_release_pagination"));
                }
                let (releases, next_url) = self.fetch_page(store, page).await?;
                next = next_url;
                for release in releases {
                    if release.draft
                        || !release.prerelease
                        || release
                            .published_at
                            .as_deref()
                            .and_then(timestamp_seconds)
                            .is_none()
                    {
                        continue;
                    }
                    let Some(version) = release
                        .tag_name
                        .strip_prefix('v')
                        .and_then(|tag| Version::parse(tag).ok())
                    else {
                        continue;
                    };
                    if version.pre.is_empty()
                        || !is_eligible(&version, current, channel, failed, skipped)
                        || best
                            .as_ref()
                            .is_some_and(|(_, v)| version.cmp_precedence(v).is_lt())
                        || !tags.insert(release.tag_name.clone())
                    {
                        continue;
                    }
                    let url = self.policy.tag_url(&release.tag_name, "latest.json");
                    if let Some(manifest) = self.fetch_manifest(store, url).await? {
                        consider(&mut best, manifest, current, channel, failed, skipped)?;
                    }
                }
            }
        }
        Ok(best.map(|(manifest, _)| manifest))
    }

    async fn fetch_manifest(
        &self,
        store: &UpdateStore,
        url: Url,
    ) -> Result<Option<ManifestV1>, FeedError> {
        let role = if url.path() == STABLE_ALIAS {
            Role::StableAlias
        } else {
            Role::Manifest
        };
        let (response, key, cached, expected_tag) = self.request(store, url, role).await?;
        if response.status() == StatusCode::NOT_FOUND {
            return Ok(None);
        }
        let parsed = |body: &str| -> Result<ManifestV1, FeedError> {
            let manifest =
                ManifestV1::parse(body).map_err(|_| FeedError::permanent("invalid_manifest"))?;
            if expected_tag.as_ref() != Some(&manifest.tag) {
                return Err(FeedError::permanent("manifest_tag_mismatch"));
            }
            self.policy.validate_manifest_asset(&manifest)?;
            Ok(manifest)
        };
        if response.status() == StatusCode::NOT_MODIFIED {
            return parsed(
                &cached
                    .ok_or_else(|| FeedError::transient("missing_update_cache"))?
                    .body,
            )
            .map(Some);
        }
        check_status(&response)?;
        let etag = header(response.headers(), ETAG);
        let body = read_text(response, MAX_MANIFEST_BYTES).await?;
        let manifest = parsed(&body)?;
        store
            .write_cache(
                &CacheEntry {
                    schema_version: 1,
                    url: key.to_string(),
                    etag,
                    body,
                    next_url: None,
                    stored_at: now_timestamp(),
                },
                MAX_MANIFEST_BYTES,
            )
            .map_err(FeedError::local)?;
        Ok(Some(manifest))
    }

    async fn fetch_page(
        &self,
        store: &UpdateStore,
        url: Url,
    ) -> Result<(Vec<Release>, Option<Url>), FeedError> {
        let (response, key, cached, _) = self.request(store, url, Role::Api).await?;
        if response.status() == StatusCode::NOT_MODIFIED {
            let entry = cached.ok_or_else(|| FeedError::transient("missing_update_cache"))?;
            let next = entry.next_url.as_deref().map(parse_url).transpose()?;
            self.validate_next(&key, next.as_ref())?;
            return Ok((parse_page(&entry.body)?, next));
        }
        check_status(&response)?;
        let next = next_link(response.headers())?;
        self.validate_next(&key, next.as_ref())?;
        let etag = header(response.headers(), ETAG);
        let body = read_text(response, MAX_API_BYTES).await?;
        let releases = parse_page(&body)?;
        store
            .write_cache(
                &CacheEntry {
                    schema_version: 1,
                    url: key.to_string(),
                    etag,
                    body,
                    next_url: next.as_ref().map(ToString::to_string),
                    stored_at: now_timestamp(),
                },
                MAX_API_BYTES,
            )
            .map_err(FeedError::local)?;
        Ok((releases, next))
    }

    fn validate_next(&self, current: &Url, next: Option<&Url>) -> Result<(), FeedError> {
        if let Some(next) = next {
            self.policy.validate(next, Role::Api)?;
            if api_page(next) <= api_page(current) {
                return Err(FeedError::permanent("invalid_release_pagination"));
            }
        }
        Ok(())
    }

    async fn request(
        &self,
        store: &UpdateStore,
        initial: Url,
        role: Role,
    ) -> Result<(Response, Url, Option<CacheEntry>, Option<String>), FeedError> {
        self.policy.validate(&initial, role)?;
        let mut url = initial.clone();
        let mut cache_key = initial;
        let mut expected_tag = tag_from_path(url.path());
        let mut redirects = 0;
        let mut repeated_304 = false;
        loop {
            let cached = if role == Role::Api {
                store
                    .load_cache(cache_key.as_str(), MAX_API_BYTES)
                    .filter(|entry| {
                        parse_page(&entry.body).is_ok()
                            && entry.next_url.as_deref().is_none_or(|next| {
                                parse_url(next).is_ok_and(|next| {
                                    self.validate_next(&cache_key, Some(&next)).is_ok()
                                })
                            })
                    })
            } else if matches!(role, Role::StableAlias | Role::Manifest) && expected_tag.is_some() {
                store
                    .load_cache(cache_key.as_str(), MAX_MANIFEST_BYTES)
                    .filter(|entry| {
                        ManifestV1::parse(&entry.body).is_ok_and(|manifest| {
                            Some(&manifest.tag) == expected_tag.as_ref()
                                && self.policy.validate_manifest_asset(&manifest).is_ok()
                        })
                    })
            } else {
                None
            };
            let mut request = self
                .client
                .get(url.clone())
                .header(ACCEPT_ENCODING, "identity")
                .timeout(if role == Role::Exe {
                    Duration::from_secs(900)
                } else {
                    Duration::from_secs(30)
                });
            if role == Role::Api {
                request = request.header(ACCEPT, "application/vnd.github+json");
            }
            let etag = (!repeated_304 && !self.policy.is_cdn(&url))
                .then(|| cached.as_ref().and_then(|entry| entry.etag.as_deref()))
                .flatten()
                .and_then(|value| reqwest::header::HeaderValue::from_str(value).ok());
            let sent_etag = etag.is_some();
            if let Some(etag) = etag {
                request = request.header(IF_NONE_MATCH, etag);
            }
            let response = request
                .send()
                .await
                .map_err(|_| FeedError::transient("update_network_failed"))?;
            let status = response.status();
            if status == StatusCode::NOT_MODIFIED && !sent_etag && role != Role::Exe {
                if repeated_304 {
                    return Err(FeedError::transient("missing_update_cache"));
                }
                repeated_304 = true;
                continue;
            }
            if !matches!(status.as_u16(), 301 | 302 | 303 | 307 | 308) {
                return Ok((response, cache_key, cached, expected_tag));
            }
            if redirects >= MAX_REDIRECTS {
                return Err(FeedError::permanent("too_many_update_redirects"));
            }
            redirects += 1;
            let location = response
                .headers()
                .get(LOCATION)
                .and_then(|value| value.to_str().ok())
                .ok_or_else(unsafe_url)?;
            let next = if location.contains("://") {
                parse_url(location)?
            } else if location.starts_with('/')
                && !location.starts_with("//")
                && !location.contains('\\')
            {
                url.join(location).map_err(|_| unsafe_url())?
            } else {
                return Err(unsafe_url());
            };
            if self.policy.is_cdn(&next) {
                // A signed CDN URL stays in memory. Every hop still gets an exact origin check.
                if role == Role::Api
                    || (role != Role::Exe && expected_tag.is_none())
                    || !next.username().is_empty()
                    || next.password().is_some()
                    || next.fragment().is_some()
                {
                    return Err(unsafe_url());
                }
            } else {
                if self.policy.is_cdn(&url) || role == Role::Api || role == Role::Exe {
                    return Err(unsafe_url());
                }
                self.policy.validate(&next, Role::Manifest)?;
                let tag = tag_from_path(next.path()).ok_or_else(unsafe_url)?;
                if expected_tag
                    .as_ref()
                    .is_some_and(|expected| *expected != tag)
                {
                    return Err(FeedError::permanent("manifest_tag_mismatch"));
                }
                expected_tag = Some(tag);
                cache_key = next.clone();
            }
            url = next;
        }
    }

    pub async fn download_and_stage(
        &self,
        store: &UpdateStore,
        manifest: &ManifestV1,
        current: &Version,
        channel: UpdateChannel,
    ) -> Result<StagedUpdate, FeedError> {
        let version = manifest
            .validate()
            .map_err(|_| FeedError::permanent("invalid_manifest"))?;
        let state = store.load_state().map_err(FeedError::local)?;
        if !is_eligible(
            &version,
            current,
            channel,
            &state.failed_versions,
            &state.skipped_versions,
        ) || state.discovered.as_ref() != Some(manifest)
        {
            return Err(FeedError::permanent("download_no_longer_eligible"));
        }
        self.download_with(
            store,
            manifest,
            Some((current, channel)),
            free_disk_bytes,
            verify_build_info,
        )
        .await
    }

    async fn download_with(
        &self,
        store: &UpdateStore,
        manifest: &ManifestV1,
        binding: Option<(&Version, UpdateChannel)>,
        free_bytes: impl FnOnce(&Path) -> Result<u64, FeedError>,
        probe: impl FnOnce(&Path, &ManifestV1) -> Result<(), FeedError> + Send + 'static,
    ) -> Result<StagedUpdate, FeedError> {
        let version = manifest
            .validate()
            .map_err(|_| FeedError::permanent("invalid_manifest"))?;
        let url = self.policy.validate_manifest_asset(manifest)?;
        let _download = store.lock_download().map_err(FeedError::local)?;
        let id = new_update_id().map_err(|_| FeedError::permanent("update_rng_failed"))?;
        let (part, _) = store.download_paths(&id).map_err(FeedError::local)?;
        store
            .modify_state(|state| {
                if state.active_attempt.is_some()
                    || state.activity == UpdateActivity::RecoveryRequired
                    || is_excluded(&version, &state.failed_versions, &state.skipped_versions)
                    || binding.is_some_and(|(current, channel)| {
                        state.discovered.as_ref() != Some(manifest)
                            || !is_eligible(
                                &version,
                                current,
                                channel,
                                &state.failed_versions,
                                &state.skipped_versions,
                            )
                    })
                {
                    return Err("download_no_longer_eligible".into());
                }
                state.activity = UpdateActivity::Downloading;
                state.progress = Some(DownloadProgress {
                    received_bytes: 0,
                    total_bytes: manifest.exe.bytes,
                });
                Ok(())
            })
            .map_err(FeedError::local)?;
        let result = async {
            require_disk_space(
                free_bytes(part.parent().expect("download directory"))?,
                manifest.exe.bytes,
            )?;
            self.download_part(store, &part, url, manifest).await?;
            store
                .modify_state(|state| {
                    state.activity = UpdateActivity::Verifying;
                    state.progress = Some(DownloadProgress {
                        received_bytes: manifest.exe.bytes,
                        total_bytes: manifest.exe.bytes,
                    });
                    Ok(())
                })
                .map_err(FeedError::local)?;
            let probe_path = part.clone();
            let probe_manifest = manifest.clone();
            tokio::task::spawn_blocking(move || probe(&probe_path, &probe_manifest))
                .await
                .map_err(|_| FeedError::permanent("build_info_probe_failed"))??;
            store
                .promote_download(&id, manifest.clone())
                .map_err(FeedError::local)
        }
        .await;
        if let Err(error) = result {
            let _ = std::fs::remove_file(part);
            store
                .modify_state(|state| {
                    let now = now_timestamp();
                    if state.active_attempt.is_none()
                        && state.activity != UpdateActivity::RecoveryRequired
                    {
                        state.progress = None;
                        state.activity = if error.transient {
                            UpdateActivity::Backoff
                        } else {
                            UpdateActivity::Failed
                        };
                        state.last_error = Some(UpdateErrorRecord {
                            code: error.code.into(),
                            at: now.clone(),
                        });
                        if error.transient {
                            state.consecutive_failures =
                                state.consecutive_failures.saturating_add(1);
                            let wait = backoff_delay(state.consecutive_failures)
                                .max(error.retry_after.unwrap_or_default());
                            state.next_check_at = Some(timestamp_after(wait));
                        }
                    }
                    if error.trust_failure {
                        state.failed_versions.insert(
                            strip_build_metadata(&version),
                            FailedVersionRecord {
                                sha256: manifest.exe.sha256.clone(),
                                code: error.code.into(),
                                restart_id: None,
                                failed_at: now,
                            },
                        );
                    }
                    Ok(())
                })
                .map_err(FeedError::local)?;
        }
        result
    }

    async fn download_part(
        &self,
        store: &UpdateStore,
        path: &Path,
        url: Url,
        manifest: &ManifestV1,
    ) -> Result<(), FeedError> {
        let (mut response, _, _, _) = self.request(store, url, Role::Exe).await?;
        check_status(&response)?;
        if response.status() != StatusCode::OK {
            return Err(FeedError::transient("invalid_download_status"));
        }
        let expected = manifest.exe.bytes;
        if response.headers().get(CONTENT_LENGTH).is_some()
            && response.content_length() != Some(expected)
        {
            return Err(FeedError::transient("download_length_mismatch"));
        }
        let mut file = tokio::fs::OpenOptions::new()
            .create_new(true)
            .write(true)
            .open(path)
            .await
            .map_err(|_| FeedError::permanent("download_create_failed"))?;
        let mut hasher = Sha256::new();
        let mut received = 0;
        let mut last_update = Instant::now();
        while let Some(chunk) = response
            .chunk()
            .await
            .map_err(|_| FeedError::transient("download_truncated"))?
        {
            received += chunk.len() as u64;
            if received > expected || received > MAX_EXE_BYTES {
                return Err(FeedError::transient("download_length_mismatch"));
            }
            file.write_all(&chunk)
                .await
                .map_err(|_| FeedError::permanent("download_write_failed"))?;
            hasher.update(chunk);
            if last_update.elapsed() >= Duration::from_secs(1) {
                store
                    .modify_state(|state| {
                        state.progress = Some(DownloadProgress {
                            received_bytes: received,
                            total_bytes: expected,
                        });
                        Ok(())
                    })
                    .map_err(FeedError::local)?;
                last_update = Instant::now();
            }
        }
        if received != expected {
            return Err(FeedError::transient("download_truncated"));
        }
        file.sync_all()
            .await
            .map_err(|_| FeedError::permanent("download_flush_failed"))?;
        if format!("{:x}", hasher.finalize()) != manifest.exe.sha256 {
            return Err(FeedError::trust("download_sha256_mismatch"));
        }
        Ok(())
    }
}

#[derive(Deserialize)]
struct Release {
    tag_name: String,
    draft: bool,
    prerelease: bool,
    published_at: Option<String>,
}

fn parse_page(body: &str) -> Result<Vec<Release>, FeedError> {
    serde_json::from_str(body).map_err(|_| FeedError::permanent("invalid_release_page"))
}

fn consider(
    best: &mut Option<(ManifestV1, Version)>,
    candidate: ManifestV1,
    current: &Version,
    channel: UpdateChannel,
    failed: &BTreeMap<String, FailedVersionRecord>,
    skipped: &[String],
) -> Result<(), FeedError> {
    let version = candidate
        .validate()
        .map_err(|_| FeedError::permanent("invalid_manifest"))?;
    if is_eligible(&version, current, channel, failed, skipped)
        && best
            .as_ref()
            .is_none_or(|(_, v)| version.cmp_precedence(v).is_gt())
    {
        *best = Some((candidate, version));
    }
    Ok(())
}

fn header(headers: &HeaderMap, name: reqwest::header::HeaderName) -> Option<String> {
    headers
        .get(name)?
        .to_str()
        .ok()
        .filter(|value| value.len() <= 1024)
        .map(str::to_owned)
}

fn next_link(headers: &HeaderMap) -> Result<Option<Url>, FeedError> {
    let mut next = None;
    for value in headers.get_all(LINK) {
        let value = value.to_str().map_err(|_| unsafe_url())?;
        for entry in value.split(',') {
            let (url, relations) = entry.trim().split_once('>').ok_or_else(unsafe_url)?;
            let is_next = relations
                .split(';')
                .filter_map(|param| param.trim().strip_prefix("rel="))
                .any(|rel| {
                    rel.trim_matches('"')
                        .split_ascii_whitespace()
                        .any(|name| name == "next")
                });
            if is_next {
                if next.is_some() {
                    return Err(FeedError::permanent("invalid_release_pagination"));
                }
                next = Some(parse_url(url.strip_prefix('<').ok_or_else(unsafe_url)?)?);
            }
        }
    }
    Ok(next)
}

pub fn backoff_delay(consecutive_failures: u32) -> Duration {
    Duration::from_secs(match consecutive_failures {
        0 => 0,
        1 => 60,
        2 => 300,
        3 => 900,
        _ => 3600,
    })
}

fn http_date(value: &str) -> Option<i64> {
    let (_, rest) = value.split_once(", ")?;
    let parts: [&str; 5] = rest.split(' ').collect::<Vec<_>>().try_into().ok()?;
    let [day, month, year, time, "GMT"] = parts else {
        return None;
    };
    let month = [
        "Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
    ]
    .iter()
    .position(|name| *name == month)?
        + 1;
    timestamp_seconds(&format!("{year}-{month:02}-{day}T{time}Z"))
}

fn rate_limit_delay(headers: &HeaderMap, now: i64) -> Option<Duration> {
    const MAX_DELAY: Duration = Duration::from_secs(86_400);
    let until = |epoch: i64| Duration::from_secs(epoch.saturating_sub(now).max(0) as u64);
    let retry = header(headers, RETRY_AFTER).and_then(|value| {
        value
            .parse::<u64>()
            .ok()
            .map(Duration::from_secs)
            .or_else(|| http_date(&value).map(until))
    });
    let reset = headers
        .get("x-ratelimit-reset")
        .and_then(|value| value.to_str().ok())
        .and_then(|value| value.parse::<i64>().ok())
        .map(until);
    retry
        .into_iter()
        .chain(reset)
        .max()
        .map(|delay| delay.min(MAX_DELAY))
}

fn check_status(response: &Response) -> Result<(), FeedError> {
    let status = response.status();
    let limited = status == StatusCode::TOO_MANY_REQUESTS
        || status == StatusCode::FORBIDDEN
            && (response.headers().contains_key(RETRY_AFTER)
                || response
                    .headers()
                    .get("x-ratelimit-remaining")
                    .is_some_and(|v| v == "0"));
    if limited || status.is_server_error() {
        let now = timestamp_seconds(&now_timestamp()).unwrap_or_default();
        let code = if limited {
            "update_rate_limited"
        } else {
            "update_server_error"
        };
        return Err(FeedError {
            retry_after: rate_limit_delay(response.headers(), now),
            ..FeedError::transient(code)
        });
    }
    if !status.is_success() {
        return Err(FeedError::permanent("update_http_status"));
    }
    Ok(())
}

async fn read_text(mut response: Response, limit: usize) -> Result<String, FeedError> {
    let error = || FeedError::permanent("update_response_too_large");
    if response
        .content_length()
        .is_some_and(|length| length > limit as u64)
    {
        return Err(error());
    }
    let mut body = Vec::new();
    while let Some(chunk) = response
        .chunk()
        .await
        .map_err(|_| FeedError::transient("update_network_failed"))?
    {
        if body.len() + chunk.len() > limit {
            return Err(error());
        }
        body.extend_from_slice(&chunk);
    }
    String::from_utf8(body).map_err(|_| FeedError::permanent("invalid_update_encoding"))
}

fn require_disk_space(free: u64, expected: u64) -> Result<(), FeedError> {
    if free < expected.saturating_add(DISK_RESERVE) {
        return Err(FeedError::permanent("insufficient_update_disk_space"));
    }
    Ok(())
}

fn free_disk_bytes(path: &Path) -> Result<u64, FeedError> {
    use windows_sys::Win32::Storage::FileSystem::GetDiskFreeSpaceExW;
    let mut free = 0;
    if unsafe {
        GetDiskFreeSpaceExW(
            wide_path(path).as_ptr(),
            &mut free,
            std::ptr::null_mut(),
            std::ptr::null_mut(),
        )
    } == 0
    {
        return Err(FeedError::permanent("update_disk_space_check_failed"));
    }
    Ok(free)
}

#[derive(Deserialize)]
pub struct BuildInfo {
    pub portable: bool,
    pub version: String,
    pub exe_sha256: String,
    pub payload_id: String,
    pub update_plan_versions: Vec<u32>,
    pub update_boot_protocol: u32,
}

impl BuildInfo {
    fn validate(&self, version: Option<&str>, sha256: &str) -> Result<(), FeedError> {
        if !self.portable
            || version.is_some_and(|version| self.version != version)
            || self.exe_sha256 != sha256
            || !self
                .update_plan_versions
                .contains(&crate::update_helper::UPDATE_PLAN_VERSION)
            || self.update_boot_protocol != crate::update_helper::UPDATE_BOOT_PROTOCOL
            || self.payload_id.trim().is_empty()
            || self.payload_id.len() > 512
        {
            return Err(FeedError::trust("build_info_mismatch"));
        }
        Ok(())
    }
}

/// Run the pinned EXE to ask what it is. A file picked by hand has no expected `version`.
pub fn probe_build_info(exe: &PinnedExe, version: Option<&str>) -> Result<BuildInfo, FeedError> {
    let failure = || FeedError::trust("build_info_probe_failed");
    let job = HubJob::new_kill_on_close().map_err(|_| failure())?;
    let mut command = Command::new(exe.path());
    command
        .arg("--print-build-info")
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::null());
    let mut child = windows_process::spawn_in_job(&mut command, &job)
        .map_err(|_| FeedError::trust("build_info_launch_failed"))?;
    let stdout = child.stdout.take().ok_or_else(failure)?;
    let (sender, reader) = std::sync::mpsc::sync_channel(1);
    std::thread::spawn(move || {
        let mut bytes = Vec::new();
        let result = stdout.take(8193).read_to_end(&mut bytes).map(|_| bytes);
        let _ = sender.send(result);
    });
    let deadline = Instant::now() + Duration::from_secs(30);
    let status = loop {
        if let Some(status) = child.try_wait().map_err(|_| failure())? {
            break status;
        }
        if Instant::now() >= deadline {
            job.terminate();
            return Err(FeedError::trust("build_info_timeout"));
        }
        std::thread::sleep(Duration::from_millis(25));
    };
    // Closing the job stops owned descendants from keeping the pipe open.
    drop(job);
    let bytes = reader
        .recv_timeout(deadline.saturating_duration_since(Instant::now()))
        .map_err(|_| FeedError::trust("build_info_timeout"))?
        .map_err(|_| failure())?;
    if !status.success() || bytes.len() > 8192 {
        return Err(failure());
    }
    let info: BuildInfo = serde_json::from_slice(&bytes).map_err(|_| failure())?;
    info.validate(version, exe.sha256())?;
    Ok(info)
}

/// The download was hashed while it was written. Hash it again under a lock that lasts until the
/// probe is over, so nothing else can run in its place.
fn verify_build_info(path: &Path, manifest: &ManifestV1) -> Result<(), FeedError> {
    let exe = PinnedExe::open(path).map_err(|_| FeedError::trust("download_rehash_failed"))?;
    if exe.sha256() != manifest.exe.sha256 {
        return Err(FeedError::trust("download_sha256_mismatch"));
    }
    probe_build_info(&exe, Some(&manifest.version)).map(drop)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::update_store::{ManifestExe, UpdateChannel::Prerelease};
    use std::io::{BufRead, BufReader, Write};
    use std::net::TcpListener;
    use std::sync::{Arc, Mutex};

    fn response(status: &str, headers: &str, body: &str) -> String {
        format!(
            "HTTP/1.1 {status}\r\nConnection: close\r\nContent-Length: {}\r\n{headers}\r\n{body}",
            body.len()
        )
    }

    // Each response is selected from the actual method, path and headers. No external URL is used.
    fn mock(handler: impl Fn(FeedPolicy, &str) -> String + Send + 'static) -> FeedPolicy {
        let server = TcpListener::bind(("127.0.0.1", 0)).unwrap();
        server.set_nonblocking(true).unwrap();
        let policy = FeedPolicy::loopback_for_test(server.local_addr().unwrap().port());
        let thread_policy = policy.clone();
        std::thread::spawn(move || {
            let mut idle = Instant::now();
            while idle.elapsed() < Duration::from_secs(3) {
                match server.accept() {
                    Ok((mut connection, _)) => {
                        idle = Instant::now();
                        connection.set_nonblocking(false).unwrap();
                        connection
                            .set_read_timeout(Some(Duration::from_secs(1)))
                            .unwrap();
                        let mut reader = BufReader::new(&mut connection);
                        let mut request = String::new();
                        loop {
                            let mut line = String::new();
                            if reader.read_line(&mut line).unwrap_or(0) == 0 || line == "\r\n" {
                                break;
                            }
                            request.push_str(&line);
                        }
                        let _ = connection
                            .write_all(handler(thread_policy.clone(), &request).as_bytes());
                    }
                    Err(error) if error.kind() == std::io::ErrorKind::WouldBlock => {
                        std::thread::sleep(Duration::from_millis(2));
                    }
                    Err(error) => panic!("{error}"),
                }
            }
        });
        policy
    }

    fn path(request: &str) -> &str {
        request.split_ascii_whitespace().nth(1).unwrap()
    }

    fn test_manifest(policy: &FeedPolicy, version: &str, data: &[u8]) -> ManifestV1 {
        let tag = format!("v{version}");
        let name = format!("mcp-agent-hub-{version}-windows-x64-portable.exe");
        ManifestV1 {
            schema_version: 1,
            version: version.into(),
            tag: tag.clone(),
            channel: if Version::parse(version).unwrap().pre.is_empty() {
                UpdateChannel::Stable
            } else {
                Prerelease
            },
            platform: "windows-x64-portable".into(),
            published_at: "2026-12-08T00:00:00Z".into(),
            exe: ManifestExe {
                url: policy.tag_url(&tag, &name).into(),
                name,
                bytes: data.len() as u64,
                sha256: format!("{:x}", Sha256::digest(data)),
            },
        }
    }

    #[test]
    fn production_policy_scopes_alias_api_and_cdn_to_their_roles() {
        let policy = FeedPolicy::production();
        for bad in [
            "http://github.com/theTd/mcp-agent-hub/releases/latest/download/latest.json",
            "https://github.com:444/theTd/mcp-agent-hub/releases/latest/download/latest.json",
            "https://github.com@malicious.invalid/theTd/mcp-agent-hub/releases/latest/download/latest.json",
            "https://@github.com/theTd/mcp-agent-hub/releases/latest/download/latest.json",
            "https://github.com/elsewhere/mcp-agent-hub/releases/latest/download/latest.json",
            "https://github.com/theTd/mcp-agent-hub/releases/latest/download/latest.json?token=hidden",
            "https://github.com/theTd/mcp-agent-hub/releases/download/v2.0.0+win/latest.json",
        ] {
            assert!(policy.validate_manifest_url(bad).is_err(), "{bad}");
        }
        assert!(policy
            .validate_manifest_url(
                "https://github.com/theTd/mcp-agent-hub/releases/download/v2.0.0%2Bwin/latest.json"
            )
            .is_ok());
        assert!(policy.validate(&policy.api_url(), Role::Api).is_ok());
        assert!(policy.validate(&policy.api_url(), Role::Manifest).is_err());
        assert!(policy.is_cdn(
            &parse_url("https://release-assets.githubusercontent.com/asset?signature=hidden")
                .unwrap()
        ));
        assert!(!policy.is_cdn(
            &parse_url("https://evil.release-assets.githubusercontent.com/asset").unwrap()
        ));
        assert!(
            !policy.is_cdn(&parse_url("https://objects.githubusercontent.com:444/asset").unwrap())
        );
    }

    #[tokio::test]
    async fn stable_alias_is_resolved_again_without_an_alias_etag() {
        let alias_calls = Arc::new(Mutex::new(0));
        let calls = Arc::clone(&alias_calls);
        let policy = mock(move |policy, request| {
            if path(request) == STABLE_ALIAS {
                assert!(!request.contains("if-none-match:"));
                let mut count = calls.lock().unwrap();
                *count += 1;
                let tag = if *count == 1 { "v2.0.0" } else { "v3.0.0" };
                return response(
                    "302 Found",
                    &format!("Location: {}\r\n", policy.tag_url(tag, "latest.json")),
                    "",
                );
            }
            let tag = tag_from_path(path(request)).unwrap();
            let body = serde_json::to_string(&test_manifest(&policy, &tag[1..], b"app")).unwrap();
            response("200 OK", "ETag: \"manifest\"\r\n", &body)
        });
        let dir = tempfile::tempdir().unwrap();
        let store = UpdateStore::new(dir.path()).unwrap();
        let feed = UpdateFeed::new(policy).unwrap();
        for v in ["2.0.0", "3.0.0"] {
            let result = feed
                .discover(
                    &store,
                    &"1.0.0".parse().unwrap(),
                    UpdateChannel::Stable,
                    &BTreeMap::new(),
                    &[],
                    None,
                )
                .await
                .unwrap()
                .unwrap();
            assert_eq!(result.version, v);
        }
        assert_eq!(*alias_calls.lock().unwrap(), 2);
    }

    #[tokio::test]
    async fn prerelease_follows_validated_pages_and_reuses_their_etags() {
        let conditional_requests = Arc::new(Mutex::new(0));
        let counted = Arc::clone(&conditional_requests);
        let policy = mock(move |policy, request| {
            let path = path(request);
            if path == STABLE_ALIAS {
                return response(
                    "302 Found",
                    &format!("Location: {}\r\n", policy.tag_url("v2.0.0", "latest.json")),
                    "",
                );
            }
            if path.starts_with(RELEASES_API) {
                if request.contains("if-none-match: \"page\"") {
                    *counted.lock().unwrap() += 1;
                    return response("304 Not Modified", "", "");
                }
                let (tag, link) = if path.ends_with("page=1") {
                    let next = policy.url(
                        "api.github.com",
                        &format!("{RELEASES_API}?per_page=100&page=2"),
                    );
                    ("v1.8.0-rc.1", format!("Link: <{next}>; rel=\"next\"\r\n"))
                } else {
                    ("v3.0.0-rc.2", String::new())
                };
                let body = format!(
                    r#"[{{"tag_name":"{tag}","draft":false,"prerelease":true,"published_at":"2026-12-08T00:00:00Z"}}]"#
                );
                return response("200 OK", &format!("ETag: \"page\"\r\n{link}"), &body);
            }
            let tag = tag_from_path(path).unwrap();
            let body = serde_json::to_string(&test_manifest(&policy, &tag[1..], b"app")).unwrap();
            response("200 OK", "", &body)
        });
        let dir = tempfile::tempdir().unwrap();
        let store = UpdateStore::new(dir.path()).unwrap();
        let feed = UpdateFeed::new(policy).unwrap();
        for _ in 0..2 {
            let result = feed
                .discover(
                    &store,
                    &"1.0.0".parse().unwrap(),
                    Prerelease,
                    &BTreeMap::new(),
                    &[],
                    None,
                )
                .await
                .unwrap()
                .unwrap();
            assert_eq!(result.version, "3.0.0-rc.2");
        }
        assert_eq!(*conditional_requests.lock().unwrap(), 2);
    }

    #[tokio::test]
    async fn missing_cache_retries_304_unconditionally_once() {
        let calls = Arc::new(Mutex::new(0));
        let counted = Arc::clone(&calls);
        let policy = mock(move |_, request| {
            assert!(!request.contains("if-none-match:"));
            let mut calls = counted.lock().unwrap();
            *calls += 1;
            if *calls == 1 {
                response("304 Not Modified", "", "")
            } else {
                response("200 OK", "", "[]")
            }
        });
        let dir = tempfile::tempdir().unwrap();
        let (page, next) = UpdateFeed::new(policy.clone())
            .unwrap()
            .fetch_page(&UpdateStore::new(dir.path()).unwrap(), policy.api_url())
            .await
            .unwrap();
        assert!(page.is_empty() && next.is_none());
        assert_eq!(*calls.lock().unwrap(), 2);
    }

    #[tokio::test]
    async fn rejects_redirects_and_pagination_outside_the_policy() {
        let policy = mock(|_, request| {
            if path(request).starts_with(RELEASES_API) {
                return response("200 OK", "Link: <https://api.github.com/repos/other/project/releases?per_page=100&page=2>; rel=\"next\"\r\n", "[]");
            }
            response(
                "302 Found",
                "Location: http://localhost:9999/?secret=signed\r\n",
                "",
            )
        });
        let dir = tempfile::tempdir().unwrap();
        let store = UpdateStore::new(dir.path()).unwrap();
        let feed = UpdateFeed::new(policy.clone()).unwrap();
        let error = feed
            .fetch_manifest(&store, policy.stable_url())
            .await
            .unwrap_err();
        assert_eq!(error.to_string(), "unsafe_update_url");
        assert_eq!(
            feed.fetch_page(&store, policy.api_url())
                .await
                .err()
                .unwrap()
                .code,
            "unsafe_update_url"
        );
    }

    #[tokio::test]
    async fn enforces_redirect_limit_and_manifest_tag_binding() {
        let policy = mock(|policy, request| {
            if path(request) == STABLE_ALIAS {
                return response(
                    "302 Found",
                    &format!("Location: {}\r\n", policy.tag_url("v2.0.0", "latest.json")),
                    "",
                );
            }
            if path(request).contains("v2.0.0") {
                let body = serde_json::to_string(&test_manifest(&policy, "3.0.0", b"app")).unwrap();
                return response("200 OK", "", &body);
            }
            response("302 Found", "Location: /cdn/loop?secret=signed\r\n", "")
        });
        let dir = tempfile::tempdir().unwrap();
        let store = UpdateStore::new(dir.path()).unwrap();
        let feed = UpdateFeed::new(policy.clone()).unwrap();
        assert_eq!(
            feed.fetch_manifest(&store, policy.stable_url())
                .await
                .unwrap_err()
                .code,
            "manifest_tag_mismatch"
        );
        let error = feed
            .fetch_manifest(&store, policy.tag_url("v3.0.0", "latest.json"))
            .await
            .unwrap_err();
        assert_eq!(error.code, "too_many_update_redirects");
    }

    #[tokio::test]
    async fn checks_retry_after_rate_limit_reset_and_backoff() {
        let policy = mock(|_, _| {
            let reset = timestamp_seconds(&timestamp_after(Duration::from_secs(120))).unwrap();
            response(
                "403 Forbidden",
                &format!(
                    "Retry-After: 7\r\nX-RateLimit-Remaining: 0\r\nX-RateLimit-Reset: {reset}\r\n"
                ),
                "",
            )
        });
        let dir = tempfile::tempdir().unwrap();
        let feed = UpdateFeed::new(policy.clone()).unwrap();
        let error = feed
            .fetch_page(&UpdateStore::new(dir.path()).unwrap(), policy.api_url())
            .await
            .err()
            .unwrap();
        assert_eq!(error.code, "update_rate_limited");
        assert!((115..=120).contains(&error.retry_after.unwrap().as_secs()));
        assert_eq!(
            http_date("Tue, 08 Dec 2026 08:11:12 GMT"),
            timestamp_seconds("2026-12-08T08:11:12Z")
        );
        assert_eq!(
            (0..6)
                .map(|n| backoff_delay(n).as_secs())
                .collect::<Vec<_>>(),
            [0, 60, 300, 900, 3600, 3600]
        );
    }

    #[test]
    fn retry_after_and_rate_limit_reset_are_capped_at_one_day() {
        let now = timestamp_seconds("2026-12-08T08:11:12Z").unwrap();
        for (header, value) in [
            (RETRY_AFTER, "18446744073709551615".to_owned()),
            (RETRY_AFTER, "Thu, 10 Dec 2026 08:11:12 GMT".to_owned()),
            (
                reqwest::header::HeaderName::from_static("x-ratelimit-reset"),
                (now + 172_800).to_string(),
            ),
        ] {
            let mut headers = HeaderMap::new();
            headers.insert(header, value.parse().unwrap());
            assert_eq!(
                rate_limit_delay(&headers, now),
                Some(Duration::from_secs(86_400))
            );
        }
    }

    #[tokio::test]
    async fn generic_github_api_forbidden_with_a_reset_header_is_permanent() {
        let policy = mock(|_, _| {
            response(
                "403 Forbidden",
                "X-RateLimit-Remaining: 12\r\nX-RateLimit-Reset: 9999999999\r\n",
                "",
            )
        });
        let dir = tempfile::tempdir().unwrap();
        let store = UpdateStore::new(dir.path()).unwrap();
        let error = UpdateFeed::new(policy.clone())
            .unwrap()
            .fetch_page(&store, policy.api_url())
            .await
            .err()
            .unwrap();
        assert_eq!(error.code, "update_http_status");
        assert!(!error.transient);
        assert!(error.retry_after.is_none());
    }

    #[tokio::test]
    async fn a_valid_discovery_resets_persisted_backoff() {
        let calls = Arc::new(Mutex::new(0));
        let counted = Arc::clone(&calls);
        let policy = mock(move |policy, request| {
            if path(request) == STABLE_ALIAS {
                let mut count = counted.lock().unwrap();
                *count += 1;
                if *count == 1 {
                    return response("503 Service Unavailable", "Retry-After: 90\r\n", "");
                }
                return response(
                    "302 Found",
                    &format!("Location: {}\r\n", policy.tag_url("v2.0.0", "latest.json")),
                    "",
                );
            }
            let body = serde_json::to_string(&test_manifest(&policy, "2.0.0", b"app")).unwrap();
            response("200 OK", "", &body)
        });
        let dir = tempfile::tempdir().unwrap();
        let store = UpdateStore::new(dir.path()).unwrap();
        let feed = UpdateFeed::new(policy).unwrap();
        let config = crate::hub_config::UpdaterConfig::default();
        let current = "1.0.0".parse().unwrap();
        assert_eq!(
            feed.check_for_updates(&store, &current, &config, false, |_| Ok(true), |_| {})
                .await
                .unwrap_err()
                .code,
            "update_server_error"
        );
        let state = store.load_state().unwrap();
        assert_eq!(state.consecutive_failures, 1);
        assert_eq!(state.activity, UpdateActivity::Backoff);
        assert_eq!(state.last_check_result, Some(CheckResult::Failed));
        assert!(state.next_check_at > state.last_check_at);
        assert!(feed
            .check_for_updates(&store, &current, &config, false, |_| Ok(true), |_| {})
            .await
            .unwrap()
            .is_some());
        let state = store.load_state().unwrap();
        assert_eq!(state.consecutive_failures, 0);
        assert_eq!(state.activity, UpdateActivity::Available);
        assert!(state.last_error.is_none());
    }

    #[tokio::test]
    async fn manual_discovery_excludes_skipped_releases_and_records_up_to_date() {
        let policy = mock(|policy, request| {
            if path(request) == STABLE_ALIAS {
                return response(
                    "302 Found",
                    &format!("Location: {}\r\n", policy.tag_url("v2.0.0", "latest.json")),
                    "",
                );
            }
            let body = serde_json::to_string(&test_manifest(&policy, "2.0.0", b"app")).unwrap();
            response("200 OK", "", &body)
        });
        let dir = tempfile::tempdir().unwrap();
        let store = UpdateStore::new(dir.path()).unwrap();
        let feed = UpdateFeed::new(policy).unwrap();
        let config = crate::hub_config::UpdaterConfig {
            auto_update: false,
            ..Default::default()
        };
        let current = Version::new(1, 0, 0);
        store
            .modify_state(|state| {
                state.skipped_versions.push(" v2.0.0+ignored ".into());
                Ok(())
            })
            .unwrap();
        assert!(feed
            .check_for_updates(&store, &current, &config, true, |_| Ok(true), |_| {})
            .await
            .unwrap()
            .is_none());
        let state = store.load_state().unwrap();
        assert!(state.last_check_at.is_some());
        assert_eq!(state.last_check_result, Some(CheckResult::UpToDate));
        assert_eq!(state.activity, UpdateActivity::Idle);
        assert!(state.discovered.is_none());
    }

    #[tokio::test]
    async fn transient_stage_metadata_error_preserves_staged_download() {
        let policy = mock(|_, _| response("404 Not Found", "", ""));
        let dir = tempfile::tempdir().unwrap();
        let store = UpdateStore::new(dir.path()).unwrap();
        let id = new_update_id().unwrap();
        let (part, exe) = store.download_paths(&id).unwrap();
        std::fs::write(&part, b"app").unwrap();
        let stage = store
            .promote_download(&id, test_manifest(&policy, "2.0.0", b"app"))
            .unwrap();
        let feed = UpdateFeed::new(policy).unwrap();
        let current = Version::new(1, 0, 0);
        let config = crate::hub_config::UpdaterConfig::default();
        let probes = std::cell::Cell::new(0);
        feed.check_for_updates(
            &store,
            &current,
            &config,
            true,
            |_| {
                probes.set(probes.get() + 1);
                Err("transient metadata error".into())
            },
            |error| panic!("unexpected cleanup: {error}"),
        )
        .await
        .unwrap();
        assert_eq!(probes.get(), 2);
        assert_eq!(store.load_state().unwrap().staged, Some(stage));
        assert_eq!(std::fs::read(&exe).unwrap().as_slice(), b"app");

        std::fs::write(&exe, b"wrong length").unwrap();
        feed.check_for_updates(
            &store,
            &current,
            &config,
            true,
            |state| store.stage_matches_size(state.staged.as_ref().unwrap()),
            |error| panic!("unexpected cleanup failure: {error}"),
        )
        .await
        .unwrap();
        assert!(store.load_state().unwrap().staged.is_none());
        assert!(!exe.exists());
    }

    #[tokio::test]
    async fn stages_only_a_complete_chunked_download_after_both_checks() {
        let policy = mock(|_, request| {
            assert!(request.contains("accept-encoding: identity"));
            if !path(request).starts_with("/cdn/") {
                return response(
                    "302 Found",
                    "Location: /cdn/asset?signature=private\r\n",
                    "",
                );
            }
            "HTTP/1.1 200 OK\r\nConnection: close\r\nTransfer-Encoding: chunked\r\n\r\n1\r\na\r\n2\r\npp\r\n0\r\n\r\n".into()
        });
        let dir = tempfile::tempdir().unwrap();
        let store = UpdateStore::new(dir.path()).unwrap();
        let manifest = test_manifest(&policy, "2.0.0", b"app");
        let feed = UpdateFeed::new(policy).unwrap();
        let stage = feed
            .download_with(
                &store,
                &manifest,
                None,
                |_| Ok(u64::MAX),
                |path, manifest| {
                    assert_eq!(path.extension().unwrap(), "part");
                    assert_eq!(
                        crate::update_helper::sha256_file(path).unwrap(),
                        manifest.exe.sha256
                    );
                    Ok(())
                },
            )
            .await
            .unwrap();
        assert_eq!(stage.manifest, manifest);
        let (part, exe) = store.download_paths(&stage.id).unwrap();
        assert!(!part.exists());
        assert_eq!(std::fs::read(exe).unwrap(), b"app");
        assert_eq!(store.load_state().unwrap().staged, Some(stage));
    }

    #[tokio::test]
    async fn truncation_is_transient_and_preserves_previous_stage() {
        let policy = mock(|_, _| {
            "HTTP/1.1 200 OK\r\nConnection: close\r\nTransfer-Encoding: chunked\r\n\r\n1\r\na\r\n"
                .into()
        });
        let dir = tempfile::tempdir().unwrap();
        let store = UpdateStore::new(dir.path()).unwrap();
        let old = test_manifest(&policy, "1.5.0", b"old");
        let id = new_update_id().unwrap();
        let (part, exe) = store.download_paths(&id).unwrap();
        std::fs::write(part, b"old").unwrap();
        let old_stage = store.promote_download(&id, old).unwrap();
        let candidate = test_manifest(&policy, "2.0.0", b"app");
        let error = UpdateFeed::new(policy)
            .unwrap()
            .download_with(
                &store,
                &candidate,
                None,
                |_| Ok(u64::MAX),
                |_, _| panic!("truncation must never reach build-info validation"),
            )
            .await
            .unwrap_err();
        assert_eq!(error.code, "download_truncated");
        let state = store.load_state().unwrap();
        assert!(error.transient && state.failed_versions.is_empty());
        assert_eq!(state.activity, UpdateActivity::Backoff);
        assert_eq!(state.consecutive_failures, 1);
        assert_eq!(state.staged, Some(old_stage));
        assert_eq!(std::fs::read(exe).unwrap(), b"old");
        assert_eq!(
            std::fs::read_dir(store.updates_dir().join("downloads"))
                .unwrap()
                .count(),
            1
        );
    }

    #[tokio::test]
    async fn complete_bad_hash_or_build_info_quarantines_the_version() {
        let policy = mock(|_, _| response("200 OK", "", "app"));
        let dir = tempfile::tempdir().unwrap();
        let store = UpdateStore::new(dir.path()).unwrap();
        let feed = UpdateFeed::new(policy.clone()).unwrap();
        let candidate = test_manifest(&policy, "2.0.0+hash", b"bad");
        let err = feed
            .download_with(
                &store,
                &candidate,
                None,
                |_| Ok(u64::MAX),
                |_, _| panic!("bad hash"),
            )
            .await
            .unwrap_err();
        assert_eq!(err.code, "download_sha256_mismatch");
        let candidate = test_manifest(&policy, "3.0.0+probe", b"app");
        let err = feed
            .download_with(
                &store,
                &candidate,
                None,
                |_| Ok(u64::MAX),
                |_, m| {
                    BuildInfo {
                        portable: true,
                        version: m.version.clone(),
                        exe_sha256: m.exe.sha256.clone(),
                        payload_id: "payload".into(),
                        update_plan_versions: vec![2],
                        update_boot_protocol: 1, // The Python edition.
                    }
                    .validate(Some(&m.version), &m.exe.sha256)
                },
            )
            .await
            .unwrap_err();
        assert_eq!(err.code, "build_info_mismatch");
        let state = store.load_state().unwrap();
        assert_eq!(
            state.failed_versions.keys().cloned().collect::<Vec<_>>(),
            ["2.0.0", "3.0.0"]
        );
        assert!(state.staged.is_none());
        assert_eq!(
            std::fs::read_dir(store.updates_dir().join("downloads"))
                .unwrap()
                .count(),
            0
        );
    }

    #[test]
    fn build_info_probe_executes_an_absolute_part_and_rejects_invalid_output() {
        let dir = tempfile::tempdir().unwrap();
        let part = dir.path().join("probe.part");
        let system = std::env::var_os("SystemRoot").unwrap();
        std::fs::copy(Path::new(&system).join("System32").join("where.exe"), &part).unwrap();
        let exe = PinnedExe::open(&part).unwrap();
        let error = probe_build_info(&exe, Some("2.0.0")).err().unwrap();
        assert_eq!(error.code, "build_info_probe_failed");
    }

    #[test]
    fn a_part_replaced_after_the_download_is_refused_before_it_runs() {
        let policy = FeedPolicy::production();
        let dir = tempfile::tempdir().unwrap();
        let part = dir.path().join("probe.part");
        let manifest = test_manifest(&policy, "2.0.0", b"app");
        // It would answer the probe with an error of its own if it ran.
        let system = std::env::var_os("SystemRoot").unwrap();
        std::fs::copy(Path::new(&system).join("System32").join("where.exe"), &part).unwrap();
        let error = verify_build_info(&part, &manifest).unwrap_err();
        assert_eq!(error.code, "download_sha256_mismatch");
        std::fs::write(&part, b"app").unwrap();
        let error = verify_build_info(&part, &manifest).unwrap_err();
        assert_eq!(error.code, "build_info_launch_failed");
    }

    #[tokio::test]
    async fn disk_space_is_checked_on_the_download_volume_before_requesting_bytes() {
        let policy = mock(|_, _| panic!("insufficient space must prevent network access"));
        let dir = tempfile::tempdir().unwrap();
        assert!(free_disk_bytes(dir.path()).is_ok());
        let store = UpdateStore::new(dir.path()).unwrap();
        let candidate = test_manifest(&policy, "2.0.0", b"app");
        let err = UpdateFeed::new(policy)
            .unwrap()
            .download_with(
                &store,
                &candidate,
                None,
                |path| {
                    assert_eq!(path, store.updates_dir().join("downloads"));
                    Ok(DISK_RESERVE + 2)
                },
                |_, _| unreachable!(),
            )
            .await
            .unwrap_err();
        assert_eq!(err.code, "insufficient_update_disk_space");
        assert!(require_disk_space(DISK_RESERVE + 3, 3).is_ok());
    }
}
