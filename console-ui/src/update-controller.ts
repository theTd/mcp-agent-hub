/**
 * The console's desktop-update controller: polling, click de-duplication, request correlation and
 * the small transient states a click produces (pending, conflict, rate limited, just updated).
 *
 * The controller takes its transport, clock, timers, visibility and storage as collaborators, so
 * `desktop/scripts/test-console-update.mjs` and the Vitest suite drive the whole decision path with
 * no DOM and no real clock. Nothing here touches `innerHTML`: the view is plain data.
 */
import {
  bridgeChanged,
  deriveUpdateButton,
  findReceipt,
  requestStarted,
  type DesktopUpdateStatus,
  type UpdateActionName,
  type UpdateButtonDescriptor,
  type UpdateClientInfo,
  type UpdateConsoleResult,
  type UpdateResultPhase,
} from './update-state';

export interface UpdateRequestBody {
  action: UpdateActionName;
  version?: string;
  stage_id?: string;
}

export interface UpdateTransport {
  /** `GET /api/hub/desktop-update/status`; must reject with `{ status, retryAfter }` on HTTP errors. */
  status(): Promise<DesktopUpdateStatus | null>;
  /** `POST /api/hub/desktop-update/request`; resolves `{ request_id }` on 202. */
  request(body: UpdateRequestBody): Promise<{ request_id?: string } | null>;
}

export interface UpdateVisibility {
  hidden(): boolean;
  subscribe(listener: () => void): () => void;
}

export interface UpdateTimers {
  setTimeout(handler: () => void, ms: number): unknown;
  clearTimeout(handle: unknown): void;
  now(): number;
}

export interface UpdateStorage {
  getItem(key: string): string | null;
  setItem(key: string, value: string): void;
}

export interface UpdateCheckOutcome {
  outcome: 'up_to_date' | 'available' | 'failed';
  at: number;
}

export interface UpdateReceipt {
  requestId: string;
  action: string;
  phase: UpdateResultPhase;
  errorCode: string | null;
  at: number;
}

export interface UpdateViewState {
  status: DesktopUpdateStatus | null;
  button: UpdateButtonDescriptor;
  pending: { action: UpdateActionName; requestId: string | null; since: number } | null;
  unconfirmed: boolean;
  conflict: boolean;
  rateLimitedSeconds: number | null;
  justUpdatedVersion: string | null;
  receipt: UpdateReceipt | null;
  checking: boolean;
  checkOutcome: UpdateCheckOutcome | null;
  /** Whether anything answered yet. A `null` status afterwards means there is no desktop shell here. */
  answered: boolean;
}

export interface ActOutcome {
  ok: boolean;
  requestId: string | null;
  code?: 'busy' | 'conflict' | 'rate_limited' | 'unsupported' | 'unavailable' | 'error';
  message?: string;
}

export interface UpdateControllerOptions {
  transport: UpdateTransport;
  client: UpdateClientInfo;
  visibility?: UpdateVisibility;
  timers?: UpdateTimers;
  storage?: UpdateStorage | null;
  pollMs?: number;
  fastPollMs?: number;
  fastPollWindowMs?: number;
  justUpdatedMs?: number;
}

export interface UpdateController {
  start(): void;
  stop(): void;
  refresh(): Promise<UpdateViewState>;
  act(action: UpdateActionName, target?: { version?: string; stage_id?: string }): Promise<ActOutcome>;
  subscribe(listener: (view: UpdateViewState) => void): () => void;
  getView(): UpdateViewState;
  state(): UpdateViewState;
  dismissJustUpdated(): void;
  dismissConflict(): void;
  clearReceipt(): void;
}

export const UPDATE_POLL_MS = 5_000;
export const UPDATE_FAST_POLL_MS = 500;
export const UPDATE_FAST_POLL_WINDOW_MS = 30_000;
export const UPDATE_JUST_UPDATED_MS = 8_000;
export const UPDATE_CONFLICT_MS = 2_000;
/** The longest wait between passive polls that keep failing. */
export const UPDATE_BACKOFF_MAX_MS = 60_000;
export const UPDATE_SEEN_RESULT_KEY = 'subAgentHub.console.seenUpdateResult.v1';

const DEFAULT_RETRY_AFTER_S = 5;

function defaultVisibility(): UpdateVisibility {
  const read = (): boolean => {
    if (typeof document === 'undefined') return false;
    return document.visibilityState === 'hidden';
  };
  return {
    hidden: read,
    subscribe: (listener) => {
      if (typeof document === 'undefined') return () => undefined;
      document.addEventListener('visibilitychange', listener);
      return () => document.removeEventListener('visibilitychange', listener);
    },
  };
}

function defaultTimers(): UpdateTimers {
  return {
    setTimeout: (handler, ms) => globalThis.setTimeout(handler, ms),
    clearTimeout: (handle) => globalThis.clearTimeout(handle as ReturnType<typeof setTimeout>),
    now: () => Date.now(),
  };
}

function safeStorage(): UpdateStorage | null {
  try {
    return globalThis.localStorage ?? null;
  } catch {
    return null;
  }
}

function httpStatusOf(error: unknown): number | null {
  const value = (error as { status?: unknown })?.status;
  return typeof value === 'number' && Number.isFinite(value) ? value : null;
}

function retryAfterOf(error: unknown): number {
  const raw = (error as { retryAfter?: unknown })?.retryAfter;
  const value = Number(raw ?? NaN);
  return Number.isFinite(value) && value >= 0 ? value : DEFAULT_RETRY_AFTER_S;
}

function messageOf(error: unknown): string {
  // No status, no answer: the request may still have arrived, so the reader looks before repeating it.
  if (!httpStatusOf(error)) return '没有收到桌面应用的答复，请先看更新状态再重试';
  if (error instanceof Error && error.message) return error.message;
  const text = String(error ?? '').trim();
  return text || '更新请求失败';
}

export function createUpdateController(options: UpdateControllerOptions): UpdateController {
  const client = options.client;
  const transport = options.transport;
  const visibility = options.visibility ?? defaultVisibility();
  const timers = options.timers ?? defaultTimers();
  const storage = options.storage === undefined ? safeStorage() : options.storage;
  const pollMs = options.pollMs ?? UPDATE_POLL_MS;
  const fastPollMs = options.fastPollMs ?? UPDATE_FAST_POLL_MS;
  const fastPollWindowMs = options.fastPollWindowMs ?? UPDATE_FAST_POLL_WINDOW_MS;
  const justUpdatedMs = options.justUpdatedMs ?? UPDATE_JUST_UPDATED_MS;

  const listeners = new Set<(view: UpdateViewState) => void>();

  let status: DesktopUpdateStatus | null = null;
  let button = deriveUpdateButton(null, client);
  let pending: UpdateViewState['pending'] = null;
  /** Which `act()` call owns `pending`; a response that does not own it may never clear it. */
  let pendingOwner: number | null = null;
  let attemptSeq = 0;
  let unconfirmed = false;
  let conflict = false;
  let rateLimitedUntil: number | null = null;
  let rateLimitedSeconds: number | null = null;
  let justUpdatedVersion: string | null = null;
  let receipt: UpdateReceipt | null = null;
  let checking = false;
  let checkOutcome: UpdateCheckOutcome | null = null;

  let running = false;
  /** Bumped by `stop()`: every in-flight GET/POST that resolves afterwards is ignored. */
  let runId = 0;
  /**
   * The GET currently in flight, shared by overlapping `poll()` calls. It belongs to one session only:
   * `stop()` drops it, because a promise captured under the previous `runId` can neither publish nor
   * reschedule, so reusing it after `start()` would silently stop the new session's polling.
   */
  let inFlightPoll: Promise<void> | null = null;
  let pollTimer: unknown = null;
  let fastUntil = 0;
  /** When a click without any further sign from the shell counts as lost. */
  let expiresAt = 0;
  let started = false;
  /** The page has no desktop shell behind it (404), or one without updates: nothing to poll for. */
  let absent = false;
  let answered = false;
  let failures = 0;
  let deadlineTimer: unknown = null;
  let countdownTimer: unknown = null;
  let conflictTimer: unknown = null;
  let justUpdatedTimer: unknown = null;
  let unsubscribeVisibility: (() => void) | null = null;
  let seenResultVersion: string | null = readSeenVersion();

  let snapshot: UpdateViewState;

  function readSeenVersion(): string | null {
    if (!storage) return null;
    try {
      const raw = storage.getItem(UPDATE_SEEN_RESULT_KEY);
      if (!raw) return null;
      const parsed: unknown = JSON.parse(raw);
      if (parsed && typeof parsed === 'object') {
        const version = (parsed as { version?: unknown }).version;
        return typeof version === 'string' && version ? version : null;
      }
    } catch {
      return null;
    }
    return null;
  }

  function rememberSeen(version: string): void {
    if (!storage) return;
    try {
      storage.setItem(UPDATE_SEEN_RESULT_KEY, JSON.stringify({ version }));
    } catch {
      /* a private-mode storage refusal only costs one repeated notice */
    }
  }

  function buildSnapshot(): UpdateViewState {
    return {
      status,
      button,
      pending,
      unconfirmed,
      conflict,
      rateLimitedSeconds,
      justUpdatedVersion,
      receipt,
      checking,
      checkOutcome,
      answered,
    };
  }

  function publish(): void {
    snapshot = buildSnapshot();
    for (const listener of [...listeners]) listener(snapshot);
  }

  snapshot = buildSnapshot();

  function cancel(handle: unknown): void {
    if (handle !== null && handle !== undefined) timers.clearTimeout(handle);
  }

  function clearTimer(name: 'poll' | 'countdown' | 'conflict' | 'justUpdated' | 'deadline'): void {
    if (name === 'poll') { cancel(pollTimer); pollTimer = null; }
    if (name === 'countdown') { cancel(countdownTimer); countdownTimer = null; }
    if (name === 'conflict') { cancel(conflictTimer); conflictTimer = null; }
    if (name === 'justUpdated') { cancel(justUpdatedTimer); justUpdatedTimer = null; }
    if (name === 'deadline') { cancel(deadlineTimer); deadlineTimer = null; }
  }

  function fastWindowOpen(): boolean {
    return pending !== null && timers.now() < fastUntil;
  }

  function clearPending(): void {
    pending = null;
    pendingOwner = null;
    fastUntil = 0;
    expiresAt = 0;
    started = false;
    clearTimer('deadline');
  }

  function expirePending(): void {
    if (!pending || visibility.hidden() || timers.now() < expiresAt) return;
    // The click never produced a terminal receipt inside the window: say so once, stop fast polling,
    // and let the person start over instead of leaving a button disabled forever.
    clearPending();
    unconfirmed = true;
    checking = false;
    publish();
  }

  /**
   * The 30 s deadline is its own timer, not a side effect of a successful poll: a bridge that stops
   * answering must still expire the pending action and say `暂未确认操作结果`. It moves on while the
   * shell reports the request as begun, and stands still while the page is hidden and reads nothing.
   */
  function armDeadline(): void {
    clearTimer('deadline');
    if (visibility.hidden()) return;
    const delay = Math.max(0, expiresAt - timers.now());
    deadlineTimer = timers.setTimeout(() => {
      deadlineTimer = null;
      if (!pending || visibility.hidden()) return;
      if (timers.now() < expiresAt) {
        armDeadline();
        return;
      }
      expirePending();
      if (running) scheduleNext();
    }, delay);
  }

  function scheduleNext(): void {
    if (!running || visibility.hidden()) return;
    clearTimer('poll');
    expirePending();
    if (absent && !pending) return;
    const delay = failures ? Math.min(UPDATE_BACKOFF_MAX_MS, pollMs * 2 ** (failures - 1))
      : fastWindowOpen() ? fastPollMs : pollMs;
    pollTimer = timers.setTimeout(() => {
      pollTimer = null;
      void poll();
    }, delay);
  }

  function scheduleCountdown(): void {
    clearTimer('countdown');
    if (rateLimitedUntil === null) return;
    const tick = (): void => {
      countdownTimer = null;
      if (rateLimitedUntil === null) return;
      const seconds = Math.max(0, Math.ceil((rateLimitedUntil - timers.now()) / 1000));
      if (seconds === 0) {
        rateLimitedUntil = null;
        if (rateLimitedSeconds !== null) {
          rateLimitedSeconds = null;
          publish();
        }
        return;
      }
      if (seconds !== rateLimitedSeconds) {
        rateLimitedSeconds = seconds;
        publish();
      }
      countdownTimer = timers.setTimeout(tick, 1_000);
    };
    const seconds = Math.max(0, Math.ceil((rateLimitedUntil - timers.now()) / 1000));
    if (seconds === 0) {
      rateLimitedUntil = null;
      rateLimitedSeconds = null;
      return;
    }
    if (seconds !== rateLimitedSeconds) {
      rateLimitedSeconds = seconds;
    }
    countdownTimer = timers.setTimeout(tick, 1_000);
  }

  function noteStatus(next: DesktopUpdateStatus | null): void {
    const previous = status;
    status = next;
    absent = next?.supported !== true;
    answered = true;

    if (bridgeChanged(previous, next)) {
      // A restarted shell is a new bridge: nothing queued against the old one can still be pending.
      clearPending();
    }

    // `choose_local` and `apply` wait for a system dialog as long as the person does. The shell drops
    // the `started` entry after two minutes, but stays busy until the dialog has its answer.
    started = pending !== null && (requestStarted(next, pending.requestId) || (started && next?.busy === true));
    if (started) expiresAt = Math.max(expiresAt, timers.now() + fastPollWindowMs);

    const terminal = findReceipt(next, pending?.requestId ?? null);
    if (terminal) {
      receipt = {
        requestId: terminal.request_id,
        action: terminal.action,
        phase: terminal.phase,
        errorCode: terminal.error_code ?? null,
        at: timers.now(),
      };
      clearPending();
      unconfirmed = false;
    }

    if (next?.activity === 'applying' && pending?.action === 'apply') {
      // The shell picked *this* apply up; from here the window reloads on its own. A different owner
      // (`check`, `download`, a skip) is still waiting for its own receipt: an `applying` snapshot it
      // did not cause may not release it.
      clearPending();
    }

    const previousCheckedAt = previous?.checked_at ?? null;
    if (next && typeof next.checked_at === 'string' && next.checked_at !== previousCheckedAt) {
      const outcome = next.last_check_result;
      if (outcome === 'up_to_date' || outcome === 'available' || outcome === 'failed') {
        checkOutcome = { outcome, at: timers.now() };
      }
    }

    const lastResult = next?.last_result;
    if (lastResult?.outcome === 'committed' && typeof lastResult.to_version === 'string' && lastResult.to_version) {
      if (lastResult.to_version !== seenResultVersion && justUpdatedVersion !== lastResult.to_version) {
        justUpdatedVersion = lastResult.to_version;
        clearTimer('justUpdated');
        justUpdatedTimer = timers.setTimeout(() => dismissJustUpdated(), justUpdatedMs);
      }
    }

    checking = false;
    button = deriveUpdateButton(next, client, { nowMs: timers.now() });
    expirePending();
    publish();
  }

  async function poll(): Promise<void> {
    // Only a GET from this session may be shared: a promise left over from before `stop()` is dead
    // weight (its `origin` no longer matches `runId`), so it must never short-circuit a fresh poll.
    if (inFlightPoll) return inFlightPoll;
    const origin = runId;
    const run = (async (): Promise<void> => {
      try {
        const next = await transport.status();
        // A poll that lands after `stop()` must not publish, re-arm a timer, or touch the state.
        if (origin !== runId) return;
        failures = 0;
        noteStatus(next ?? null);
      } catch {
        // A passive poll that fails is not news: keep the last valid view and ask again, less often.
        if (origin === runId) failures += 1;
      }
    })();
    inFlightPoll = run;
    try {
      await run;
    } finally {
      if (inFlightPoll === run) inFlightPoll = null;
      if (running && origin === runId) scheduleNext();
    }
  }

  function dismissJustUpdated(): void {
    clearTimer('justUpdated');
    if (justUpdatedVersion) rememberSeen(justUpdatedVersion);
    seenResultVersion = justUpdatedVersion ?? seenResultVersion;
    if (justUpdatedVersion === null) return;
    justUpdatedVersion = null;
    publish();
  }

  function dismissConflict(): void {
    clearTimer('conflict');
    if (!conflict) return;
    conflict = false;
    publish();
  }

  function clearReceipt(): void {
    if (!receipt) return;
    receipt = null;
    publish();
  }

  function markRateLimited(seconds: number): void {
    rateLimitedUntil = timers.now() + Math.max(0, seconds) * 1000;
    scheduleCountdown();
    publish();
  }

  function markConflict(): void {
    conflict = true;
    clearTimer('conflict');
    conflictTimer = timers.setTimeout(() => {
      conflictTimer = null;
      if (!conflict) return;
      conflict = false;
      publish();
    }, UPDATE_CONFLICT_MS);
    publish();
  }

  function markUnsupported(attempt: number | null): void {
    status = { supported: false, activity: 'unsupported', enabled_actions: [] };
    absent = true;
    answered = true;
    button = deriveUpdateButton(status, client, { nowMs: timers.now() });
    if (attempt === null || pendingOwner === attempt) clearPending();
    publish();
  }

  async function act(
    action: UpdateActionName,
    target: { version?: string; stage_id?: string } = {},
  ): Promise<ActOutcome> {
    // One action owns the surface at a time: a click while `pending` stands (even an idle `check`
    // click, even a different action) is refused instead of racing the first request.
    if (pending) return { ok: false, requestId: null, code: 'busy' };
    if (status && status.supported === false) return { ok: false, requestId: null, code: 'unsupported' };
    if (rateLimitedUntil !== null && timers.now() < rateLimitedUntil) {
      return { ok: false, requestId: null, code: 'rate_limited' };
    }

    const body: UpdateRequestBody = { action };
    if (action === 'download') {
      const version = target.version ?? status?.available_version ?? null;
      if (!version) return { ok: false, requestId: null, code: 'unavailable' };
      if (status && status.available_version && status.available_version !== version) {
        return { ok: false, requestId: null, code: 'conflict' };
      }
      body.version = version;
    } else if (action === 'apply') {
      const version = target.version ?? null;
      const stageId = target.stage_id ?? null;
      const staged = status?.staged_version ?? null;
      const stagedId = status?.stage_id ?? null;
      // Send exactly what is on screen, or nothing: a newer pair the page has not drawn yet is not
      // the person's decision.
      if (!version || !stageId || version !== staged || stageId !== stagedId) {
        return { ok: false, requestId: null, code: 'unavailable' };
      }
      body.version = version;
      body.stage_id = stageId;
    } else if (action === 'skip_version') {
      const version = target.version ?? null;
      if (!version) return { ok: false, requestId: null, code: 'unavailable' };
      body.version = version;
      if (target.stage_id) body.stage_id = target.stage_id;
    } else if (action === 'clear_skipped_versions') {
      if (!button.canClear && !button.skippedVersions.length) {
        return { ok: false, requestId: null, code: 'unavailable' };
      }
    } else if (action === 'choose_local') {
      if (!button.canChooseLocal) return { ok: false, requestId: null, code: 'unavailable' };
    } else if (action === 'check') {
      if (!button.canCheck && button.state !== 'idle' && button.state !== 'up_to_date') {
        return { ok: false, requestId: null, code: 'unavailable' };
      }
    }

    const attempt = (attemptSeq += 1);
    const origin = runId;
    const owns = (): boolean => pendingOwner === attempt;
    unconfirmed = false;
    receipt = null;
    if (action === 'check') checking = true;
    pending = { action, requestId: null, since: timers.now() };
    pendingOwner = attempt;
    fastUntil = timers.now() + fastPollWindowMs;
    expiresAt = fastUntil;
    started = false;
    armDeadline();
    publish();
    if (running) scheduleNext();

    try {
      const answer = await transport.request(body);
      if (origin !== runId) return { ok: false, requestId: null, code: 'busy' };
      const requestId = typeof answer?.request_id === 'string' && answer.request_id ? answer.request_id : null;
      if (owns()) {
        pending = { ...pending, requestId };
      }
      publish();
      await poll();
      return { ok: true, requestId };
    } catch (error) {
      const code = httpStatusOf(error);
      if (origin !== runId) {
        // Stopped while the POST was in flight: never publish, never touch the next session's state.
        return { ok: false, requestId: null, code: 'busy' };
      }
      if (!owns()) {
        // The 30 s deadline (or a restarted bridge) already took this action out of our hands. Report
        // the answer, but leave whatever pending state the controller now holds exactly as it is.
        const staleCode = code === 409 ? 'conflict' : code === 429 ? 'rate_limited' : 'error';
        return { ok: false, requestId: null, code: staleCode, message: messageOf(error) };
      }
      if (code === 409) {
        clearPending();
        markConflict();
        await poll();
        return { ok: false, requestId: null, code: 'conflict', message: messageOf(error) };
      }
      if (code === 429) {
        clearPending();
        checking = false;
        markRateLimited(retryAfterOf(error));
        return { ok: false, requestId: null, code: 'rate_limited', message: messageOf(error) };
      }
      if (code === 404) {
        clearPending();
        checking = false;
        markUnsupported(null);
        return { ok: false, requestId: null, code: 'unsupported', message: messageOf(error) };
      }
      clearPending();
      checking = false;
      publish();
      return { ok: false, requestId: null, code: 'error', message: messageOf(error) };
    } finally {
      if (running) scheduleNext();
    }
  }

  function start(): void {
    if (running) return;
    running = true;
    unsubscribeVisibility = visibility.subscribe(() => {
      if (visibility.hidden()) {
        clearTimer('poll');
        return;
      }
      if (pending) {
        // Nothing was read while the page was hidden: give the next answers a moment to arrive.
        expiresAt = Math.max(expiresAt, timers.now() + pollMs * 2);
        armDeadline();
      }
      if (!absent || pending) void poll();
    });
    // A remount keeps whatever the click had already queued; the deadline is re-armed, never lost.
    if (pending) armDeadline();
    if (visibility.hidden()) {
      publish();
      return;
    }
    void poll();
  }

  function stop(): void {
    running = false;
    // Every promise that resolves from here on belongs to a session nobody is watching.
    runId += 1;
    // A GET still out is not reusable by the session `start()` opens next: forget it so the new
    // session issues its own read instead of awaiting a dead promise that will never reschedule.
    inFlightPoll = null;
    clearTimer('poll');
    clearTimer('countdown');
    clearTimer('conflict');
    clearTimer('justUpdated');
    clearTimer('deadline');
    unsubscribeVisibility?.();
    unsubscribeVisibility = null;
  }

  return {
    start,
    stop,
    refresh: async (): Promise<UpdateViewState> => {
      await poll();
      return snapshot;
    },
    act,
    subscribe(listener) {
      listeners.add(listener);
      // An early initial GET may already have landed; the new subscriber starts from the live view.
      listener(snapshot);
      return () => listeners.delete(listener);
    },
    getView: () => snapshot,
    state: () => snapshot,
    dismissJustUpdated,
    dismissConflict,
    clearReceipt,
  };
}

export type { UpdateConsoleResult };
