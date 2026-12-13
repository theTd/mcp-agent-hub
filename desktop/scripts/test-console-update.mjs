/**
 * Contract tests for the console's desktop-update surface, run against the **built** bundle
 * (`static/dist/wave0.mjs`) rather than the TypeScript sources, so a green run means the artifact
 * that ships is the one that matches `desktop/update-ui-states.json`.
 *
 *   node --test desktop/scripts/test-console-update.mjs
 *
 * The bundle must import cleanly with no DOM (that alone is the "no side effects on import" proof),
 * every fixture case must reproduce its `console` block verbatim, and the controller's click /
 * polling / error decisions are driven with a fake clock and a fake transport.
 */
import assert from 'node:assert/strict';
import { readFileSync, readdirSync } from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

import * as wave0 from '../../static/dist/wave0.mjs';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.resolve(HERE, '../..');
const FIXTURE = path.join(ROOT, 'desktop', 'update-ui-states.json');

const fixture = JSON.parse(readFileSync(FIXTURE, 'utf8'));

// The retired primitive is spelled in two pieces so this test never matches its own scan.
const RETIRED_CALL = `toa${'st('}`;
const FORBIDDEN_HTML = `inner${'HTML'}`;

function statusFor(entry) {
  return { ...fixture.defaults, ...entry.status };
}

function consoleBlock(button) {
  return {
    state: button.state,
    label: button.label,
    primary: button.primary,
    skip: button.skip,
  };
}

// ------------------------------------------------------------------------------- fake clock

function fakeClock(startMs) {
  let now = startMs;
  let seq = 0;
  const pending = new Map();
  return {
    timers: {
      setTimeout(handler, ms) {
        const id = `t${(seq += 1)}`;
        pending.set(id, { at: now + Math.max(0, Number(ms) || 0), handler });
        return id;
      },
      clearTimeout(id) {
        pending.delete(id);
      },
      now: () => now,
    },
    /** Fire every timer due inside `ms`, in order, letting each async chain settle. */
    async advance(ms) {
      const target = now + ms;
      for (;;) {
        let next = null;
        for (const [id, entry] of pending) {
          if (entry.at <= target && (next === null || entry.at < next.entry.at)) next = { id, entry };
        }
        if (!next) break;
        pending.delete(next.id);
        now = next.entry.at;
        next.entry.handler();
        await settle();
      }
      now = target;
      await settle();
    },
    pending: () => pending.size,
  };
}

/** Let queued microtasks and the controller's async chains run. */
function settle() {
  return new Promise((resolve) => setImmediate(resolve));
}

function httpError(status, retryAfter) {
  return Object.assign(new Error(`HTTP ${status}`), { status, retryAfter });
}

function fakeTransport(initial) {
  const calls = { status: 0, requests: [] };
  let current = initial;
  let nextFailure = null;
  return {
    calls,
    set(next) {
      current = next;
    },
    fail(error, on = 'request') {
      nextFailure = { error, on };
    },
    transport: {
      async status() {
        calls.status += 1;
        if (nextFailure?.on === 'status') {
          const { error } = nextFailure;
          nextFailure = null;
          throw error;
        }
        return current;
      },
      async request(body) {
        calls.requests.push(body);
        if (nextFailure?.on === 'request') {
          const { error } = nextFailure;
          nextFailure = null;
          throw error;
        }
        return { request_id: 'req-1' };
      },
    },
  };
}

function fakeVisibility(hidden = false) {
  const listeners = new Set();
  const state = { hidden };
  return {
    visibility: {
      hidden: () => state.hidden,
      subscribe(listener) {
        listeners.add(listener);
        return () => listeners.delete(listener);
      },
    },
    set(next) {
      state.hidden = next;
      for (const listener of [...listeners]) listener();
    },
  };
}

function memoryStorage() {
  const data = new Map();
  return {
    getItem: (key) => (data.has(key) ? data.get(key) : null),
    setItem: (key, value) => data.set(key, String(value)),
  };
}

const stagedStatus = () => ({
  ...fixture.defaults,
  activity: 'staged',
  staged_version: '2.0.0+portable.1',
  stage_id: 'a'.repeat(32),
  enabled_actions: ['apply', 'skip_version', 'check'],
});

// ------------------------------------------------------------------------------------ bundle

test('the built bundle imports with no DOM and exposes the console surface', () => {
  assert.equal(typeof document, 'undefined', 'this test must run outside a DOM');
  for (const name of [
    'deriveUpdateButton',
    'createUpdateController',
    'createHubTransport',
    'mountWave0',
    'mountWave1',
    'hubConnectionState',
    'banner',
    'snackbar',
    'morph',
    'fieldError',
    'announce',
    'readTerminalTheme',
    'consoleTheme',
  ]) {
    assert.equal(typeof wave0[name], 'function', `${name} must be exported`);
  }
});

test('static/dist holds exactly the two Wave 0 artifacts', () => {
  const files = readdirSync(path.join(ROOT, 'static', 'dist')).sort();
  assert.deepEqual(files, ['wave0.css', 'wave0.mjs']);
});

test('index.html declares every mount point and loads the bundle last', () => {
  const html = readFileSync(path.join(ROOT, 'static', 'index.html'), 'utf8');
  for (const id of [
    'updateIsland', 'themeIsland', 'bannerSlot', 'snackbarSlot',
    'attnPillMount', 'fleetRailMount', 'workspaceMount', 'inspectorDrawerMount',
    'quickLaunchMount', 'settingsWorkbenchMount', 'commandPaletteMount', 'shortcutSheetMount',
    'historyModal', 'historyComposerMount', 'confirmDialog',
  ]) {
    assert.ok(html.includes(`id="${id}"`), `index.html must declare #${id}`);
  }
  assert.ok(html.includes('href="/static/dist/wave0.css"'), 'the page must link the bundle stylesheet');
  const bootAt = html.indexOf('subAgentHub.console.theme.v1');
  const firstSheetAt = html.indexOf('<link rel="stylesheet"');
  assert.ok(bootAt > 0 && bootAt < firstSheetAt, 'the theme must resolve before the first stylesheet');
  for (const stale of ['updateCluster', 'updateBanner', 'updateHint', 'toastHost',
    'profileModal', 'mcpModal', 'launchModal', 'updateSettingsIsland', 'launchModalMount',
    'launcherSection', 'eventsSection', 'archiveSearch', 'sessionBoard', 'reviewHistoryModal', 'tuiWaitingBanner']) {
    assert.equal(html.includes(`id="${stale}"`), false, `#${stale} belongs to the retired markup`);
  }
  const manifest = new Set(readFileSync(path.join(ROOT, 'desktop/portable/payload.txt'), 'utf8').split(/\r?\n/));
  for (const module of [
    'session-board.js', 'event-feed.js', 'profile-manager.js', 'engine-catalog.js',
    'routing-guide.js', 'reviewer-settings.js', 'session-launcher.js',
  ]) {
    assert.ok(!manifest.has(`static/js/${module}`), `retired module ${module} is in the portable payload`);
    assert.ok(!readdirSync(path.join(ROOT, 'static', 'js')).includes(module), `retired module ${module}`);
  }
});

test('the served bundle includes the Workspace and Wave 3 surfaces', () => {
  const asset = (...parts) => readFileSync(path.join(ROOT, 'static', ...parts), 'utf8');
  const css = asset('dist', 'wave0.css');
  for (const selector of ['.insp-timeline', '.sc-delivery', '.tx-file-chip', '.swb', '.ql-modal', '.cp-modal', '.ks-modal']) {
    assert.ok(css.includes(selector), `missing served style ${selector}`);
  }
  const bundle = asset('dist', 'wave0.mjs');
  for (const expected of [
    '执行结果未知', 'inspectorDrawer', 'historyComposerMount', 'approval_reviewer_status',
    'settingsWorkbenchMount', 'quickLaunchMount', 'commandPaletteMount', 'shortcutSheetMount', 'hub-restart',
  ]) {
    assert.ok(bundle.includes(expected), `missing served behavior ${expected}`);
  }
  const workspace = asset('js', 'session-workspace.js');
  const consoleEntry = asset('js', 'hub-console.js');
  for (const code of [workspace, consoleEntry, bundle]) {
    assert.doesNotMatch(code, /reviewHistoryModal|openReviewerHistory|tui[-_]?waiting[-_]?banner/i);
  }
  assert.doesNotMatch(workspace, /function mountTerminal\b/);
});

// ------------------------------------------------------------------------ fixture parity

test('the fixture still has 23 cases, each with a console block', () => {
  assert.equal(fixture.schema_version, 1);
  assert.equal(fixture.cases.length, 23);
  for (const entry of fixture.cases) {
    assert.ok(entry.expected?.console, `${entry.id} has no console expectation`);
  }
});

for (const entry of fixture.cases) {
  test(`fixture ${entry.id}`, () => {
    const button = wave0.deriveUpdateButton(statusFor(entry), { kind: 'desktop' }, { nowMs: entry.now_ms });
    assert.deepEqual(consoleBlock(button), entry.expected.console);
  });
}

test('progress is floored, exact at 59/60/69, and wordless without a total', () => {
  const byId = (id) => fixture.cases.find((item) => item.id === id);
  for (const [id, percent] of [['downloading_59', 59], ['downloading_60', 60], ['downloading_69', 69]]) {
    const button = wave0.deriveUpdateButton(statusFor(byId(id)), { kind: 'desktop' });
    assert.equal(button.progressPercent, percent);
    assert.match(button.label, new RegExp(`下载中 ${percent}%`));
  }
  const unknown = wave0.deriveUpdateButton(statusFor(byId('downloading_unknown_total')), { kind: 'desktop' });
  assert.equal(unknown.progressPercent, null);
  assert.equal(unknown.label, '下载中…');
});

test('skips carry the canonical version, never the build metadata', () => {
  const available = wave0.deriveUpdateButton(statusFor(fixture.cases.find((c) => c.id === 'available')), {
    kind: 'desktop',
  });
  assert.equal(available.skip.version, '2.1.0');
  const ready = wave0.deriveUpdateButton({ ...fixture.defaults, ...stagedStatus() }, { kind: 'desktop' });
  assert.equal(ready.skip.version, '2.0.0');
  assert.equal(ready.primary.stage_id, 'a'.repeat(32));
});

test('recovery_required removes the primary instead of offering a disabled button', () => {
  const button = wave0.deriveUpdateButton(statusFor(fixture.cases.find((c) => c.id === 'recovery_required')), {
    kind: 'desktop',
  });
  assert.equal(button.state, 'recovery_required');
  assert.equal(button.primary, null);
  assert.equal(button.label, '更新需要恢复');
});

test('a newer feed release is offered beside a staged build without touching the primary', () => {
  const button = wave0.deriveUpdateButton(
    statusFor(fixture.cases.find((c) => c.id === 'ready_plus_newer_available')),
    { kind: 'desktop' },
  );
  assert.equal(button.state, 'ready');
  assert.equal(button.primary.action, 'apply');
  assert.equal(button.secondaryAvailable.version, '2.1.0+feed.8');
  assert.equal(button.secondaryAvailable.skip.version, '2.1.0');
});

// --------------------------------------------------------------------------- controller

test('a second click on the same action is refused while the first is in flight', async () => {
  const clock = fakeClock(1_767_323_045_000);
  const fake = fakeTransport({ ...fixture.defaults });
  let release;
  const gate = new Promise((resolve) => { release = resolve; });
  fake.transport.request = async (body) => {
    fake.calls.requests.push(body);
    await gate;
    return { request_id: 'req-1' };
  };
  const controller = wave0.createUpdateController({
    transport: fake.transport,
    client: { kind: 'desktop' },
    timers: clock.timers,
    visibility: fakeVisibility().visibility,
    storage: memoryStorage(),
  });
  await controller.refresh();
  const first = controller.act('check');
  const second = await controller.act('check');
  assert.equal(second.ok, false);
  assert.equal(second.code, 'busy');
  release();
  const done = await first;
  assert.equal(done.ok, true);
  assert.equal(done.requestId, 'req-1');
  assert.equal(fake.calls.requests.length, 1);
  controller.stop();
});

test('polling stops while the tab is hidden and resumes when it comes back', async () => {
  const clock = fakeClock(1_767_323_045_000);
  const fake = fakeTransport({ ...fixture.defaults });
  const vis = fakeVisibility(false);
  const controller = wave0.createUpdateController({
    transport: fake.transport,
    client: { kind: 'desktop' },
    timers: clock.timers,
    visibility: vis.visibility,
    storage: memoryStorage(),
  });
  controller.start();
  await settle();
  const afterStart = fake.calls.status;
  assert.ok(afterStart >= 1);

  vis.set(true);
  await clock.advance(20_000);
  assert.equal(fake.calls.status, afterStart, 'a hidden tab must not poll');

  vis.set(false);
  await settle();
  assert.equal(fake.calls.status, afterStart + 1, 'coming back polls at once');
  controller.stop();
  const stopped = fake.calls.status;
  await clock.advance(20_000);
  assert.equal(fake.calls.status, stopped, 'a stopped controller polls nothing');
});

test('409 marks a conflict and re-reads the status', async () => {
  const clock = fakeClock(1_767_323_045_000);
  const fake = fakeTransport({ ...fixture.defaults });
  fake.fail(httpError(409));
  const controller = wave0.createUpdateController({
    transport: fake.transport,
    client: { kind: 'desktop' },
    timers: clock.timers,
    visibility: fakeVisibility().visibility,
    storage: memoryStorage(),
  });
  await controller.refresh();
  const before = fake.calls.status;
  const outcome = await controller.act('check');
  assert.equal(outcome.code, 'conflict');
  assert.equal(controller.state().conflict, true);
  assert.ok(fake.calls.status > before, 'the conflict path refreshes immediately');
  assert.equal(controller.state().pending, null);
  controller.stop();
});

test('429 counts Retry-After down and refuses further clicks until it elapses', async () => {
  const clock = fakeClock(1_767_323_045_000);
  const fake = fakeTransport({ ...fixture.defaults });
  fake.fail(httpError(429, 3));
  const controller = wave0.createUpdateController({
    transport: fake.transport,
    client: { kind: 'desktop' },
    timers: clock.timers,
    visibility: fakeVisibility().visibility,
    storage: memoryStorage(),
  });
  await controller.refresh();
  const outcome = await controller.act('check');
  assert.equal(outcome.code, 'rate_limited');
  assert.equal(controller.state().rateLimitedSeconds, 3);

  const blocked = await controller.act('check');
  assert.equal(blocked.code, 'rate_limited');
  assert.equal(fake.calls.requests.length, 1, 'no request while the window is closed');

  await clock.advance(1_000);
  assert.equal(controller.state().rateLimitedSeconds, 2);
  await clock.advance(2_000);
  assert.equal(controller.state().rateLimitedSeconds, null);
  controller.stop();
});

test('404 hides the surface: the bridge is not part of this build', async () => {
  const clock = fakeClock(1_767_323_045_000);
  const fake = fakeTransport({ ...fixture.defaults });
  fake.fail(httpError(404));
  const controller = wave0.createUpdateController({
    transport: fake.transport,
    client: { kind: 'desktop' },
    timers: clock.timers,
    visibility: fakeVisibility().visibility,
    storage: memoryStorage(),
  });
  await controller.refresh();
  const outcome = await controller.act('check');
  assert.equal(outcome.code, 'unsupported');
  assert.equal(controller.state().button.visible, false);
  controller.stop();
});

test('apply sends exactly the staged version and stage id, or nothing at all', async () => {
  const clock = fakeClock(1_767_323_045_000);
  const staged = stagedStatus();
  const fake = fakeTransport(staged);
  const controller = wave0.createUpdateController({
    transport: fake.transport,
    client: { kind: 'desktop' },
    timers: clock.timers,
    visibility: fakeVisibility().visibility,
    storage: memoryStorage(),
  });
  await controller.refresh();
  const button = controller.state().button;
  assert.equal(button.state, 'ready');

  const stale = await controller.act('apply', { ...button.primary, version: '1.9.9' });
  assert.equal(stale.code, 'unavailable');
  assert.equal(fake.calls.requests.length, 0);

  const bare = await controller.act('apply');
  assert.equal(bare.code, 'unavailable');
  assert.equal(fake.calls.requests.length, 0);

  const ok = await controller.act('apply', { version: button.primary.version, stage_id: button.primary.stage_id });
  assert.equal(ok.ok, true);
  assert.deepEqual(fake.calls.requests, [{
    action: 'apply',
    version: '2.0.0+portable.1',
    stage_id: 'a'.repeat(32),
  }]);
  controller.stop();
});

test('a terminal receipt for the request id clears pending and stops the fast window', async () => {
  const clock = fakeClock(1_767_323_045_000);
  const fake = fakeTransport({ ...fixture.defaults });
  const controller = wave0.createUpdateController({
    transport: fake.transport,
    client: { kind: 'desktop' },
    timers: clock.timers,
    visibility: fakeVisibility().visibility,
    storage: memoryStorage(),
  });
  await controller.refresh();
  const outcome = await controller.act('check');
  assert.equal(outcome.ok, true);
  assert.equal(controller.state().pending.requestId, 'req-1');

  fake.set({
    ...fixture.defaults,
    checked_at: '2026-01-02T03:04:06Z',
    last_check_result: 'up_to_date',
    console_results: [{ request_id: 'req-1', action: 'check', phase: 'completed', at: '2026-01-02T03:04:06Z' }],
  });
  await controller.refresh();
  const view = controller.state();
  assert.equal(view.pending, null);
  assert.equal(view.receipt.requestId, 'req-1');
  assert.equal(view.receipt.phase, 'completed');
  controller.stop();
});

test('a bridge id change drops anything queued against the old shell', async () => {
  const clock = fakeClock(1_767_323_045_000);
  const fake = fakeTransport({ ...fixture.defaults });
  const controller = wave0.createUpdateController({
    transport: fake.transport,
    client: { kind: 'desktop' },
    timers: clock.timers,
    visibility: fakeVisibility().visibility,
    storage: memoryStorage(),
  });
  await controller.refresh();
  await controller.act('check');
  assert.ok(controller.state().pending);

  fake.set({ ...fixture.defaults, bridge_id: 'c'.repeat(32) });
  await controller.refresh();
  assert.equal(controller.state().pending, null);
  controller.stop();
});

test('a failed passive poll keeps the last good view instead of blanking it', async () => {
  const clock = fakeClock(1_767_323_045_000);
  const fake = fakeTransport({ ...fixture.defaults });
  const controller = wave0.createUpdateController({
    transport: fake.transport,
    client: { kind: 'desktop' },
    timers: clock.timers,
    visibility: fakeVisibility().visibility,
    storage: memoryStorage(),
  });
  await controller.refresh();
  const before = controller.state().button.state;
  fake.fail(httpError(500), 'status');
  await assert.doesNotReject(() => controller.refresh());
  assert.equal(controller.state().button.state, before);
  controller.stop();
});

// ------------------------------------------------------------------------------ hygiene

test('the update and feedback sources never build HTML from strings', () => {
  // `dangerouslySetInnerHTML` and `.innerHTML =` are the two ways a template string could become
  // markup; prose that merely names the API is not a violation.
  const ASSIGNMENT = new RegExp(`\\.${FORBIDDEN_HTML}\\s*=`, 'i');
  const JSX_PROP = `dangerouslySet${FORBIDDEN_HTML}`;
  for (const relative of [
    'console-ui/src/UpdateIsland.tsx',
    'console-ui/src/settings/UpdateAppPage.tsx',
    'console-ui/src/feedback.ts',
    'console-ui/src/FeedbackLayer.tsx',
    'console-ui/src/update-state.ts',
    'console-ui/src/update-controller.ts',
  ]) {
    const text = readFileSync(path.join(ROOT, relative), 'utf8');
    assert.equal(ASSIGNMENT.test(text), false, `${relative} must not assign markup`);
    assert.equal(text.includes(JSX_PROP), false, `${relative} must not set markup as a prop`);
  }
});

test('no module calls the retired transient primitive any more', () => {
  const files = [];
  const walk = (dir) => {
    for (const entry of readdirSync(dir, { withFileTypes: true })) {
      const full = path.join(dir, entry.name);
      if (entry.isDirectory()) walk(full);
      else if (/\.(js|mjs|ts|tsx)$/.test(entry.name)) files.push(full);
    }
  };
  walk(path.join(ROOT, 'static', 'js'));
  walk(path.join(ROOT, 'console-ui', 'src'));
  assert.ok(files.length > 10);
  for (const file of files) {
    const text = readFileSync(file, 'utf8');
    assert.equal(text.includes(RETIRED_CALL), false, `${path.relative(ROOT, file)} still calls it`);
  }
  const bundle = readFileSync(path.join(ROOT, 'static', 'dist', 'wave0.mjs'), 'utf8');
  assert.equal(bundle.includes(RETIRED_CALL), false, 'the bundle ships no retired primitive');
});
