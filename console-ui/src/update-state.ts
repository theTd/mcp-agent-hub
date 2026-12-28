/**
 * The desktop update state machine: one pure projection from the bridge status to the button, the
 * popover cells and the Settings tab.
 *
 * `desktop/update-ui-states.json` is the shared contract Slice 0A built for the tray menu; the
 * `console` block of all 23 cases is reproduced verbatim here (`state`, `label`, `primary`, `skip`).
 * Everything else (`visible`, progress, hints, skipped versions) is presentation the console adds.
 */

/**
 * The console state names. The shared fixture calls the staged state `ready`; the blueprint calls
 * the same condition `ready_to_restart`. The fixture is authoritative for the machine name, the
 * island copy is what the reader sees.
 */
export type UpdateConsoleState =
  | 'unsupported'
  | 'idle'
  | 'checking'
  | 'up_to_date'
  | 'available'
  | 'downloading'
  | 'verifying'
  | 'ready'
  | 'busy'
  | 'applying'
  | 'backoff'
  | 'failed'
  | 'rolled_back'
  | 'recovery_required';

export type UpdateActionName =
  | 'check'
  | 'download'
  | 'apply'
  | 'choose_local'
  | 'skip_version'
  | 'clear_skipped_versions';

export type UpdateResultPhase = 'started' | 'completed' | 'cancelled' | 'rejected' | 'failed';

export interface UpdateConsoleResult {
  request_id: string;
  action: string;
  phase: UpdateResultPhase;
  error_code?: string | null;
  at: string;
}

export type UpdateOutcome = 'committed' | 'failed' | 'rolled_back' | 'recovery_required';

export interface UpdateLastResult {
  outcome: UpdateOutcome;
  from_version: string;
  to_version: string;
  at: string;
}

/** One `GET /api/hub/desktop-update/status` payload, as the desktop's `console_desktop_api.rs` answers it. */
export interface DesktopUpdateStatus {
  schema_version?: number;
  bridge_id?: string | null;
  supported?: boolean;
  current_version?: string | null;
  activity?: string | null;
  available_version?: string | null;
  staged_version?: string | null;
  stage_id?: string | null;
  received_bytes?: number | null;
  total_bytes?: number | null;
  auto_apply_eligible?: boolean;
  busy?: boolean;
  enabled_actions?: readonly string[] | null;
  checked_at?: string | null;
  last_check_result?: string | null;
  skipped_versions?: readonly string[] | null;
  error_code?: string | null;
  last_result?: Partial<UpdateLastResult> | null;
  resume_failed_count?: number | null;
  console_results?: readonly UpdateConsoleResult[] | null;
  /** Set when the shell already has a native confirmation dialog on screen. */
  native_confirmation?: boolean;
  /** `true` while the discovery backoff gate refuses another check. */
  backoff_blocked?: boolean;
}

export type UpdateClientKind = 'desktop' | 'browser' | 'unsupported';

export interface UpdateClientInfo {
  kind: UpdateClientKind;
}

/** One actionable control the popover (or the button) may show. */
export interface UpdateControl {
  label: string;
  enabled: boolean;
  action: UpdateActionName;
  version?: string;
  stage_id?: string;
}

export interface UpdateSecondaryOffer {
  version: string;
  download: UpdateControl;
  skip: UpdateControl;
}

export interface UpdateButtonDescriptor {
  state: UpdateConsoleState;
  label: string | null;
  primary: UpdateControl | null;
  skip: UpdateControl | null;
  visible: boolean;
  progressPercent: number | null;
  progressText: string;
  detail: string;
  canCheck: boolean;
  canClear: boolean;
  /** The shell offers to pick a local EXE in its own file dialog. Only ever true when it says so. */
  canChooseLocal: boolean;
  skippedVersions: string[];
  currentVersion: string | null;
  checkedAt: string | null;
  errorCode: string | null;
  errorHint: string;
  lastResult: UpdateLastResult | null;
  resumeFailedCount: number | null;
  secondaryAvailable: UpdateSecondaryOffer | null;
}

export interface DeriveUpdateOptions {
  /** Epoch ms used for the freshness window; tests pass the case's `now_ms`. */
  nowMs?: number;
}

/** How long a finished `check` keeps the console in `up_to_date` (one poll interval). */
export const FRESH_CHECK_MS = 5_000;

const MIB = 1024 * 1024;

// Error codes the bridge may report; each becomes one plain sentence. The keys are the exact strings
// `desktop/src-tauri/src/{update_feed,update_store,update_helper,update_controller}.rs` write into
// `status.json.error_code`. Unknown codes fall back to the generic line so a raw code (or anything
// path-like behind it) never reaches the page.
const ERROR_HINTS: Readonly<Record<string, string>> = {
  // Discovery (update_feed.rs): the release channel could not be read.
  update_network_failed: '网络连接中断，请稍后重试',
  update_server_error: '更新服务暂时不可用，稍后自动重试',
  update_rate_limited: '更新服务请求过于频繁，稍后自动重试',
  update_http_status: '更新源返回了异常响应，已停止更新',
  update_response_too_large: '更新信息超出预期大小，已停止读取',
  unsafe_update_url: '更新源地址未通过安全校验，已停止更新',
  invalid_manifest: '更新信息格式不正确，已停止更新',
  manifest_tag_mismatch: '更新信息与发布版本不一致，已停止更新',
  invalid_manifest_channel: '更新渠道与更新包不匹配，已停止更新',
  invalid_release_page: '发布列表格式不正确，已停止更新',
  invalid_release_pagination: '发布列表分页异常，已停止更新',
  missing_update_cache: '本地更新缓存缺失，请稍后重试',
  too_many_update_redirects: '更新源跳转次数过多，已停止更新',
  invalid_update_encoding: '更新信息编码异常，已停止更新',
  update_client_failed: '无法初始化更新下载服务',
  update_store_failed: '本地更新状态读写失败，请重启应用后重试',
  update_check_suspended: '暂时无法检查更新，请稍后重试',
  update_lock_busy: '更新任务正忙，请稍后重试',
  // Download (update_feed.rs; `update_store.rs` guards the paths): byte-level integrity of the exe.
  insufficient_update_disk_space: '磁盘空间不足，无法完成更新',
  update_disk_space_check_failed: '无法确认磁盘剩余空间，已停止更新',
  unsafe_update_parent: '更新目录不安全，已停止更新',
  unsafe_update_file_identity: '更新文件被替换或指向异常位置，已停止更新',
  download_length_mismatch: '更新包大小与发布信息不符，已停止下载',
  download_truncated: '下载中断，请稍后重试',
  download_create_failed: '无法创建下载文件，请检查磁盘权限',
  download_write_failed: '下载写入失败，请检查磁盘空间',
  download_flush_failed: '下载文件写入磁盘失败，请稍后重试',
  download_sha256_mismatch: '更新包校验失败，已保留当前版本',
  download_rehash_failed: '更新包复检失败，已保留当前版本',
  download_no_longer_eligible: '该版本已不符合升级条件，已停止下载',
  invalid_download_status: '下载源返回了异常响应，请稍后重试',
  // Verification (update_feed.rs probe_build_info): the staged exe must be the reported build.
  build_info_mismatch: '更新包与当前版本不匹配，已停止安装',
  build_info_probe_failed: '无法校验更新包，已停止安装',
  build_info_launch_failed: '无法启动更新包校验，已停止安装',
  build_info_timeout: '更新包校验超时，已停止安装',
  // Apply and restart (update_controller.rs / update_helper.rs): only reachable after a valid stage.
  stale_stage: '待安装的更新已过期，请重新检查更新',
  failed_update_version: '该版本此前更新失败，已跳过',
  invalid_update_version: '更新包版本号无效，已停止安装',
  update_sha256_mismatch: '更新包校验失败，已保留当前版本',
  interrupted_update: '上次更新被中断，已回滚到当前版本',
  update_rolled_back: '更新未完成，已回滚到当前版本',
  update_recovery_required: '更新需要手动恢复，请重新启动桌面应用',
  update_failed: '更新未能完成，请重新启动桌面应用',
  helper_launch_failed: '无法启动更新助手，已保留当前版本',
  live_session_count_changed: '会话数量发生变化，已中止重启',
  restart_unconfirmed: '未收到重启确认，已保留当前版本',
  restart_refused: '桌面应用拒绝了重启请求，已保留当前版本',
  hub_restart_incomplete: '本地服务重启未完成，请稍后重试',
  old_process_exit_timeout: '旧进程未按时退出，已停止更新',
  expired_update_plan: '更新计划已过期，请重新检查更新',
  staged_exe_mismatch: '已下载的更新包与记录不符，已停止安装',
  // A console request the shell refused before it began, or could not finish.
  update_unavailable: '当前不能执行这个更新操作',
  update_busy: '正在处理另一个更新操作，请稍后再试',
  stale_bridge: 'Hub 已经重启，请重新操作',
  stale_candidate: '可用版本已变化，请重新检查更新',
  update_state_unavailable: '无法读取本地更新状态，请重启应用后重试',
  update_state_write_failed: '无法保存本地更新状态，请检查磁盘空间',
  update_feed_unavailable: '没有可用的更新源，请检查更新设置',
  update_backoff: '更新服务暂时不可用，请稍后再试',
  update_prepare_failed: '无法准备更新，已保留当前版本',
  restart_preview_failed: '无法读取正在运行的会话，已停止更新',
};

export const GENERIC_UPDATE_ERROR = '更新失败，请稍后重试';

/** One friendly sentence for an `error_code`, never the raw code itself. */
export function errorHintText(code: unknown): string {
  // `Object.hasOwn` keeps prototype names (`constructor`, `toString`) from resolving to functions.
  return typeof code === 'string' && Object.hasOwn(ERROR_HINTS, code)
    ? ERROR_HINTS[code]
    : GENERIC_UPDATE_ERROR;
}

/** `v1.0.0` for a version string, `''` when the hub did not report one; never `vv1.0.0`. */
export function versionLabel(value: unknown): string {
  if (typeof value !== 'string') return '';
  const text = value.trim();
  if (!text) return '';
  return `v${text.startsWith('v') ? text.slice(1) : text}`;
}

/** Bytes as MiB: one decimal under 100 MiB, whole numbers above, `0 MiB` for nothing yet. */
export function formatMiB(bytes: unknown): string {
  const value = (Number(bytes) || 0) / MIB;
  if (!(value > 0)) return '0 MiB';
  if (value >= 100) return `${Math.round(value)} MiB`;
  return `${value.toFixed(1)} MiB`;
}

/** `39.3 / 61.0 MiB` — the one-unit, two-number readout the popover shows under its bar. */
export function formatMiBPair(received: unknown, total: unknown): string {
  const totalBytes = Number(total) || 0;
  if (!(totalBytes > 0)) return formatMiB(received);
  return `${formatMiB(received).replace(' MiB', '')} / ${formatMiB(totalBytes)}`;
}

/**
 * The canonical version the bridge accepts as a skip key: build metadata dropped, prerelease kept.
 *
 * `desktop_update_bridge.py::_version_key` and `update_store.rs::version_key` both strip exactly one
 * leading lowercase `v` and the `+build` suffix, then keep everything else — so `2.0.0-rc.1+build.8`
 * canonicalises to `2.0.0-rc.1`. Dropping `-rc.1` here would make the console skip a different
 * version than the one the tray skips.
 */
export function canonicalVersion(value: unknown): string {
  if (typeof value !== 'string') return '';
  let text = value.trim();
  if (!text) return '';
  if (text.startsWith('v')) text = text.slice(1);
  const build = text.indexOf('+');
  return build >= 0 ? text.slice(0, build) : text;
}

interface ParsedVersion {
  core: bigint[];
  pre: string[];
}

/**
 * One numeric SemVer field as a `bigint`. JS numbers lose precision above 2^53, which would make
 * `2.0.0-rc.9007199254740992` and `2.0.0-rc.9007199254740993` compare equal and hide a real release.
 * Anything that is not all digits is not a SemVer number and sorts as `0`, as before.
 */
function numericField(part: string): bigint {
  return /^\d+$/.test(part) ? BigInt(part) : 0n;
}

function parseVersion(value: string): ParsedVersion {
  const text = canonicalVersion(value);
  const dash = text.indexOf('-');
  const coreText = dash >= 0 ? text.slice(0, dash) : text;
  const preText = dash >= 0 ? text.slice(dash + 1) : '';
  const core = coreText.split('.').map(numericField);
  return { core, pre: preText ? preText.split('.') : [] };
}

function comparePreIdentifiers(left: string[], right: string[]): number {
  // SemVer 2.0 §11.4: a version with more identifiers wins when every shared one is equal, and a
  // version without a prerelease outranks every prerelease of the same core.
  const length = Math.max(left.length, right.length);
  for (let index = 0; index < length; index += 1) {
    const a = left[index];
    const b = right[index];
    if (a === undefined) return -1;
    if (b === undefined) return 1;
    const aNumeric = /^\d+$/.test(a);
    const bNumeric = /^\d+$/.test(b);
    if (aNumeric && bNumeric) {
      const diff = BigInt(a) - BigInt(b);
      if (diff !== 0n) return diff > 0n ? 1 : -1;
    } else if (aNumeric) {
      return -1; // numeric identifiers always have lower precedence than alphanumeric ones
    } else if (bNumeric) {
      return 1;
    } else if (a !== b) {
      return a > b ? 1 : -1; // ASCII lexical order
    }
  }
  return 0;
}

/**
 * Full SemVer 2.0 precedence (`semver` crate / `packaging.version` agree with this): the numeric core
 * first, then the prerelease identifiers, then build metadata (ignored). `2.0.0-rc.2` is therefore
 * strictly newer than `2.0.0-rc.1`, which is what lets the console offer it beside a staged rc.1.
 */
export function compareVersions(left: string, right: string): number {
  const a = parseVersion(left);
  const b = parseVersion(right);
  for (let index = 0; index < Math.max(a.core.length, b.core.length); index += 1) {
    const leftField = a.core[index] ?? 0n;
    const rightField = b.core[index] ?? 0n;
    if (leftField !== rightField) return leftField > rightField ? 1 : -1;
  }
  if (!a.pre.length && !b.pre.length) return 0;
  if (!a.pre.length) return 1;
  if (!b.pre.length) return -1;
  return comparePreIdentifiers(a.pre, b.pre);
}

function progressPercentOf(status: DesktopUpdateStatus): number | null {
  const received = Number(status.received_bytes);
  const total = Number(status.total_bytes);
  if (!Number.isFinite(received) || !Number.isFinite(total) || total <= 0) return null;
  return Math.max(0, Math.min(100, Math.floor((Math.max(0, received) * 100) / total)));
}

function progressLine(status: DesktopUpdateStatus, percent: number | null): string {
  const received = Number(status.received_bytes);
  const total = Number(status.total_bytes);
  const label = status.activity === 'verifying' ? '校验' : '下载';
  if (!Number.isFinite(total) || total <= 0) return `${label} ${formatMiB(received)}`;
  return `${label} ${formatMiB(received)} / ${formatMiB(total)}${percent === null ? '' : ` · ${percent}%`}`;
}

function parseTimestamp(value: unknown): number | null {
  if (typeof value !== 'string' || !value) return null;
  const parsed = Date.parse(value);
  return Number.isFinite(parsed) ? parsed : null;
}

function normalizeLastResult(raw: unknown): UpdateLastResult | null {
  if (!raw || typeof raw !== 'object') return null;
  const value = raw as Partial<UpdateLastResult>;
  const outcomes: readonly string[] = ['committed', 'failed', 'rolled_back', 'recovery_required'];
  if (typeof value.outcome !== 'string' || !outcomes.includes(value.outcome)) return null;
  if (typeof value.from_version !== 'string' || typeof value.to_version !== 'string') return null;
  if (typeof value.at !== 'string') return null;
  return {
    outcome: value.outcome as UpdateOutcome,
    from_version: value.from_version,
    to_version: value.to_version,
    at: value.at,
  };
}

function skippedList(raw: unknown): string[] {
  if (!Array.isArray(raw)) return [];
  const seen: string[] = [];
  for (const value of raw) {
    if (typeof value === 'string' && value && !seen.includes(value)) seen.push(value);
  }
  return seen;
}

function hiddenDescriptor(): UpdateButtonDescriptor {
  return {
    state: 'unsupported',
    label: null,
    primary: null,
    skip: null,
    visible: false,
    progressPercent: null,
    progressText: '',
    detail: '',
    canCheck: false,
    canClear: false,
    canChooseLocal: false,
    skippedVersions: [],
    currentVersion: null,
    checkedAt: null,
    errorCode: null,
    errorHint: '',
    lastResult: null,
    resumeFailedCount: null,
    secondaryAvailable: null,
  };
}

/**
 * Pure mapping: one desktop-update status payload -> everything the update surface may show.
 *
 * Pass `options.nowMs` when replaying the shared fixture; the freshness window of `已是最新` is
 * measured against it.
 */
export function deriveUpdateButton(
  status: DesktopUpdateStatus | null,
  client: UpdateClientInfo,
  options: DeriveUpdateOptions = {},
): UpdateButtonDescriptor {
  if (!status || status.supported !== true || client.kind === 'unsupported') {
    const hidden = hiddenDescriptor();
    if (status && status.current_version) hidden.currentVersion = status.current_version;
    return hidden;
  }

  const nowMs = options.nowMs ?? Date.now();
  const activity = (typeof status.activity === 'string' && status.activity ? status.activity : 'idle') as string;
  const actions = Array.isArray(status.enabled_actions) ? status.enabled_actions : null;
  // An absent list means "the bridge did not say", so a control keeps its natural default; an empty
  // list is an explicit refusal (recovery_required ships exactly that).
  const can = (action: UpdateActionName): boolean => (actions === null ? true : actions.includes(action));

  const currentVersion = typeof status.current_version === 'string' && status.current_version
    ? status.current_version
    : null;
  const stageId = typeof status.stage_id === 'string' && status.stage_id ? status.stage_id : null;
  const stagedVersion = typeof status.staged_version === 'string' && status.staged_version
    ? status.staged_version
    : null;
  const availableVersion = typeof status.available_version === 'string' && status.available_version
    ? status.available_version
    : null;
  const percent = activity === 'downloading' || activity === 'verifying' ? progressPercentOf(status) : null;
  const progressText = activity === 'downloading' || activity === 'verifying'
    ? progressLine(status, percent)
    : '';

  let state: UpdateConsoleState;
  switch (activity) {
    case 'unsupported':
      state = 'unsupported';
      break;
    case 'checking':
      state = 'checking';
      break;
    case 'available':
      state = availableVersion ? 'available' : 'idle';
      break;
    case 'downloading':
      state = 'downloading';
      break;
    case 'verifying':
      state = 'verifying';
      break;
    case 'staged':
      if (status.busy === true) state = 'busy';
      else if (stageId && stagedVersion) state = 'ready';
      else state = 'idle';
      break;
    case 'applying':
      state = 'applying';
      break;
    case 'backoff':
      state = 'backoff';
      break;
    case 'failed':
      state = 'failed';
      break;
    case 'rolled_back':
      state = 'rolled_back';
      break;
    case 'recovery_required':
      state = 'recovery_required';
      break;
    case 'idle':
    default: {
      const checkedAt = parseTimestamp(status.checked_at);
      const fresh = status.last_check_result === 'up_to_date'
        && checkedAt !== null
        && nowMs - checkedAt >= 0
        && nowMs - checkedAt < FRESH_CHECK_MS;
      state = fresh ? 'up_to_date' : 'idle';
      break;
    }
  }

  if (state === 'unsupported') {
    return { ...hiddenDescriptor(), currentVersion };
  }

  let label: string | null = null;
  let primary: UpdateControl | null = null;
  let skip: UpdateControl | null = null;

  switch (state) {
    case 'idle':
      label = '检查更新';
      primary = { label, enabled: can('check'), action: 'check' };
      break;
    case 'up_to_date':
      label = '已是最新';
      primary = { label: '检查更新', enabled: can('check'), action: 'check' };
      break;
    case 'checking':
      label = '正在检查…';
      break;
    case 'available': {
      label = `下载 v${availableVersion}`;
      primary = { label, enabled: can('download'), action: 'download', version: String(availableVersion) };
      skip = {
        label: '跳过此版本',
        enabled: can('skip_version'),
        action: 'skip_version',
        version: canonicalVersion(availableVersion),
      };
      break;
    }
    case 'downloading':
      label = percent === null ? '下载中…' : `下载中 ${percent}%`;
      break;
    case 'verifying':
      label = '正在校验…';
      break;
    case 'ready':
      label = `重启并升级到 v${stagedVersion}…`;
      primary = {
        label,
        enabled: client.kind === 'browser' ? false : can('apply'),
        action: 'apply',
        version: String(stagedVersion),
        stage_id: String(stageId),
      };
      skip = {
        label: '跳过此版本',
        enabled: can('skip_version'),
        action: 'skip_version',
        version: canonicalVersion(stagedVersion),
        stage_id: String(stageId),
      };
      break;
    case 'busy':
      label = '等待升级确认…';
      break;
    case 'applying':
      label = '正在重启并升级…';
      break;
    case 'backoff': {
      const blocked = status.backoff_blocked === true || !can('check');
      label = blocked ? '稍后重试检查更新' : '重试检查更新';
      primary = { label, enabled: !blocked, action: 'check' };
      break;
    }
    case 'failed':
    case 'rolled_back':
      label = '重试检查更新';
      primary = { label, enabled: can('check'), action: 'check' };
      break;
    case 'recovery_required':
      label = '更新需要恢复';
      break;
    default:
      label = '检查更新';
      primary = { label, enabled: can('check'), action: 'check' };
      break;
  }

  const lastResult = normalizeLastResult(status.last_result);
  const errorCode = typeof status.error_code === 'string' && status.error_code ? status.error_code : null;

  let detail: string;
  switch (state) {
    case 'checking':
      detail = '正在检查更新';
      break;
    case 'up_to_date':
      detail = `已是最新版本${currentVersion ? `（v${currentVersion}）` : ''}`;
      break;
    case 'available':
      detail = `新版本 v${availableVersion} 可用`;
      break;
    case 'downloading':
      detail = progressText || '正在下载更新包';
      break;
    case 'verifying':
      detail = progressText ? `${progressText} · 正在校验更新包` : '正在校验更新包';
      break;
    case 'ready':
      detail = `v${stagedVersion} 已下载完成，重启后生效`;
      break;
    case 'busy':
      detail = '请在系统对话框中确认升级';
      break;
    case 'applying':
      detail = '正在重启并升级，界面即将重新加载';
      break;
    case 'backoff':
      detail = '更新服务暂时不可用，稍后自动重试';
      break;
    case 'failed':
      detail = errorHintText(errorCode);
      break;
    case 'rolled_back':
      detail = `更新未完成，已回滚到 ${versionLabel(currentVersion) || '当前版本'}`;
      break;
    case 'recovery_required':
      detail = '更新需要手动恢复，请重新启动桌面应用';
      break;
    default:
      detail = status.busy === true ? '正在处理上一个更新操作' : '点击检查更新';
      break;
  }

  // A newer release on the feed outranks the staged build: the popover offers that download too.
  let secondaryAvailable: UpdateSecondaryOffer | null = null;
  if (state === 'ready' && availableVersion && stagedVersion && compareVersions(availableVersion, stagedVersion) > 0) {
    secondaryAvailable = {
      version: availableVersion,
      download: {
        label: `下载 v${availableVersion}`,
        enabled: can('download'),
        action: 'download',
        version: availableVersion,
      },
      skip: {
        label: '跳过此版本',
        enabled: can('skip_version'),
        action: 'skip_version',
        version: canonicalVersion(availableVersion),
      },
    };
  }

  return {
    state,
    label,
    primary,
    skip,
    visible: true,
    progressPercent: percent,
    progressText,
    detail,
    canCheck: can('check') && state !== 'checking' && status.busy !== true,
    canClear: can('clear_skipped_versions'),
    canChooseLocal: actions !== null && actions.includes('choose_local'),
    skippedVersions: skippedList(status.skipped_versions),
    currentVersion,
    checkedAt: typeof status.checked_at === 'string' ? status.checked_at : null,
    errorCode,
    errorHint: errorCode ? errorHintText(errorCode) : '',
    lastResult,
    resumeFailedCount: Number.isFinite(Number(status.resume_failed_count))
      ? Number(status.resume_failed_count)
      : null,
    secondaryAvailable,
  };
}

/** `true` when the payload shows a bridge the console has not polled before. */
export function bridgeChanged(previous: DesktopUpdateStatus | null, next: DesktopUpdateStatus | null): boolean {
  const before = previous?.bridge_id ?? null;
  const after = next?.bridge_id ?? null;
  return before !== null && after !== null && before !== after;
}

/** The terminal receipt for `requestId`, if the bridge has already recorded one. */
export function findReceipt(
  status: DesktopUpdateStatus | null,
  requestId: string | null,
): UpdateConsoleResult | null {
  if (!status || !requestId || !Array.isArray(status.console_results)) return null;
  const terminal: readonly string[] = ['completed', 'cancelled', 'rejected', 'failed'];
  for (const entry of status.console_results) {
    if (entry && entry.request_id === requestId && terminal.includes(entry.phase)) return entry;
  }
  return null;
}

/** Whether the shell says it began `requestId`: from here a system dialog may take minutes. */
export function requestStarted(status: DesktopUpdateStatus | null, requestId: string | null): boolean {
  return Boolean(requestId) && Array.isArray(status?.console_results)
    && status.console_results.some((entry) => entry?.request_id === requestId && entry.phase === 'started');
}
