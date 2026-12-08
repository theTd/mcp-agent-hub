// Desktop update controller: "检查更新" and "重启并升级…" for the console top bar.
//
// The module is deliberately split into three layers so `desktop/scripts/test-console-update.mjs`
// can drive the whole decision path in plain Node with no DOM:
//
//   1. `deriveUpdateView(status, options)` — a pure status -> view-model mapping (no DOM, no timers).
//   2. `createDomView(elements)`           — applies that model through text nodes only.
//   3. `createUpdateController(options)`   — polling, click de-duplication, 409/429 recovery and toasts.
//
// The console never restarts the application itself: the upgrade button only asks the desktop
// shell to open its own native confirmation dialog for one exact staged `(stage_id, version)`.
//
// Security: every version, progress and status string written by this module goes through
// `textContent`. The module never assigns `innerHTML` (the unit test asserts that on the source).

export const UPDATE_POLL_MS = 5000;

const MIB = 1024 * 1024;
const BUSY_ACTIVITIES = new Set(['checking', 'downloading', 'verifying', 'applying']);
const PROGRESS_ACTIVITIES = new Set(['downloading', 'verifying']);

// Error codes the bridge may report; each becomes one plain sentence. The keys are the exact strings
// `desktop/src-tauri/src/{update_feed,update_store,update_helper,update_controller}.rs` write into
// `status.json.error_code` — `download_length_mismatch` (not `download_size_mismatch`),
// `insufficient_update_disk_space` (not `disk_space_low`), `update_rate_limited` (not `rate_limited`).
// Unknown codes fall back to the generic line so a raw code (or anything path-like behind it) never
// reaches the page.
const ERROR_HINTS = {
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
};
const FALLBACK_ERROR_HINT = '更新失败，请稍后重试';

/** `v1.0.0` for a version string, `''` when the hub did not report one. */
export function versionLabel(value) {
  return typeof value === 'string' && value ? `v${value}` : '';
}

/** Bytes as MiB: one decimal under 100 MiB, whole numbers above, `0 MiB` for nothing yet. */
export function formatMiB(bytes) {
  const value = (Number(bytes) || 0) / MIB;
  if (!(value > 0)) return '0 MiB';
  if (value >= 100) return `${Math.round(value)} MiB`;
  return `${value.toFixed(1)} MiB`;
}

/** The compact live progress line for `downloading` / `verifying`; `''` for any other activity. */
export function progressText(status) {
  if (!status || !PROGRESS_ACTIVITIES.has(status.activity)) return '';
  const received = Number.isFinite(status.received_bytes) ? Math.max(0, status.received_bytes) : 0;
  const total = Number.isFinite(status.total_bytes) ? Math.max(0, status.total_bytes) : 0;
  const label = status.activity === 'verifying' ? '校验' : '下载';
  if (total > 0) {
    const percent = Math.min(100, Math.floor((received * 100) / total));
    return `${label} ${formatMiB(received)} / ${formatMiB(total)} · ${percent}%`;
  }
  // Total unknown: no percentage to state, so only show what has arrived.
  return `${label} ${formatMiB(received)}`;
}

/** One friendly sentence for an `error_code`, never the raw code itself. */
export function errorHintText(code) {
  // `Object.hasOwn` keeps prototype names (`constructor`, `toString`) from resolving to functions.
  return typeof code === 'string' && Object.hasOwn(ERROR_HINTS, code)
    ? ERROR_HINTS[code]
    : FALLBACK_ERROR_HINT;
}

function activityHint(status, supported) {
  if (!supported) return null;
  switch (status.activity) {
    case 'rolled_back':
      return { text: `更新未完成，已回滚到 ${versionLabel(status.current_version) || '当前版本'}`, tone: 'warning' };
    case 'recovery_required':
      return { text: '更新需要手动恢复，请重新启动桌面应用', tone: 'danger' };
    case 'failed':
      return { text: errorHintText(status.error_code), tone: 'danger' };
    case 'backoff':
      return { text: '更新服务暂时不可用，稍后自动重试', tone: 'muted' };
    default:
      return null;
  }
}

const EMPTY_VIEW = {
  supported: false,
  activity: 'unsupported',
  version: { visible: false, text: '' },
  check: { visible: false, disabled: true, busy: false },
  progress: { visible: false, text: '' },
  stage: { visible: false, text: '' },
  banner: { visible: false, text: '', tone: 'success', upgradeDisabled: true, dismissDisabled: true },
  hint: { visible: false, text: '', tone: 'muted' },
  binding: null,
};

/**
 * Pure mapping: one desktop-update status payload -> everything the top bar may show.
 *
 * `options.dismissedStageId` is the stage the user already waved away, `options.checkInFlight` /
 * `options.promptInFlight` are the controller's in-flight flags. `binding` is what the upgrade
 * button is allowed to send — the exact pair currently on screen, never a newer one heard of by a
 * background poll the user has not seen yet.
 */
export function deriveUpdateView(status, options = {}) {
  if (!status || typeof status !== 'object') return { ...EMPTY_VIEW };
  const supported = status.supported === true;
  const activity = typeof status.activity === 'string' && status.activity ? status.activity : (supported ? 'idle' : 'unsupported');
  const dismissed = typeof options.dismissedStageId === 'string' && options.dismissedStageId
    ? options.dismissedStageId : null;
  const checkInFlight = options.checkInFlight === true;
  const promptInFlight = options.promptInFlight === true;

  const currentVersion = versionLabel(status.current_version);
  const stagedVersion = versionLabel(status.staged_version);
  const stageId = typeof status.stage_id === 'string' && status.stage_id ? status.stage_id : null;

  const busy = BUSY_ACTIVITIES.has(activity);
  const applying = activity === 'applying';
  const stageReady = supported && Boolean(stagedVersion && stageId)
    && (activity === 'staged' || status.auto_apply_eligible === true);
  const binding = stageReady ? { stageId, version: status.staged_version } : null;

  const progress = supported ? progressText(status) : '';
  const hint = activityHint({ ...status, activity }, supported);

  const bannerVisible = applying || (stageReady && stageId !== dismissed);
  let bannerText = '';
  if (applying) {
    bannerText = `正在应用更新${stagedVersion ? ` ${stagedVersion}` : ''}，应用即将重启…`;
  } else if (stageReady) {
    bannerText = `新版本 ${stagedVersion} 已就绪，重启后完成升级`;
  }

  const stageVisible = applying || stageReady;
  let stageText = '';
  if (applying) {
    stageText = `正在升级${stagedVersion ? ` ${stagedVersion}` : ''}`;
  } else if (stageReady) {
    stageText = `${stagedVersion} 可升级`;
  }

  return {
    supported,
    activity,
    version: { visible: Boolean(currentVersion), text: currentVersion },
    check: {
      visible: supported,
      disabled: !supported || busy || checkInFlight,
      busy: activity === 'checking' || checkInFlight,
    },
    progress: { visible: Boolean(progress), text: progress },
    stage: { visible: stageVisible, text: stageText },
    banner: {
      visible: bannerVisible,
      text: bannerText,
      // Green while the build waits for a click, blue once the shell is already applying it.
      tone: applying ? 'pending' : 'success',
      upgradeDisabled: promptInFlight || applying || !binding,
      // Once the shell is applying the update there is nothing left to postpone.
      dismissDisabled: applying || !binding,
    },
    hint: hint
      ? { visible: true, text: hint.text, tone: hint.tone }
      : { visible: false, text: '', tone: 'muted' },
    binding,
  };
}

// ------------------------------------------------------------------- DOM view
function setText(el, text) {
  if (el && el.textContent !== text) el.textContent = text;
}

function setHidden(el, hidden) {
  if (!el) return;
  el.hidden = Boolean(hidden);
  if (typeof el.setAttribute === 'function') {
    if (hidden) el.setAttribute('hidden', '');
    else if (typeof el.removeAttribute === 'function') el.removeAttribute('hidden');
  }
}

function setDisabled(el, disabled) {
  if (el) el.disabled = Boolean(disabled);
}

function setTitle(el, text) {
  if (el) el.title = text;
}

function setDataset(el, key, value) {
  if (el && el.dataset) el.dataset[key] = value;
}

/**
 * Binds the model to the console's own elements. Every string lands on a text node; the only
 * attributes touched are `hidden`, `disabled`, `data-*` and `title`.
 */
export function createDomView(elements = {}) {
  return {
    apply(model) {
      const clusterVisible = model.version.visible || model.check.visible
        || model.progress.visible || model.stage.visible;
      setHidden(elements.cluster, !clusterVisible);

      setText(elements.versionPill, model.version.text);
      setHidden(elements.versionPill, !model.version.visible);

      setHidden(elements.checkButton, !model.check.visible);
      setDisabled(elements.checkButton, model.check.disabled);
      setDataset(elements.checkButton, 'busy', model.check.busy ? 'true' : 'false');
      setTitle(elements.checkButton, model.check.busy ? '正在检查更新…' : '检查更新');

      setText(elements.progress, model.progress.text);
      setHidden(elements.progress, !model.progress.visible);

      setText(elements.stageText, model.stage.text);
      setHidden(elements.stagePill, !model.stage.visible);
      setTitle(elements.stagePill, model.stage.visible ? '查看更新详情' : '');

      setText(elements.bannerText, model.banner.text);
      setHidden(elements.banner, !model.banner.visible);
      setDataset(elements.banner, 'tone', model.banner.tone);
      setHidden(elements.upgradeButton, !model.banner.visible);
      setDisabled(elements.upgradeButton, model.banner.upgradeDisabled);
      setHidden(elements.dismissButton, !model.banner.visible);
      setDisabled(elements.dismissButton, model.banner.dismissDisabled);

      setText(elements.hintText, model.hint.text);
      setHidden(elements.hint, !model.hint.visible);
      setDataset(elements.hint, 'tone', model.hint.tone);
    },
  };
}

// -------------------------------------------------------------------- controller
const DEFAULT_TIMERS = {
  setTimeout: (fn, ms) => setTimeout(fn, ms),
  clearTimeout: (id) => clearTimeout(id),
};

function readVisibility(visibility) {
  if (!visibility) return 'visible';
  if (typeof visibility.get === 'function') return visibility.get();
  if (typeof visibility.state === 'string') return visibility.state;
  return 'visible';
}

function retryAfterSeconds(err) {
  const value = Number(err?.retryAfter);
  return Number.isFinite(value) && value >= 0 ? Math.ceil(value) : null;
}

/**
 * The whole update surface as one controller. Everything visible or timing-related is injected:
 * `api` (status / check / prompt), `view` (`.apply(model)`), `toast`, `timers`, `visibility`.
 */
export function createUpdateController(options = {}) {
  const api = options.api || {};
  const view = options.view || { apply() {} };
  const toast = typeof options.toast === 'function' ? options.toast : () => {};
  const timers = options.timers || DEFAULT_TIMERS;
  const visibility = options.visibility || null;
  const pollMs = Number.isFinite(options.pollMs) ? Math.max(0, options.pollMs) : UPDATE_POLL_MS;

  const state = {
    status: null,
    model: { ...EMPTY_VIEW },
    dismissedStageId: null,
    statusPromise: null,
    statusQueued: false,
    checkInFlight: false,
    promptInFlight: false,
    running: false,
    timer: null,
    unsubscribe: null,
  };

  function render() {
    state.model = deriveUpdateView(state.status, {
      dismissedStageId: state.dismissedStageId,
      checkInFlight: state.checkInFlight,
      promptInFlight: state.promptInFlight,
    });
    view.apply(state.model);
    return state.model;
  }

  function visible() {
    return readVisibility(visibility) !== 'hidden';
  }

  function cancelTimer() {
    if (state.timer !== null) {
      timers.clearTimeout(state.timer);
      state.timer = null;
    }
  }

  function scheduleNext() {
    if (!state.running || !visible()) return;
    cancelTimer();
    state.timer = timers.setTimeout(() => {
      state.timer = null;
      void tick();
    }, pollMs);
  }

  /** One poll; a second call while one is in flight only marks "run again right after". */
  function fetchStatus() {
    if (state.statusPromise) {
      state.statusQueued = true;
      return state.statusPromise;
    }
    const promise = (async () => {
      let repeat = true;
      while (repeat) {
        repeat = false;
        try {
          const data = await api.fetchDesktopUpdateStatus();
          if (data && typeof data === 'object') {
            state.status = data;
            render();
          }
        } catch {
          // A failed status poll must stay quiet: the update pill simply keeps its last state.
        }
        if (state.statusQueued) {
          state.statusQueued = false;
          repeat = true;
        }
      }
    })();
    state.statusPromise = promise;
    // Cleared from both outcomes, so a view that throws cannot wedge polling forever.
    const settle = () => {
      if (state.statusPromise === promise) state.statusPromise = null;
    };
    promise.then(settle, settle);
    return promise;
  }

  function tick() {
    if (!state.running || !visible()) return Promise.resolve();
    scheduleNext();
    return fetchStatus();
  }

  function onVisibilityChange() {
    if (!state.running) return;
    if (!visible()) {
      cancelTimer();
      return;
    }
    scheduleNext();
    void fetchStatus();
  }

  async function start() {
    state.running = true;
    if (!state.unsubscribe && visibility && typeof visibility.subscribe === 'function') {
      state.unsubscribe = visibility.subscribe(onVisibilityChange);
    }
    if (!visible()) return;
    scheduleNext();
    await fetchStatus();
  }

  function stop() {
    state.running = false;
    cancelTimer();
    if (typeof state.unsubscribe === 'function') {
      state.unsubscribe();
      state.unsubscribe = null;
    }
  }

  /**
   * A definitive `404` means the bridge is switched off (source mode, or a shell without the handoff):
   * every actionable control has to disappear at once instead of leaving a dead banner on screen.
   * The version pill stays, because the hub still knows which build is running.
   */
  function markUnsupported() {
    const previous = state.status && typeof state.status === 'object' ? state.status : {};
    state.status = {
      ...previous,
      supported: false,
      activity: 'unsupported',
      available_version: null,
      staged_version: null,
      stage_id: null,
      received_bytes: 0,
      total_bytes: 0,
      auto_apply_eligible: false,
      error_code: null,
    };
    state.dismissedStageId = null;
    render();
  }

  async function notifyFailure(err, action) {
    const status = Number(err?.status);
    if (status === 409) {
      // The stage moved under the banner (or a slot is busy): re-read before saying anything,
      // so the next click binds the pair the hub actually holds now.
      await fetchStatus();
      toast(action === 'prompt' ? '更新状态已变化，已重新读取最新版本' : '更新请求繁忙，请稍后再试', 'info');
      return;
    }
    if (status === 429) {
      const wait = retryAfterSeconds(err);
      toast(wait ? `操作过于频繁，请 ${wait} 秒后再试` : '操作过于频繁，请稍后再试', 'info');
      return;
    }
    if (status === 404) {
      markUnsupported();
      toast('当前环境不支持自动更新', 'info');
      return;
    }
    toast(action === 'prompt' ? '无法打开更新确认窗口，请稍后再试' : '检查更新失败，请稍后再试', 'error');
  }

  /** "检查更新" click. Returns true when a request was actually dispatched. */
  async function check() {
    if (state.checkInFlight) return false;
    const status = state.status;
    if (!status || status.supported !== true) return false;
    if (BUSY_ACTIVITIES.has(status.activity)) return false;

    state.checkInFlight = true;
    render();
    let dispatched = false;
    try {
      dispatched = true;
      await api.requestDesktopUpdateCheck();
      toast('已请求检查更新', 'info');
      await fetchStatus();
    } catch (err) {
      await notifyFailure(err, 'check');
    } finally {
      state.checkInFlight = false;
      render();
    }
    return dispatched;
  }

  /**
   * "重启并升级…" click. Uses the pair currently on screen: the button only ever asks the
   * desktop shell to confirm that exact staged update.
   */
  async function prompt() {
    if (state.promptInFlight) return false;
    const binding = state.model.binding;
    if (!binding || !binding.stageId || !binding.version) return false;
    if (!state.model.banner.visible || state.model.banner.upgradeDisabled) return false;

    state.promptInFlight = true;
    render();
    let dispatched = false;
    try {
      dispatched = true;
      await api.requestDesktopUpdatePrompt(binding.stageId, binding.version);
      // `202` only means the request reached the desktop shell: it may still discard a stale stage,
      // skip because another dialog or operation is active, or find the user away. Say "sent", not
      // "the dialog is open".
      toast('升级确认请求已发送到桌面应用，请留意系统弹窗', 'info');
      await fetchStatus();
    } catch (err) {
      await notifyFailure(err, 'prompt');
    } finally {
      state.promptInFlight = false;
      render();
    }
    return dispatched;
  }

  /** "稍后" click: hides the banner for this exact stage only; the top bar keeps the indicator. */
  function dismiss() {
    const binding = state.model.binding;
    if (!binding || !binding.stageId) return false;
    state.dismissedStageId = binding.stageId;
    render();
    return true;
  }

  /** The top-bar indicator reopens the banner the user waved away, still for the same stage. */
  function showBanner() {
    if (!state.model.binding) return false;
    state.dismissedStageId = null;
    render();
    return true;
  }

  render();

  return {
    start,
    stop,
    refresh: fetchStatus,
    check,
    prompt,
    dismiss,
    showBanner,
    getModel: () => state.model,
    getStatus: () => state.status,
    isPolling: () => state.running,
  };
}
