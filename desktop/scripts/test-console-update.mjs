// Contract tests for the console's desktop-update surface (static/js/desktop-update.js).
//
// They run in plain Node (`node --test desktop/scripts/test-console-update.mjs`) because the
// controller takes its API, view, timers and visibility as injected collaborators: no browser,
// no DOM and no clock is required.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

import {
  UPDATE_POLL_MS,
  createDomView,
  createUpdateController,
  deriveUpdateView,
  errorHintText,
  formatMiB,
  progressText,
} from '../../static/js/desktop-update.js';

const HERE = dirname(fileURLToPath(import.meta.url));
const MODULE_PATH = join(HERE, '..', '..', 'static', 'js', 'desktop-update.js');
const MIB = 1024 * 1024;
const STAGE_A = 'a'.repeat(32);
const STAGE_B = 'b'.repeat(32);

/** One realistic `GET /api/hub/desktop-update` payload, as desktop_update_bridge.py returns it. */
function statusOf(overrides = {}) {
  return {
    schema_version: 1,
    bridge_id: 'bridge-test',
    supported: true,
    current_version: '1.0.0',
    activity: 'idle',
    available_version: null,
    staged_version: null,
    stage_id: null,
    received_bytes: 0,
    total_bytes: 0,
    auto_apply_eligible: false,
    checked_at: null,
    error_code: null,
    ...overrides,
  };
}

/** A stand-in element: it records text nodes and attributes, and fails loudly on any HTML write. */
function makeElement(label) {
  return {
    label,
    textContent: '',
    hidden: false,
    disabled: false,
    title: '',
    dataset: {},
    attributes: {},
    innerHTML: null,
    outerHTML: null,
    htmlWrites: 0,
    setAttribute(name, value) {
      this.attributes[name] = String(value);
    },
    removeAttribute(name) {
      delete this.attributes[name];
    },
  };
}

function makeElements() {
  return {
    cluster: makeElement('cluster'),
    versionPill: makeElement('versionPill'),
    checkButton: makeElement('checkButton'),
    progress: makeElement('progress'),
    stagePill: makeElement('stagePill'),
    stageText: makeElement('stageText'),
    banner: makeElement('banner'),
    bannerText: makeElement('bannerText'),
    upgradeButton: makeElement('upgradeButton'),
    dismissButton: makeElement('dismissButton'),
    hint: makeElement('hint'),
    hintText: makeElement('hintText'),
  };
}

const flush = () => new Promise((resolve) => setImmediate(resolve));

/** A deterministic timer queue: nothing fires until the test says so. */
function makeTimers() {
  let nextId = 0;
  const queue = new Map();
  return {
    setTimeout(fn, ms) {
      nextId += 1;
      queue.set(nextId, { fn, ms });
      return nextId;
    },
    clearTimeout(id) {
      queue.delete(id);
    },
    pending: () => queue.size,
    delays: () => [...queue.values()].map((entry) => entry.ms),
    async runEarliest() {
      const first = [...queue.entries()][0];
      if (!first) return false;
      queue.delete(first[0]);
      await first[1].fn();
      await flush();
      await flush();
      return true;
    },
  };
}

function makeVisibility(initial = 'visible') {
  let current = initial;
  const listeners = new Set();
  return {
    get: () => current,
    subscribe(handler) {
      listeners.add(handler);
      return () => listeners.delete(handler);
    },
    set(next) {
      current = next;
      for (const handler of [...listeners]) handler();
    },
    listenerCount: () => listeners.size,
  };
}

function makeView() {
  const models = [];
  return {
    models,
    apply(model) {
      models.push(model);
    },
    last() {
      return models[models.length - 1];
    },
  };
}

function makeToast() {
  const messages = [];
  const toast = (message, kind) => {
    messages.push({ message, kind });
  };
  toast.messages = messages;
  toast.text = () => messages.map((entry) => entry.message).join(' | ');
  return toast;
}

function makeApi(nextStatus, { onCheck, onPrompt } = {}) {
  let current = nextStatus;
  const calls = { status: 0, check: 0, prompt: 0, promptArguments: [] };
  return {
    calls,
    setStatus(next) {
      current = next;
    },
    async fetchDesktopUpdateStatus() {
      calls.status += 1;
      return typeof current === 'function' ? current(calls.status) : current;
    },
    async requestDesktopUpdateCheck() {
      calls.check += 1;
      return onCheck ? onCheck(calls.check) : { request_id: 'check-request' };
    },
    async requestDesktopUpdatePrompt(stageId, version) {
      calls.prompt += 1;
      calls.promptArguments.push({ stageId, version });
      return onPrompt ? onPrompt(stageId, version) : { request_id: 'prompt-request' };
    },
  };
}

function makeController({ api, timers, visibility = makeVisibility(), toast = makeToast(), view = makeView(), pollMs } = {}) {
  const controller = createUpdateController({
    api,
    view,
    toast,
    timers: timers || makeTimers(),
    visibility,
    ...(pollMs === undefined ? {} : { pollMs }),
  });
  return { controller, view, toast, visibility };
}

function httpError(status, message, extra = {}) {
  return Object.assign(new Error(message), { status }, extra);
}

// --------------------------------------------------------------- formatting
test('formats byte counts as MiB with a stable shape', () => {
  assert.equal(formatMiB(0), '0 MiB');
  assert.equal(formatMiB(-4), '0 MiB');
  assert.equal(formatMiB(Number.NaN), '0 MiB');
  assert.equal(formatMiB(MIB / 2), '0.5 MiB');
  assert.equal(formatMiB(12 * MIB), '12.0 MiB');
  assert.equal(formatMiB(150 * MIB), '150 MiB');
});

test('builds the compact progress line only for downloading and verifying', () => {
  const downloading = statusOf({
    activity: 'downloading',
    received_bytes: 12 * MIB,
    total_bytes: 40 * MIB,
  });
  assert.equal(progressText(downloading), '下载 12.0 MiB / 40.0 MiB · 30%');

  const verifying = statusOf({ activity: 'verifying', received_bytes: 40 * MIB, total_bytes: 40 * MIB });
  assert.equal(progressText(verifying), '校验 40.0 MiB / 40.0 MiB · 100%');

  // An unknown total has no honest percentage, so only what arrived is stated.
  const unknownTotal = statusOf({ activity: 'downloading', received_bytes: 3 * MIB, total_bytes: 0 });
  assert.equal(progressText(unknownTotal), '下载 3.0 MiB');
  assert.equal(progressText(unknownTotal).includes('%'), false);

  // A stale received count larger than the total cannot inflate the bar past 100%.
  const overshoot = statusOf({ activity: 'downloading', received_bytes: 50 * MIB, total_bytes: 40 * MIB });
  assert.equal(progressText(overshoot), '下载 50.0 MiB / 40.0 MiB · 100%');

  assert.equal(progressText(statusOf({ activity: 'idle' })), '');
  assert.equal(progressText(null), '');
});

test('error codes become plain sentences and never echo the raw code', () => {
  // The exact strings the Rust updater writes into `status.json.error_code`.
  assert.equal(errorHintText('download_sha256_mismatch'), '更新包校验失败，已保留当前版本');
  assert.equal(errorHintText('download_length_mismatch'), '更新包大小与发布信息不符，已停止下载');
  assert.equal(errorHintText('build_info_mismatch'), '更新包与当前版本不匹配，已停止安装');
  assert.equal(errorHintText('insufficient_update_disk_space'), '磁盘空间不足，无法完成更新');
  assert.equal(errorHintText('update_rate_limited'), '更新服务请求过于频繁，稍后自动重试');
  assert.equal(errorHintText('unsafe_update_parent'), '更新目录不安全，已停止更新');
  assert.equal(errorHintText('failed_update_version'), '该版本此前更新失败，已跳过');
  assert.equal(errorHintText('update_recovery_required'), '更新需要手动恢复，请重新启动桌面应用');

  // Codes Rust never emits are not labelled: the map describes the shell, not an invented vocabulary.
  for (const stale of ['checksum_mismatch', 'download_size_mismatch', 'disk_space_low', 'rate_limited',
                       'signature_invalid', 'unsupported_platform', 'insufficient_space']) {
    assert.equal(errorHintText(stale), '更新失败，请稍后重试', stale);
  }

  // A prototype key would otherwise resolve to a function; every non-code stays opaque.
  for (const opaque of ['constructor', 'toString', '__proto__', 'hasOwnProperty', 'valueOf',
                        'E:\\private\\stage\\bad.zip', '', null, undefined, 17]) {
    assert.equal(errorHintText(opaque), '更新失败，请稍后重试', String(opaque));
  }
});

// ------------------------------------------------------------- view deriving
test('an idle supported bridge shows the version pill and the check button', () => {
  const model = deriveUpdateView(statusOf());
  assert.equal(model.supported, true);
  assert.deepEqual(model.version, { visible: true, text: 'v1.0.0' });
  assert.equal(model.check.visible, true);
  assert.equal(model.check.disabled, false);
  assert.equal(model.check.busy, false);
  assert.equal(model.progress.visible, false);
  assert.equal(model.stage.visible, false);
  assert.equal(model.banner.visible, false);
  assert.equal(model.hint.visible, false);
  assert.equal(model.binding, null);
});

test('downloading shows live progress and disables the check button', () => {
  const model = deriveUpdateView(statusOf({
    activity: 'downloading',
    received_bytes: 12 * MIB,
    total_bytes: 40 * MIB,
  }));
  assert.equal(model.progress.visible, true);
  assert.equal(model.progress.text, '下载 12.0 MiB / 40.0 MiB · 30%');
  assert.equal(model.check.disabled, true);
  assert.equal(model.check.busy, false);
});

test('verifying keeps the bytes visible and the check button disabled', () => {
  const model = deriveUpdateView(statusOf({
    activity: 'verifying',
    received_bytes: 40 * MIB,
    total_bytes: 40 * MIB,
  }));
  assert.equal(model.progress.text, '校验 40.0 MiB / 40.0 MiB · 100%');
  assert.equal(model.check.disabled, true);
});

test('an in-flight check click disables the button before the hub answers', () => {
  const model = deriveUpdateView(statusOf(), { checkInFlight: true });
  assert.equal(model.check.disabled, true);
  assert.equal(model.check.busy, true);
});

test('a staged build binds its banner to one exact stage and version', () => {
  const model = deriveUpdateView(statusOf({
    activity: 'staged',
    staged_version: '1.2.3',
    stage_id: STAGE_A,
  }));
  assert.equal(model.banner.visible, true);
  assert.equal(model.banner.text, '新版本 v1.2.3 已就绪，重启后完成升级');
  assert.equal(model.banner.tone, 'success');
  assert.equal(model.banner.upgradeDisabled, false);
  assert.equal(model.banner.dismissDisabled, false);
  assert.deepEqual(model.binding, { stageId: STAGE_A, version: '1.2.3' });
  assert.equal(model.stage.visible, true);
  assert.equal(model.stage.text, 'v1.2.3 可升级');
  assert.equal(model.progress.visible, false);
});

test('auto_apply_eligible exposes the staged banner even outside activity "staged"', () => {
  const model = deriveUpdateView(statusOf({
    activity: 'available',
    staged_version: '1.2.3',
    stage_id: STAGE_A,
    auto_apply_eligible: true,
  }));
  assert.equal(model.banner.visible, true);
  assert.deepEqual(model.binding, { stageId: STAGE_A, version: '1.2.3' });
});

test('a half-reported stage never becomes an actionable prompt', () => {
  const missingId = deriveUpdateView(statusOf({ activity: 'staged', staged_version: '1.2.3', stage_id: null }));
  assert.equal(missingId.binding, null);
  assert.equal(missingId.banner.visible, false);

  const missingVersion = deriveUpdateView(statusOf({ activity: 'staged', staged_version: null, stage_id: STAGE_A }));
  assert.equal(missingVersion.binding, null);
  assert.equal(missingVersion.banner.visible, false);
});

test('applying reports the restart and disables every action', () => {
  const model = deriveUpdateView(statusOf({
    activity: 'applying',
    staged_version: '1.2.3',
    stage_id: STAGE_A,
  }));
  assert.equal(model.banner.visible, true);
  assert.equal(model.banner.text, '正在应用更新 v1.2.3，应用即将重启…');
  assert.equal(model.banner.tone, 'pending');
  assert.equal(model.banner.upgradeDisabled, true);
  assert.equal(model.banner.dismissDisabled, true);
  assert.equal(model.check.disabled, true);
  assert.equal(model.stage.visible, true);
  assert.equal(model.stage.text, '正在升级 v1.2.3');
});

test('rolled_back, recovery_required and failed surface one concise hint each', () => {
  const rolledBack = deriveUpdateView(statusOf({ activity: 'rolled_back' }));
  assert.equal(rolledBack.hint.visible, true);
  assert.equal(rolledBack.hint.tone, 'warning');
  assert.equal(rolledBack.hint.text, '更新未完成，已回滚到 v1.0.0');

  const recovery = deriveUpdateView(statusOf({ activity: 'recovery_required' }));
  assert.equal(recovery.hint.visible, true);
  assert.equal(recovery.hint.tone, 'danger');

  const failed = deriveUpdateView(statusOf({ activity: 'failed', error_code: 'download_sha256_mismatch' }));
  assert.equal(failed.hint.visible, true);
  assert.equal(failed.hint.tone, 'danger');
  assert.equal(failed.hint.text, '更新包校验失败，已保留当前版本');
  assert.equal(failed.hint.text.includes('download_sha256_mismatch'), false);

  const prototypeKey = deriveUpdateView(statusOf({ activity: 'failed', error_code: 'constructor' }));
  assert.equal(prototypeKey.hint.text, '更新失败，请稍后重试');
  assert.equal(prototypeKey.hint.text.includes('constructor'), false);

  const opaque = deriveUpdateView(statusOf({ activity: 'failed', error_code: 'C:\\Users\\me\\stage' }));
  assert.equal(opaque.hint.text, '更新失败，请稍后重试');
  assert.equal(opaque.hint.text.includes('Users'), false);
});

test('source and dev mode hide every action without reporting an error', () => {
  const model = deriveUpdateView(statusOf({ supported: false, activity: 'unsupported' }));
  assert.equal(model.supported, false);
  assert.deepEqual(model.version, { visible: true, text: 'v1.0.0' });
  assert.equal(model.check.visible, false);
  assert.equal(model.check.disabled, true);
  assert.equal(model.progress.visible, false);
  assert.equal(model.stage.visible, false);
  assert.equal(model.banner.visible, false);
  assert.equal(model.hint.visible, false);
  assert.equal(model.binding, null);

  const noVersion = deriveUpdateView(statusOf({ supported: false, current_version: null }));
  assert.equal(noVersion.version.visible, false);
});

test('nothing is rendered before the first status arrives', () => {
  const model = deriveUpdateView(null);
  assert.equal(model.version.visible, false);
  assert.equal(model.check.visible, false);
  assert.equal(model.check.disabled, true);
  assert.equal(model.banner.visible, false);
  assert.equal(model.hint.visible, false);
});

// ------------------------------------------------------------- dom view
test('the DOM view writes text nodes and never HTML', () => {
  const elements = makeElements();
  const view = createDomView(elements);

  view.apply(deriveUpdateView(statusOf({ activity: 'staged', staged_version: '1.2.3', stage_id: STAGE_A })));
  assert.equal(elements.cluster.hidden, false);
  assert.equal(elements.versionPill.textContent, 'v1.0.0');
  assert.equal(elements.versionPill.hidden, false);
  assert.equal(elements.checkButton.hidden, false);
  assert.equal(elements.checkButton.disabled, false);
  assert.equal(elements.progress.textContent, '');
  assert.equal(elements.progress.hidden, true);
  assert.equal(elements.stageText.textContent, 'v1.2.3 可升级');
  assert.equal(elements.stagePill.hidden, false);
  assert.equal(elements.bannerText.textContent, '新版本 v1.2.3 已就绪，重启后完成升级');
  assert.equal(elements.banner.hidden, false);
  assert.equal(elements.banner.dataset.tone, 'success');
  assert.equal(elements.upgradeButton.disabled, false);
  assert.equal(elements.upgradeButton.hidden, false);
  assert.equal(elements.dismissButton.hidden, false);
  assert.equal(elements.hint.hidden, true);

  view.apply(deriveUpdateView(statusOf({ supported: false, activity: 'unsupported' })));
  assert.equal(elements.cluster.hidden, false);
  assert.equal(elements.banner.hidden, true);
  assert.equal(elements.checkButton.hidden, true);
  assert.equal(elements.stagePill.hidden, true);
  assert.equal(elements.hint.hidden, true);

  // Before the first poll nothing at all is rendered, so the cluster itself collapses.
  view.apply(deriveUpdateView(null));
  assert.equal(elements.cluster.hidden, true);
  assert.equal(elements.versionPill.hidden, true);

  for (const element of Object.values(elements)) {
    assert.equal(element.innerHTML, null, `${element.label} received innerHTML`);
    assert.equal(element.outerHTML, null, `${element.label} received outerHTML`);
  }
});

test('the update module never assigns HTML markup', () => {
  // Comments are allowed to talk about the rule; only executable code is scanned.
  const source = readFileSync(MODULE_PATH, 'utf8')
    .replace(/\/\*[\s\S]*?\*\//g, '')
    .replace(/\/\/[^\n]*/g, '');
  for (const forbidden of ['innerHTML', 'outerHTML', 'insertAdjacentHTML', 'document.write']) {
    assert.equal(source.includes(forbidden), false, `static/js/desktop-update.js uses ${forbidden}`);
  }
});

// ------------------------------------------------------------- controller
test('the controller polls every five seconds while the page is visible', async () => {
  const api = makeApi(statusOf());
  const timers = makeTimers();
  const { controller } = makeController({ api, timers });

  await controller.start();
  assert.equal(api.calls.status, 1);
  assert.deepEqual(timers.delays(), [UPDATE_POLL_MS]);
  assert.equal(UPDATE_POLL_MS, 5000);

  assert.equal(await timers.runEarliest(), true);
  assert.equal(api.calls.status, 2);
  assert.deepEqual(timers.delays(), [5000]);

  controller.stop();
  assert.equal(timers.pending(), 0);
});

test('a failing status poll stays quiet and keeps the five-second cadence', async () => {
  const api = makeApi(statusOf());
  let failFirst = true;
  api.fetchDesktopUpdateStatus = async () => {
    api.calls.status += 1;
    if (failFirst) {
      failFirst = false;
      throw httpError(403, 'Desktop update requires a loopback connection');
    }
    return statusOf();
  };
  const timers = makeTimers();
  const { controller, toast, view } = makeController({ api, timers });

  await controller.start();
  assert.equal(api.calls.status, 1);
  assert.equal(toast.messages.length, 0, 'a refused status poll must not toast');
  assert.equal(view.last().version.visible, false);
  assert.deepEqual(timers.delays(), [UPDATE_POLL_MS]);

  await timers.runEarliest();
  assert.equal(api.calls.status, 2);
  assert.equal(view.last().version.text, 'v1.0.0');
  controller.stop();
});

test('a hidden page stops polling and becoming visible polls at once', async () => {
  const api = makeApi(statusOf());
  const timers = makeTimers();
  const visibility = makeVisibility('visible');
  const { controller } = makeController({ api, timers, visibility });

  await controller.start();
  assert.equal(api.calls.status, 1);

  visibility.set('hidden');
  assert.equal(timers.pending(), 0);
  assert.equal(await timers.runEarliest(), false);
  assert.equal(api.calls.status, 1);

  visibility.set('visible');
  await flush();
  assert.equal(api.calls.status, 2);
  assert.deepEqual(timers.delays(), [5000]);
  controller.stop();
});

test('a hidden page at startup waits for visibility before the first poll', async () => {
  const api = makeApi(statusOf());
  const timers = makeTimers();
  const visibility = makeVisibility('hidden');
  const { controller } = makeController({ api, timers, visibility });

  await controller.start();
  assert.equal(api.calls.status, 0);
  assert.equal(timers.pending(), 0);

  visibility.set('visible');
  await flush();
  assert.equal(api.calls.status, 1);
  assert.deepEqual(timers.delays(), [5000]);
  controller.stop();
});

test('the upgrade click sends the exact pair that is on screen', async () => {
  const api = makeApi(statusOf({ activity: 'staged', staged_version: '1.5.0', stage_id: STAGE_A }));
  const { controller, view } = makeController({ api });

  await controller.start();
  assert.equal(view.last().binding.version, '1.5.0');

  assert.equal(await controller.prompt(), true);
  assert.deepEqual(api.calls.promptArguments, [{ stageId: STAGE_A, version: '1.5.0' }]);
});

test('the upgrade click follows the displayed stage, never a pair the hub replaced', async () => {
  const api = makeApi(statusOf({ activity: 'staged', staged_version: '1.5.0', stage_id: STAGE_A }));
  const { controller, view } = makeController({ api });
  await controller.start();

  api.setStatus(statusOf({ activity: 'staged', staged_version: '1.6.0', stage_id: STAGE_B }));
  await controller.refresh();
  assert.equal(view.last().binding.stageId, STAGE_B);

  assert.equal(await controller.prompt(), true);
  assert.deepEqual(api.calls.promptArguments, [{ stageId: STAGE_B, version: '1.6.0' }]);
});

test('a second upgrade click while one is in flight is ignored', async () => {
  let release;
  const api = makeApi(statusOf({ activity: 'staged', staged_version: '1.5.0', stage_id: STAGE_A }), {
    onPrompt: () => new Promise((resolve) => { release = resolve; }),
  });
  const { controller } = makeController({ api });
  await controller.start();

  const first = controller.prompt();
  await flush();
  const second = controller.prompt();
  assert.equal(await second, false);
  assert.equal(api.calls.prompt, 1);

  release({ request_id: 'prompt-request' });
  assert.equal(await first, true);
  assert.equal(api.calls.prompt, 1);
});

test('a stale-stage 409 refreshes the status and explains itself in a toast', async () => {
  const api = makeApi(statusOf({ activity: 'staged', staged_version: '1.5.0', stage_id: STAGE_A }), {
    onPrompt: async () => {
      api.setStatus(statusOf({ activity: 'staged', staged_version: '1.6.0', stage_id: STAGE_B }));
      throw httpError(409, 'Desktop update stage has changed');
    },
  });
  const { controller, toast, view } = makeController({ api });
  await controller.start();

  assert.equal(await controller.prompt(), true);
  assert.equal(api.calls.prompt, 1);
  assert.deepEqual(api.calls.promptArguments, [{ stageId: STAGE_A, version: '1.5.0' }]);
  // The 409 forced a re-read, so the banner now binds the pair the hub really holds.
  assert.equal(view.last().binding.stageId, STAGE_B);
  assert.equal(view.last().binding.version, '1.6.0');
  assert.match(toast.text(), /已重新读取最新版本/);
});

test('a 429 upgrade is reported with the Retry-After seconds', async () => {
  const api = makeApi(statusOf({ activity: 'staged', staged_version: '1.5.0', stage_id: STAGE_A }), {
    onPrompt: async () => { throw httpError(429, 'Desktop update request is rate limited', { retryAfter: 12 }); },
  });
  const { controller, toast } = makeController({ api });
  await controller.start();

  assert.equal(await controller.prompt(), true);
  assert.match(toast.text(), /12 秒/);
});

test('a 202 prompt acknowledgement says the request was sent, never that a dialog opened', async () => {
  const api = makeApi(statusOf({ activity: 'staged', staged_version: '1.5.0', stage_id: STAGE_A }));
  const { controller, toast } = makeController({ api });
  await controller.start();

  assert.equal(await controller.prompt(), true);
  assert.equal(toast.messages.length, 1);
  const [entry] = toast.messages;
  // `202` means queued: the shell may still discard a stale stage or skip while another dialog is up.
  assert.equal(entry.kind, 'info');
  assert.equal(entry.message, '升级确认请求已发送到桌面应用，请留意系统弹窗');
  for (const promise of ['请确认', '已打开', '已弹出', '确认后重启']) {
    assert.equal(entry.message.includes(promise), false, `the acknowledgement promises ${promise}`);
  }
});

test('a definitive 404 clears the stale actionable controls at once', async () => {
  const staged = statusOf({ activity: 'staged', staged_version: '1.5.0', stage_id: STAGE_A });
  const checkApi = makeApi(staged, {
    onCheck: async () => { throw httpError(404, 'Desktop update bridge is disabled'); },
  });
  const checkRun = makeController({ api: checkApi });
  await checkRun.controller.start();
  assert.equal(checkRun.view.last().banner.visible, true);
  assert.equal(checkRun.view.last().check.visible, true);

  assert.equal(await checkRun.controller.check(), true);
  const cleared = checkRun.view.last();
  assert.equal(cleared.supported, false);
  assert.equal(cleared.check.visible, false, 'a disabled bridge must not keep the check button');
  assert.equal(cleared.stage.visible, false, 'a disabled bridge must not keep the stage pill');
  assert.equal(cleared.banner.visible, false, 'a disabled bridge must not keep the upgrade banner');
  assert.equal(cleared.binding, null);
  // The build in use is still worth reporting, so the version pill survives.
  assert.equal(cleared.version.text, 'v1.0.0');
  assert.match(checkRun.toast.text(), /不支持自动更新/);
  // And the cleared surface refuses the next click instead of re-sending it.
  assert.equal(await checkRun.controller.check(), false);
  assert.equal(checkApi.calls.check, 1);

  const promptApi = makeApi(staged, {
    onPrompt: async () => { throw httpError(404, 'Desktop update bridge is disabled'); },
  });
  const promptRun = makeController({ api: promptApi });
  await promptRun.controller.start();
  assert.equal(await promptRun.controller.prompt(), true);
  assert.equal(promptApi.calls.prompt, 1);
  assert.equal(promptRun.view.last().supported, false);
  assert.equal(promptRun.view.last().banner.visible, false);
  assert.equal(promptRun.view.last().binding, null);
  assert.match(promptRun.toast.text(), /不支持自动更新/);
  assert.equal(await promptRun.controller.prompt(), false);
  assert.equal(promptApi.calls.prompt, 1);
});

test('check clicks are de-duplicated while one request is in flight', async () => {
  let release;
  const api = makeApi(statusOf(), {
    onCheck: () => new Promise((resolve) => { release = resolve; }),
  });
  const { controller, view } = makeController({ api });
  await controller.start();

  const first = controller.check();
  await flush();
  assert.equal(view.last().check.disabled, true);
  assert.equal(await controller.check(), false);
  assert.equal(api.calls.check, 1);

  release({ request_id: 'check-request' });
  assert.equal(await first, true);
  assert.equal(api.calls.check, 1);
  assert.equal(view.last().check.disabled, false);
});

test('check clicks refuse to fire while the bridge is busy or unsupported', async () => {
  const downloading = makeApi(statusOf({ activity: 'downloading', received_bytes: MIB, total_bytes: 4 * MIB }));
  const first = makeController({ api: downloading });
  await first.controller.start();
  assert.equal(await first.controller.check(), false);
  assert.equal(downloading.calls.check, 0);
  assert.equal(first.view.last().check.disabled, true);

  const unsupported = makeApi(statusOf({ supported: false, activity: 'unsupported' }));
  const second = makeController({ api: unsupported });
  await second.controller.start();
  assert.equal(await second.controller.check(), false);
  assert.equal(unsupported.calls.check, 0);

  const staged = makeApi(statusOf({ activity: 'staged', staged_version: '1.5.0', stage_id: STAGE_A }));
  const third = makeController({ api: staged });
  await third.controller.start();
  assert.equal(await third.controller.check(), true);
  assert.equal(staged.calls.check, 1);
});

test('a 429 check respects Retry-After and leaves the button usable again', async () => {
  const api = makeApi(statusOf(), {
    onCheck: async () => { throw httpError(429, 'rate limited', { retryAfter: 30 }); },
  });
  const { controller, toast, view } = makeController({ api });
  await controller.start();

  assert.equal(await controller.check(), true);
  assert.equal(api.calls.check, 1);
  assert.match(toast.text(), /30 秒/);
  assert.equal(view.last().check.disabled, false);
  assert.equal(view.last().check.busy, false);
});

test('a dismissed banner stays dismissed for that stage and returns for a new one', async () => {
  const api = makeApi(statusOf({ activity: 'staged', staged_version: '1.5.0', stage_id: STAGE_A }));
  const { controller, view } = makeController({ api });
  await controller.start();
  assert.equal(view.last().banner.visible, true);

  assert.equal(controller.dismiss(), true);
  assert.equal(view.last().banner.visible, false);
  // The compact top-bar indicator stays available while the banner is gone.
  assert.equal(view.last().stage.visible, true);
  assert.equal(view.last().binding.version, '1.5.0');

  await controller.refresh();
  assert.equal(view.last().banner.visible, false);
  assert.equal(view.last().binding.stageId, STAGE_A);

  assert.equal(controller.showBanner(), true);
  assert.equal(view.last().banner.visible, true);

  controller.dismiss();
  api.setStatus(statusOf({ activity: 'staged', staged_version: '1.6.0', stage_id: STAGE_B }));
  await controller.refresh();
  assert.equal(view.last().banner.visible, true);
  assert.equal(view.last().binding.stageId, STAGE_B);
});

test('the upgrade action does nothing without a displayed stage', async () => {
  const api = makeApi(statusOf());
  const { controller } = makeController({ api });
  await controller.start();

  assert.equal(await controller.prompt(), false);
  assert.equal(api.calls.prompt, 0);
  assert.equal(controller.dismiss(), false);
});
