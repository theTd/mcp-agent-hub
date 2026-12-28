/**
 * The console's single reactive store: sessions, tabs, the 2-slot split, Fleet preferences, unread
 * counts, the archive page and the batch mutations.
 *
 * Three rules shape this module:
 *
 *   1. **Snapshots are immutable.** `getSnapshot()` keeps returning the same object until something
 *      actually changed, so `useSyncExternalStore`-style consumers never re-render on an identical
 *      poll. Every mutation builds a new top-level object and reuses the untouched arrays.
 *   2. **One request in flight.** The session poll is a self-rescheduling timeout, never `setInterval`:
 *      a slow hub cannot stack requests, and a request that overlaps a local mutation is discarded by
 *      an epoch guard instead of overwriting the newer local truth.
 *   3. **Nothing here touches the DOM to decide state.** `document` is injected only for
 *      `document.hidden`, `storage` only for the four persisted preferences, `timers` only so tests
 *      can drive the cadence. Batch completions surface through the Wave 0 snackbar/banner, never a
 *      toast.
 */
import { banner, snackbar } from './feedback';
import {
  deriveAttentionItems,
  deriveAttentionQueue,
  deriveFleetSections,
  flattenFleetOrder,
  isGroupCollapsed,
} from './fleet-derivations';
import {
  COMPLETED_STATUSES,
  LIVE_STATUSES,
  normalizeArchivePage,
  normalizeSession,
  normalizeSessionsSnapshot,
} from './hub-types';
import type {
  ArchiveRecord,
  AttentionItem,
  DoubaoDispatchDegraded,
  FleetDensity,
  GroupByMode,
  HubSession,
  InspectorTab,
  RestartResult,
  SessionsSnapshotEnvelope,
  SlotView,
  ViewMode,
} from './hub-types';

// ---------------------------------------------------------------------------- injected seams

/** The three REST calls the store owns. The legacy `hubApi` satisfies this structurally. */
export interface HubApi {
  ackRestartResult?(restartId: string): Promise<unknown>;
  listSessions(): Promise<SessionsSnapshotEnvelope | unknown>;
  listArchive?(
    query: { limit: number; offset: number; q: string },
    options?: { signal?: AbortSignal },
  ): Promise<unknown>;
  /**
   * `DELETE /api/sessions/{id}`. `archiveOnly` asks the hub to file the session away instead of
   * killing it, so a session that turned live again answers 409 rather than dying under the user.
   */
  deleteSession?(sessionId: string, options?: { archiveOnly?: boolean }): Promise<unknown>;
}

export interface StoreTimers {
  setTimeout(handler: () => void, ms: number): unknown;
  clearTimeout(handle: unknown): void;
}

export interface StoreDocument {
  readonly hidden: boolean;
  addEventListener?(type: 'visibilitychange', listener: () => void): void;
  removeEventListener?(type: 'visibilitychange', listener: () => void): void;
}

export interface StoreStorage {
  getItem(key: string): string | null;
  setItem(key: string, value: string): void;
}

export type StoreTone = 'run' | 'warning' | 'danger' | 'success';

/** The two feedback tiers a batch completion is allowed to use. */
export interface StoreNotify {
  snackbar?(options: { message: string; tone?: StoreTone; durationMs?: number }): unknown;
  banner?(options: {
    id?: string;
    message: string;
    tone?: StoreTone;
    dismissible?: boolean;
    autoClearMs?: number;
  }): unknown;
}

export interface HubStoreOptions {
  api: HubApi;
  storage?: StoreStorage | null;
  document?: StoreDocument | null;
  timers?: StoreTimers;
  /** Mirrors each applied session snapshot into the legacy console state. */
  onLegacySync?: (snapshot: HubSnapshot) => void;
  notify?: StoreNotify | null;
  now?: () => number;
  /** Foreground poll cadence; the spec's 2,500 ms. */
  pollMs?: number;
  /** Hidden-tab cadence; the spec's 10,000 ms. */
  hiddenPollMs?: number;
  /** Parallel `DELETE /api/sessions/{id}` calls a batch may run; the spec's 3. */
  batchConcurrency?: number;
  /** One archive page. */
  archivePageSize?: number;
}

export type BatchFailure = { sessionId: string; message: string };

/** Everything Fleet, the wall, the pill and the keybinds read. */
export interface HubSnapshot {
  status: 'idle' | 'loading' | 'ready' | 'error';
  error: string | null;
  /**
   * Failed `/api/sessions` polls since the last good one, `0` after every applied envelope. A single
   * 503 is a hiccup on a busy hub (the 2 s poll competes with a multi-GB archive read), not a
   * disconnect: the shell keeps reading "connected" until a second one lands in a row.
   */
  consecutiveErrors: number;
  globalSeq: number;
  restartResult: RestartResult | null;
  /** Live views first, then persisted rows — the one list Fleet and the wall both render. */
  sessions: readonly HubSession[];
  persistedSessions: readonly HubSession[];
  archiveTotal: number;
  recentEvents: readonly unknown[];
  defaultCwd: string;
  hubPort: number | null;
  concurrency: Readonly<Record<string, unknown>> | null;
  /**
   * Doubao's shared service degradation, `null` while healthy. An unchanged poll keeps the previous
   * object, so the banner does not re-render every 2.5 s for the same incident.
   */
  doubaoDispatchDegraded?: DoubaoDispatchDegraded | null;
  /** Epoch milliseconds of the last applied snapshot (the wall's 快照 HH:MM). */
  fetchedAt: number | null;

  openTabs: readonly string[];
  activeSlot: 0 | 1;
  splitEnabled: boolean;
  splitSlots: readonly [string | null, string | null];
  slotViews: readonly [SlotView, SlotView];
  viewMode: ViewMode;

  fleetQuery: string;
  groupBy: GroupByMode;
  density: FleetDensity;
  fleetWidth: number;
  collapsedGroups: Readonly<Record<string, boolean>>;
  selection: readonly string[];
  selectionAnchor: string | null;
  unreadCounts: Readonly<Record<string, number>>;
  /** The session `Alt+A` / the pill last jumped to, so `[` `]` can step from it. */
  attentionFocusId: string | null;

  archiveOpen: boolean;
  archiveQuery: string;
  archiveItems: readonly ArchiveRecord[];
  /** Total for the current archive query. */
  archiveCount: number;
  archiveOffset: number;
  archiveLoading: boolean;
  archiveError: string | null;
  archiveHasMore: boolean;

  batchBusy: boolean;
  batchFailures: readonly BatchFailure[];
  inspectorOpen: boolean;
  /** Which reading the drawer shows; survives closing so it reopens where it was left. */
  inspectorTab?: InspectorTab;
  /**
   * The pane `⋯` menu that is open, by pane and session. It lives here rather than in the pane's own
   * `useState` because a menu action moves tabs, which re-renders the tree the menu is mounted in.
   */
  paneMenu?: { slot: 0 | 1; sessionId: string } | null;
  /** The last 清空终端草稿 request; `seq` makes asking twice for one session two separate asks. */
  draftClear?: { sessionId: string; seq: number } | null;
}

/** How many failed `/api/sessions` polls in a row the shell tolerates before it says "断开". */
export const DISCONNECT_AFTER_FAILURES = 2;

export type HubConnectionState = 'connecting' | 'connected' | 'disconnected';

/**
 * The one connection rule the shell, the settings' MCP block and the legacy banner share.
 *
 * - Before the first envelope (`fetchedAt === null`): "connecting", or "disconnected" as soon as the
 *   very first load failed — there is no earlier reading to keep showing.
 * - Afterwards: one transient failure stays "connected", because the hub answers a 503 while a
 *   multi-GB read is in flight and the next 2 s poll usually succeeds. `DISCONNECT_AFTER_FAILURES`
 *   failures in a row mean it really is gone; any applied envelope resets the count to 0.
 */
export function hubConnectionState(snapshot: HubSnapshot): HubConnectionState {
  if (snapshot.fetchedAt === null) return snapshot.error ? 'disconnected' : 'connecting';
  return snapshot.consecutiveErrors >= DISCONNECT_AFTER_FAILURES ? 'disconnected' : 'connected';
}

/** The actions every component is allowed to call; `createHubStore` returns this plus the store. */
export interface HubStoreActions {
  ackRestartResult(restartId: string): Promise<boolean>;
  refreshSessions(): Promise<void>;
  upsertSession(session: unknown): void;
  removeSession(sessionId: string): void;
  terminateSession(sessionId: string): Promise<boolean>;
  openSession(sessionId: string): void;
  closeTab(sessionId: string): void;
  setActiveSlot(slot: 0 | 1): void;
  setSlotView(slot: 0 | 1, view: SlotView, options?: { moveTerminal?: boolean }): void;
  toggleSplit(): void;
  openInOtherSlot(sessionId: string, view?: SlotView): void;
  /**
   * Drag / menu placement, in one atomic layout commit: enable the split when a session is dropped
   * into slot 1 from single mode, swap the two panes when the dragged tab is already on screen, or
   * replace the target pane while the displaced tab stays open.
   */
  moveTabToSlot(sessionId: string, targetSlot: 0 | 1): void;
  setViewMode(mode: ViewMode): void;
  setFleetQuery(query: string): void;
  setGroupBy(mode: GroupByMode): void;
  setDensity(density: FleetDensity): void;
  toggleGroupCollapsed(key: string): void;
  setFleetWidth(width: number): void;
  toggleSelection(sessionId: string, options?: { range?: boolean }): void;
  selectRange(sessionId: string): void;
  clearSelection(): void;
  setArchiveOpen(open: boolean): void;
  searchArchive(query: string): Promise<void>;
  loadMoreArchive(): Promise<void>;
  jumpAttention(index?: number | 'next' | 'prev'): string | null;
  /** The Completed group header: every eligible completed session. */
  batchArchiveCompleted(): Promise<void>;
  /** The batch bar: exactly these ids (the current selection by default), never a wider sweep. */
  batchArchiveSelected(sessionIds?: readonly string[]): Promise<void>;
  batchTerminateSelected(sessionIds?: readonly string[]): Promise<void>;
  archiveSession(sessionId: string): Promise<boolean>;
  toggleInspector(): void;
  /** Open the drawer, optionally on a tab and on a session that is not focused yet. */
  openInspector(tab?: InspectorTab, sessionId?: string): void;
  closeInspector(): void;
  setInspectorTab(tab: InspectorTab): void;
  /** Open the pane `⋯` menu, or close it when it is already open on the same pane and session. */
  togglePaneMenu(slot: 0 | 1, sessionId: string): void;
  closePaneMenu(): void;
  /** Ask a pane's composer to clear the Codex TUI draft; the request is an event, not component state. */
  requestDraftClear(sessionId: string): void;
}

export interface HubStore extends HubStoreActions {
  getSnapshot(): HubSnapshot;
  subscribe(listener: (snapshot: HubSnapshot) => void): () => void;
  start(): void;
  stop(): void;
}

// ------------------------------------------------------------------------------- constants

const FLEET_MIN = 280;
const FLEET_MAX = 420;
const FLEET_DEFAULT = 320;
const FLEET_STEP = 16;
const POLL_MS = 2_500;
const HIDDEN_POLL_MS = 10_000;
const BATCH_CONCURRENCY = 3;
/** The batch never runs more than this many DELETEs at once, even if a host asks for more. */
const BATCH_MAX_CONCURRENCY = 3;
const ARCHIVE_PAGE = 50;
const ARCHIVE_MAX_LIMIT = 200;
const STORE_KEY = 'subAgentHub.fleet.v1';
const LEGACY_PREFS_KEY = 'subAgentHub.console.prefs.v1';

const GROUP_MODES: readonly GroupByMode[] = ['project', 'parent', 'engine', 'status', 'none'];

// ------------------------------------------------------------------------------ utilities

function clampWidth(value: unknown): number {
  const width = typeof value === 'number' && Number.isFinite(value) ? Math.round(value) : FLEET_DEFAULT;
  return Math.min(FLEET_MAX, Math.max(FLEET_MIN, width));
}

function errorText(error: unknown): string {
  if (error instanceof Error && error.message.trim()) return error.message.trim();
  const value = String(error ?? '').trim();
  return value || '操作失败';
}

/**
 * An archive refusal is the one failure the console can explain: the hub answers 409 when the row
 * went live between the click and the request, and that has to read as "still running", not "error".
 */
function archiveFailure(error: unknown): string {
  const status = (error as { status?: number } | null)?.status;
  const detail = errorText(error);
  if (status !== 409) return detail;
  return `会话仍在运行，未归档（${detail}）`;
}

function parseJson(raw: string | null): Record<string, unknown> | null {
  if (!raw) return null;
  try {
    const parsed: unknown = JSON.parse(raw);
    return parsed && typeof parsed === 'object' && !Array.isArray(parsed)
      ? (parsed as Record<string, unknown>)
      : null;
  } catch {
    return null;
  }
}

function uniqueIds(ids: readonly string[]): string[] {
  const seen = new Set<string>();
  const out: string[] = [];
  for (const id of ids) {
    if (!id || seen.has(id)) continue;
    seen.add(id);
    out.push(id);
  }
  return out;
}

/** Remove one key from an unread map without mutating the snapshot's copy. */
function withoutKey(map: Readonly<Record<string, number>>, key: string): Record<string, number> {
  if (!(key in map)) return map as Record<string, number>;
  const next: Record<string, number> = { ...map };
  delete next[key];
  return next;
}

const defaultTimers: StoreTimers = {
  setTimeout: (handler, ms) => globalThis.setTimeout(handler, ms),
  clearTimeout: (handle) => globalThis.clearTimeout(handle as ReturnType<typeof globalThis.setTimeout>),
};

const defaultNotify: StoreNotify = {
  snackbar: (options) => snackbar(options),
  banner: (options) => banner(options),
};

/**
 * Freeze one published value all the way down — arrays, records and every nested row inside them.
 *
 * A consumer that sorts, splices or patches something it read from the store would otherwise mutate
 * store state outside a store command, so every published structure is frozen at publication
 * instead of trusted. That includes the nested blocks the console reads but does not own:
 * `snapshot.concurrency.config` and `session.pending_interaction.options` are as immutable as the
 * top-level snapshot.
 *
 * Primitives (and `null`) are returned untouched, and a value that is already frozen is not walked
 * again: a publish reuses the arrays and rows that did not change, so each walk costs only the data
 * this publish actually replaced.
 */
export function deepFreeze<T>(value: T): T {
  if (value === null || typeof value !== 'object') return value;
  if (Object.isFrozen(value)) return value;
  Object.freeze(value);
  if (Array.isArray(value)) {
    for (const entry of value) deepFreeze(entry);
    return value;
  }
  for (const entry of Object.values(value as Record<string, unknown>)) deepFreeze(entry);
  return value;
}

/**
 * Freeze one published snapshot, nested collections included: the two session lists, the archive
 * page, the batch failures, `concurrency`, tabs, slots, selection, unread counts and the collapsed
 * group map. `deepFreeze` covers every field of the snapshot in one walk.
 */
function freezePublished(next: HubSnapshot): HubSnapshot {
  return deepFreeze(next);
}

interface SlotLayout {
  splitEnabled: boolean;
  activeSlot: 0 | 1;
  splitSlots: [string | null, string | null];
  slotViews: [SlotView, SlotView];
}

/**
 * The invariants, in one place: single mode means an empty second slot and slot 0 focused; a split
 * with no sessions collapses; the focused slot always holds something when anything is open; and a
 * session may own the terminal view in at most one slot.
 */
function normalizeLayout(layout: SlotLayout): SlotLayout {
  let { splitEnabled, activeSlot, splitSlots, slotViews } = layout;
  if (!splitEnabled) {
    return {
      splitEnabled: false,
      activeSlot: 0,
      splitSlots: [splitSlots[0], null],
      slotViews: [slotViews[0], 'transcript'],
    };
  }
  if (!splitSlots[0] && splitSlots[1]) {
    splitSlots = [splitSlots[1], null];
    slotViews = [slotViews[1], 'transcript'];
    activeSlot = 0;
  }
  if (!splitSlots[0] && !splitSlots[1]) {
    return {
      splitEnabled: false,
      activeSlot: 0,
      splitSlots: [null, null],
      slotViews: ['transcript', 'transcript'],
    };
  }
  if (!splitSlots[activeSlot]) activeSlot = splitSlots[0] ? 0 : 1;
  if (
    splitSlots[0] !== null
    && splitSlots[0] === splitSlots[1]
    && slotViews[0] === 'terminal'
    && slotViews[1] === 'terminal'
  ) {
    slotViews = activeSlot === 1 ? ['transcript', 'terminal'] : ['terminal', 'transcript'];
  }
  return { splitEnabled, activeSlot, splitSlots, slotViews };
}

/** The previous degradation object when the new poll reports the very same thing, else the new one. */
function sameDegraded(
  previous: DoubaoDispatchDegraded | null,
  next: DoubaoDispatchDegraded | null,
): DoubaoDispatchDegraded | null {
  if (!previous || !next) return next;
  return JSON.stringify(previous) === JSON.stringify(next) ? previous : next;
}

function oppositeView(view: SlotView): SlotView {
  return view === 'terminal' ? 'transcript' : 'terminal';
}

function isQueuedSession(session: HubSession): boolean {
  return session.status === 'queued' || Boolean(session.queue);
}

/**
 * Archivable on status alone: over, no process, and past every launch/recovery phase.
 *
 * This says nothing about *where* the row came from — see `archivableNow` inside the store, which
 * also requires the id to still be on the hub's live list.
 */
export function isArchivable(session: HubSession): boolean {
  if (session.process_alive || session.launch_pending) return false;
  if (isQueuedSession(session)) return false;
  if (!COMPLETED_STATUSES.includes(session.status)) return false;
  return !LIVE_STATUSES.includes(session.status);
}

/** Terminable: something is still running, queued, or about to start. */
export function isTerminable(session: HubSession): boolean {
  if (session.process_alive) return true;
  if (isQueuedSession(session)) return true;
  return LIVE_STATUSES.includes(session.status);
}

// ---------------------------------------------------------------------------------- store

export function createHubStore(options: HubStoreOptions): HubStore {
  const api = options.api;
  const timers = options.timers ?? defaultTimers;
  const doc = options.document ?? null;
  const storage = options.storage ?? null;
  const notify = options.notify === null ? {} : (options.notify ?? defaultNotify);
  const clock = options.now ?? (() => Date.now());
  const pollMs = options.pollMs ?? POLL_MS;
  const hiddenPollMs = options.hiddenPollMs ?? HIDDEN_POLL_MS;
  // One to three workers, whatever the host asks for: a fourth parallel DELETE only adds load.
  const batchLimit = Math.min(
    BATCH_MAX_CONCURRENCY,
    Math.max(1, Math.floor(options.batchConcurrency ?? BATCH_CONCURRENCY)),
  );
  const pageSize = Math.max(1, Math.floor(options.archivePageSize ?? ARCHIVE_PAGE));

  // ---------------------------------------------------------------- persisted preferences
  const prefs = readPreferences();

  function readPreferences(): {
    fleetWidth: number;
    groupBy: GroupByMode;
    density: FleetDensity;
    collapsedGroups: Record<string, boolean>;
    migrated: boolean;
  } {
    let own: Record<string, unknown> | null = null;
    if (storage) {
      try {
        own = parseJson(storage.getItem(STORE_KEY));
      } catch {
        own = null;
      }
    }
    let fleetWidth = clampWidth(own?.fleetWidth);
    let migrated = false;
    if (own === null || typeof own.fleetWidth !== 'number') {
      // The Wave 0 sidebar width becomes the Fleet width once; afterwards our own record wins.
      if (storage) {
        try {
          const legacy = parseJson(storage.getItem(LEGACY_PREFS_KEY));
          const legacyWidth = legacy?.fleetWidth ?? legacy?.sidebarWidth;
          if (typeof legacyWidth === 'number' && Number.isFinite(legacyWidth)) {
            fleetWidth = clampWidth(legacyWidth);
            migrated = true;
          }
        } catch {
          /* storage unavailable: the default stands */
        }
      }
    }
    const groupBy = GROUP_MODES.includes(own?.groupBy as GroupByMode)
      ? (own?.groupBy as GroupByMode)
      : 'project';
    const density: FleetDensity = own?.density === 'comfortable' ? 'comfortable' : 'compact';
    const collapsed: Record<string, boolean> = {};
    const rawCollapsed = own?.collapsedGroups;
    if (rawCollapsed && typeof rawCollapsed === 'object' && !Array.isArray(rawCollapsed)) {
      for (const [key, value] of Object.entries(rawCollapsed as Record<string, unknown>)) {
        if (typeof value === 'boolean') collapsed[key] = value;
      }
    }
    return { fleetWidth, groupBy, density, collapsedGroups: collapsed, migrated };
  }

  function persistPreferences(overrides?: {
    fleetWidth?: number;
    groupBy?: GroupByMode;
    density?: FleetDensity;
    collapsedGroups?: Record<string, boolean>;
  }): void {
    if (!storage) return;
    const payload = {
      fleetWidth: overrides?.fleetWidth ?? snapshot.fleetWidth,
      groupBy: overrides?.groupBy ?? snapshot.groupBy,
      density: overrides?.density ?? snapshot.density,
      collapsedGroups: overrides?.collapsedGroups ?? snapshot.collapsedGroups,
    };
    try {
      storage.setItem(STORE_KEY, JSON.stringify(payload));
    } catch {
      /* a full or blocked storage must not take the console down */
    }
  }

  // ------------------------------------------------------------------------------ snapshot
  let snapshot: HubSnapshot = freezePublished({
    status: 'idle',
    error: null,
    consecutiveErrors: 0,
    globalSeq: 0,
    restartResult: null,
    sessions: [],
    persistedSessions: [],
    archiveTotal: 0,
    recentEvents: [],
    defaultCwd: '',
    hubPort: null,
    concurrency: null,
    doubaoDispatchDegraded: null,
    fetchedAt: null,

    openTabs: [],
    activeSlot: 0,
    splitEnabled: false,
    splitSlots: [null, null],
    slotViews: ['transcript', 'transcript'],
    // Always boot in the workspace, single pane: the wall and a split are choices, not a memory.
    viewMode: 'workspace',

    fleetQuery: '',
    groupBy: prefs.groupBy,
    density: prefs.density,
    fleetWidth: prefs.fleetWidth,
    collapsedGroups: prefs.collapsedGroups,
    selection: [],
    selectionAnchor: null,
    unreadCounts: {},
    attentionFocusId: null,

    archiveOpen: false,
    archiveQuery: '',
    archiveItems: [],
    archiveCount: 0,
    archiveOffset: 0,
    archiveLoading: false,
    archiveError: null,
    archiveHasMore: false,

    batchBusy: false,
    batchFailures: [],
    inspectorOpen: false,
    inspectorTab: 'overview',
    paneMenu: null,
    draftClear: null,
  });

  // The Wave 0 sidebar width is written into our own record once, right after the boot snapshot
  // exists; from then on the legacy key is never read again.
  if (prefs.migrated) persistPreferences();

  const listeners = new Set<(next: HubSnapshot) => void>();

  /**
   * The ids `/api/sessions` returned in its live `sessions` array, as opposed to the already
   * archived SQLite rows it also sends under `persisted_sessions`.
   *
   * `snapshot.sessions` publishes both lists as one render list, but the two are not the same kind
   * of row: `DELETE /api/sessions/{id}?archive_only=true` only ever touches an in-memory session, so
   * asking it to archive a row that only exists in `persisted_sessions` is a 404 by construction.
   * Archive eligibility therefore asks this set, never the merged list.
   */
  let liveSessionIds = new Set<string>();

  /** Archivable *here*: over, no process, and still a live row the hub can still close. */
  function archivableNow(session: HubSession): boolean {
    return liveSessionIds.has(session.session_id) && isArchivable(session);
  }

  function commit(patch: Partial<HubSnapshot>): void {
    let changed = false;
    for (const key of Object.keys(patch) as Array<keyof HubSnapshot>) {
      if (!Object.is(patch[key], snapshot[key])) {
        changed = true;
        break;
      }
    }
    if (!changed) return;
    snapshot = freezePublished({ ...snapshot, ...patch }) as HubSnapshot;
    for (const listener of [...listeners]) {
      try {
        listener(snapshot);
      } catch {
        /* one broken subscriber must not stop the others */
      }
    }
  }

  function syncLegacy(): void {
    options.onLegacySync?.(snapshot);
  }

  // ------------------------------------------------------------------------- session poll
  let running = false;
  let runId = 0;
  let generation = 0;
  /** Non-null exactly while one `listSessions()` call is on the wire. */
  let inFlightToken: object | null = null;
  let inFlightPromise: Promise<void> | null = null;
  let timer: unknown = null;
  let pendingRefresh = false;
  let hidden = doc?.hidden === true;
  let visibilityBound = false;

  const lastStepCount = new Map<string, number>();
  const incarnations = new Map<string, string>();

  function focusedSessionId(): string | null {
    if (snapshot.viewMode !== 'workspace') return null;
    return snapshot.splitSlots[snapshot.activeSlot];
  }

  function onVisibilityChange(): void {
    hidden = doc?.hidden === true;
    if (!running) return;
    if (timer !== null) {
      timers.clearTimeout(timer);
      timer = null;
    }
    // Coming back to the tab is a reason to look right away, not to wait out the slow cadence.
    if (!hidden) pendingRefresh = true;
    scheduleNext();
  }

  function bindVisibility(): void {
    if (visibilityBound || !doc?.addEventListener) return;
    doc.addEventListener('visibilitychange', onVisibilityChange);
    visibilityBound = true;
  }

  function unbindVisibility(): void {
    if (!visibilityBound || !doc?.removeEventListener) return;
    doc.removeEventListener('visibilitychange', onVisibilityChange);
    visibilityBound = false;
  }

  function scheduleNext(): void {
    if (!running) return;
    if (timer !== null) {
      timers.clearTimeout(timer);
      timer = null;
    }
    const soon = pendingRefresh;
    pendingRefresh = false;
    const delay = soon ? 0 : hidden ? hiddenPollMs : pollMs;
    timer = timers.setTimeout(() => {
      timer = null;
      void refreshSessions();
    }, delay);
  }

  function refreshSessions(): Promise<void> {
    if (!running) return Promise.resolve();
    if (inFlightToken) {
      // Coalesce: the next eligible start is the once-only request already scheduled, not a second one.
      pendingRefresh = true;
      return inFlightPromise ?? Promise.resolve();
    }
    const run = runId;
    const epoch = generation;
    const token = {};
    inFlightToken = token;
    const flight = (async () => {
      try {
        const raw = await api.listSessions();
        if (!running || run !== runId) return;
        if (epoch !== generation) {
          // A local mutation happened while this answer was on the wire: it is older news.
          pendingRefresh = true;
          return;
        }
        applyEnvelope(raw);
      } catch (error) {
        if (!running || run !== runId) return;
        // `error` stays set for every failure (the wall's 快照 line and the archive read it), while
        // `consecutiveErrors` is what the shell's connection dot debounces on.
        commit({
          status: snapshot.status === 'ready' ? 'ready' : 'error',
          error: errorText(error),
          consecutiveErrors: snapshot.consecutiveErrors + 1,
        });
      } finally {
        if (inFlightToken === token) {
          inFlightToken = null;
          inFlightPromise = null;
        }
        if (running) {
          // A flight that outlived its own run (stop → start) leaves the newer run owing a refresh.
          if (run !== runId) pendingRefresh = true;
          scheduleNext();
        }
      }
    })();
    inFlightPromise = flight;
    return flight;
  }

  const ackedRestarts = new Set<string>();
  const restartAcks = new Map<string, Promise<boolean>>();

  function ackRestartResult(restartId: string): Promise<boolean> {
    if (ackedRestarts.has(restartId)) return Promise.resolve(true);
    const pending = restartAcks.get(restartId);
    if (pending) return pending;
    if (!api.ackRestartResult) return Promise.resolve(false);

    const ack = Promise.resolve().then(() => api.ackRestartResult!(restartId))
      .catch((error: unknown) => {
        if ((error as { status?: number } | null)?.status !== 409) throw error;
      })
      .then(() => {
        ackedRestarts.add(restartId);
        if (snapshot.restartResult?.restart_id === restartId) commit({ restartResult: null });
        return true;
      }, () => false)
      .finally(() => restartAcks.delete(restartId));
    restartAcks.set(restartId, ack);
    return ack;
  }

  function applyEnvelope(raw: unknown): void {
    const envelope = normalizeSessionsSnapshot(raw);
    // Only these ids are live rows the hub can still close; `persisted_sessions` is the archive.
    liveSessionIds = new Set(envelope.sessions.map((session) => session.session_id));
    const sessions = [...envelope.sessions, ...envelope.persisted_sessions];
    const previousArchiveTotal = snapshot.archiveTotal;
    const before = snapshot;
    const unreadCounts = accumulateUnread(sessions);
    commit({
      status: 'ready',
      error: null,
      consecutiveErrors: 0,
      globalSeq: envelope.global_seq,
      sessions,
      persistedSessions: envelope.persisted_sessions,
      archiveTotal: envelope.archive_total,
      recentEvents: envelope.recent_events,
      defaultCwd: envelope.default_cwd,
      hubPort: envelope.hub_port,
      concurrency: envelope.concurrency,
      doubaoDispatchDegraded: sameDegraded(snapshot.doubaoDispatchDegraded ?? null, envelope.doubao_dispatch_degraded),
      restartResult: envelope.restart_result && !ackedRestarts.has(envelope.restart_result.restart_id)
        ? envelope.restart_result : null,
      fetchedAt: clock(),
      unreadCounts,
    });
    if (snapshot !== before) syncLegacy();
    if (
      snapshot.archiveOpen
      && !snapshot.archiveQuery.trim()
      && envelope.archive_total !== previousArchiveTotal
    ) {
      // Keep the rows already loaded: one page at the current depth, not a jump back to page 1's 50.
      const limit = Math.min(ARCHIVE_MAX_LIMIT, Math.max(pageSize, snapshot.archiveItems.length));
      void fetchArchive({ q: '', offset: 0, limit, replace: true });
    }
  }

  /**
   * Unread is a step-count delta against the previous observation. The first sighting of a session
   * (and a new incarnation, or a counter that went backwards) rebaselines instead of inventing unread.
   */
  function accumulateUnread(sessions: readonly HubSession[]): Record<string, number> {
    const focused = focusedSessionId();
    const next: Record<string, number> = {};
    const live = new Set<string>();
    for (const session of sessions) {
      const sessionId = session.session_id;
      live.add(sessionId);
      const incarnation = String(session.created_at ?? '');
      const previousSteps = lastStepCount.get(sessionId);
      const sameIncarnation = incarnations.get(sessionId) === incarnation;
      const steps = session.step_count;
      let unread = snapshot.unreadCounts[sessionId] ?? 0;
      if (previousSteps === undefined || !sameIncarnation || steps < previousSteps) {
        unread = 0;
      } else if (steps > previousSteps && sessionId !== focused) {
        unread += steps - previousSteps;
      }
      lastStepCount.set(sessionId, steps);
      incarnations.set(sessionId, incarnation);
      if (unread > 0) next[sessionId] = unread;
    }
    for (const sessionId of [...lastStepCount.keys()]) {
      if (live.has(sessionId)) continue;
      lastStepCount.delete(sessionId);
      incarnations.delete(sessionId);
    }
    return next;
  }

  /** Drop one id from the unread bookkeeping as well as the published map. */
  function forgetUnread(sessionId: string, unreadCounts: Record<string, number>): Record<string, number> {
    lastStepCount.delete(sessionId);
    incarnations.delete(sessionId);
    return withoutKey(unreadCounts, sessionId);
  }

  // ---------------------------------------------------------------------------- sessions

  function applyRemoval(sessionId: string): void {
    const sessions = snapshot.sessions.filter((session) => session.session_id !== sessionId);
    if (sessions.length === snapshot.sessions.length) return;
    liveSessionIds.delete(sessionId);
    const slots: [string | null, string | null] = [
      snapshot.splitSlots[0] === sessionId ? null : snapshot.splitSlots[0],
      snapshot.splitSlots[1] === sessionId ? null : snapshot.splitSlots[1],
    ];
    const layout = normalizeLayout({
      splitEnabled: snapshot.splitEnabled,
      activeSlot: snapshot.activeSlot,
      splitSlots: slots,
      slotViews: [snapshot.slotViews[0], snapshot.slotViews[1]],
    });
    commit({
      sessions,
      ...layout,
      openTabs: snapshot.openTabs.filter((id) => id !== sessionId),
      selection: snapshot.selection.filter((id) => id !== sessionId),
      unreadCounts: forgetUnread(sessionId, snapshot.unreadCounts),
      attentionFocusId: snapshot.attentionFocusId === sessionId ? null : snapshot.attentionFocusId,
    });
    syncLegacy();
  }

  function removeSession(sessionId: string): void {
    generation += 1;
    applyRemoval(sessionId);
  }

  function upsertSession(raw: unknown): void {
    const session = normalizeSession(raw);
    if (!session) return;
    generation += 1;
    // A locally upserted row is a live row: the caller just read it from the hub's own live list.
    liveSessionIds.add(session.session_id);
    const sessions = [...snapshot.sessions];
    const index = sessions.findIndex((entry) => entry.session_id === session.session_id);
    if (index >= 0) sessions[index] = session;
    else sessions.push(session);
    commit({ sessions, unreadCounts: accumulateUnread(sessions) });
    syncLegacy();
  }

  // ------------------------------------------------------------------------ tabs & split

  function withTab(sessionId: string): readonly string[] {
    return snapshot.openTabs.includes(sessionId)
      ? snapshot.openTabs
      : [...snapshot.openTabs, sessionId];
  }

  function openSession(sessionId: string): void {
    if (!sessionId) return;
    const tabs = withTab(sessionId);
    const visible = snapshot.splitSlots[0] === sessionId ? 0 : snapshot.splitSlots[1] === sessionId ? 1 : null;
    if (visible !== null) {
      commit({
        viewMode: 'workspace',
        openTabs: tabs,
        activeSlot: visible,
        unreadCounts: withoutKey(snapshot.unreadCounts, sessionId),
      });
      return;
    }
    const target: 0 | 1 = snapshot.splitEnabled ? snapshot.activeSlot : 0;
    const slots: [string | null, string | null] = [snapshot.splitSlots[0], snapshot.splitSlots[1]];
    slots[target] = sessionId;
    commit({
      viewMode: 'workspace',
      openTabs: tabs,
      splitSlots: slots,
      activeSlot: target,
      unreadCounts: withoutKey(snapshot.unreadCounts, sessionId),
    });
  }

  function closeTab(sessionId: string): void {
    const index = snapshot.openTabs.indexOf(sessionId);
    if (index < 0) return;
    const tabs = snapshot.openTabs.filter((id) => id !== sessionId);
    const adjacent = tabs.length ? (tabs[Math.min(index, tabs.length - 1)] ?? null) : null;
    const replaced: [string | null, string | null] = [
      snapshot.splitSlots[0] === sessionId ? adjacent : snapshot.splitSlots[0],
      snapshot.splitSlots[1] === sessionId ? adjacent : snapshot.splitSlots[1],
    ];
    const layout = normalizeLayout({
      splitEnabled: snapshot.splitEnabled,
      activeSlot: snapshot.activeSlot,
      splitSlots: replaced,
      slotViews: [snapshot.slotViews[0], snapshot.slotViews[1]],
    });
    // Closing the focused tab hands its pane to the neighbour: that neighbour is now being read, so
    // its badge clears in the same commit instead of lingering until the next click.
    const wasFocused = snapshot.viewMode === 'workspace'
      && snapshot.splitSlots[snapshot.activeSlot] === sessionId;
    const nowFocused = layout.splitSlots[layout.activeSlot];
    commit({
      openTabs: tabs,
      ...layout,
      selection: snapshot.selection.filter((id) => id !== sessionId),
      unreadCounts: wasFocused && nowFocused
        ? withoutKey(snapshot.unreadCounts, nowFocused)
        : snapshot.unreadCounts,
    });
  }

  function setActiveSlot(slot: 0 | 1): void {
    if (slot === 1 && !snapshot.splitEnabled) return;
    const sessionId = snapshot.splitSlots[slot];
    if (!sessionId) return;
    commit({
      activeSlot: slot,
      unreadCounts: withoutKey(snapshot.unreadCounts, sessionId),
    });
  }

  function setSlotView(slot: 0 | 1, view: SlotView, options?: { moveTerminal?: boolean }): void {
    const sessionId = snapshot.splitSlots[slot];
    if (!sessionId) return;
    const other: 0 | 1 = slot === 0 ? 1 : 0;
    const views: [SlotView, SlotView] = [snapshot.slotViews[0], snapshot.slotViews[1]];
    const sameSession = snapshot.splitSlots[other] === sessionId;
    const moveTerminal = options?.moveTerminal && view === 'terminal';
    if (sameSession && views[other] === view && !moveTerminal) {
      // That exact (session, view) pair is already on screen: focus it, do not duplicate it.
      commit({ activeSlot: other, unreadCounts: withoutKey(snapshot.unreadCounts, sessionId) });
      return;
    }
    views[slot] = view;
    if (view === 'terminal' && sameSession && views[other] === 'terminal') {
      // Only one terminal per session: the pane that already had it gives it up.
      views[other] = 'transcript';
    }
    commit({ slotViews: views, activeSlot: moveTerminal ? slot : snapshot.activeSlot,
      unreadCounts: withoutKey(snapshot.unreadCounts, sessionId) });
  }

  function toggleSplit(): void {
    if (snapshot.splitEnabled) {
      const sessionId = snapshot.splitSlots[snapshot.activeSlot]
        ?? snapshot.splitSlots[0]
        ?? snapshot.openTabs[0]
        ?? null;
      const view = snapshot.splitSlots[snapshot.activeSlot]
        ? snapshot.slotViews[snapshot.activeSlot]
        : snapshot.slotViews[0];
      commit({
        splitEnabled: false,
        activeSlot: 0,
        splitSlots: [sessionId, null],
        slotViews: [view, 'transcript'],
      });
      return;
    }
    const primary = snapshot.splitSlots[0] ?? snapshot.openTabs[0] ?? null;
    if (!primary) {
      commit({ splitEnabled: true, splitSlots: [null, null] });
      return;
    }
    const secondary = snapshot.openTabs.find((id) => id !== primary) ?? primary;
    const secondaryView: SlotView = secondary === primary ? oppositeView(snapshot.slotViews[0]) : 'transcript';
    commit(normalizeLayout({
      splitEnabled: true,
      activeSlot: snapshot.activeSlot,
      splitSlots: [primary, secondary],
      slotViews: [snapshot.slotViews[0], secondaryView],
    }));
  }

  function openInOtherSlot(sessionId: string, view?: SlotView): void {
    if (!sessionId) return;
    const tabs = withTab(sessionId);
    const focusedSlot = snapshot.activeSlot;
    const focusedId = snapshot.splitSlots[focusedSlot];
    const target: 0 | 1 = snapshot.splitEnabled ? (focusedSlot === 0 ? 1 : 0) : 1;
    const chosen: SlotView = view
      ?? (focusedId === sessionId ? oppositeView(snapshot.slotViews[focusedSlot]) : 'transcript');
    if (focusedId === sessionId && snapshot.slotViews[focusedSlot] === chosen) {
      commit({ openTabs: tabs, activeSlot: focusedSlot });
      return;
    }
    const slots: [string | null, string | null] = [snapshot.splitSlots[0], snapshot.splitSlots[1]];
    slots[target] = sessionId;
    const views: [SlotView, SlotView] = [snapshot.slotViews[0], snapshot.slotViews[1]];
    views[target] = chosen;
    commit({
      openTabs: tabs,
      ...normalizeLayout({
        splitEnabled: true,
        activeSlot: focusedSlot,
        splitSlots: slots,
        slotViews: views,
      }),
    });
  }

  function setViewMode(mode: ViewMode): void {
    commit({
      viewMode: mode,
      inspectorOpen: mode === 'workspace' && snapshot.inspectorOpen,
      // A menu whose pane is off screen is not a menu anyone can see; reopening is one click.
      paneMenu: mode === 'workspace' ? (snapshot.paneMenu ?? null) : null,
    });
  }

  /**
   * Place `sessionId` in `targetSlot` in one commit. Three cases, and the difference between them is
   * the whole point of the gesture:
   *
   *   1. Single pane → slot 1 opens the split. The dropped session keeps slot 0's view untouched and
   *      gets the complementary one, because a session may hold the terminal in at most one pane.
   *   2. The tab is already visible in the other pane → the two panes swap places, each keeping the
   *      view it was showing. Nothing is unloaded, nothing is duplicated.
   *   3. The tab is off screen → it replaces the target pane; the displaced tab stays open as a tab.
   */
  function moveTabToSlot(sessionId: string, targetSlot: 0 | 1): void {
    if (!sessionId) return;
    const tabs = withTab(sessionId);
    const unreadCounts = withoutKey(snapshot.unreadCounts, sessionId);

    if (targetSlot === 1 && !snapshot.splitEnabled) {
      const baseView = snapshot.slotViews[0];
      const complementary: SlotView = snapshot.splitSlots[0] === sessionId
        ? oppositeView(baseView)
        : 'transcript';
      commit({
        openTabs: tabs,
        ...normalizeLayout({
          splitEnabled: true,
          activeSlot: 1,
          splitSlots: [snapshot.splitSlots[0], sessionId],
          slotViews: [baseView, complementary],
        }),
        unreadCounts,
      });
      return;
    }

    const existing: 0 | 1 | null = snapshot.splitSlots[targetSlot] === sessionId
      ? targetSlot
      : snapshot.splitSlots[0] === sessionId
        ? 0
        : snapshot.splitSlots[1] === sessionId
          ? 1
          : null;

    if (existing === targetSlot) {
      // Dropping a pane onto itself is a focus, not a move.
      commit({ openTabs: tabs, activeSlot: targetSlot, unreadCounts });
      return;
    }

    const slots: [string | null, string | null] = [snapshot.splitSlots[0], snapshot.splitSlots[1]];
    const views: [SlotView, SlotView] = [snapshot.slotViews[0], snapshot.slotViews[1]];
    if (existing !== null) {
      // On screen in the other pane: swap the panes and their views, so neither loses its reading.
      slots[0] = snapshot.splitSlots[1];
      slots[1] = snapshot.splitSlots[0];
      views[0] = snapshot.slotViews[1];
      views[1] = snapshot.slotViews[0];
    } else {
      slots[targetSlot] = sessionId;
    }
    const layout = normalizeLayout({
      splitEnabled: true,
      activeSlot: targetSlot,
      splitSlots: slots,
      slotViews: views,
    });
    commit({ openTabs: tabs, ...layout, unreadCounts });
  }

  // ------------------------------------------------------------------------------ fleet

  function visibleOrder(): string[] {
    return flattenFleetOrder(deriveFleetSections(snapshot.sessions, {
      query: snapshot.fleetQuery,
      groupBy: snapshot.groupBy,
      collapsedGroups: snapshot.collapsedGroups,
    }));
  }

  function setFleetQuery(query: string): void {
    commit({ fleetQuery: query });
  }

  function setGroupBy(mode: GroupByMode): void {
    if (!GROUP_MODES.includes(mode)) return;
    commit({ groupBy: mode });
    persistPreferences({ groupBy: mode });
  }

  function setDensity(density: FleetDensity): void {
    const next: FleetDensity = density === 'comfortable' ? 'comfortable' : 'compact';
    commit({ density: next });
    persistPreferences({ density: next });
  }

  function toggleGroupCollapsed(key: string): void {
    if (!key) return;
    // One shared default (currently Queued and Completed) so the first click always opens a group
    // that rendered collapsed.
    const collapsedGroups = { ...snapshot.collapsedGroups, [key]: !isGroupCollapsed(snapshot.collapsedGroups, key) };
    commit({ collapsedGroups });
    persistPreferences({ collapsedGroups });
  }

  function setFleetWidth(width: number): void {
    const next = clampWidth(width);
    if (next === snapshot.fleetWidth) return;
    commit({ fleetWidth: next });
    persistPreferences({ fleetWidth: next });
  }

  function selectRange(sessionId: string): void {
    if (!sessionId) return;
    const order = visibleOrder();
    const anchor = snapshot.selectionAnchor ?? sessionId;
    const from = order.indexOf(anchor);
    const to = order.indexOf(sessionId);
    if (from < 0 || to < 0) {
      commit({
        selection: uniqueIds([...snapshot.selection, sessionId]),
        selectionAnchor: sessionId,
      });
      return;
    }
    const start = Math.min(from, to);
    const end = Math.max(from, to);
    commit({ selection: order.slice(start, end + 1), selectionAnchor: anchor });
  }

  function toggleSelection(sessionId: string, selectionOptions?: { range?: boolean }): void {
    if (!sessionId) return;
    if (selectionOptions?.range) {
      selectRange(sessionId);
      return;
    }
    const selected = snapshot.selection.includes(sessionId);
    commit({
      selection: selected
        ? snapshot.selection.filter((id) => id !== sessionId)
        : uniqueIds([...snapshot.selection, sessionId]),
      selectionAnchor: sessionId,
    });
  }

  function clearSelection(): void {
    if (!snapshot.selection.length && snapshot.selectionAnchor === null) return;
    commit({ selection: [], selectionAnchor: null });
  }

  // ---------------------------------------------------------------------------- attention

  function pickAttention(index?: number | 'next' | 'prev'): AttentionItem | null {
    const items = deriveAttentionItems(snapshot.sessions);
    if (!items.length) return null;
    if (index === 'next' || index === 'prev') {
      const queue = deriveAttentionQueue(items);
      if (!queue.length) return null;
      const anchor = snapshot.attentionFocusId;
      let position = anchor ? queue.findIndex((item) => item.sessionId === anchor) : -1;
      if (position < 0) position = index === 'next' ? -1 : 0;
      const nextPosition = index === 'next'
        ? (position + 1) % queue.length
        : (position - 1 + queue.length) % queue.length;
      return queue[nextPosition] ?? null;
    }
    const wanted = typeof index === 'number' && Number.isFinite(index) ? Math.floor(index) : 0;
    return items[Math.max(0, Math.min(items.length - 1, wanted))] ?? null;
  }

  function jumpAttention(index?: number | 'next' | 'prev'): string | null {
    const item = pickAttention(index);
    if (!item) return null;
    commit({ attentionFocusId: item.sessionId });
    openSession(item.sessionId);
    return item.sessionId;
  }

  // ------------------------------------------------------------------------------ archive
  let archiveGeneration = 0;
  /** The one archive request on the wire; superseded queries abort it instead of racing it. */
  let archiveAbort: AbortController | null = null;

  function abortArchive(): void {
    const controller = archiveAbort;
    archiveAbort = null;
    controller?.abort();
  }

  async function fetchArchive(query: {
    q: string;
    offset: number;
    limit: number;
    replace: boolean;
  }): Promise<void> {
    if (!api.listArchive) {
      commit({ archiveLoading: false, archiveError: '当前 Hub 不支持归档列表' });
      return;
    }
    abortArchive();
    const controller = new AbortController();
    archiveAbort = controller;
    const generation2 = (archiveGeneration += 1);
    commit({ archiveLoading: true, archiveError: null });
    try {
      const raw = await api.listArchive(
        { limit: query.limit, offset: query.offset, q: query.q },
        { signal: controller.signal },
      );
      if (generation2 !== archiveGeneration) return;
      const page = normalizeArchivePage(raw);
      let items: ArchiveRecord[];
      if (query.replace) {
        items = page.sessions;
      } else {
        const seen = new Set(snapshot.archiveItems.map((item) => item.session_id));
        items = [...snapshot.archiveItems];
        for (const item of page.sessions) {
          if (seen.has(item.session_id)) continue;
          seen.add(item.session_id);
          items.push(item);
        }
      }
      commit({
        archiveItems: items,
        archiveCount: page.total,
        archiveOffset: items.length,
        archiveLoading: false,
        archiveError: null,
        archiveHasMore: items.length < page.total,
      });
    } catch (error) {
      if (generation2 !== archiveGeneration) return;
      commit({ archiveLoading: false, archiveError: errorText(error) });
    } finally {
      if (archiveAbort === controller) archiveAbort = null;
    }
  }

  function setArchiveOpen(open: boolean): void {
    if (open === snapshot.archiveOpen) return;
    commit({ archiveOpen: open });
    if (!open) {
      archiveGeneration += 1;
      abortArchive();
      commit({ archiveLoading: false });
      return;
    }
    void fetchArchive({
      q: snapshot.archiveQuery,
      offset: 0,
      limit: Math.min(ARCHIVE_MAX_LIMIT, Math.max(pageSize, snapshot.archiveItems.length)),
      replace: true,
    });
  }

  async function searchArchive(query: string): Promise<void> {
    const q = query.trim();
    archiveGeneration += 1;
    commit({ archiveQuery: query, archiveItems: [], archiveOffset: 0, archiveHasMore: false });
    await fetchArchive({ q, offset: 0, limit: pageSize, replace: true });
  }

  async function loadMoreArchive(): Promise<void> {
    if (snapshot.archiveLoading || !snapshot.archiveHasMore || !snapshot.archiveOpen) return;
    await fetchArchive({
      q: snapshot.archiveQuery.trim(),
      offset: snapshot.archiveOffset,
      limit: pageSize,
      replace: false,
    });
  }

  // ------------------------------------------------------------------------------- batches

  function noApiFailure(): void {
    const options2 = {
      id: 'batch-unavailable',
      message: '当前 Hub 不支持删除会话，批量操作未执行',
      tone: 'danger' as const,
      dismissible: true,
      autoClearMs: 8_000,
    };
    notify.banner?.(options2);
  }

  function notifyBatch(verb: 'archive' | 'terminate', archived: number, failures: readonly BatchFailure[]): void {
    const action = verb === 'archive' ? '归档' : '终止';
    if (!failures.length) {
      if (archived > 0) {
        notify.snackbar?.({
          message: `已${action} ${archived} 个会话`,
          tone: 'success',
          durationMs: 2_600,
        });
      }
      return;
    }
    const first = failures[0];
    const tail = failures.length > 1 ? ` 等 ${failures.length} 项` : '';
    notify.banner?.({
      id: `batch-${verb}-failed`,
      message: `已${action} ${archived} 个会话，${failures.length} 个失败${tail}：${first?.message ?? '未知错误'}`,
      tone: 'danger',
      dismissible: true,
      autoClearMs: 10_000,
    });
  }

  async function runBatch(verb: 'archive' | 'terminate', targets: readonly string[]): Promise<void> {
    if (snapshot.batchBusy) return;
    const ids = uniqueIds(targets);
    if (!ids.length) return;
    const remove = api.deleteSession?.bind(api);
    if (!remove) {
      noApiFailure();
      return;
    }
    const archive = verb === 'archive';
    commit({ batchBusy: true, batchFailures: [] });
    const failures: BatchFailure[] = [];
    const succeeded = new Set<string>();
    const queue = [...ids];
    const revalidate = (session: HubSession): boolean => (
      archive ? archivableNow(session) : isTerminable(session)
    );
    const worker = async (): Promise<void> => {
      for (;;) {
        const sessionId = queue.shift();
        if (!sessionId) return;
        // Re-check the row the moment before the request: a poll may have restarted the session.
        const session = snapshot.sessions.find((entry) => entry.session_id === sessionId);
        if (!session || !revalidate(session)) {
          const message = !session
            ? '会话已不在列表中'
            : archive
              ? liveSessionIds.has(sessionId)
                ? '会话仍在运行，已跳过归档'
                // Only `persisted_sessions` knows this row: the hub has nothing left to archive,
                // and a DELETE for it would be a 404 dressed up as a failure.
                : '会话已在归档中，跳过重复归档'
              : '会话已结束，已跳过终止';
          failures.push({ sessionId, message });
          continue;
        }
        try {
          // Archiving is never a kill: the hub files the session away and answers 409 if it went
          // live again, instead of destroying a process the user did not ask to stop.
          await remove(sessionId, archive ? { archiveOnly: true } : undefined);
          succeeded.add(sessionId);
          generation += 1;
          applyRemoval(sessionId);
        } catch (error) {
          failures.push({ sessionId, message: archive ? archiveFailure(error) : errorText(error) });
        }
      }
    };
    const workers = Array.from({ length: Math.min(batchLimit, queue.length) }, () => worker());
    await Promise.all(workers);
    // Whatever went through leaves the selection. Every failed row is selected, whether or not it
    // was selected before the click: a 全部归档 sweep starts from no selection at all, and the row
    // the hub refused has to end up selected so the person can retry it with one click.
    const nextSelected = snapshot.selection.filter((id) => !succeeded.has(id));
    for (const failure of failures) {
      if (!nextSelected.includes(failure.sessionId)) nextSelected.push(failure.sessionId);
    }
    commit({
      batchBusy: false,
      batchFailures: failures,
      selection: nextSelected,
    });
    notifyBatch(verb, succeeded.size, failures);
    // One coalesced refresh for the whole batch, never one per row.
    void refreshSessions();
  }

  /**
   * The Completed group header: every eligible completed session, by design.
   *
   * Eligible means *live* and ended: `snapshot.sessions` also carries the already archived
   * `persisted_sessions` rows, and those are not the hub's to close any more.
   */
  async function batchArchiveCompleted(): Promise<void> {
    const targets = snapshot.sessions.filter(archivableNow).map((session) => session.session_id);
    if (!targets.length) {
      notify.snackbar?.({ message: '没有可归档的会话。进程仍在的会话请先终止', tone: 'warning', durationMs: 4_000 });
      return;
    }
    await runBatch('archive', targets);
  }

  /** The batch bar: exactly the rows the person selected, never the wider completed sweep. */
  async function batchArchiveSelected(sessionIds: readonly string[] = snapshot.selection): Promise<void> {
    await runBatch('archive', sessionIds);
  }

  async function batchTerminateSelected(sessionIds: readonly string[] = snapshot.selection): Promise<void> {
    await runBatch('terminate', sessionIds);
  }

  /** One row's 归档: always `archive_only`, so a live process can never be killed by filing it away. */
  async function archiveSession(sessionId: string): Promise<boolean> {
    if (!api.deleteSession) {
      noApiFailure();
      return false;
    }
    const session = snapshot.sessions.find((entry) => entry.session_id === sessionId);
    // A row that only came from `persisted_sessions` is already archived: asking the hub to archive
    // it again is a 404, not a retry.
    if (!session || !archivableNow(session)) return false;
    try {
      await api.deleteSession(sessionId, { archiveOnly: true });
      generation += 1;
      applyRemoval(sessionId);
      void refreshSessions();
      return true;
    } catch (error) {
      notify.banner?.({
        id: 'archive-failed',
        message: `归档失败：${archiveFailure(error)}`,
        tone: 'danger',
        dismissible: true,
        autoClearMs: 8_000,
      });
      return false;
    }
  }

  async function terminateSession(sessionId: string): Promise<boolean> {
    if (!api.deleteSession) {
      noApiFailure();
      return false;
    }
    const session = snapshot.sessions.find((entry) => entry.session_id === sessionId);
    if (!session || !isTerminable(session)) return false;
    try {
      // Plain terminate: no `archive_only`, because the point is to stop the process.
      await api.deleteSession(sessionId);
      generation += 1;
      void refreshSessions();
      return true;
    } catch (error) {
      notify.banner?.({
        id: 'terminate-failed',
        message: `终止失败：${errorText(error)}`,
        tone: 'danger',
        dismissible: true,
        autoClearMs: 8_000,
      });
      return false;
    }
  }

  // ------------------------------------------------------------------------------- public

  return {
    getSnapshot: () => snapshot,
    subscribe(listener) {
      listeners.add(listener);
      return () => {
        listeners.delete(listener);
      };
    },
    start() {
      if (running) return;
      running = true;
      runId += 1;
      hidden = doc?.hidden === true;
      bindVisibility();
      commit({ status: snapshot.status === 'ready' ? 'ready' : 'loading' });
      void refreshSessions();
    },
    stop() {
      // F: the archive drawer is a request of its own, so a search can be on the wire before the
      // session poll ever started. Its abort and cleanup therefore come first: behind the
      // "not running" early return they would never run, and a stop would leave that request live.
      archiveGeneration += 1;
      abortArchive();
      commit({ archiveLoading: false });
      if (!running) return;
      running = false;
      runId += 1;
      pendingRefresh = false;
      // The call already on the wire is disowned, never forgotten: a restart waits for it to settle
      // instead of stacking a second `/api/sessions` GET on top of an unresolved one.
      if (timer !== null) {
        timers.clearTimeout(timer);
        timer = null;
      }
      unbindVisibility();
    },
    refreshSessions,
    ackRestartResult,
    upsertSession,
    removeSession,
    terminateSession,
    archiveSession,
    openSession,
    closeTab,
    setActiveSlot,
    setSlotView,
    toggleSplit,
    openInOtherSlot,
    moveTabToSlot,
    setViewMode,
    setFleetQuery,
    setGroupBy,
    setDensity,
    toggleGroupCollapsed,
    setFleetWidth,
    toggleSelection,
    selectRange,
    clearSelection,
    setArchiveOpen,
    searchArchive,
    loadMoreArchive,
    jumpAttention,
    batchArchiveCompleted,
    batchArchiveSelected,
    batchTerminateSelected,
    toggleInspector() {
      commit({ inspectorOpen: !snapshot.inspectorOpen });
    },
    openInspector(tab?: InspectorTab, sessionId?: string) {
      // A drawer about another session is a lie: focus that session first, in the same gesture.
      if (sessionId) {
        const visible = snapshot.splitSlots[0] === sessionId ? 0
          : snapshot.splitSlots[1] === sessionId ? 1 : null;
        if (visible === null) openSession(sessionId);
        else if (snapshot.activeSlot !== visible) setActiveSlot(visible);
      }
      const next = snapshot;
      commit({
        viewMode: 'workspace',
        inspectorOpen: true,
        // No tab means "wherever it was left", not "back to overview".
        ...(tab ? { inspectorTab: tab } : {}),
        unreadCounts: sessionId
          ? withoutKey(next.unreadCounts, sessionId)
          : next.unreadCounts,
      });
    },
    closeInspector() {
      if (!snapshot.inspectorOpen) return;
      commit({ inspectorOpen: false });
    },
    setInspectorTab(tab: InspectorTab) {
      if (snapshot.inspectorTab === tab) return;
      commit({ inspectorTab: tab });
    },
    togglePaneMenu(slot, sessionId) {
      const current = snapshot.paneMenu;
      if (current && current.slot === slot && current.sessionId === sessionId) {
        commit({ paneMenu: null });
        return;
      }
      commit({ paneMenu: { slot, sessionId } });
    },
    closePaneMenu() {
      if (!snapshot.paneMenu) return;
      commit({ paneMenu: null });
    },
    requestDraftClear(sessionId) {
      const seq = (snapshot.draftClear?.seq ?? 0) + 1;
      commit({ draftClear: { sessionId, seq } });
    },
  };
}

/** Re-exported so components can size the resizer with the same numbers the store clamps to. */
export const FLEET_WIDTH = {
  min: FLEET_MIN,
  max: FLEET_MAX,
  step: FLEET_STEP,
  default: FLEET_DEFAULT,
} as const;

/** Exactly what `FleetRail` may call; `createHubStore()` satisfies it structurally. */
export type FleetActions = Pick<
  HubStore,
  | 'openSession'
  | 'openInOtherSlot'
  | 'terminateSession'
  | 'setFleetQuery'
  | 'setGroupBy'
  | 'setDensity'
  | 'toggleGroupCollapsed'
  | 'setFleetWidth'
  | 'toggleSelection'
  | 'clearSelection'
  | 'setArchiveOpen'
  | 'searchArchive'
  | 'loadMoreArchive'
  | 'batchArchiveCompleted'
  | 'batchArchiveSelected'
  | 'batchTerminateSelected'
  | 'jumpAttention'
>;

/** Exactly what `ReadOnlyWall` may call. */
export type WallActions = Pick<HubStore, 'openSession' | 'setFleetQuery'>;
