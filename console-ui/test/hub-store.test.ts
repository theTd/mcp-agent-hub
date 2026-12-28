import { describe, expect, it, vi } from 'vitest';

import { createHubStore, FLEET_WIDTH, hubConnectionState } from '../src/hub-store';
import { deriveFleetSections } from '../src/fleet-derivations';
import type {
  HubApi,
  HubSnapshot,
  HubStore,
  StoreDocument,
  StoreNotify,
  StoreStorage,
  StoreTimers,
} from '../src/hub-store';
import type { HubSession } from '../src/hub-types';

// ---------------------------------------------------------------------------------- fixtures

async function flush(): Promise<void> {
  for (let i = 0; i < 8; i += 1) await Promise.resolve();
}

interface TimerTask {
  id: number;
  at: number;
  handler: () => void;
}

/** A deterministic setTimeout the store cannot tell from the real one. */
class FakeTimers implements StoreTimers {
  now = 0;
  private seq = 0;
  private tasks: TimerTask[] = [];

  setTimeout(handler: () => void, ms: number): unknown {
    const id = (this.seq += 1);
    this.tasks.push({ id, at: this.now + Math.max(0, ms), handler });
    return id;
  }

  clearTimeout(handle: unknown): void {
    this.tasks = this.tasks.filter((task) => task.id !== handle);
  }

  get pending(): number {
    return this.tasks.length;
  }

  async advance(ms: number): Promise<void> {
    const target = this.now + ms;
    for (let guard = 0; guard < 500; guard += 1) {
      const due = this.tasks
        .filter((task) => task.at <= target)
        .sort((left, right) => left.at - right.at)[0];
      if (!due) break;
      this.tasks = this.tasks.filter((task) => task !== due);
      this.now = due.at;
      due.handler();
      await flush();
    }
    this.now = target;
    await flush();
  }
}

class FakeDocument implements StoreDocument {
  hidden = false;
  listeners = new Set<() => void>();

  addEventListener(_type: 'visibilitychange', listener: () => void): void {
    this.listeners.add(listener);
  }

  removeEventListener(_type: 'visibilitychange', listener: () => void): void {
    this.listeners.delete(listener);
  }

  emit(): void {
    for (const listener of [...this.listeners]) listener();
  }
}

class MemoryStorage implements StoreStorage {
  private map = new Map<string, string>();

  getItem(key: string): string | null {
    return this.map.get(key) ?? null;
  }

  setItem(key: string, value: string): void {
    this.map.set(key, value);
  }

  read(key: string): Record<string, unknown> | null {
    const raw = this.map.get(key);
    return raw ? (JSON.parse(raw) as Record<string, unknown>) : null;
  }
}

type Deferred<T> = {
  resolve: (value: T) => void;
  reject: (error: unknown) => void;
};

class FakeApi implements HubApi {
  sessionCalls = 0;
  archiveCalls: Array<{ limit: number; offset: number; q: string }> = [];
  archiveSignals: Array<AbortSignal | undefined> = [];
  deleteCalls: string[] = [];
  deleteOptions: Array<{ archiveOnly?: boolean } | undefined> = [];
  activeDeletes = 0;
  maxActiveDeletes = 0;

  private sessions: Array<Deferred<unknown>> = [];
  private archives: Array<Deferred<unknown> & { params: { limit: number; offset: number; q: string } }> = [];
  private deletes: Array<Deferred<unknown> & { id: string }> = [];

  listSessions(): Promise<unknown> {
    this.sessionCalls += 1;
    return new Promise((resolve, reject) => {
      this.sessions.push({ resolve, reject });
    });
  }

  get pendingSessions(): number {
    return this.sessions.length;
  }

  resolveSessions(value: unknown): void {
    this.sessions.shift()?.resolve(value);
  }

  rejectSessions(error: unknown): void {
    this.sessions.shift()?.reject(error);
  }

  listArchive(
    params: { limit: number; offset: number; q: string },
    options: { signal?: AbortSignal } = {},
  ): Promise<unknown> {
    this.archiveCalls.push({ ...params });
    this.archiveSignals.push(options.signal);
    return new Promise((resolve, reject) => {
      this.archives.push({ resolve, reject, params: { ...params } });
    });
  }

  get pendingArchives(): number {
    return this.archives.length;
  }

  archiveAt(index = 0): { limit: number; offset: number; q: string } | undefined {
    return this.archives[index]?.params;
  }

  resolveArchive(value: unknown, index = 0): void {
    const [entry] = this.archives.splice(index, 1);
    entry?.resolve(value);
  }

  rejectArchive(error: unknown, index = 0): void {
    const [entry] = this.archives.splice(index, 1);
    entry?.reject(error);
  }

  deleteSession(sessionId: string, options?: { archiveOnly?: boolean }): Promise<unknown> {
    this.deleteCalls.push(sessionId);
    this.deleteOptions.push(options);
    this.activeDeletes += 1;
    this.maxActiveDeletes = Math.max(this.maxActiveDeletes, this.activeDeletes);
    return new Promise((resolve, reject) => {
      this.deletes.push({
        id: sessionId,
        resolve: (value) => {
          this.activeDeletes -= 1;
          resolve(value);
        },
        reject: (error) => {
          this.activeDeletes -= 1;
          reject(error);
        },
      });
    });
  }

  get pendingDeletes(): number {
    return this.deletes.length;
  }

  releaseDelete(sessionId?: string): void {
    const index = sessionId ? this.deletes.findIndex((entry) => entry.id === sessionId) : 0;
    if (index < 0) return;
    const [entry] = this.deletes.splice(index, 1);
    entry?.resolve(undefined);
  }

  failDelete(sessionId: string, message: string): void {
    this.failDeleteWith(sessionId, new Error(message));
  }

  failDeleteWith(sessionId: string, error: unknown): void {
    const index = this.deletes.findIndex((entry) => entry.id === sessionId);
    if (index < 0) return;
    const [entry] = this.deletes.splice(index, 1);
    entry?.reject(error);
  }
}

/** A refusal that carries the HTTP status `static/js/hub-api.js` attaches to its errors. */
function httpError(status: number, message: string): Error & { status: number } {
  return Object.assign(new Error(message), { status });
}

function row(patch: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    session_id: 's-1',
    title: null,
    task: null,
    engine: 'codex',
    status: 'running',
    process_alive: true,
    step_count: 0,
    created_at: 1_000,
    last_output_at: 1_000,
    ...patch,
  };
}

function envelope(sessions: Array<Record<string, unknown>>, patch: Record<string, unknown> = {}) {
  return {
    global_seq: 7,
    sessions,
    persisted_sessions: [],
    archive_total: 0,
    recent_events: [],
    default_cwd: 'E:\\repo',
    hub_port: 8123,
    concurrency: null,
    ...patch,
  };
}

function archivePage(ids: string[], total: number, offset = 0) {
  return {
    sessions: ids.map((sessionId) => ({ session_id: sessionId, title: sessionId })),
    total,
    limit: 50,
    offset,
  };
}

function sessionOf(store: HubStore, sessionId: string): HubSession | undefined {
  return store.getSnapshot().sessions.find((session) => session.session_id === sessionId);
}

function build(options: {
  api?: FakeApi;
  timers?: FakeTimers;
  storage?: StoreStorage | null;
  document?: StoreDocument | null;
  notify?: { snackbar?: ReturnType<typeof vi.fn>; banner?: ReturnType<typeof vi.fn> } | null;
  onLegacySync?: (snapshot: HubSnapshot) => void;
  batchConcurrency?: number;
} = {}): { store: HubStore; api: FakeApi; timers: FakeTimers } {
  const api = options.api ?? new FakeApi();
  const timers = options.timers ?? new FakeTimers();
  const store = createHubStore({
    api,
    timers,
    storage: options.storage ?? null,
    document: options.document ?? null,
    notify: options.notify === undefined ? null : (options.notify as StoreNotify | null),
    onLegacySync: options.onLegacySync,
    batchConcurrency: options.batchConcurrency,
    now: () => 1_700_000_000_000,
  });
  return { store, api, timers };
}

// -------------------------------------------------------------------------------------- tests

describe('hub store snapshots', () => {
  it('publishes a frozen snapshot and keeps the reference until something changes', () => {
    const { store } = build();
    const first = store.getSnapshot();
    expect(Object.isFrozen(first)).toBe(true);

    store.setFleetQuery('');
    expect(store.getSnapshot()).toBe(first);

    store.setFleetQuery('deck');
    const second = store.getSnapshot();
    expect(second).not.toBe(first);
    expect(second.fleetQuery).toBe('deck');
    expect(first.fleetQuery).toBe('');
  });

  it('notifies subscribers once per real change and stops after unsubscribe', () => {
    const { store } = build();
    const seen: string[] = [];
    const off = store.subscribe((snapshot) => seen.push(snapshot.fleetQuery));

    store.setFleetQuery('a');
    store.setFleetQuery('a');
    store.setFleetQuery('b');
    off();
    store.setFleetQuery('c');

    expect(seen).toEqual(['a', 'b']);
  });

  it('boots in the workspace, single pane, with the fleet defaults', () => {
    const { store } = build();
    const snapshot = store.getSnapshot();
    expect(snapshot.viewMode).toBe('workspace');
    expect(snapshot.splitEnabled).toBe(false);
    expect(snapshot.splitSlots).toEqual([null, null]);
    expect(snapshot.openTabs).toEqual([]);
    expect(snapshot.groupBy).toBe('project');
    expect(snapshot.density).toBe('compact');
    expect(snapshot.fleetWidth).toBe(FLEET_WIDTH.default);
    expect(snapshot.status).toBe('idle');
  });

  it('keeps a throwing subscriber from starving the others', () => {
    const { store } = build();
    const seen: string[] = [];
    store.subscribe(() => {
      throw new Error('boom');
    });
    store.subscribe((snapshot) => seen.push(snapshot.fleetQuery));
    store.setFleetQuery('x');
    expect(seen).toEqual(['x']);
  });
});

describe('hub store polling', () => {
  it('fetches immediately on start and then every 2.5s', async () => {
    const { store, api, timers } = build();
    store.start();
    expect(api.sessionCalls).toBe(1);
    expect(store.getSnapshot().status).toBe('loading');

    api.resolveSessions(envelope([row()]));
    await flush();
    expect(store.getSnapshot().status).toBe('ready');
    expect(store.getSnapshot().sessions).toHaveLength(1);
    expect(store.getSnapshot().fetchedAt).toBe(1_700_000_000_000);

    await timers.advance(2_499);
    expect(api.sessionCalls).toBe(1);
    await timers.advance(1);
    expect(api.sessionCalls).toBe(2);
  });

  it('never puts two session requests on the wire at once', async () => {
    const { store, api, timers } = build();
    store.start();
    void store.refreshSessions();
    void store.refreshSessions();
    expect(api.sessionCalls).toBe(1);

    api.resolveSessions(envelope([]));
    await flush();
    // The coalesced refresh runs as soon as the wire is free, not a second concurrent call.
    await timers.advance(0);
    expect(api.sessionCalls).toBe(2);
    api.resolveSessions(envelope([]));
    await flush();
    expect(api.sessionCalls).toBe(2);
  });

  it('drops an answer that a local mutation overtook, then re-asks', async () => {
    const { store, api, timers } = build();
    store.start();
    store.upsertSession(row({ session_id: 'local', title: 'local truth' }));

    api.resolveSessions(envelope([row({ session_id: 'stale', title: 'old news' })]));
    await flush();
    expect(store.getSnapshot().sessions.map((session) => session.session_id)).toEqual(['local']);

    await timers.advance(0);
    expect(api.sessionCalls).toBe(2);
    api.resolveSessions(envelope([row({ session_id: 'fresh', title: 'new news' })]));
    await flush();
    expect(store.getSnapshot().sessions.map((session) => session.session_id)).toEqual(['fresh']);
  });

  it('ignores an answer that arrives after stop, and stops asking', async () => {
    const { store, api, timers } = build();
    store.start();
    store.stop();
    api.resolveSessions(envelope([row({ session_id: 'late' })]));
    await flush();
    expect(store.getSnapshot().sessions).toEqual([]);
    expect(store.getSnapshot().status).toBe('loading');

    await timers.advance(30_000);
    expect(api.sessionCalls).toBe(1);
  });

  it('records an error without discarding a ready snapshot', async () => {
    const { store, api } = build();
    store.start();
    api.resolveSessions(envelope([row()]));
    await flush();

    void store.refreshSessions();
    api.rejectSessions(new Error('hub down'));
    await flush();
    expect(store.getSnapshot().status).toBe('ready');
    expect(store.getSnapshot().error).toBe('hub down');
    expect(store.getSnapshot().sessions).toHaveLength(1);

    void store.refreshSessions();
    api.resolveSessions(envelope([row()]));
    await flush();
    expect(store.getSnapshot().error).toBeNull();
  });

  it('backs off to 10s while the tab is hidden and looks again on return', async () => {
    const doc = new FakeDocument();
    const { store, api, timers } = build({ document: doc });
    store.start();
    api.resolveSessions(envelope([]));
    await flush();
    expect(doc.listeners.size).toBe(1);

    doc.hidden = true;
    doc.emit();
    await timers.advance(2_500);
    expect(api.sessionCalls).toBe(1);
    await timers.advance(7_500);
    expect(api.sessionCalls).toBe(2);
    api.resolveSessions(envelope([]));
    await flush();

    doc.hidden = false;
    doc.emit();
    await timers.advance(0);
    expect(api.sessionCalls).toBe(3);

    store.stop();
    expect(doc.listeners.size).toBe(0);
  });
});

describe('hub store connection indicator', () => {
  it('boots as connecting and reports a first-load failure immediately', async () => {
    const { store, api } = build();
    expect(hubConnectionState(store.getSnapshot())).toBe('connecting');

    store.start();
    api.rejectSessions(Object.assign(new Error('503 Service Unavailable'), { status: 503 }));
    await flush();

    const snapshot = store.getSnapshot();
    expect(snapshot.fetchedAt).toBeNull();
    expect(snapshot.error).toBe('503 Service Unavailable');
    expect(snapshot.consecutiveErrors).toBe(1);
    // Nothing was ever read, so there is no earlier view to keep showing.
    expect(snapshot.status).toBe('error');
    expect(hubConnectionState(snapshot)).toBe('disconnected');
  });

  it('absorbs one transient poll failure and only disconnects on the second in a row', async () => {
    const { store, api } = build();
    store.start();
    api.resolveSessions(envelope([row()]));
    await flush();
    expect(hubConnectionState(store.getSnapshot())).toBe('connected');

    void store.refreshSessions();
    api.rejectSessions(Object.assign(new Error('503 Service Unavailable'), { status: 503 }));
    await flush();

    let snapshot = store.getSnapshot();
    expect(snapshot.consecutiveErrors).toBe(1);
    // Backward compatible: the error text is still published for the rail's empty state.
    expect(snapshot.error).toBe('503 Service Unavailable');
    expect(snapshot.status).toBe('ready');
    expect(snapshot.sessions).toHaveLength(1);
    // …but the connection stays up: one 503 while a multi-GB read is in flight is a hiccup.
    expect(hubConnectionState(snapshot)).toBe('connected');

    void store.refreshSessions();
    api.rejectSessions(Object.assign(new Error('503 Service Unavailable'), { status: 503 }));
    await flush();

    snapshot = store.getSnapshot();
    expect(snapshot.consecutiveErrors).toBe(2);
    expect(hubConnectionState(snapshot)).toBe('disconnected');
    // The ready snapshot is still not discarded while the shell says "reconnecting".
    expect(snapshot.status).toBe('ready');
    expect(snapshot.sessions).toHaveLength(1);
  });

  it('clears back to connected on the next good poll', async () => {
    const { store, api } = build();
    store.start();
    api.resolveSessions(envelope([row()]));
    await flush();

    void store.refreshSessions();
    api.rejectSessions(new Error('hub down'));
    await flush();
    void store.refreshSessions();
    api.rejectSessions(new Error('hub down'));
    await flush();
    expect(hubConnectionState(store.getSnapshot())).toBe('disconnected');

    void store.refreshSessions();
    api.resolveSessions(envelope([row()]));
    await flush();

    const snapshot = store.getSnapshot();
    expect(snapshot.consecutiveErrors).toBe(0);
    expect(snapshot.error).toBeNull();
    expect(hubConnectionState(snapshot)).toBe('connected');
  });

  it('counts only consecutive failures, not a cumulative tally', async () => {
    const { store, api } = build();
    store.start();
    api.resolveSessions(envelope([row()]));
    await flush();

    for (let i = 0; i < 3; i += 1) {
      void store.refreshSessions();
      api.rejectSessions(new Error('hub down'));
      await flush();
      void store.refreshSessions();
      api.resolveSessions(envelope([row()]));
      await flush();
      // A good poll in between always resets the streak, so the shell never disconnects.
      expect(store.getSnapshot().consecutiveErrors).toBe(0);
      expect(hubConnectionState(store.getSnapshot())).toBe('connected');
    }
  });
});

describe('hub store unread', () => {
  it('counts steps that arrived while a session was not on screen', async () => {
    const { store, api, timers } = build();
    store.start();
    api.resolveSessions(envelope([
      row({ session_id: 'a', step_count: 5 }),
      row({ session_id: 'b', step_count: 2 }),
    ]));
    await flush();
    expect(store.getSnapshot().unreadCounts).toEqual({});

    store.openSession('a');
    await timers.advance(2_500);
    api.resolveSessions(envelope([
      row({ session_id: 'a', step_count: 8 }),
      row({ session_id: 'b', step_count: 5 }),
    ]));
    await flush();
    // The focused pane never accrues unread; the background session gets the full delta.
    expect(store.getSnapshot().unreadCounts).toEqual({ b: 3 });

    store.openSession('b');
    expect(store.getSnapshot().unreadCounts).toEqual({});
  });

  it('rebaselines on a counter that went backwards and on a new incarnation', async () => {
    const { store, api, timers } = build();
    store.start();
    api.resolveSessions(envelope([row({ session_id: 'a', step_count: 10 })]));
    await flush();
    store.openSession('b');

    await timers.advance(2_500);
    api.resolveSessions(envelope([row({ session_id: 'a', step_count: 4 })]));
    await flush();
    expect(store.getSnapshot().unreadCounts).toEqual({});

    await timers.advance(2_500);
    api.resolveSessions(envelope([row({ session_id: 'a', step_count: 9, created_at: 5_000 })]));
    await flush();
    expect(store.getSnapshot().unreadCounts).toEqual({});
  });

  it('does not invent unread for a session seen for the first time', async () => {
    const { store, api, timers } = build();
    store.start();
    api.resolveSessions(envelope([]));
    await flush();
    store.openSession('a');

    await timers.advance(2_500);
    api.resolveSessions(envelope([row({ session_id: 'late', step_count: 40 })]));
    await flush();
    expect(store.getSnapshot().unreadCounts).toEqual({});
  });
});

describe('hub store tabs and split', () => {
  it('opens into slot 0 in single mode and replaces the pane', () => {
    const { store } = build();
    store.openSession('a');
    expect(store.getSnapshot().openTabs).toEqual(['a']);
    expect(store.getSnapshot().splitSlots).toEqual(['a', null]);

    store.openSession('b');
    expect(store.getSnapshot().openTabs).toEqual(['a', 'b']);
    expect(store.getSnapshot().splitSlots).toEqual(['b', null]);
    expect(store.getSnapshot().activeSlot).toBe(0);
  });

  it('focuses a session that is already visible instead of duplicating it', () => {
    const { store } = build();
    store.openSession('a');
    store.openSession('b');
    store.toggleSplit();
    expect(store.getSnapshot().splitSlots).toEqual(['b', 'a']);

    store.setActiveSlot(0);
    store.openSession('a');
    expect(store.getSnapshot().activeSlot).toBe(1);
    expect(store.getSnapshot().openTabs).toEqual(['a', 'b']);
  });

  it('splits the focused session into transcript + terminal when there is nothing else', () => {
    const { store } = build();
    store.openSession('a');
    store.toggleSplit();
    const snapshot = store.getSnapshot();
    expect(snapshot.splitEnabled).toBe(true);
    expect(snapshot.splitSlots).toEqual(['a', 'a']);
    expect(snapshot.slotViews).toEqual(['transcript', 'terminal']);
  });

  it('refuses to duplicate an exact (session, view) pair and focuses it instead', () => {
    const { store } = build();
    store.openSession('a');
    store.toggleSplit();
    store.setActiveSlot(0);

    store.setSlotView(0, 'terminal');
    const snapshot = store.getSnapshot();
    expect(snapshot.activeSlot).toBe(1);
    expect(snapshot.slotViews).toEqual(['transcript', 'terminal']);

    store.setSlotView(1, 'transcript');
    expect(store.getSnapshot().activeSlot).toBe(0);
    expect(store.getSnapshot().slotViews).toEqual(['transcript', 'terminal']);
  });

  it('gives a session\'s terminal to exactly one pane', () => {
    const { store } = build();
    store.openSession('a');
    store.toggleSplit();
    store.openSession('b');
    store.openInOtherSlot('a', 'terminal');
    store.openInOtherSlot('b');

    const snapshot = store.getSnapshot();
    expect(snapshot.splitSlots).toEqual(['b', 'b']);
    expect(snapshot.slotViews).toEqual(['transcript', 'terminal']);
  });

  it('promotes the focused pane when a split is collapsed', () => {
    const { store } = build();
    store.openSession('a');
    store.openSession('b');
    store.toggleSplit();
    expect(store.getSnapshot().splitSlots).toEqual(['b', 'a']);

    store.setActiveSlot(1);
    store.toggleSplit();
    const snapshot = store.getSnapshot();
    expect(snapshot.splitEnabled).toBe(false);
    expect(snapshot.splitSlots).toEqual(['a', null]);
    expect(snapshot.activeSlot).toBe(0);
    expect(snapshot.openTabs).toEqual(['a', 'b']);
  });

  it('closes a tab into its neighbour without touching the session list', () => {
    const { store, api } = build();
    api.resolveSessions(envelope([row({ session_id: 'a' }), row({ session_id: 'b' })]));
    store.openSession('a');
    store.openSession('b');

    store.closeTab('b');
    expect(store.getSnapshot().openTabs).toEqual(['a']);
    expect(store.getSnapshot().splitSlots).toEqual(['a', null]);
  });

  it('leaves a session alone when its tab closes, and leaves an empty split collapsed', () => {
    const { store } = build();
    store.openSession('a');
    store.closeTab('a');
    expect(store.getSnapshot().openTabs).toEqual([]);
    expect(store.getSnapshot().splitSlots).toEqual([null, null]);
    expect(store.getSnapshot().splitEnabled).toBe(false);
  });

  it('opens a session from the wall back into the workspace', () => {
    const { store } = build();
    store.setViewMode('wall');
    store.openSession('a');
    expect(store.getSnapshot().viewMode).toBe('workspace');
  });

  it('toggles the inspector without disturbing the panes', () => {
    const { store } = build();
    store.openSession('a');
    store.toggleInspector();
    expect(store.getSnapshot().inspectorOpen).toBe(true);
    expect(store.getSnapshot().splitSlots).toEqual(['a', null]);
    store.toggleInspector();
    expect(store.getSnapshot().inspectorOpen).toBe(false);
  });
});

describe('hub store preferences', () => {
  it('migrates the Wave 0 sidebar width into the fleet width once', () => {
    const storage = new MemoryStorage();
    storage.setItem('subAgentHub.console.prefs.v1', JSON.stringify({ sidebarWidth: 400 }));

    const { store } = build({ storage });
    expect(store.getSnapshot().fleetWidth).toBe(400);
    expect(storage.read('subAgentHub.fleet.v1')).toMatchObject({ fleetWidth: 400 });
  });

  it('clamps a migrated width into the rail bounds', () => {
    const wide = new MemoryStorage();
    wide.setItem('subAgentHub.console.prefs.v1', JSON.stringify({ sidebarWidth: 999 }));
    expect(build({ storage: wide }).store.getSnapshot().fleetWidth).toBe(FLEET_WIDTH.max);

    const narrow = new MemoryStorage();
    narrow.setItem('subAgentHub.console.prefs.v1', JSON.stringify({ sidebarWidth: 10 }));
    expect(build({ storage: narrow }).store.getSnapshot().fleetWidth).toBe(FLEET_WIDTH.min);
  });

  it('ignores the legacy key once its own record exists', () => {
    const storage = new MemoryStorage();
    storage.setItem('subAgentHub.console.prefs.v1', JSON.stringify({ sidebarWidth: 400 }));
    storage.setItem('subAgentHub.fleet.v1', JSON.stringify({ fleetWidth: 300, groupBy: 'engine', density: 'comfortable' }));

    const { store } = build({ storage });
    const snapshot = store.getSnapshot();
    expect(snapshot.fleetWidth).toBe(300);
    expect(snapshot.groupBy).toBe('engine');
    expect(snapshot.density).toBe('comfortable');
  });

  it('persists width, grouping, density and collapsed groups', () => {
    const storage = new MemoryStorage();
    const { store } = build({ storage });

    store.setFleetWidth(500);
    expect(store.getSnapshot().fleetWidth).toBe(FLEET_WIDTH.max);
    expect(storage.read('subAgentHub.fleet.v1')).toMatchObject({ fleetWidth: FLEET_WIDTH.max });

    store.setFleetWidth(100);
    expect(store.getSnapshot().fleetWidth).toBe(FLEET_WIDTH.min);

    store.setGroupBy('parent');
    store.setDensity('comfortable');
    store.toggleGroupCollapsed('__completed__');

    const saved = storage.read('subAgentHub.fleet.v1');
    expect(saved).toMatchObject({
      fleetWidth: FLEET_WIDTH.min,
      groupBy: 'parent',
      density: 'comfortable',
      collapsedGroups: { __completed__: false },
    });
  });

  it('opens the completed bucket on the first toggle and closes it on the second', () => {
    const { store } = build();
    expect(store.getSnapshot().collapsedGroups).toEqual({});
    store.toggleGroupCollapsed('__completed__');
    expect(store.getSnapshot().collapsedGroups).toEqual({ __completed__: false });
    store.toggleGroupCollapsed('__completed__');
    expect(store.getSnapshot().collapsedGroups).toEqual({ __completed__: true });
  });

  it('ignores an unknown grouping mode', () => {
    const { store } = build();
    store.setGroupBy('nonsense' as never);
    expect(store.getSnapshot().groupBy).toBe('project');
  });

  it('still works with a storage that throws', () => {
    const hostile: StoreStorage = {
      getItem() {
        throw new Error('blocked');
      },
      setItem() {
        throw new Error('blocked');
      },
    };
    const { store } = build({ storage: hostile });
    expect(store.getSnapshot().fleetWidth).toBe(FLEET_WIDTH.default);
    expect(() => store.setFleetWidth(360)).not.toThrow();
    expect(store.getSnapshot().fleetWidth).toBe(360);
  });
});

describe('hub store R2 regressions', () => {
  const completed = (sessionId: string): Record<string, unknown> => row({
    session_id: sessionId,
    status: 'completed',
    process_alive: false,
    ended_at: 2_000,
  });

  it('selects a failed row even when 全部归档 started from no selection', async () => {
    const notify = { snackbar: vi.fn(), banner: vi.fn() };
    const { store, api } = build({ notify });
    store.start();
    api.resolveSessions(envelope([completed('gone'), completed('racy')]));
    await flush();
    // The Completed group header needs no selection at all.
    expect(store.getSnapshot().selection).toEqual([]);

    const batch = store.batchArchiveCompleted();
    api.failDeleteWith('racy', httpError(409, 'session restarted'));
    api.releaseDelete('gone');
    await batch;
    await flush();

    const snapshot = store.getSnapshot();
    expect(snapshot.batchFailures).toEqual([
      { sessionId: 'racy', message: '会话仍在运行，未归档（session restarted）' },
    ]);
    // The row that went through left; the one the hub refused is selected for a one-click retry,
    // even though it was never selected before the sweep.
    expect(snapshot.selection).toEqual(['racy']);
    expect(sessionOf(store, 'racy')).toBeDefined();
    expect(notify.banner).toHaveBeenCalledWith(expect.objectContaining({
      tone: 'danger',
      message: expect.stringContaining('会话仍在运行，未归档'),
    }));
  });

  it('freezes the nested payloads a consumer could otherwise mutate', async () => {
    const { store, api } = build();
    store.start();
    api.resolveSessions(envelope([
      row({
        session_id: 'a',
        pending_interaction: {
          request_id: 'req-1',
          kind: 'approval_request',
          summary: 'rm -rf build',
          created_at: 10,
          waiting_on: 'parent',
          can_respond: true,
          options: ['Yes', 'No'],
          option_actions: ['approve_once', 'deny'],
          active_principles: { count: 0, items: [] },
        },
      }),
    ], {
      concurrency: {
        config: { engines: { codex: 2 }, max_queue: 200 },
        usage: { codex: { active: 1, queued: 0 } },
      },
    }));
    await flush();

    const snapshot = store.getSnapshot();
    const session = sessionOf(store, 'a');
    const interaction = session?.pending_interaction;
    if (!interaction) throw new Error('missing pending interaction');
    const concurrency = snapshot.concurrency as unknown as {
      config: { engines: Record<string, number> };
    };

    expect(Object.isFrozen(snapshot.concurrency)).toBe(true);
    expect(Object.isFrozen(concurrency.config)).toBe(true);
    expect(Object.isFrozen(concurrency.config.engines)).toBe(true);
    expect(Object.isFrozen(interaction)).toBe(true);
    expect(Object.isFrozen(interaction.options)).toBe(true);
    expect(Object.isFrozen(interaction.active_principles.items)).toBe(true);

    // Strict mode: the writes a component must never make now throw instead of corrupting state.
    expect(() => {
      concurrency.config.engines.codex = 9;
    }).toThrow(TypeError);
    expect(() => {
      (interaction.options as string[]).push('Maybe');
    }).toThrow(TypeError);
    expect(() => {
      (snapshot.concurrency as Record<string, unknown>).config = null;
    }).toThrow(TypeError);
    expect(concurrency.config.engines.codex).toBe(2);
  });

  it('aborts an archive search that started before the poll, even when there is no run to stop', async () => {
    const { store, api } = build();
    expect(store.getSnapshot().status).toBe('idle');

    store.setArchiveOpen(true);
    const opening = api.archiveSignals[0];
    expect(opening?.aborted).toBe(false);
    void store.searchArchive('alpha');
    expect(opening?.aborted).toBe(true);
    const alpha = api.archiveSignals[1];
    expect(alpha?.aborted).toBe(false);

    // The session poll never started, so `stop()` used to return before it touched the archive.
    store.stop();
    expect(alpha?.aborted).toBe(true);
    expect(store.getSnapshot().archiveLoading).toBe(false);
    expect(api.sessionCalls).toBe(0);

    // A late answer for the aborted search cannot land after the stop either.
    api.resolveArchive(archivePage(['late'], 1), 0);
    await flush();
    expect(store.getSnapshot().archiveItems).toEqual([]);
  });

  it('says so when the archive sweep has nothing it may archive', async () => {
    const notify = { snackbar: vi.fn(), banner: vi.fn() };
    const { store, api } = build({ notify });
    store.start();
    api.resolveSessions(envelope([row({ session_id: 'idle', status: 'completed', process_alive: true })]));
    await flush();
    await store.batchArchiveCompleted();
    expect(api.deleteCalls).toEqual([]);
    expect(notify.snackbar).toHaveBeenCalledWith(expect.objectContaining({ message: expect.stringContaining('没有可归档的会话') }));
  });

  it('archives only ended rows on the live list, never an already archived persisted row', async () => {
    const { store, api } = build();
    store.start();
    api.resolveSessions(envelope(
      [completed('live-done')],
      {
        // Already archived: `/api/sessions` reports it out of SQLite, and `_close_session` cannot
        // see it, so a DELETE for it would be a 404.
        persisted_sessions: [row({ session_id: 'archived-1', status: 'exited', process_alive: false, ended_at: 1_000, archived_at: 1_500 })],
        archive_total: 1,
      },
    ));
    await flush();
    expect(store.getSnapshot().persistedSessions.map((session) => session.session_id))
      .toEqual(['archived-1']);

    const batch = store.batchArchiveCompleted();
    expect(api.deleteCalls).toEqual(['live-done']);
    api.releaseDelete('live-done');
    await batch;
    await flush();

    // Zero requests for the row that only exists in the archive, and no failure invented for it.
    expect(api.deleteCalls).toEqual(['live-done']);
    expect(store.getSnapshot().batchFailures).toEqual([]);
    expect(sessionOf(store, 'archived-1')?.session_id).toBe('archived-1');

    // The same rule for the row's own 归档 button.
    await expect(store.archiveSession('archived-1')).resolves.toBe(false);
    expect(api.deleteCalls).toEqual(['live-done']);
  });

  it('still archives a selected persisted row as a skip, never as a DELETE', async () => {
    const { store, api } = build();
    store.start();
    api.resolveSessions(envelope([], {
      persisted_sessions: [row({ session_id: 'archived-1', status: 'exited', process_alive: false, ended_at: 1_000 })],
    }));
    await flush();

    store.toggleSelection('archived-1');
    await store.batchArchiveSelected();
    expect(api.deleteCalls).toEqual([]);
    expect(store.getSnapshot().batchFailures).toEqual([
      { sessionId: 'archived-1', message: '会话已在归档中，跳过重复归档' },
    ]);
  });
});

describe('hub store selection', () => {

  it('toggles and range-selects in visible order', async () => {
    const { store, api } = build();
    store.start();
    api.resolveSessions(envelope([
      row({ session_id: 'a', created_at: 40 }),
      row({ session_id: 'b', created_at: 30 }),
      row({ session_id: 'c', created_at: 20 }),
      row({ session_id: 'd', created_at: 10 }),
    ]));
    await flush();

    store.toggleSelection('b');
    expect(store.getSnapshot().selection).toEqual(['b']);
    store.toggleSelection('b');
    expect(store.getSnapshot().selection).toEqual([]);

    store.toggleSelection('b');
    store.toggleSelection('d', { range: true });
    expect(store.getSnapshot().selection).toEqual(['b', 'c', 'd']);

    store.clearSelection();
    expect(store.getSnapshot().selection).toEqual([]);
    expect(store.getSnapshot().selectionAnchor).toBeNull();
  });
});

describe('hub store attention', () => {
  const escalated = (id: string, at: number) => row({
    session_id: id,
    pending_interaction: {
      request_id: `req-${id}`,
      kind: 'approval_request',
      summary: id,
      created_at: at,
      waiting_on: 'parent',
      can_respond: true,
      escalated_by_reviewer: true,
    },
  });

  it('steps through the parent queue and wraps', async () => {
    const { store, api } = build();
    store.start();
    api.resolveSessions(envelope([escalated('one', 10), escalated('two', 20)]));
    await flush();

    expect(store.jumpAttention()).toBe('one');
    expect(store.getSnapshot().attentionFocusId).toBe('one');
    expect(store.getSnapshot().splitSlots).toEqual(['one', null]);

    expect(store.jumpAttention('next')).toBe('two');
    expect(store.jumpAttention('next')).toBe('one');
    expect(store.jumpAttention('prev')).toBe('two');
  });

  it('returns null when nothing needs attention', async () => {
    const { store, api } = build();
    store.start();
    api.resolveSessions(envelope([row({ session_id: 'quiet' })]));
    await flush();
    expect(store.jumpAttention()).toBeNull();
    expect(store.jumpAttention('next')).toBeNull();
  });

  it('clamps an out-of-range index', async () => {
    const { store, api } = build();
    store.start();
    api.resolveSessions(envelope([escalated('one', 10)]));
    await flush();
    expect(store.jumpAttention(99)).toBe('one');
    expect(store.jumpAttention(-5)).toBe('one');
  });

  it('keeps an archived error session out of the attention list and queue', async () => {
    const { store, api } = build();
    store.start();
    api.resolveSessions(envelope(
      [row({
        session_id: 'live-error',
        status: 'running',
        last_turn_outcome: 'error',
        last_turn_error: { kind: 'network', message: 'socket hang up' },
        last_turn_error_at: 2_000,
      })],
      {
        // Closed history straight out of SQLite: the hub cannot retry or close it again, so an
        // earlier failed turn on it must never ask for a person again.
        persisted_sessions: [row({
          session_id: 'old-terminated',
          status: 'terminated',
          process_alive: false,
          ended_at: 4_000,
          last_turn_outcome: 'error',
          last_turn_error: { kind: 'network', message: 'socket hang up' },
        })],
      },
    ));
    await flush();

    const snapshot = store.getSnapshot();
    expect(snapshot.persistedSessions.map((session) => session.session_id)).toEqual(['old-terminated']);
    expect(snapshot.persistedSessions[0]?.archived).toBe(true);
    expect(sessionOf(store, 'live-error')?.archived).toBe(false);

    const sections = deriveFleetSections(snapshot.sessions);
    expect(sections.attention.map((item) => item.sessionId)).toEqual(['live-error']);
    expect(sections.counts.attention).toBe(1);

    // `[` / `]`, the Deck's `k / N` and the rail all read that one list.
    expect(store.jumpAttention(0)).toBe('live-error');
    // The stepping queue only holds answerable requests, so an error row is reached by index only.
    expect(store.jumpAttention('next')).toBeNull();
  });
});

describe('hub store archive', () => {
  it('loads one page, then the next, and clears the loading flag', async () => {
    const { store, api } = build();
    store.setArchiveOpen(true);
    expect(store.getSnapshot().archiveOpen).toBe(true);
    expect(api.archiveCalls[0]).toEqual({ limit: 50, offset: 0, q: '' });
    expect(store.getSnapshot().archiveLoading).toBe(true);

    api.resolveArchive(archivePage(Array.from({ length: 50 }, (_, i) => `s-${i}`), 60, 0));
    await flush();
    let snapshot = store.getSnapshot();
    expect(snapshot.archiveItems).toHaveLength(50);
    expect(snapshot.archiveCount).toBe(60);
    expect(snapshot.archiveHasMore).toBe(true);
    expect(snapshot.archiveOffset).toBe(50);
    expect(snapshot.archiveLoading).toBe(false);

    const more = store.loadMoreArchive();
    expect(api.archiveCalls[1]).toEqual({ limit: 50, offset: 50, q: '' });
    api.resolveArchive(archivePage(Array.from({ length: 10 }, (_, i) => `s-${50 + i}`), 60, 50));
    await more;
    await flush();

    snapshot = store.getSnapshot();
    expect(snapshot.archiveItems).toHaveLength(60);
    expect(snapshot.archiveHasMore).toBe(false);
  });

  it('keeps the newest search when an older one answers late', async () => {
    const { store, api } = build();
    store.setArchiveOpen(true);
    api.resolveArchive(archivePage(['first'], 1));
    await flush();

    void store.searchArchive('alpha');
    void store.searchArchive('beta');
    expect(store.getSnapshot().archiveQuery).toBe('beta');
    expect(store.getSnapshot().archiveItems).toEqual([]);
    expect(store.getSnapshot().archiveLoading).toBe(true);

    api.resolveArchive(archivePage(['beta-1'], 1), 1);
    await flush();
    expect(store.getSnapshot().archiveItems.map((item) => item.session_id)).toEqual(['beta-1']);

    api.resolveArchive(archivePage(['alpha-1'], 1), 0);
    await flush();
    expect(store.getSnapshot().archiveItems.map((item) => item.session_id)).toEqual(['beta-1']);
  });

  it('records a failed archive request instead of blanking the list', async () => {
    const { store, api } = build();
    store.setArchiveOpen(true);
    api.rejectArchive(new Error('archive offline'));
    await flush();
    expect(store.getSnapshot().archiveError).toBe('archive offline');
    expect(store.getSnapshot().archiveLoading).toBe(false);
  });

  it('reports a hub that cannot archive at all', async () => {
    const api = { listSessions: () => Promise.resolve(envelope([])) } as HubApi;
    const store = createHubStore({ api, notify: null, document: null, storage: null });
    store.setArchiveOpen(true);
    await flush();
    expect(store.getSnapshot().archiveError).toBe('当前 Hub 不支持归档列表');
  });

  it('refetches at the loaded depth when the archive total moves', async () => {
    const { store, api, timers } = build();
    store.start();
    api.resolveSessions(envelope([], { archive_total: 60 }));
    await flush();

    store.setArchiveOpen(true);
    api.resolveArchive(archivePage(Array.from({ length: 60 }, (_, i) => `s-${i}`), 60));
    await flush();
    expect(store.getSnapshot().archiveItems).toHaveLength(60);

    await timers.advance(2_500);
    api.resolveSessions(envelope([], { archive_total: 70 }));
    await flush();
    expect(api.archiveCalls[api.archiveCalls.length - 1]).toEqual({ limit: 60, offset: 0, q: '' });
  });

  it('closes without leaving a stale request behind', async () => {
    const { store, api } = build();
    store.setArchiveOpen(true);
    store.setArchiveOpen(false);
    expect(store.getSnapshot().archiveOpen).toBe(false);
    expect(store.getSnapshot().archiveLoading).toBe(false);
    api.resolveArchive(archivePage(['late'], 1));
    await flush();
    expect(store.getSnapshot().archiveItems).toEqual([]);
  });
});

describe('hub store batches', () => {
  function completedRows(count: number): Array<Record<string, unknown>> {
    return Array.from({ length: count }, (_, i) => row({
      session_id: `c-${i}`,
      status: 'completed',
      process_alive: false,
      ended_at: 2_000,
    }));
  }

  it('archives every eligible session with at most three deletes in flight', async () => {
    const notify = { snackbar: vi.fn(), banner: vi.fn() };
    const { store, api } = build({ notify });
    store.start();
    api.resolveSessions(envelope(completedRows(5)));
    await flush();
    const callsBefore = api.sessionCalls;

    const batch = store.batchArchiveCompleted();
    expect(api.deleteCalls).toHaveLength(3);
    expect(api.maxActiveDeletes).toBe(3);
    expect(store.getSnapshot().batchBusy).toBe(true);

    api.releaseDelete(api.deleteCalls[0]);
    await flush();
    expect(api.deleteCalls).toHaveLength(4);
    expect(api.maxActiveDeletes).toBe(3);

    while (api.pendingDeletes > 0) {
      api.releaseDelete();
      await flush();
    }
    await batch;
    await flush();

    expect(api.deleteCalls).toHaveLength(5);
    expect(store.getSnapshot().sessions).toEqual([]);
    expect(store.getSnapshot().batchBusy).toBe(false);
    expect(store.getSnapshot().batchFailures).toEqual([]);
    expect(api.sessionCalls).toBe(callsBefore + 1);
    expect(notify.snackbar).toHaveBeenCalledWith(expect.objectContaining({ message: '已归档 5 个会话' }));
    expect(notify.banner).not.toHaveBeenCalled();
  });

  it('never targets a running, queued or process-alive session', async () => {
    const { store, api } = build();
    store.start();
    api.resolveSessions(envelope([
      ...completedRows(1),
      row({ session_id: 'alive', status: 'running' }),
      row({ session_id: 'queued', status: 'queued' }),
      row({ session_id: 'zombie', status: 'completed', process_alive: true }),
    ]));
    await flush();

    const batch = store.batchArchiveCompleted();
    expect(api.deleteCalls).toEqual(['c-0']);
    api.releaseDelete('c-0');
    await batch;
  });

  it('skips a row that started running while the batch was in flight', async () => {
    const notify = { snackbar: vi.fn(), banner: vi.fn() };
    const { store, api } = build({ notify });
    store.start();
    api.resolveSessions(envelope(completedRows(4)));
    await flush();

    const batch = store.batchArchiveCompleted();
    expect(api.deleteCalls).toHaveLength(3);

    store.upsertSession(row({ session_id: 'c-3', status: 'running', process_alive: true }));
    while (api.pendingDeletes > 0) {
      api.releaseDelete();
      await flush();
    }
    await batch;
    await flush();

    expect(api.deleteCalls).toHaveLength(3);
    expect(store.getSnapshot().batchFailures).toEqual([
      { sessionId: 'c-3', message: '会话仍在运行，已跳过归档' },
    ]);
    expect(notify.banner).toHaveBeenCalledWith(expect.objectContaining({
      message: '已归档 3 个会话，1 个失败：会话仍在运行，已跳过归档',
      tone: 'danger',
    }));
  });

  it('keeps a failed deletion in place and reports it', async () => {
    const notify = { snackbar: vi.fn(), banner: vi.fn() };
    const { store, api } = build({ notify });
    store.start();
    api.resolveSessions(envelope([
      row({ session_id: 'a', status: 'running' }),
      row({ session_id: 'b', status: 'running' }),
    ]));
    await flush();

    store.toggleSelection('a');
    store.toggleSelection('b');
    const batch = store.batchTerminateSelected();
    expect(api.deleteCalls.sort()).toEqual(['a', 'b']);

    api.failDelete('a', 'killed by the OS');
    api.releaseDelete('b');
    await batch;
    await flush();

    expect(store.getSnapshot().batchFailures).toEqual([{ sessionId: 'a', message: 'killed by the OS' }]);
    expect(sessionOf(store, 'a')).toBeDefined();
    expect(sessionOf(store, 'b')).toBeUndefined();
    // The row that failed stays selected, so a retry is one click; the one that went through does not.
    expect(store.getSnapshot().selection).toEqual(['a']);
    expect(notify.banner).toHaveBeenCalledWith(expect.objectContaining({ tone: 'danger' }));
  });

  it('skips the termination of a session that already ended', async () => {
    const { store, api } = build();
    store.start();
    api.resolveSessions(envelope([
      row({ session_id: 'done', status: 'completed', process_alive: false }),
    ]));
    await flush();

    store.toggleSelection('done');
    await store.batchTerminateSelected();
    expect(api.deleteCalls).toEqual([]);
    expect(store.getSnapshot().batchFailures).toEqual([
      { sessionId: 'done', message: '会话已结束，已跳过终止' },
    ]);
  });

  it('reports a hub without a delete endpoint', async () => {
    const notify = { snackbar: vi.fn(), banner: vi.fn() };
    const api = {
      listSessions: () => Promise.resolve(envelope([
        row({ session_id: 'a', status: 'completed', process_alive: false }),
      ])),
    } as HubApi;
    const store = createHubStore({ api, notify, document: null, storage: null, timers: new FakeTimers() });
    store.start();
    await flush();

    await store.batchArchiveCompleted();
    expect(notify.banner).toHaveBeenCalledWith(expect.objectContaining({
      message: '当前 Hub 不支持删除会话，批量操作未执行',
    }));
    await expect(store.terminateSession('a')).resolves.toBe(false);
  });

  it('refuses to terminate something that is already over', async () => {
    const { store, api } = build();
    store.start();
    api.resolveSessions(envelope([
      row({ session_id: 'done', status: 'completed', process_alive: false }),
    ]));
    await flush();
    await expect(store.terminateSession('done')).resolves.toBe(false);
    expect(api.deleteCalls).toEqual([]);
  });

  it('terminates a live session and re-asks for the list', async () => {
    const { store, api } = build();
    store.start();
    api.resolveSessions(envelope([row({ session_id: 'live', status: 'running' })]));
    await flush();

    const done = store.terminateSession('live');
    expect(api.deleteCalls).toEqual(['live']);
    api.releaseDelete('live');
    await expect(done).resolves.toBe(true);
    await flush();
    expect(api.sessionCalls).toBe(2);
  });

  it('surfaces a termination failure without dropping the row', async () => {
    const notify = { snackbar: vi.fn(), banner: vi.fn() };
    const { store, api } = build({ notify });
    store.start();
    api.resolveSessions(envelope([row({ session_id: 'live' })]));
    await flush();

    const done = store.terminateSession('live');
    api.failDelete('live', 'permission denied');
    await expect(done).resolves.toBe(false);
    expect(sessionOf(store, 'live')).toBeDefined();
    expect(notify.banner).toHaveBeenCalledWith(expect.objectContaining({
      message: '终止失败：permission denied',
      tone: 'danger',
    }));
  });
});

describe('hub store session mutations', () => {
  it('upserts a row into place and removes it again', async () => {
    const syncs: number[] = [];
    const { store } = build({ onLegacySync: (snapshot) => syncs.push(snapshot.sessions.length) });

    store.upsertSession(row({ session_id: 'a' }));
    store.upsertSession(row({ session_id: 'b' }));
    expect(store.getSnapshot().sessions.map((session) => session.session_id)).toEqual(['a', 'b']);

    store.upsertSession(row({ session_id: 'a', title: 'renamed' }));
    expect(sessionOf(store, 'a')?.title).toBe('renamed');

    store.removeSession('a');
    expect(store.getSnapshot().sessions.map((session) => session.session_id)).toEqual(['b']);
    expect(syncs).toEqual([1, 2, 2, 1]);
  });

  it('drops the removed session from tabs, slots and selection', async () => {
    const { store } = build();
    store.upsertSession(row({ session_id: 'a' }));
    store.openSession('a');
    store.toggleSelection('a');

    store.removeSession('a');
    const snapshot = store.getSnapshot();
    expect(snapshot.openTabs).toEqual([]);
    expect(snapshot.splitSlots).toEqual([null, null]);
    expect(snapshot.selection).toEqual([]);
  });

  it('ignores a payload without a session id', () => {
    const { store } = build();
    store.upsertSession({ title: 'no id' });
    expect(store.getSnapshot().sessions).toEqual([]);
  });

  it('mirrors each applied snapshot into the legacy state', async () => {
    const syncs: HubSnapshot[] = [];
    const { store, api } = build({ onLegacySync: (snapshot) => syncs.push(snapshot) });
    store.start();
    api.resolveSessions(envelope([row()]));
    await flush();
    expect(syncs).toHaveLength(1);
    expect(syncs[0]?.sessions).toHaveLength(1);
  });
});

describe('hub store review regressions', () => {
  const completed = (sessionId: string): Record<string, unknown> => row({
    session_id: sessionId,
    status: 'completed',
    process_alive: false,
    ended_at: 2_000,
  });

  it('archives only the selected rows from the batch bar', async () => {
    const { store, api } = build();
    store.start();
    api.resolveSessions(envelope([completed('c-0'), completed('c-1'), completed('c-2')]));
    await flush();

    store.toggleSelection('c-1');
    const batch = store.batchArchiveSelected();
    expect(api.deleteCalls).toEqual(['c-1']);
    api.releaseDelete('c-1');
    await batch;

    expect(api.deleteCalls).toEqual(['c-1']);
    expect(sessionOf(store, 'c-0')).toBeDefined();
    expect(sessionOf(store, 'c-1')).toBeUndefined();
    expect(sessionOf(store, 'c-2')).toBeDefined();
  });

  it('sends archive_only for every archive and a plain DELETE for terminate', async () => {
    const { store, api } = build();
    store.start();
    api.resolveSessions(envelope([completed('c-0')]));
    await flush();

    const archived = store.batchArchiveCompleted();
    expect(api.deleteOptions).toEqual([{ archiveOnly: true }]);
    api.releaseDelete('c-0');
    await archived;

    store.upsertSession(row({ session_id: 'live', process_alive: true, status: 'running' }));
    const terminated = store.terminateSession('live');
    expect(api.deleteOptions.at(-1)).toBeUndefined();
    api.releaseDelete('live');
    await expect(terminated).resolves.toBe(true);
  });

  it('records a 409 archive refusal on a row that stays selected', async () => {
    const notify = { snackbar: vi.fn(), banner: vi.fn() };
    const { store, api } = build({ notify });
    store.start();
    api.resolveSessions(envelope([completed('c-0'), completed('c-1')]));
    await flush();

    store.toggleSelection('c-0');
    store.toggleSelection('c-1');
    const batch = store.batchArchiveSelected();
    api.failDeleteWith('c-1', httpError(409, 'session restarted'));
    api.releaseDelete('c-0');
    await batch;
    await flush();

    const snapshot = store.getSnapshot();
    expect(snapshot.batchFailures).toEqual([
      { sessionId: 'c-1', message: '会话仍在运行，未归档（session restarted）' },
    ]);
    // Never swallowed: the row is still there, still selected, and the failure is reported.
    expect(snapshot.selection).toEqual(['c-1']);
    expect(sessionOf(store, 'c-1')).toBeDefined();
    expect(notify.banner).toHaveBeenCalledWith(expect.objectContaining({
      tone: 'danger',
      message: expect.stringContaining('会话仍在运行，未归档'),
    }));
  });

  it('terminates exactly the ids captured when the confirm was armed', async () => {
    const { store, api } = build();
    store.start();
    api.resolveSessions(envelope([row({ session_id: 'a' }), row({ session_id: 'b' })]));
    await flush();

    store.toggleSelection('a');
    store.toggleSelection('b');
    // The arming captured just 'a' before the selection grew; the confirm must honour that list.
    const batch = store.batchTerminateSelected(['a']);
    expect(api.deleteCalls).toEqual(['a']);
    api.releaseDelete('a');
    await batch;
    expect(sessionOf(store, 'b')).toBeDefined();
  });

  it('waits for a pre-stop fetch before restarting the poll', async () => {
    const { store, api, timers } = build();
    store.start();
    expect(api.sessionCalls).toBe(1);

    store.stop();
    store.start();
    // The unresolved pre-stop GET is still on the wire: no second `/api/sessions` on top of it.
    expect(api.sessionCalls).toBe(1);

    api.resolveSessions(envelope([row({ session_id: 'stale' })]));
    await flush();
    expect(store.getSnapshot().sessions).toEqual([]);

    await timers.advance(0);
    expect(api.sessionCalls).toBe(2);
    api.resolveSessions(envelope([row({ session_id: 'fresh' })]));
    await flush();
    expect(store.getSnapshot().sessions.map((session) => session.session_id)).toEqual(['fresh']);
  });

  it('freezes every nested collection it publishes', async () => {
    const { store, api } = build();
    store.start();
    api.resolveSessions(envelope([row({ session_id: 'a' })], { concurrency: { engine: 'omp', active: 1 } }));
    await flush();

    const snapshot = store.getSnapshot();
    const lists = [
      snapshot.sessions,
      snapshot.persistedSessions,
      snapshot.recentEvents,
      snapshot.openTabs,
      snapshot.splitSlots,
      snapshot.slotViews,
      snapshot.selection,
      snapshot.archiveItems,
      snapshot.batchFailures,
    ];
    for (const list of lists) expect(Object.isFrozen(list)).toBe(true);
    for (const record of [snapshot.collapsedGroups, snapshot.unreadCounts, snapshot.concurrency]) {
      expect(Object.isFrozen(record)).toBe(true);
    }
    for (const session of snapshot.sessions) expect(Object.isFrozen(session)).toBe(true);

    expect(() => (snapshot.sessions as HubSession[]).push(snapshot.sessions[0]!)).toThrow(TypeError);
    expect(() => {
      (snapshot.unreadCounts as Record<string, number>).a = 3;
    }).toThrow(TypeError);
  });

  it('clears the unread badge on the tab that inherits a closed pane', async () => {
    const { store, api, timers } = build();
    store.start();
    api.resolveSessions(envelope([
      row({ session_id: 'a', step_count: 1 }),
      row({ session_id: 'b', step_count: 1 }),
    ]));
    await flush();
    store.openSession('a');
    store.openSession('b');
    await timers.advance(2500);
    api.resolveSessions(envelope([
      row({ session_id: 'a', step_count: 4 }),
      row({ session_id: 'b', step_count: 1 }),
    ]));
    await flush();
    expect(store.getSnapshot().unreadCounts).toEqual({ a: 3 });

    store.closeTab('b');
    const snapshot = store.getSnapshot();
    expect(snapshot.openTabs).toEqual(['a']);
    expect(snapshot.splitSlots).toEqual(['a', null]);
    // The neighbour is now the visible pane, so its badge cannot keep counting.
    expect(snapshot.unreadCounts).toEqual({});
  });

  it('clamps the batch concurrency to one or three', async () => {
    for (const [requested, expected] of [[0, 1], [9, 3]] as const) {
      const { store, api } = build({ batchConcurrency: requested });
      store.start();
      api.resolveSessions(envelope(['c-0', 'c-1', 'c-2', 'c-3', 'c-4'].map(completed)));
      await flush();

      const batch = store.batchArchiveCompleted();
      expect(api.maxActiveDeletes).toBe(expected);
      while (api.pendingDeletes > 0) {
        api.releaseDelete();
        await flush();
      }
      await batch;
    }
  });

  it('aborts the archive request a newer search supersedes', async () => {
    const { store, api } = build();
    store.setArchiveOpen(true);
    const opening = api.archiveSignals[0];
    expect(opening?.aborted).toBe(false);

    void store.searchArchive('alpha');
    expect(opening?.aborted).toBe(true);
    const alpha = api.archiveSignals[1];

    void store.searchArchive('beta');
    expect(alpha?.aborted).toBe(true);
    expect(api.archiveSignals[2]?.aborted).toBe(false);
  });

  it('aborts the archive request on drawer close and on stop', async () => {
    const { store, api } = build();
    store.setArchiveOpen(true);
    store.setArchiveOpen(false);
    expect(api.archiveSignals[0]?.aborted).toBe(true);

    store.start();
    store.setArchiveOpen(true);
    const reopened = api.archiveSignals[1];
    store.stop();
    expect(reopened?.aborted).toBe(true);
  });

  it('treats the queued bucket as collapsed by default and opens it on the first toggle', () => {
    const { store } = build();
    expect(store.getSnapshot().collapsedGroups).toEqual({});
    store.toggleGroupCollapsed('__queued__');
    expect(store.getSnapshot().collapsedGroups).toEqual({ __queued__: false });
    store.toggleGroupCollapsed('__queued__');
    expect(store.getSnapshot().collapsedGroups).toEqual({ __queued__: true });
  });

  it('archives a single row through archive_only', async () => {
    const { store, api } = build();
    store.start();
    api.resolveSessions(envelope([completed('done')]));
    await flush();

    const archived = store.archiveSession('done');
    expect(api.deleteOptions).toEqual([{ archiveOnly: true }]);
    api.releaseDelete('done');
    await expect(archived).resolves.toBe(true);
    expect(sessionOf(store, 'done')).toBeUndefined();
  });
});

describe('hub store moveTabToSlot', () => {
  it('opens the split from single mode with the complementary view', () => {
    const { store } = build();
    store.openSession('a');
    store.moveTabToSlot('a', 1);

    const snapshot = store.getSnapshot();
    expect(snapshot.splitEnabled).toBe(true);
    expect(snapshot.splitSlots).toEqual(['a', 'a']);
    expect(snapshot.slotViews).toEqual(['transcript', 'terminal']);
    expect(snapshot.activeSlot).toBe(1);
  });

  it('installs a second session in slot 1 and focuses it without touching slot 0', () => {
    const { store } = build();
    store.openSession('a');
    store.moveTabToSlot('b', 1);

    const snapshot = store.getSnapshot();
    expect(snapshot.splitEnabled).toBe(true);
    expect(snapshot.splitSlots).toEqual(['a', 'b']);
    expect(snapshot.slotViews).toEqual(['transcript', 'transcript']);
    expect(snapshot.activeSlot).toBe(1);
    expect(snapshot.openTabs).toEqual(['a', 'b']);
  });

  it('swaps the panes and their views when the dragged tab is already on screen', () => {
    const { store } = build();
    store.openSession('a');
    store.openSession('b');
    store.toggleSplit();
    expect(store.getSnapshot().splitSlots).toEqual(['b', 'a']);
    store.setSlotView(1, 'terminal', { moveTerminal: true });
    const before = store.getSnapshot();
    expect(before.slotViews).toEqual(['transcript', 'terminal']);

    // Drag the tab shown in pane 1 onto pane 2: the readings trade places, nothing is unloaded.
    store.moveTabToSlot(before.splitSlots[0] ?? '', 1);
    const after = store.getSnapshot();
    expect(after.splitSlots).toEqual([before.splitSlots[1], before.splitSlots[0]]);
    expect(after.slotViews).toEqual([before.slotViews[1], before.slotViews[0]]);
    expect(after.activeSlot).toBe(1);
    expect(after.openTabs).toEqual(before.openTabs);
  });

  it('replaces the target pane with an off-screen tab and leaves the displaced one open', () => {
    const { store } = build();
    store.openSession('a');
    store.moveTabToSlot('b', 1);
    expect(store.getSnapshot().splitSlots).toEqual(['a', 'b']);

    // `c` is only a tab: dropping it on pane 2 replaces `b`, which stays open as a tab.
    store.moveTabToSlot('c', 1);
    const snapshot = store.getSnapshot();
    expect(snapshot.splitSlots).toEqual(['a', 'c']);
    expect(snapshot.openTabs).toEqual(['a', 'b', 'c']);
    expect(snapshot.activeSlot).toBe(1);
  });

  it('clears the target pane unread count and activates it in the same commit', () => {
    const { store, api } = build();
    store.start();
    api.resolveSessions(envelope([row({ session_id: 'a', step_count: 1 })]));
    store.openSession('a');
    store.moveTabToSlot('b', 1);
    store.setActiveSlot(0);

    // A new step lands while `a` is not the focused pane...
    api.resolveSessions(envelope([row({ session_id: 'a', step_count: 5 }), row({ session_id: 'b' })]));
    expect(store.getSnapshot().splitSlots).toEqual(['a', 'b']);
    store.moveTabToSlot('b', 1);
    const snapshot = store.getSnapshot();
    expect(snapshot.activeSlot).toBe(1);
    expect(snapshot.unreadCounts.b ?? 0).toBe(0);
    expect(snapshot.splitSlots).toEqual(['a', 'b']);
  });

  it('ignores a drop onto the pane that already shows the tab', () => {
    const { store } = build();
    store.openSession('a');
    const before = store.getSnapshot();
    store.moveTabToSlot('a', 0);
    const after = store.getSnapshot();
    expect(after.splitEnabled).toBe(before.splitEnabled);
    expect(after.splitSlots).toEqual(before.splitSlots);
    expect(after.activeSlot).toBe(0);
  });
});

describe('hub store inspector', () => {
  it('opens on overview by default and keeps the chosen tab across close/reopen', () => {
    const { store } = build();
    expect(store.getSnapshot().inspectorTab).toBe('overview');
    store.openInspector();
    expect(store.getSnapshot().inspectorOpen).toBe(true);
    expect(store.getSnapshot().inspectorTab).toBe('overview');

    store.setInspectorTab('activity');
    store.closeInspector();
    expect(store.getSnapshot().inspectorOpen).toBe(false);
    expect(store.getSnapshot().inspectorTab).toBe('activity');

    store.openInspector();
    expect(store.getSnapshot().inspectorTab).toBe('activity');
  });

  it('focuses the requested session before opening the drawer on it', () => {
    const { store } = build();
    store.openSession('a');
    store.openSession('b');
    store.toggleSplit();
    expect(store.getSnapshot().splitSlots).toEqual(['b', 'a']);
    store.setActiveSlot(0);

    store.openInspector('approvals', 'a');
    const snapshot = store.getSnapshot();
    expect(snapshot.inspectorOpen).toBe(true);
    expect(snapshot.inspectorTab).toBe('approvals');
    expect(snapshot.activeSlot).toBe(1);
  });

  it('opens an off-screen session in the focused pane so the drawer is never about another pane', () => {
    const { store } = build();
    store.openSession('a');
    store.openSession('b');
    store.openInspector('overview', 'a');
    const snapshot = store.getSnapshot();
    expect(snapshot.activeSlot).toBe(0);
    expect(snapshot.splitSlots[0]).toBe('a');
    expect(snapshot.inspectorOpen).toBe(true);
  });

  it('closes the drawer when the console leaves the workspace view', () => {
    const { store } = build();
    store.openInspector('activity');
    expect(store.getSnapshot().inspectorOpen).toBe(true);
    store.setViewMode('wall');
    expect(store.getSnapshot().inspectorOpen).toBe(false);
    // ...and the tab is remembered for the way back.
    expect(store.getSnapshot().inspectorTab).toBe('activity');
  });
});

describe('hub store pane menu and draft-clear requests', () => {
  it('keeps one pane menu open at a time and closes it on a second click', () => {
    const { store } = build();
    expect(store.getSnapshot().paneMenu).toBeNull();

    store.togglePaneMenu(0, 'a');
    expect(store.getSnapshot().paneMenu).toEqual({ slot: 0, sessionId: 'a' });

    // The other pane's menu takes over instead of stacking.
    store.togglePaneMenu(1, 'b');
    expect(store.getSnapshot().paneMenu).toEqual({ slot: 1, sessionId: 'b' });

    store.togglePaneMenu(1, 'b');
    expect(store.getSnapshot().paneMenu).toBeNull();
  });

  it('closes an open menu once, then leaves the snapshot alone', () => {
    const { store } = build();
    store.togglePaneMenu(0, 'a');
    store.closePaneMenu();
    const closed = store.getSnapshot();
    expect(closed.paneMenu).toBeNull();
    // Nothing is open: closing again must not churn the snapshot every other component renders from.
    store.closePaneMenu();
    expect(store.getSnapshot()).toBe(closed);
  });

  it('drops the menu when the console leaves the workspace view', () => {
    const { store } = build();
    store.togglePaneMenu(0, 'a');
    store.setViewMode('wall');
    expect(store.getSnapshot().paneMenu).toBeNull();
  });

  it('numbers every draft-clear request so a repeat ask is a new event', () => {
    const { store } = build();
    expect(store.getSnapshot().draftClear).toBeNull();

    store.requestDraftClear('a');
    expect(store.getSnapshot().draftClear).toEqual({ sessionId: 'a', seq: 1 });
    store.requestDraftClear('a');
    expect(store.getSnapshot().draftClear).toEqual({ sessionId: 'a', seq: 2 });

    // A different session picks up the same counter, so no panel can mistake one for the other.
    store.requestDraftClear('b');
    expect(store.getSnapshot().draftClear).toEqual({ sessionId: 'b', seq: 3 });
  });
});

it('normalizes a restart result and coalesces its ACK without clearing a newer restart', async () => {
  const result = (id: string) => ({
    restart_id: id, finished_at: '2026-12-13T02:00:00Z', target_count: 2, restored_count: 1,
    skipped_count: 0, failed_count: 1,
    failed_sessions: [{ session_id: 'failed', code: 'resume_failed' }, { session_id: 'malformed' }],
  });
  let restart = result('old');
  let failOlder: (error: Error) => void = () => undefined;
  const ack = vi.fn((id: string) => id === 'old'
    ? new Promise((_, reject) => { failOlder = reject; }) : Promise.resolve());
  const store = createHubStore({ api: {
    listSessions: async () => envelope([], { restart_result: restart }),
    ackRestartResult: ack,
  }, timers: new FakeTimers(), notify: null });
  store.start();
  await flush();
  expect(store.getSnapshot().restartResult?.failed_sessions).toEqual([{ session_id: 'failed', code: 'resume_failed' }]);
  const first = store.ackRestartResult('old');
  expect(store.ackRestartResult('old')).toBe(first);
  await flush();
  expect(ack).toHaveBeenCalledTimes(1);

  restart = result('new');
  await store.refreshSessions();
  failOlder(httpError(409, 'stale'));
  await expect(first).resolves.toBe(true);
  expect(store.getSnapshot().restartResult?.restart_id).toBe('new');
  await expect(store.ackRestartResult('new')).resolves.toBe(true);
  expect(store.getSnapshot().restartResult).toBeNull();
  await store.refreshSessions();
  expect(store.getSnapshot().restartResult).toBeNull();
  store.stop();
});
