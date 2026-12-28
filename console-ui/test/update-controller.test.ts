/**
 * The controller's decision path: cadence, visibility, the 30 s window, request correlation and the
 * three HTTP answers the bridge can give a click. Everything runs on a manual clock, so the tests
 * assert exact schedules instead of sleeping.
 */
import { readFileSync } from 'node:fs';
import path from 'node:path';
import process from 'node:process';

import { describe, expect, it, vi } from 'vitest';

import {
  createUpdateController,
  UPDATE_BACKOFF_MAX_MS,
  UPDATE_CONFLICT_MS,
  UPDATE_FAST_POLL_MS,
  UPDATE_FAST_POLL_WINDOW_MS,
  UPDATE_POLL_MS,
  type UpdateTransport,
  type UpdateViewState,
  type UpdateVisibility,
} from '../src/update-controller';
import type { DesktopUpdateStatus } from '../src/update-state';

interface Fixture {
  defaults: Record<string, unknown>;
  cases: Array<{ id: string; status: Record<string, unknown> }>;
}

const fixture = JSON.parse(
  readFileSync(path.resolve(process.cwd(), '../desktop/update-ui-states.json'), 'utf8'),
) as Fixture;

const BASE = fixture.defaults as DesktopUpdateStatus;
const STAGE_ID = 'a'.repeat(32);

function statusOf(id: string, patch: Partial<DesktopUpdateStatus> = {}): DesktopUpdateStatus {
  const entry = fixture.cases.find((item) => item.id === id);
  return { ...BASE, ...(entry?.status ?? {}), ...patch } as DesktopUpdateStatus;
}

async function flush(): Promise<void> {
  for (let index = 0; index < 8; index += 1) await Promise.resolve();
  await new Promise((resolve) => setImmediate(resolve));
  await Promise.resolve();
}

class ManualClock {
  private time = 0;
  private nextId = 1;
  private order = 0;
  private timers = new Map<number, { at: number; order: number; fn: () => void }>();

  now = (): number => this.time;

  setTimeout = (fn: () => void, ms: number): unknown => {
    const id = this.nextId;
    this.nextId += 1;
    this.timers.set(id, { at: this.time + ms, order: this.order, fn });
    this.order += 1;
    return id;
  };

  clearTimeout = (handle: unknown): void => {
    if (typeof handle === 'number') this.timers.delete(handle);
  };

  pending(): number {
    return this.timers.size;
  }

  async advance(ms: number): Promise<void> {
    const end = this.time + ms;
    for (;;) {
      const due = [...this.timers.entries()]
        .filter(([, timer]) => timer.at <= end)
        .sort((left, right) => left[1].at - right[1].at || left[1].order - right[1].order)[0];
      if (!due) break;
      const [id, timer] = due;
      this.timers.delete(id);
      this.time = Math.max(this.time, timer.at);
      timer.fn();
      await flush();
    }
    this.time = end;
    await flush();
  }
}

function createVisibility(hidden = false): UpdateVisibility & { set(value: boolean): void } {
  const listeners = new Set<() => void>();
  let isHidden = hidden;
  return {
    hidden: () => isHidden,
    subscribe(listener) {
      listeners.add(listener);
      return () => listeners.delete(listener);
    },
    set(value: boolean) {
      isHidden = value;
      for (const listener of [...listeners]) listener();
    },
  };
}

interface FakeTransport extends UpdateTransport {
  setStatus(next: DesktopUpdateStatus | null): void;
  calls(): number;
  statusMock: ReturnType<typeof vi.fn>;
  requestMock: ReturnType<typeof vi.fn>;
}

function createTransport(initial: DesktopUpdateStatus | null): FakeTransport {
  let current = initial;
  const statusMock = vi.fn(async () => current);
  const requestMock = vi.fn(async () => ({ request_id: 'req-1' }));
  return {
    status: statusMock as unknown as UpdateTransport['status'],
    request: requestMock as unknown as UpdateTransport['request'],
    setStatus(next) {
      current = next;
    },
    calls: () => statusMock.mock.calls.length,
    statusMock,
    requestMock,
  };
}

function setup(options: { status?: DesktopUpdateStatus | null; hidden?: boolean } = {}) {
  const clock = new ManualClock();
  const transport = createTransport(options.status === undefined ? statusOf('idle') : options.status);
  const visibility = createVisibility(options.hidden ?? false);
  const controller = createUpdateController({
    transport,
    client: { kind: 'desktop' },
    visibility,
    timers: clock,
    storage: null,
  });
  return { clock, transport, visibility, controller };
}

describe('polling cadence', () => {
  it('polls once on start and every 5 s while visible', async () => {
    const { clock, transport, controller } = setup();
    controller.start();
    await flush();
    expect(transport.calls()).toBe(1);

    await clock.advance(UPDATE_POLL_MS - 1);
    expect(transport.calls()).toBe(1);
    await clock.advance(1);
    expect(transport.calls()).toBe(2);
    controller.stop();
  });

  it('pauses while hidden and catches up the moment the page is visible again', async () => {
    const { clock, transport, visibility, controller } = setup({ hidden: true });
    controller.start();
    await flush();
    expect(transport.calls()).toBe(0);

    visibility.set(false);
    await flush();
    expect(transport.calls()).toBe(1);

    await clock.advance(UPDATE_POLL_MS);
    expect(transport.calls()).toBe(2);

    visibility.set(true);
    await clock.advance(UPDATE_POLL_MS * 4);
    expect(transport.calls()).toBe(2);

    visibility.set(false);
    await flush();
    expect(transport.calls()).toBe(3);
    controller.stop();
  });

  it('keeps the last good view when a passive poll fails', async () => {
    const { clock, transport, controller } = setup();
    controller.start();
    await flush();
    const first = controller.getView();
    expect(first.button.state).toBe('idle');

    transport.statusMock.mockRejectedValueOnce(new Error('network down'));
    await clock.advance(UPDATE_POLL_MS);
    expect(controller.getView().button.state).toBe('idle');
    expect(controller.getView().status).toEqual(first.status);

    await clock.advance(UPDATE_POLL_MS);
    expect(transport.calls()).toBe(3);
    controller.stop();
  });
});

describe('click path', () => {
  it('starts 500 ms fast polling from the click and stops at the 30 s deadline', async () => {
    const { clock, transport, controller } = setup({ status: statusOf('available') });
    controller.start();
    await flush();
    const before = transport.calls();

    const outcome = await controller.act('download', { version: '2.1.0+feed.8' });
    expect(outcome.ok).toBe(true);
    await clock.advance(UPDATE_FAST_POLL_MS * 2);
    expect(transport.calls()).toBeGreaterThanOrEqual(before + 2);

    await clock.advance(UPDATE_FAST_POLL_WINDOW_MS);
    const view = controller.getView();
    expect(view.pending).toBeNull();
    expect(view.unconfirmed).toBe(true);
    controller.stop();
  });

  it('never submits the same action twice while the first is in flight', async () => {
    const { transport, controller } = setup({ status: statusOf('idle') });
    controller.start();
    await flush();

    const [first, second] = await Promise.all([controller.act('check'), controller.act('check')]);
    expect(first.ok).toBe(true);
    expect(second.ok).toBe(false);
    expect(second.code).toBe('busy');
    expect(transport.requestMock).toHaveBeenCalledTimes(1);
    controller.stop();
  });

  it('correlates the request id and stops fast polling on a terminal receipt', async () => {
    const { clock, transport, controller } = setup({ status: statusOf('available') });
    controller.start();
    await flush();
    await controller.act('download', { version: '2.1.0+feed.8' });
    expect(controller.getView().pending?.requestId).toBe('req-1');

    transport.setStatus(statusOf('downloading_59', {
      console_results: [{
        request_id: 'req-1',
        action: 'download',
        phase: 'completed',
        error_code: null,
        at: '2026-01-02T03:04:06Z',
      }],
    }));
    await clock.advance(UPDATE_FAST_POLL_MS);
    const view = controller.getView();
    expect(view.receipt?.phase).toBe('completed');
    expect(view.receipt?.action).toBe('download');
    expect(view.pending).toBeNull();

    const settled = transport.calls();
    await clock.advance(1_000);
    expect(transport.calls()).toBe(settled);
    controller.stop();
  });

  it('clears a declined native dialog without an error', async () => {
    const { clock, transport, controller } = setup({ status: statusOf('ready_auto_apply_on') });
    controller.start();
    await flush();
    await controller.act('apply', { version: '2.0.0+portable.1', stage_id: STAGE_ID });

    transport.setStatus(statusOf('ready_auto_apply_on', {
      console_results: [{
        request_id: 'req-1',
        action: 'apply',
        phase: 'cancelled',
        error_code: null,
        at: '2026-01-02T03:04:06Z',
      }],
    }));
    await clock.advance(UPDATE_FAST_POLL_MS);
    const view = controller.getView();
    expect(view.receipt?.phase).toBe('cancelled');
    expect(view.pending).toBeNull();
    expect(view.unconfirmed).toBe(false);
    controller.stop();
  });

  it('reports a 409 as a two-second conflict and refreshes immediately', async () => {
    const { clock, transport, controller } = setup({ status: statusOf('available') });
    controller.start();
    await flush();
    transport.requestMock.mockRejectedValueOnce(Object.assign(new Error('target changed'), { status: 409 }));
    const before = transport.calls();

    const outcome = await controller.act('download', { version: '2.1.0+feed.8' });
    expect(outcome.code).toBe('conflict');
    expect(controller.getView().conflict).toBe(true);
    expect(transport.calls()).toBeGreaterThan(before);

    await clock.advance(UPDATE_CONFLICT_MS);
    expect(controller.getView().conflict).toBe(false);
    controller.stop();
  });

  it('honours Retry-After and refuses clicks until it expires', async () => {
    const { clock, transport, controller } = setup({ status: statusOf('idle') });
    controller.start();
    await flush();
    transport.requestMock.mockRejectedValueOnce(
      Object.assign(new Error('too many'), { status: 429, retryAfter: 3 }),
    );

    const outcome = await controller.act('check');
    expect(outcome.code).toBe('rate_limited');
    expect(controller.getView().rateLimitedSeconds).toBe(3);

    const blocked = await controller.act('check');
    expect(blocked.code).toBe('rate_limited');

    await clock.advance(1_000);
    expect(controller.getView().rateLimitedSeconds).toBe(2);
    await clock.advance(2_000);
    expect(controller.getView().rateLimitedSeconds).toBeNull();
    controller.stop();
  });

  it('treats a 404 as "no bridge" and hides the surface', async () => {
    const { transport, controller } = setup({ status: statusOf('idle') });
    controller.start();
    await flush();
    transport.requestMock.mockRejectedValueOnce(Object.assign(new Error('missing'), { status: 404 }));
    const outcome = await controller.act('check');
    expect(outcome.code).toBe('unsupported');
    expect(controller.getView().button.visible).toBe(false);
    controller.stop();
  });

  it('sends the exact staged pair and nothing else', async () => {
    const { transport, controller } = setup({ status: statusOf('ready_auto_apply_on') });
    controller.start();
    await flush();

    const wrong = await controller.act('apply', { version: '2.0.0+portable.1', stage_id: 'b'.repeat(32) });
    expect(wrong.code).toBe('unavailable');
    expect(transport.requestMock).not.toHaveBeenCalled();

    const ok = await controller.act('apply', { version: '2.0.0+portable.1', stage_id: STAGE_ID });
    expect(ok.ok).toBe(true);
    expect(transport.requestMock).toHaveBeenCalledWith({
      action: 'apply',
      version: '2.0.0+portable.1',
      stage_id: STAGE_ID,
    });
    controller.stop();
  });

  it('sends the canonical version for a skip, with the stage when the popover has one', async () => {
    const available = setup({ status: statusOf('available') });
    available.controller.start();
    await flush();
    await available.controller.act('skip_version', { version: '2.1.0' });
    expect(available.transport.requestMock).toHaveBeenCalledWith({ action: 'skip_version', version: '2.1.0' });
    available.controller.stop();

    const ready = setup({ status: statusOf('ready_auto_apply_on') });
    ready.controller.start();
    await flush();
    await ready.controller.act('skip_version', { version: '2.0.0', stage_id: STAGE_ID });
    expect(ready.transport.requestMock).toHaveBeenCalledWith({
      action: 'skip_version',
      version: '2.0.0',
      stage_id: STAGE_ID,
    });
    ready.controller.stop();
  });

  it('clears skipped versions only when the bridge offers it', async () => {
    const { transport, controller } = setup({ status: statusOf('idle', { skipped_versions: ['2.0.0'] }) });
    controller.start();
    await flush();
    const outcome = await controller.act('clear_skipped_versions');
    expect(outcome.ok).toBe(true);
    expect(transport.requestMock).toHaveBeenCalledWith({ action: 'clear_skipped_versions' });
    controller.stop();

    const blocked = setup({ status: statusOf('recovery_required') });
    blocked.controller.start();
    await flush();
    const refused = await blocked.controller.act('clear_skipped_versions');
    expect(refused.code).toBe('unavailable');
    expect(blocked.transport.requestMock).not.toHaveBeenCalled();
    blocked.controller.stop();
  });

  it('drops everything queued against a bridge that was replaced', async () => {
    const { clock, transport, controller } = setup({ status: statusOf('available') });
    controller.start();
    await flush();
    await controller.act('download', { version: '2.1.0+feed.8' });
    expect(controller.getView().pending).not.toBeNull();

    transport.setStatus(statusOf('available', { bridge_id: 'c'.repeat(32) }));
    await clock.advance(UPDATE_FAST_POLL_MS);
    expect(controller.getView().pending).toBeNull();
    controller.stop();
  });

  it('keeps a pending check through an applying snapshot it did not cause', async () => {
    const { clock, transport, controller } = setup({ status: statusOf('idle') });
    controller.start();
    await flush();
    const outcome = await controller.act('check');
    expect(outcome.ok).toBe(true);
    expect(controller.getView().pending?.action).toBe('check');

    // Something else in the shell is restarting: no receipt for `req-1` exists, and a `check` owner
    // may not be released by an `applying` it never asked for.
    transport.setStatus(statusOf('idle', {
      activity: 'applying',
      console_results: [],
    }));
    await clock.advance(UPDATE_FAST_POLL_MS);

    const view = controller.getView();
    expect(view.pending?.action).toBe('check');
    expect(view.pending?.requestId).toBe('req-1');
    expect(view.receipt).toBeNull();
    // The surface still belongs to the check: a second click is refused, not silently re-issued.
    const again = await controller.act('check');
    expect(again.code).toBe('busy');
    controller.stop();
  });

  it('releases a pending apply as soon as the shell reports applying', async () => {
    const { clock, transport, controller } = setup({ status: statusOf('ready_auto_apply_on') });
    controller.start();
    await flush();
    await controller.act('apply', { version: '2.0.0+portable.1', stage_id: STAGE_ID });
    expect(controller.getView().pending?.action).toBe('apply');

    transport.setStatus(statusOf('ready_auto_apply_on', { activity: 'applying' }));
    await clock.advance(UPDATE_FAST_POLL_MS);
    expect(controller.getView().pending).toBeNull();
    expect(controller.getView().button.state).toBe('applying');
    controller.stop();
  });
});

describe('one owner per click', () => {
  it('refuses every second click until the terminal receipt lands', async () => {
    const { transport, controller } = setup({ status: statusOf('idle') });
    controller.start();
    await flush();

    const first = await controller.act('check');
    expect(first.ok).toBe(true);
    // The 202 is in, the terminal receipt is not: the click still owns the surface.
    expect(controller.getView().pending?.requestId).toBe('req-1');

    const again = await controller.act('check');
    expect(again.code).toBe('busy');
    const other = await controller.act('download', { version: '2.1.0' });
    expect(other.code).toBe('busy');
    expect(transport.requestMock).toHaveBeenCalledTimes(1);
    controller.stop();
  });

  it('never lets a dead request rewrite the state of the one that replaced it', async () => {
    const { clock, transport, controller } = setup({ status: statusOf('available') });
    controller.start();
    await flush();

    let rejectRequest!: (error: unknown) => void;
    transport.requestMock.mockImplementationOnce(
      () => new Promise((_resolve, reject) => { rejectRequest = reject; }),
    );
    const stale = controller.act('download', { version: '2.1.0+feed.8' });

    // The 30 s deadline expires the request nobody answered …
    await clock.advance(UPDATE_FAST_POLL_WINDOW_MS + 1);
    expect(controller.getView().pending).toBeNull();
    expect(controller.getView().unconfirmed).toBe(true);

    // … and the person starts over, which is a new owner.
    const fresh = await controller.act('check');
    expect(fresh.ok).toBe(true);
    expect(controller.getView().pending?.action).toBe('check');

    rejectRequest(Object.assign(new Error('target changed'), { status: 409 }));
    const outcome = await stale;
    expect(outcome.code).toBe('conflict');
    // The late 409 belongs to a request that no longer owns anything: no conflict flash, no clear.
    expect(controller.getView().conflict).toBe(false);
    expect(controller.getView().pending?.action).toBe('check');
    controller.stop();
  });
});

describe('lifecycle', () => {
  it('hands a new subscriber the live snapshot immediately', async () => {
    const { controller } = setup();
    controller.start();
    await flush();

    const seen: UpdateViewState[] = [];
    const unsubscribe = controller.subscribe((view) => seen.push(view));
    expect(seen).toHaveLength(1);
    expect(seen[0].button.state).toBe('idle');
    expect(seen[0]).toBe(controller.getView());
    unsubscribe();
    controller.stop();
  });

  it('asks for a local file with the action alone, and waits as long as the system dialog does', async () => {
    const offered = statusOf('idle', { enabled_actions: ['check', 'choose_local'] });
    const { clock, transport, controller } = setup({ status: statusOf('idle', { enabled_actions: ['check'] }) });
    controller.start();
    await flush();
    expect(await controller.act('choose_local')).toMatchObject({ ok: false, code: 'unavailable' });
    transport.setStatus(offered);
    await controller.refresh();
    expect((await controller.act('choose_local')).ok).toBe(true);
    expect(transport.requestMock.mock.calls).toEqual([[{ action: 'choose_local' }]]);

    const receipt = (phase: 'started' | 'cancelled') => [{ request_id: 'req-1', action: 'choose_local' as const, phase, at: '' }];
    const busy = { ...offered, busy: true, enabled_actions: [] };
    transport.setStatus({ ...busy, console_results: receipt('started') });
    await clock.advance(100_000);
    transport.setStatus({ ...busy, console_results: [] }); // the shell forgets the entry after 120 s
    await clock.advance(100_000);
    expect(controller.getView()).toMatchObject({ pending: { action: 'choose_local' }, unconfirmed: false });
    expect((await controller.act('check')).ok).toBe(false);
    expect(transport.requestMock).toHaveBeenCalledTimes(1);

    transport.setStatus({ ...offered, console_results: receipt('cancelled') });
    await clock.advance(UPDATE_POLL_MS);
    expect(controller.getView()).toMatchObject({ pending: null, unconfirmed: false, receipt: { phase: 'cancelled' } });
    controller.stop();
  });

  it('stops asking where nothing can answer, until somebody asks for it', async () => {
    for (const status of [null, { supported: false, activity: 'unsupported' } as DesktopUpdateStatus]) {
      const { clock, transport, visibility, controller } = setup({ status });
      controller.start();
      await flush();
      await clock.advance(600_000);
      visibility.set(true);
      visibility.set(false);
      await clock.advance(600_000);
      expect(transport.calls()).toBe(1);
      expect(clock.pending()).toBe(0);

      transport.setStatus(statusOf('idle'));
      expect((await controller.refresh()).button.visible).toBe(true);
      await clock.advance(UPDATE_POLL_MS);
      expect(transport.calls()).toBe(3);
      controller.stop();
    }
  });

  it('asks less and less often while the polls fail', async () => {
    const { clock, transport, controller } = setup();
    const at: number[] = [];
    transport.statusMock.mockImplementation(async () => { at.push(clock.now()); throw new Error('gone'); });
    controller.start();
    await flush();
    await clock.advance(200_000);
    expect(at).toEqual([0, 5_000, 15_000, 35_000, 75_000, 135_000, 195_000]);
    expect(at.at(-1)! - at.at(-2)!).toBe(UPDATE_BACKOFF_MAX_MS);
    transport.statusMock.mockImplementation(async () => statusOf('idle'));
    await clock.advance(UPDATE_BACKOFF_MAX_MS);
    const calls = transport.calls();
    await clock.advance(UPDATE_POLL_MS);
    expect(transport.calls()).toBe(calls + 1);
    controller.stop();
  });

  it('does not count the time a hidden page reads nothing', async () => {
    const { clock, transport, visibility, controller } = setup({ status: statusOf('available') });
    controller.start();
    await flush();
    await controller.act('download', { version: '2.1.0+feed.8' });
    visibility.set(true);
    const calls = transport.calls();
    await clock.advance(UPDATE_FAST_POLL_WINDOW_MS * 4);
    expect(transport.calls()).toBe(calls);
    expect(controller.getView().unconfirmed).toBe(false);
    transport.setStatus(statusOf('available', {
      console_results: [{ request_id: 'req-1', action: 'download', phase: 'completed', at: '' }],
    }));
    visibility.set(false);
    await flush();
    expect(controller.getView()).toMatchObject({ pending: null, receipt: { phase: 'completed' } });
    controller.stop();
  });

  it('expires the pending action on its own deadline when no poll ever answers', async () => {
    const { clock, transport, controller } = setup({ status: statusOf('available') });
    controller.start();
    await flush();
    transport.statusMock.mockRejectedValue(new Error('bridge hung'));

    const outcome = await controller.act('download', { version: '2.1.0+feed.8' });
    expect(outcome.ok).toBe(true);
    expect(controller.getView().pending).not.toBeNull();

    await clock.advance(UPDATE_FAST_POLL_WINDOW_MS + 1);
    expect(controller.getView().pending).toBeNull();
    expect(controller.getView().unconfirmed).toBe(true);
    // The next click is allowed again: the deadline released the surface.
    expect((await controller.act('check')).ok).toBe(true);
    controller.stop();
  });

  it('ignores a GET that resolves after stop()', async () => {
    const { transport, controller } = setup();
    let resolveStatus!: (value: DesktopUpdateStatus) => void;
    transport.statusMock.mockImplementationOnce(
      () => new Promise<DesktopUpdateStatus>((resolve) => { resolveStatus = resolve; }),
    );
    const seen: UpdateViewState[] = [];
    controller.subscribe((view) => seen.push(view));
    controller.start();
    await flush();
    controller.stop();
    const published = seen.length;

    resolveStatus(statusOf('available'));
    await flush();
    expect(seen).toHaveLength(published);
    expect(controller.getView().status).toBeNull();
  });

  it('ignores a POST that resolves after stop()', async () => {
    const { transport, controller } = setup({ status: statusOf('available') });
    controller.start();
    await flush();
    let resolveRequest!: (value: { request_id: string }) => void;
    transport.requestMock.mockImplementationOnce(
      () => new Promise<{ request_id: string }>((resolve) => { resolveRequest = resolve; }),
    );
    const seen: UpdateViewState[] = [];
    controller.subscribe((view) => seen.push(view));
    const pendingAct = controller.act('download', { version: '2.1.0+feed.8' });
    controller.stop();
    const published = seen.length;

    resolveRequest({ request_id: 'req-late' });
    const outcome = await pendingAct;
    expect(outcome.code).toBe('busy');
    expect(seen).toHaveLength(published);
  });

  it('does not let a GET left in flight by stop() stall the next session', async () => {
    const { clock, transport, controller } = setup();
    let resolveA!: (value: DesktopUpdateStatus | null) => void;
    transport.statusMock.mockImplementationOnce(
      () => new Promise<DesktopUpdateStatus | null>((resolve) => { resolveA = resolve; }),
    );
    controller.start();
    await flush();
    expect(transport.calls()).toBe(1);

    // The island unmounts while poll A hangs, then mounts again: poll B must actually run.
    controller.stop();
    controller.start();
    await flush();
    expect(transport.calls()).toBe(2);

    // Poll A lands late. It belongs to the stopped session: no publish, and no timer of its own.
    resolveA(statusOf('available'));
    await flush();
    expect(controller.getView().button.state).toBe('idle');

    // Poll B's cadence is intact: the next tick still fires and still reads.
    await clock.advance(UPDATE_POLL_MS);
    expect(transport.calls()).toBe(3);
    controller.stop();
  });
});

describe('result notices', () => {
  const committed = statusOf('idle', {
    last_result: {
      outcome: 'committed',
      from_version: '1.0.3',
      to_version: '2.1.0',
      at: '2026-01-02T03:04:05Z',
    },
  });

  function memoryStorage(): { getItem(key: string): string | null; setItem(key: string, value: string): void } {
    const map = new Map<string, string>();
    return {
      getItem: (key) => map.get(key) ?? null,
      setItem: (key, value) => {
        map.set(key, value);
      },
    };
  }

  it('announces a committed upgrade once per build and remembers the dismissal', async () => {
    const clock = new ManualClock();
    const storage = memoryStorage();
    const transport = createTransport(committed);
    const controller = createUpdateController({
      transport,
      client: { kind: 'desktop' },
      visibility: createVisibility(),
      timers: clock,
      storage,
    });
    controller.start();
    await flush();
    expect(controller.getView().justUpdatedVersion).toBe('2.1.0');

    controller.dismissJustUpdated();
    expect(controller.getView().justUpdatedVersion).toBeNull();
    expect(storage.getItem('subAgentHub.console.seenUpdateResult.v1')).toContain('2.1.0');
    controller.stop();

    const again = createUpdateController({
      transport,
      client: { kind: 'desktop' },
      visibility: createVisibility(),
      timers: clock,
      storage,
    });
    again.start();
    await flush();
    expect(again.getView().justUpdatedVersion).toBeNull();
    again.stop();
  });

  it('auto-settles the notice after the read window', async () => {
    const clock = new ManualClock();
    const transport = createTransport(committed);
    const controller = createUpdateController({
      transport,
      client: { kind: 'desktop' },
      visibility: createVisibility(),
      timers: clock,
      storage: memoryStorage(),
    });
    controller.start();
    await flush();
    expect(controller.getView().justUpdatedVersion).toBe('2.1.0');
    await clock.advance(8_000);
    expect(controller.getView().justUpdatedVersion).toBeNull();
    controller.stop();
  });
});
