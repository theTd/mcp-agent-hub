import { useEffect, useLayoutEffect, useRef, useState } from 'preact/hooks';
import { ContextWindowChip } from './ContextWindowChip';
import {
  mergeSteerDeliveries,
  normalizeSteerDelivery,
  type ArchiveRecord,
  type ContextWindowInfo,
  type HubSession,
  type SteerDelivery,
  type SteerDeliveryState,
} from './hub-types';
import './steer-composer.css';

/**
 * The one message box of a pane, and the four things a message can mean right now.
 *
 *   disabled  — the session cannot take a message yet (queued, starting without a process,
 *               recovering). The draft is kept and the reason is on screen.
 *   context   — a live session is asking a question or waiting on an approval: what you type is
 *               extra context for the current request, not an answer to it. Collapsed to a 32px bar
 *               until asked for (Alt+S), so the reply card keeps the floor.
 *   interject — the turn is open: the message joins the running turn.
 *   followup  — the process is alive but idle: the message starts the next turn.
 *   resume    — nothing is running: the message resumes the session, unless the hub said it cannot.
 *
 * The delivery strip is driven by real `/message` receipts only. Nothing here promotes a send on a
 * timer: `pending` means the hub has not answered yet, and it stays that way until it does.
 */

export type SteerMode = 'disabled' | 'context' | 'interject' | 'followup' | 'resume';

export interface SteerSendPayload {
  text: string;
  intent: 'steer';
}

export interface SteerSendResult {
  ok: boolean;
  error?: string;
  status?: number;
  /** `capacity_full`, `session_queued`, `session_starting`, `interaction_pending`, … */
  code?: string;
  submit_id?: string;
  delivery?: SteerDelivery;
}

export interface ClearDraftResult {
  ok: boolean;
  code?: string;
  error?: string;
}

export interface SteerComposerProps {
  session: HubSession | null;
  sessionId: string;
  /** An ended session opened from the archive: no live row, but the same composer. */
  archive?: ArchiveRecord | null;
  ended?: boolean;
  /** The archive record modal is open: never steal focus, never open the draft banner by itself. */
  suspended?: boolean;
  /** Receipts from the transcript poller; `session.steer_deliveries` is used when absent. */
  deliveries?: readonly SteerDelivery[];
  /** The live context-window reading, normally straight from the transcript poll. */
  contextWindow?: ContextWindowInfo | null;
  /** Bumped by the pane `⋯` menu's 清空终端草稿 item. */
  clearRequest?: number;
  onSend?(sessionId: string, payload: SteerSendPayload): Promise<SteerSendResult> | SteerSendResult;
  onClearDraft?(sessionId: string): Promise<ClearDraftResult> | ClearDraftResult;
  onDelivered?(sessionId: string, delivery: SteerDelivery): void;
  onModeChange?(mode: SteerMode): void;
}

const ACK_HOLD_MS = 2400; // 已读 holds, then fades (a receipt, not a timer, is what got it there)
const CLEARED_HOLD_MS = 1200;
const COMPOSE_MAX_PX = 168;

/**
 * Drafts and last submissions outlive the component: a slot move, a view flip, a Wall round trip or
 * a resume of the same session id remounts this composer, and the reader's text must come back.
 */
const drafts = new Map<string, string>();
const submissions = new Map<string, string>();
const receiptsBySession = new Map<string, SteerDelivery[]>();
/** The text of every accepted send, keyed by `submit_id`: a later receipt may arrive without it. */
const submissionText = new Map<string, string>();
/** The highest 清空终端草稿 request each session has already acted on: a remount must not re-ask. */
const clearedThrough = new Map<string, number>();

/**
 * The send in flight belongs to the session, not to this component instance. A tab switch, a Wall
 * round trip or a split move unmounts the composer while the POST is still open; the remounted
 * instance reads this record and keeps 发送中… locked instead of offering a second send. `draftRev`
 * is the draft's generation, bumped by every keystroke: only the resolution that still finds the
 * generation it submitted may clear the box.
 */
interface SessionSendState {
  inFlight: boolean;
  draftRev: number;
  /** Why the last send was refused: it belongs to the session too, not to the instance that sent it. */
  error: string | null;
  listeners: Set<() => void>;
}
const sendStates = new Map<string, SessionSendState>();

function sendState(sessionId: string): SessionSendState {
  let state = sendStates.get(sessionId);
  if (!state) {
    state = { inFlight: false, draftRev: 0, error: null, listeners: new Set() };
    sendStates.set(sessionId, state);
  }
  return state;
}

/** Tell every mounted composer of this session that its shared send state moved. */
function notifySendState(state: SessionSendState): void {
  for (const listener of [...state.listeners]) listener();
}

/** Tests only: the registry is module-level on purpose. */
export function resetSteerComposerState(): void {
  drafts.clear();
  submissions.clear();
  submissionText.clear();
  receiptsBySession.clear();
  clearedThrough.clear();
  sendStates.clear();
}

export function steerDraftFor(sessionId: string): string {
  return drafts.get(sessionId) ?? '';
}

/** The text of the last accepted send, kept for 重试 when a receipt comes back retryable. */
export function lastSteerSubmission(sessionId: string): string {
  return submissions.get(sessionId) ?? '';
}

const EMPTY_DELIVERIES: readonly SteerDelivery[] = [];

/** `engine` carries the CLI family (`codex`, `claude`, …); only Codex holds a TUI draft line. */
export function isCodexSession(session: HubSession | null | undefined): boolean {
  return String(session?.engine ?? '').toLowerCase().includes('codex');
}

/**
 * Which mode the composer is in. Precedence is the whole contract: a queued session is disabled
 * even if it also reports a pending interaction; a live pending interaction is context even though
 * its process is alive and its turn is open.
 */
export function resolveSteerMode(
  session: HubSession | null | undefined,
  options: { ended?: boolean } = {},
): SteerMode {
  if (!session) return options.ended ? 'resume' : 'disabled';
  const status = String(session.status || '');
  if (session.queue || session.launch_pending || status === 'queued') return 'disabled';
  if (status === 'recovering') return 'disabled';
  if (status === 'starting' && !session.process_alive) return 'disabled';
  if (session.process_alive) {
    if (session.pending_interaction) return 'context';
    return session.turn_open ? 'interject' : 'followup';
  }
  return 'resume';
}

/** Why a disabled composer is disabled, in the operator's words. */
export function disabledReason(session: HubSession | null | undefined): string {
  if (!session) return '会话不可用';
  const status = String(session.status || '');
  if (session.queue || status === 'queued') {
    const position = Number(session.queue?.position);
    return Number.isFinite(position) && position > 0
      ? `排队中（第 ${position} 位），启动后可发送`
      : '排队中，启动后可发送';
  }
  if (status === 'recovering') return '正在恢复，暂不能发送';
  if (session.launch_pending || status === 'starting') return '正在启动，暂不能发送';
  return '当前暂不能发送';
}

export interface ModeCopy {
  pill: string;
  placeholder: string;
  hint: string;
  send: string;
  primary: boolean;
}

const MODE_COPY: Record<SteerMode, ModeCopy> = {
  disabled: {
    pill: '等待', placeholder: '当前不能发送消息', hint: '', send: '发送', primary: false,
  },
  context: {
    pill: '补充',
    placeholder: '补充上下文，不作为回答发送',
    hint: '处理当前请求后可发送',
    send: '补充',
    primary: false,
  },
  interject: {
    pill: '插话',
    placeholder: '插话：补充给正在进行的这一轮',
    hint: 'Enter 插话，Shift+Enter 换行',
    send: '插话',
    primary: true,
  },
  followup: {
    pill: '追问',
    placeholder: '追问：开始新的一轮',
    hint: 'Enter 发送，Shift+Enter 换行',
    send: '发送',
    primary: true,
  },
  resume: {
    pill: '继续',
    placeholder: '继续这个已结束的会话',
    hint: '发送后自动恢复这个会话',
    send: '继续',
    primary: true,
  },
};

export function steerModeCopy(mode: SteerMode): ModeCopy {
  return MODE_COPY[mode];
}

/** 409s and refusals mean different things to the person who typed; say which one happened. */
function failureText(result: SteerSendResult): string {
  switch (result.code) {
    case 'capacity_full': return '引擎已满，消息未发送';
    case 'session_queued': return '会话排队中，消息未发送';
    case 'session_starting': return '会话正在启动，消息未发送';
    case 'recovering': return '会话正在恢复，消息未发送';
    case 'interaction_pending': return '先处理当前请求，消息未发送';
    case 'session_not_resumable': return '这个会话不可恢复，消息未发送';
    default:
      return result.error || `发送失败${result.status ? `（${result.status}）` : ''}`;
  }
}

function sameDeliveries(a: readonly SteerDelivery[], b: readonly SteerDelivery[]): boolean {
  if (a.length !== b.length) return false;
  return a.every((delivery, index) => {
    const other = b[index];
    return other !== undefined
      && other.submit_id === delivery.submit_id
      && other.state === delivery.state
      && other.reason === delivery.reason
      && other.retryable === delivery.retryable;
  });
}

function obj(value: unknown): Record<string, unknown> | null {
  return value && typeof value === 'object' && !Array.isArray(value)
    ? value as Record<string, unknown>
    : null;
}

function receiptFromBody(body: unknown, text: string): SteerDelivery | null {
  const row = obj(body);
  if (!row) return null;
  const explicit = normalizeSteerDelivery(row.steer_delivery ?? row.delivery ?? row.receipt);
  if (explicit) return explicit;
  const submitId = typeof row.submit_id === 'string' ? row.submit_id : '';
  if (!submitId) return null;
  return normalizeSteerDelivery({
    submit_id: submitId,
    state: row.state ?? 'pending',
    at: row.at,
    reason: row.reason,
    retryable: row.retryable,
    recovery_required: row.recovery_required,
    text,
  });
}

/** Default transport: `POST /api/sessions/{id}/message`. Replaceable for hosts with their own API. */
export async function defaultSteerSend(
  sessionId: string, payload: SteerSendPayload,
): Promise<SteerSendResult> {
  let response: Response;
  try {
    response = await fetch(`/api/sessions/${encodeURIComponent(sessionId)}/message`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
      body: JSON.stringify(payload),
    });
  } catch (error) {
    return { ok: false, code: 'network', error: error instanceof Error ? error.message : String(error) };
  }
  const body = await response.json().catch(() => null);
  const row = obj(body);
  if (!response.ok) {
    const code = typeof row?.code === 'string' ? row.code : typeof row?.error_code === 'string' ? row.error_code : undefined;
    const message = typeof row?.message === 'string' ? row.message : typeof row?.error === 'string' ? row.error : '';
    return { ok: false, status: response.status, code, error: message };
  }
  const delivery = receiptFromBody(body, payload.text);
  return { ok: true, delivery: delivery ?? undefined, submit_id: delivery?.submit_id };
}

/** Default transport for the 清空终端草稿 flow: clear the engine's input line, resend nothing. */
export async function defaultClearDraft(sessionId: string): Promise<ClearDraftResult> {
  let response: Response;
  try {
    response = await fetch(`/api/sessions/${encodeURIComponent(sessionId)}/input`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
      body: JSON.stringify({ text: '', clear_input: true }),
    });
  } catch (error) {
    return { ok: false, error: error instanceof Error ? error.message : String(error) };
  }
  const body = await response.json().catch(() => null);
  const row = obj(body);
  const delivery = obj(row?.delivery);
  const reason = typeof delivery?.reason === 'string' ? delivery.reason : typeof row?.reason === 'string' ? row.reason : '';
  const code = reason || (typeof row?.code === 'string' ? row.code : '');
  const note = typeof delivery?.note === 'string' ? delivery.note
    : typeof row?.message === 'string' ? row.message
      : typeof row?.error === 'string' ? row.error : '';
  if (!response.ok) {
    return { ok: false, code: code || undefined, error: note || `HTTP ${response.status}` };
  }
  // The same reading the wired console adapter gives the body: `ok` is the hub's verdict, and the
  // reason can sit one level down in `delivery`. `clear_unconfirmed` is never 已清空.
  if (row?.ok === false) return { ok: false, code: code || undefined, error: note || undefined };
  if (code === 'clear_unconfirmed') return { ok: false, code, error: note || undefined };
  return { ok: true, code: code || undefined };
}

const STATE_LABEL: Record<SteerDeliveryState, string> = {
  pending: '发送中…',
  landed: '已落框',
  acknowledged: '已读',
  failed: '未送达',
  unconfirmed: '送达未确认',
};

/**
 * The 清空终端草稿 action for a pane with no composer mounted (a live `终端` view mounts xterm, not
 * this box). Same per-session request bookkeeping as the composer, so a remount never asks twice.
 */
export async function clearTerminalDraft(
  sessionId: string,
  request: number,
  onClearDraft?: (id: string) => Promise<ClearDraftResult> | ClearDraftResult,
): Promise<ClearDraftResult | null> {
  if (!request || (clearedThrough.get(sessionId) ?? 0) >= request) return null;
  clearedThrough.set(sessionId, request);
  try {
    return await (onClearDraft ?? defaultClearDraft)(sessionId);
  } catch (error) {
    return { ok: false, error: error instanceof Error ? error.message : String(error) };
  }
}

const STATE_TITLE: Record<SteerDeliveryState, string> = {
  pending: '已交给引擎，等待落框回执',
  landed: '已写入引擎的输入框，尚未确认提交',
  acknowledged: '引擎已记录这条输入',
  failed: '消息没有送达，可以重试',
  unconfirmed: '无法确认这条消息是否落框，请查看终端',
};

function deliveryLabel(delivery: SteerDelivery): string {
  if (delivery.state === 'landed') {
    // The receipt knows how the message got in; the operator should too.
    if (delivery.reason === 'live_write_unchecked') return '已落框 · 提交未确认';
    if (delivery.reason === 'argv_launch') return '已交给引擎';
    return '已落框';
  }
  return STATE_LABEL[delivery.state];
}

function DeliveryGlyph({ state }: { state: SteerDeliveryState }) {
  if (state === 'pending') return <span class="tx-spin sc-strip-spin" aria-hidden="true" />;
  if (state === 'landed' || state === 'acknowledged') {
    return <svg class="icon icon-xs" aria-hidden="true"><use href="#i-check" /></svg>;
  }
  return <svg class="icon icon-xs" aria-hidden="true"><use href="#i-rotate-ccw" /></svg>;
}

export function SteerComposer({
  session,
  sessionId,
  archive = null,
  ended = false,
  suspended = false,
  deliveries,
  contextWindow,
  clearRequest = 0,
  onSend,
  onClearDraft,
  onDelivered,
  onModeChange,
}: SteerComposerProps) {
  const mode = resolveSteerMode(session, { ended: ended || Boolean(archive) });
  const copy = MODE_COPY[mode];
  const resumable = session?.resumable ?? archive?.resumable ?? null;
  const resumeBlocked = mode === 'resume' && resumable === false;
  const blockReason = session?.resume_block_reason ?? archive?.resume_block_reason ?? '这个会话不可恢复';
  // The poll's reading is the live one; a row (live or archived) is the fallback for a pane whose
  // transcript has not answered yet, and for the archive modal's composer, which never polls.
  const windowInfo = contextWindow ?? session?.context_window ?? archive?.context_window ?? null;

  const [value, setValue] = useState(() => drafts.get(sessionId) ?? '');
  const [busy, setBusy] = useState(() => sendState(sessionId).inFlight);
  const [error, setError] = useState<string | null>(() => sendState(sessionId).error);
  const [invalid, setInvalid] = useState(false);
  const [contextExpanded, setContextExpanded] = useState(false);
  const [receipts, setReceipts] = useState<SteerDelivery[]>(
    () => receiptsBySession.get(sessionId) ?? [],
  );
  const [fading, setFading] = useState<string | null>(null);
  const [bannerOpen, setBannerOpen] = useState(false);
  const [clearState, setClearState] = useState<'idle' | 'clearing' | 'cleared'>('idle');
  const [clearError, setClearError] = useState<string | null>(null);
  const inputRef = useRef<HTMLTextAreaElement | null>(null);
  const stripRef = useRef<HTMLSpanElement | null>(null);

  // A different session in the same pane: load that session's draft, keep this one's.
  const lastSession = useRef(sessionId);
  useEffect(() => {
    if (lastSession.current === sessionId) return;
    lastSession.current = sessionId;
    setValue(drafts.get(sessionId) ?? '');
    setBusy(sendState(sessionId).inFlight);
    setReceipts(receiptsBySession.get(sessionId) ?? []);
    setError(sendState(sessionId).error);
    setInvalid(false);
    setContextExpanded(false);
    setBannerOpen(false);
    setClearState('idle');
  }, [sessionId]);

  // The send outlives this instance: a remount mid-POST re-reads the shared in-flight flag (the send
  // button stays locked) and the shared draft (which the resolution clears when it is still ours).
  // The receipt and the refusal a POST resolves with are shared for the same reason: the instance
  // that started the POST may already be unmounted, and the one on screen must show them at once
  // instead of waiting for a poll to catch up.
  useEffect(() => {
    const shared = sendState(sessionId);
    const listener = () => {
      setBusy(shared.inFlight);
      setValue((current) => {
        const next = drafts.get(sessionId) ?? '';
        return next === current ? current : next;
      });
      setError(shared.error);
      setReceipts((current) => {
        const cached = receiptsBySession.get(sessionId);
        if (!cached?.length) return current;
        // Merged, never replaced: a receipt written by an earlier instance's POST joins what this
        // one already shows, and a fold only ever moves a submit_id forward (已读 never regresses).
        const merged = mergeSteerDeliveries(current, cached);
        if (sameDeliveries(current, merged)) return current;
        receiptsBySession.set(sessionId, merged);
        return merged;
      });
    };
    shared.listeners.add(listener);
    listener();
    return () => {
      shared.listeners.delete(listener);
    };
  }, [sessionId]);

  // Receipts: props win, merged (never replaced) so a later poll cannot erase an older send.
  const incoming = deliveries ?? session?.steer_deliveries ?? EMPTY_DELIVERIES;
  useEffect(() => {
    if (!incoming.length) return;
    setReceipts((current) => {
      const next = mergeSteerDeliveries(current, incoming);
      if (sameDeliveries(current, next)) return current;
      receiptsBySession.set(sessionId, next);
      return next;
    });
  }, [incoming, sessionId]);

  const latest = receipts.length ? receipts[receipts.length - 1] : null;

  useEffect(() => {
    setFading(null);
    if (latest?.state !== 'acknowledged') return undefined;
    const submitId = latest.submit_id;
    const timer = setTimeout(() => setFading(submitId), ACK_HOLD_MS);
    return () => clearTimeout(timer);
  }, [latest?.state, latest?.submit_id]);

  useEffect(() => {
    if (mode !== 'context') setContextExpanded(false);
  }, [mode]);

  useEffect(() => {
    onModeChange?.(mode);
  }, [mode, onModeChange]);

  const codex = isCodexSession(session);
  const draftPending = Boolean(session?.tui_draft_pending);
  const recoveryNeeded = Boolean(latest?.recovery_required);
  // A live Codex session can be holding half-typed input in its TUI; offering 清空 is the only safe
  // repair, and it must never resend the browser's draft.
  const bannerEligible = codex && Boolean(session?.process_alive) && !suspended;

  useEffect(() => {
    if (!bannerEligible) {
      setBannerOpen(false);
      return;
    }
    if (draftPending || recoveryNeeded) setBannerOpen(true);
  }, [bannerEligible, draftPending, recoveryNeeded]);

  // Layout effect, not effect: the ask arrives as a prop bump from the pane menu and must produce the
  // banner and the clear request with that same commit — a frame-deferred effect can land after the
  // host has already re-rendered the pane for another reason and drop the feedback on the floor.
  useLayoutEffect(() => {
    if (!clearRequest) return;
    // The request is an event from the pane menu, not a mode: a host that remounts this composer
    // while `seq` is still 1 is showing the same ask again, not asking a second time.
    if ((clearedThrough.get(sessionId) ?? 0) >= clearRequest) return;
    clearedThrough.set(sessionId, clearRequest);
    setBannerOpen(true);
    void clearDraft();
  }, [clearRequest, sessionId]);

  // Auto-grow the box with its text, up to about eight lines. No fudge added to `scrollHeight`: it
  // already includes the 3px padding above and below, so one line lands on exactly 26px — the height
  // of the send button and the gauge beside it, which is what keeps the row on one centreline.
  useEffect(() => {
    const el = inputRef.current;
    if (!el || !el.scrollHeight) return;
    el.style.height = 'auto';
    el.style.height = `${Math.min(el.scrollHeight, COMPOSE_MAX_PX)}px`;
  }, [value, mode]);

  const sendDisabled = mode === 'disabled' || mode === 'context' || resumeBlocked || busy;

  function updateValue(next: string): void {
    // A new generation: a send that resolves from here on must not clear this text.
    sendState(sessionId).draftRev += 1;
    setValue(next);
    drafts.set(sessionId, next);
    setInvalid(false);
  }

  async function submit(override?: string, options: { keepDraft?: boolean } = {}): Promise<void> {
    const shared = sendState(sessionId);
    // The in-flight flag is the session's, not this instance's: a composer remounted mid-POST must
    // not start a second one.
    if (sendDisabled || shared.inFlight) return;
    const sent = override ?? value;
    if (!sent.trim()) {
      setInvalid(true);
      inputRef.current?.focus();
      return;
    }
    submissions.set(sessionId, sent);
    const submittedRev = shared.draftRev;
    shared.inFlight = true;
    shared.error = null;
    notifySendState(shared);
    setError(null);
    let result: SteerSendResult;
    try {
      result = await (onSend ?? defaultSteerSend)(sessionId, { text: sent, intent: 'steer' });
    } catch (thrown) {
      result = { ok: false, error: thrown instanceof Error ? thrown.message : String(thrown) };
    }
    shared.inFlight = false;
    if (!result?.ok) {
      // Shared before the notify: the composer on screen now may not be the one that sent.
      shared.error = failureText(result ?? { ok: false });
      notifySendState(shared);
      setError(shared.error);
      inputRef.current?.focus();
      return;
    }
    shared.error = null;
    // Only what was sent, and only while the box still holds that generation: anything typed while
    // the POST was in flight stays. A 重试 resolved from here keeps the reader's draft untouched.
    if (!options.keepDraft && shared.draftRev === submittedRev) drafts.set(sessionId, '');
    const receipt = result.delivery
      ?? normalizeSteerDelivery({
        submit_id: result.submit_id ?? `local-${Date.now()}`,
        state: 'pending',
        at: Date.now() / 1000,
        reason: null,
        retryable: false,
        recovery_required: false,
        text: sent,
      });
    if (receipt) {
      submissionText.set(receipt.submit_id, sent);
      // Merge against what the session holds now, not against the receipts this instance rendered
      // when the POST started: a poll may already have brought 已读 for this very submit_id.
      const next = mergeSteerDeliveries(receiptsBySession.get(sessionId) ?? receipts, [receipt]);
      receiptsBySession.set(sessionId, next);
      setReceipts(next);
      onDelivered?.(sessionId, receipt);
    }
    notifySendState(shared);
  }

  async function clearDraft(): Promise<void> {
    if (clearState === 'clearing') return;
    setClearState('clearing');
    setClearError(null);
    let result: ClearDraftResult;
    try {
      result = await (onClearDraft ?? defaultClearDraft)(sessionId);
    } catch (thrown) {
      result = { ok: false, error: thrown instanceof Error ? thrown.message : String(thrown) };
    }
    if (!result?.ok) {
      setClearState('idle');
      setClearError(result?.code === 'clear_unconfirmed' ? '清空未确认，请查看终端' : (result?.error || '清空失败'));
      return;
    }
    setClearState('cleared');
    setTimeout(() => {
      setBannerOpen(false);
      setClearState('idle');
    }, CLEARED_HOLD_MS);
  }

  /** The text behind one receipt: the transcript echoes it back, `/message` and late polls do not. */
  function retryText(receipt: SteerDelivery | null | undefined): string {
    if (!receipt) return '';
    const echoed = typeof receipt.text === 'string' ? receipt.text : '';
    if (echoed.trim()) return echoed;
    return submissionText.get(receipt.submit_id) ?? '';
  }

  function retry(receipt: SteerDelivery): void {
    const text = retryText(receipt);
    if (!text.trim()) return;
    // Resend that receipt's own text. The box is not restored, not overwritten and not cleared on
    // acceptance: the reader may already be halfway through the next message.
    void submit(text, { keepDraft: true });
  }

  function onKeydown(event: KeyboardEvent): void {
    if (event.key === 'Escape' && mode === 'context' && !value) {
      // Empty 补充 collapses back to the bar; the pane's Escape priority keeps its hands off it.
      event.preventDefault();
      event.stopPropagation();
      setContextExpanded(false);
      return;
    }
    const plainEnter = event.key === 'Enter' && !event.shiftKey && !event.isComposing && event.keyCode !== 229;
    if (!plainEnter || event.ctrlKey || event.altKey || event.metaKey) return;
    event.preventDefault();
    void submit();
  }

  const hint = mode === 'disabled'
    ? disabledReason(session)
    : resumeBlocked
      ? blockReason
      : copy.hint;

  const strip = latest ? (
    <span
      ref={stripRef}
      class="sc-delivery"
      data-state={latest.state}
      data-fading={fading === latest.submit_id ? 'true' : 'false'}
      title={`${STATE_TITLE[latest.state]}${latest.reason && latest.state === 'landed' ? `（${latest.reason}）` : ''}`}
      aria-live="polite"
    >
      <DeliveryGlyph state={latest.state} />
      <span class="sc-delivery-text">{deliveryLabel(latest)}</span>
      {latest.state === 'failed' && latest.retryable && retryText(latest) ? (
        <button type="button" class="sc-retry" onClick={() => retry(latest)}>重试</button>
      ) : null}
    </span>
  ) : null;

  const banner = bannerOpen ? (
    <div class="sc-draft-banner" role="status" data-state={clearState}>
      <span class="sc-draft-text">终端里有未提交的输入草稿</span>
      <button
        type="button"
        class="btn btn-sm sc-draft-clear"
        onClick={() => void clearDraft()}
        disabled={clearState !== 'idle'}
      >
        {clearState === 'clearing' ? '清空中…' : clearState === 'cleared' ? '已清空' : '清空草稿'}
      </button>
      {clearError ? <span class="sc-error" role="alert">{clearError}</span> : null}
    </div>
  ) : null;

  if (mode === 'context' && !contextExpanded) {
    return (
      <div class={`sc sc-mode-context sc-collapsed${suspended ? ' is-suspended' : ''}`}>
        <div class="sc-pending-bar">
          <span class="sc-pending-label">补充上下文（不作为回答）</span>
          <button
            type="button"
            class="btn btn-ghost btn-sm sc-pending-expand"
            onClick={() => {
              setContextExpanded(true);
              requestAnimationFrame(() => inputRef.current?.focus());
            }}
          >展开 Alt+S</button>
        </div>
      </div>
    );
  }

  return (
    <div class={`sc sc-mode-${mode}${suspended ? ' is-suspended' : ''}`}>
      {banner}
      <form
        class="tx-compose"
        data-mode={mode}
        autocomplete="off"
        onSubmit={(event) => { event.preventDefault(); void submit(); }}
      >
        <div class="tx-compose-row">
          <span class="sc-pill" data-mode={mode}>{copy.pill}</span>
          <textarea
            ref={inputRef}
            class={`tx-compose-input${invalid ? ' is-invalid' : ''}`}
            rows={1}
            value={value}
            placeholder={mode === 'disabled' || resumeBlocked ? hint : copy.placeholder}
            aria-label={mode === 'interject' ? '插话给正在进行的这一轮' : '发送消息给 Agent'}
            disabled={mode === 'disabled' || resumeBlocked}
            readOnly={busy}
            onInput={(event) => updateValue((event.target as HTMLTextAreaElement).value)}
            onKeyDown={onKeydown}
          />
          {/* The gauge sits at the right, immediately left of the send button: `[ring 23%] [插话]`. */}
          <ContextWindowChip contextWindow={windowInfo} />
          <button
            type="submit"
            class={`btn btn-sm sc-send${copy.primary ? ' btn-primary' : ''}`}
            disabled={sendDisabled}
            title={mode === 'context' ? copy.hint : copy.send}
          >{busy ? '发送中…' : copy.send}</button>
        </div>
        <div class="sc-foot">
          <span class="sc-hint" data-mode={mode}>{hint}</span>
          {strip}
        </div>
        {error ? <p class="sc-error" role="alert">{error}</p> : null}
      </form>
    </div>
  );
}
