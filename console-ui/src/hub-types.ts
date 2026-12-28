/**
 * The Wave 1 wire contract, in strict TypeScript.
 *
 * Every type here mirrors a payload `server.py` / `session_manager.py` already sends, plus the
 * additive fields Wave 1 Slice 1A puts on the same payload. The console has to survive an older hub
 * (a hub started before this bundle was installed answers without the new keys), so:
 *
 *   - fields an older payload simply does not have are optional on the *wire* types;
 *   - every reader goes through the normalisers at the bottom of this file, which fill the defaults
 *     the components and derivations are allowed to assume.
 *
 * That split is deliberate: the UI never writes `session.pending_interaction?.x ?? y` chains, and a
 * half-arrived payload can never make `deriveAttentionItems` throw.
 */

// --------------------------------------------------------------------------- interactions

/** What a response button actually does; `other` is any engine-specific extra choice. */
export type OptionAction = 'approve_once' | 'approve_session' | 'deny' | 'deny_feedback' | 'other';

/** A standing approval principle already in force for this session's subject class. */
export interface ActivePrinciple {
  principle_id: string;
  decision: 'permit' | 'forbid';
  subject_kind: string;
  subject_family: string;
  text: string;
}

export interface ActivePrincipleSet {
  count: number;
  items: ActivePrinciple[];
}

/** The reviewer's own verdict row, flattened for the parent's eyes. */
export interface PendingReviewSummary {
  summary: string;
  suggestion: 'deny' | null;
  decision: string | null;
  reason_code: string | null;
}

/**
 * One pending parent interaction as the console renders it: the request itself, whether the parent
 * may answer it at all, what the reviewer concluded, and the principle context a deny must name.
 */
export interface ConsolePendingInteraction {
  request_id: string;
  session_id: string;
  engine: string;
  kind: 'approval_request' | 'question';
  title: string;
  summary: string;
  prompt: string;
  source: string;
  /** Epoch seconds the request was raised; `null` only on a malformed payload. */
  created_at: number;
  /** Who owes the answer. `null` on payloads that predate the field. */
  waiting_on: 'parent' | 'reviewer' | 'confirmation' | null;
  /** True when this console may answer, including human takeover during reviewer ownership. */
  can_respond: boolean;
  options: string[];
  /** Parallel to `options`; `null` when the engine sent no action mapping. */
  option_actions: OptionAction[] | null;
  escalated_by_reviewer: boolean;
  escalation_reason: string | null;
  gate_stage: string | null;
  gate_detail: string | null;
  subject_kind: string | null;
  subject_family: string | null;
  subject_summary: string | null;
  principle_required: boolean;
  /** Every denial needs a reason, and a principle cannot cover a group of sessions. */
  plain_answers?: boolean;
  /** `false` when a question takes only its listed options. */
  free_answer?: boolean;
  /** What the engine reports beside the command, such as extra permissions. */
  facts?: Array<{ label: string; value: string }>;
  /** What the person must know before answering, such as why approval is not offered. */
  notice?: string;
  /** Identifies what is being answered. A draft written for other evidence is void. */
  evidence?: string;
  active_principles: ActivePrincipleSet;
  review: PendingReviewSummary | null;
}

// ------------------------------------------------------------------------------- sessions

/** Who started a session: another session, or a bare process (MCP server, CLI, desktop). */
export type SpawnedBy =
  | { session_id: string; title: string | null }
  | { process: string | null; pid: number | null }
  | null;

/** Why a launched session is not running yet, and where it stands in line. */
export interface QueueInfo {
  position: number;
  ahead: number;
  engine: string;
  group: string;
  engine_limit: number | null;
  engine_active: number;
  engine_queued: number;
  group_limit: number | null;
  group_active: number;
  group_queued: number;
  queued_at: number | null;
}

/** The last turn's failure, as the hub recorded it. */
export interface TurnError {
  kind?: string;
  retryable?: boolean;
  message?: string;
}

// ------------------------------------------------------------------ steering & diff payloads

/**
 * How far one steered message got. The console draws its delivery strip from these receipts only:
 * there is no timer that "promotes" a send, so `pending` means the hub has not answered yet, not
 * that the UI is waiting politely.
 */
export type SteerDeliveryState = 'pending' | 'landed' | 'acknowledged' | 'failed' | 'unconfirmed';

/** One `/message` receipt, keyed by the hub's `submit_id` so late proof updates the same send. */
export interface SteerDelivery {
  submit_id: string;
  state: SteerDeliveryState;
  at: number | null;
  /** Why this state: `live_write_unchecked`, `argv_launch`, a failure code, … */
  reason: string | null;
  retryable: boolean;
  /** The engine may still be holding a half-typed draft; the composer offers 清空终端草稿. */
  recovery_required: boolean;
  /** Only transcript responses carry the text back; a receipt from `/message` usually does not. */
  text?: string | null;
}

// -------------------------------------------------------------------- context window

/** One place where new turns and launches are held back, or were before. */
export interface DispatchPause {
  scope_kind: 'scope' | 'task';
  scope_id: string;
  paused: boolean;
  scope_revision: number;
  label: string;
}

/** `GET /api/dispatch-pauses`. `actor` is this page's own name, `null` where the Hub does not say. */
export interface DispatchState {
  actor: string | null;
  /** Every client that a session can be handed to. */
  clients: readonly string[];
  pauses: readonly DispatchPause[];
}

/**
 * The context window reading behind the composer's gauge, on the session row and the archive row.
 * `window_estimated` is AGY, whose window is its measured compaction point.
 */
export interface ContextWindowInfo {
  /** The CLI family the reading came from (`codex`, `claude`, `agy`, …). */
  engine?: string | null;
  model?: string | null;
  /** `null` when the engine gave no evidence; that is not zero. */
  used_tokens: number | null;
  /** The model's window; `null` when the hub does not know it (nothing to draw a ring against). */
  window_tokens: number | null;
  /** The auto-compaction threshold; `null` when the engine does not report one. */
  compact_tokens?: number | null;
  /** The hub's own ratio readings. The gauge recomputes them from the token counts instead. */
  used_pct?: number | null;
  compact_pct?: number | null;
  window_estimated?: boolean;
  /** A compaction just landed: the ring still holds the reading from before it. */
  awaiting_post_compact?: boolean;
  /** This session has compacted at least once. */
  compacted?: boolean;
  source?: string | null;
  estimated_note?: string | null;
  updated_at?: number | null;
}

/** What a transcript poll carries beside its entries: the same reading a session row holds. */
export interface ContextWindowPayload {
  context_window?: ContextWindowInfo | null;
}

/** Which inspector tab is open; the drawer is one surface with three readings. */
export type InspectorTab = 'overview' | 'approvals' | 'activity';

/** The reviewer block's live state, flattened for the pane header. */
export interface ApprovalReviewerStatus {
  requested?: boolean;
  active?: boolean;
  reason?: string | null;
}

/**
 * One session row: a live shell, a queued launch, or a persisted record folded into the same shape.
 * The list is exactly what `/api/sessions` returns in `sessions` / `persisted_sessions`.
 */
export interface RouteStamp {
  id: string;
  name: string;
  source: string;
  revision: number;
}

export interface HubSession {
  routing_preset?: RouteStamp | null;
  session_id: string;
  title: string | null;
  task: string | null;
  engine: string;
  agent_type: string | null;
  profile_id: string | null;
  model: string | null;
  effective_model: string | null;
  effective_model_label: string | null;
  effective_thinking_level: string | null;
  /** The login a v1 Hub gave the session; only its owner is told. */
  account?: string | null;
  cwd: string | null;
  status: string;
  end_reason: string | null;
  process_alive: boolean;
  turn_open: boolean;
  current_activity: string | null;
  step_count: number;
  created_at: number | null;
  updated_at: number | null;
  last_output_at: number | null;
  ended_at: number | null;
  archived_at?: number | null;
  pending_interaction: ConsolePendingInteraction | null;
  spawned_by?: SpawnedBy;
  git_root?: string | null;
  worktree_name?: string | null;
  git_project_root?: string | null;
  git_repo_label?: string | null;
  undelivered_count?: number;
  undelivered_since?: number | null;
  last_turn_error?: TurnError | null;
  last_turn_outcome?: string | null;
  last_turn_error_at?: number | null;
  queue?: QueueInfo | null;
  launch_pending?: boolean;
  approval_principle_group?: string | null;
  final_response_preview?: string | null;
  last_response?: string | null;
  /**
   * Wave 2 Slice 2B additions. Every one of them is optional on the wire: a hub started before this
   * bundle answers without them, and `normalizeSession` fills the neutral value a component may use.
   */
  /** The turn a steered message lands in; `null` when the hub does not report one. */
  turn_id?: string | null;
  /** Paths this session touched, newest last (file chips read this). */
  files_changed?: readonly string[];
  /** `/message` receipts, oldest first; one entry per `submit_id`. */
  steer_deliveries?: readonly SteerDelivery[];
  /** The engine's TUI is holding typed but unsubmitted input (Codex). */
  tui_draft_pending?: boolean | null;
  /** Opaque engine handle a resume needs; passed back untouched. */
  conversation_ref?: Record<string, unknown> | string | null;
  /** `false` means the engine says this session cannot be resumed; `null` is "not reported". */
  resumable?: boolean | null;
  resume_block_reason?: string | null;
  /** A record of the old version: it can be read and never continued. */
  read_only?: boolean;
  /** The client in charge; `null` when nobody is, or when the Hub does not say. */
  owner?: string | null;
  task_id?: string | null;
  /** Nobody is in charge and it waits for someone. `null`: this Hub cannot hand sessions over. */
  needs_takeover?: boolean | null;
  can_clear_draft?: boolean;
  /** The dispatch pauses that hold its next turn, in words. */
  paused_by?: readonly string[];
  approval_reviewer?: Record<string, unknown> | null;
  approval_reviewer_status?: ApprovalReviewerStatus | null;
  /** How much of the model's window this session fills; `null` when unmeasured. */
  context_window?: ContextWindowInfo | null;
  /**
   * `true` for a row that is already closed history: every `persisted_sessions` row, plus any live
   * row the hub reports with `archived_at`. It changes nothing about the row's own reading — it only
   * tells the attention zone that the session is over, so an old failure stops asking for a person.
   */
  archived?: boolean;
}

/** The concurrency block `/api/sessions` already carries (saved caps + live counts). */
export interface ConcurrencySnapshot {
  config?: Record<string, unknown>;
  usage?: Record<string, unknown>;
  [key: string]: unknown;
}

export interface RestartResult {
  restart_id: string;
  finished_at: string;
  target_count: number;
  restored_count: number;
  failed_count: number;
  skipped_count: number;
  failed_sessions: readonly { session_id: string; code: string }[];
}

/**
 * Doubao's one shared `doubao.exe --type=service` lost its dispatch/WS push and the CLIs fell back to
 * polling. `/api/sessions` carries it as `doubao_dispatch_degraded`, `null` while healthy (and again
 * as soon as the service logs `stage == "ready"`). The hub only reports it: `recovery_command` is a
 * string for a person to run when no Doubao task is active, never something the console executes.
 */
export interface DoubaoDispatchDegraded {
  degraded: true;
  /** `dispatch_lifecycle` (a native `cli_dispatch_lifecycle` event) or `objective_fallback`. */
  source: string;
  /** Epoch seconds, like every other hub timestamp; the console's per-incident dismissal key. */
  detected_at: number | null;
  detected_at_text: string;
  /** `stopped` / `failed` / `cleanup_failed` / `disabled` / `objective_fallback`. */
  stage: string;
  reason: string;
  worker: string;
  /** Live Doubao sessions (starting/running/waiting/recovering) that ride the shared service now. */
  affected_sessions: number;
  affected_session_ids: readonly string[];
  recovery_command: string;
}

/** `/api/sessions`: one envelope holds the whole console snapshot. */
export interface SessionsSnapshotEnvelope {
  global_seq: number;
  sessions: HubSession[];
  persisted_sessions: HubSession[];
  restart_result: RestartResult | null;
  archive_total: number;
  recent_events: unknown[];
  default_cwd: string;
  hub_port: number | null;
  concurrency: ConcurrencySnapshot | null;
  /** `null` when the hub is healthy or predates the field. */
  doubao_dispatch_degraded: DoubaoDispatchDegraded | null;
}

/** One archived session, as `/api/archive` and the Fleet archive list read it. */
export interface ArchiveRecord {
  session_id: string;
  profile_id?: string | null;
  profile_name?: string | null;
  engine?: string | null;
  kind?: string | null;
  title?: string | null;
  cwd?: string | null;
  last_task?: string | null;
  task_first_line?: string | null;
  effective_model?: string | null;
  effective_model_label: string | null;
  effective_thinking_level?: string | null;
  model_line?: string | null;
  status?: string | null;
  end_reason?: string | null;
  end_reason_label?: string | null;
  ended_at?: number | null;
  archived_at?: number | null;
  created_at?: number | null;
  exit_code?: number | null;
  step_count?: number | null;
  resume_count?: number | null;
  last_resumed_at?: number | null;
  conversation_ref?: unknown;
  /** `null` is "the hub did not say", which is not the same answer as `false`. */
  resumable?: boolean | null;
  resume_block_reason?: string | null;
  /** A record of the old version: it can be read and never continued. */
  read_only?: boolean;
  archived?: boolean;
  has_final_response?: boolean;
  /** Summary rows the sessions envelope still carries (older hubs) keep the raw caller record. */
  routing_preset?: RouteStamp | null;
  spawned_by_caller?: SpawnedBy | Record<string, unknown> | null;
  /** The last context-window reading the session had; `null` when it was never measured. */
  context_window?: ContextWindowInfo | null;
}

/** `/api/archive`: one page plus the filtered total. */
export interface ArchivePage {
  sessions: ArchiveRecord[];
  total: number;
  limit: number;
  offset: number;
}

/** A standing approval principle row (Settings / Approval Deck). */
export interface ApprovalPrincipleRow {
  principle_id: string;
  decision: 'permit' | 'forbid';
  subject_kind: string;
  subject_family: string;
  text: string;
  scope: string;
  created_at: number | null;
  updated_at?: number | null;
  session_id?: string | null;
  group?: string | null;
  active?: boolean;
}

// --------------------------------------------------------------------------------- views

/** How the Fleet rail buckets the active sessions. */
export type GroupByMode = 'project' | 'parent' | 'engine' | 'status' | 'none';

/** Row height of the Fleet list. */
export type FleetDensity = 'compact' | 'comfortable';

/** Which surface a workspace slot renders: the transcript, or the live terminal. */
export type SlotView = 'transcript' | 'terminal';

/** The two top-level views: the split workspace, or the read-only thumbnail wall. */
export type ViewMode = 'workspace' | 'wall';

/** Why a session sits in the pinned 需要处理 zone. Ordered: 1 is the most urgent. */
export type AttentionTier = 'escalated' | 'approval' | 'question' | 'undelivered' | 'error';

/** One pinned row: at most one per session, the highest tier that session qualifies for. */
export interface AttentionItem {
  sessionId: string;
  tier: AttentionTier;
  title: string;
  engine: string;
  status: string;
  /** The timestamp the tier is judged by (request time, undelivered onset, error time). */
  timestamp: number | null;
  /** The interaction this row answers; `null` for `undelivered` / `error`. */
  requestId: string | null;
  /** `approval_request` / `question` for the two request tiers, else `null`. */
  kind: 'approval_request' | 'question' | null;
  /** Never colour alone: the text tag that names the reason (原则建议 / 未送达 / …). */
  label: string;
  /** The command or question snippet the person has to read before acting. */
  ask: string;
  escalated: boolean;
  canRespond: boolean;
  waitingOn: ConsolePendingInteraction['waiting_on'];
}

/** One collapsible Fleet group. */
export interface FleetGroup {
  key: string;
  label: string;
  sessions: HubSession[];
  count: number;
  /** `true` for the completed bucket, which starts collapsed. */
  defaultCollapsed: boolean;
}

/** A wall section: the pinned attention block, or one Fleet group rendered as cards. */
export interface WallSection {
  key: string;
  kind: 'attention' | 'active' | 'queued' | 'completed';
  label: string;
  count: number;
  sessions: HubSession[];
  /** Tier per session id, for the cards' callout; `{}` outside the attention block. */
  attention: Record<string, AttentionItem>;
  defaultCollapsed: boolean;
}

/** Everything Fleet and the wall render from one pass over the session list. */
export interface FleetSections {
  /** Pinned, search-independent, never collapsible. */
  attention: AttentionItem[];
  attentionQueue: AttentionItem[];
  activeGroups: FleetGroup[];
  activeCount: number;
  queued: HubSession[];
  completed: HubSession[];
  completedGroup: FleetGroup;
  completedCollapsed: boolean;
  /** Attention first, then the grouped active/queued/completed sections — same search & grouping. */
  wallSections: WallSection[];
  /** Counts over the search-filtered active + queued + completed set (attention is its own count). */
  counts: {
    all: number;
    attention: number;
    active: number;
    queued: number;
    completed: number;
  };
  /** Sessions matching the search, before the active/queued/completed partition. */
  filteredCount: number;
}

/** The statuses that mean "this session is over"; `interrupted` is resumable and stays active. */
export const COMPLETED_STATUSES: readonly string[] = [
  'completed',
  'exited',
  'terminated',
  'crashed',
  'error',
  'failed',
];

/** The statuses a live/soon-live session may carry. */
export const LIVE_STATUSES: readonly string[] = [
  'starting',
  'running',
  'resumed',
  'waiting_parent',
  'interrupted',
  'recovering',
];

// ---------------------------------------------------------------------------- normalising

function str(value: unknown): string | null {
  return typeof value === 'string' ? value : null;
}

function num(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) ? value : null;
}

function bool(value: unknown): boolean {
  return value === true;
}

function record(value: unknown): Record<string, unknown> | null {
  return value && typeof value === 'object' && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : null;
}

/** A positive count, or 0 — `undelivered_count` arrives as null on older payloads. */
function count(value: unknown): number {
  const value2 = num(value);
  return value2 !== null && value2 > 0 ? Math.floor(value2) : 0;
}

function normalizePrinciples(raw: unknown): ActivePrincipleSet {
  const block = record(raw);
  const items: ActivePrinciple[] = [];
  const list = Array.isArray(block?.items) ? block.items : [];
  for (const entry of list) {
    const row = record(entry);
    if (!row) continue;
    items.push({
      principle_id: str(row.principle_id) ?? '',
      decision: row.decision === 'forbid' ? 'forbid' : 'permit',
      subject_kind: str(row.subject_kind) ?? '',
      subject_family: str(row.subject_family) ?? '',
      text: str(row.text) ?? '',
    });
  }
  const reported = num(block?.count);
  return {
    count: reported !== null && reported >= 0 ? Math.floor(reported) : items.length,
    items,
  };
}

/**
 * One pending interaction. Returns `null` for anything that is not a usable request — a string
 * `pending_interaction` from an old hub, or an object with no request id (the console cannot answer
 * a request it cannot name).
 */
export function normalizePendingInteraction(raw: unknown): ConsolePendingInteraction | null {
  const row = record(raw);
  if (!row) return null;
  const requestId = str(row.request_id);
  if (!requestId) return null;
  const kind = row.kind === 'question' ? 'question' : 'approval_request';
  const options = Array.isArray(row.options)
    ? row.options.map((option) => (typeof option === 'string' ? option : String(option ?? '')))
    : [];
  const rawActions = Array.isArray(row.option_actions) ? row.option_actions : null;
  const optionActions: OptionAction[] | null = rawActions
    ? rawActions.map((action) => {
      return action === 'approve_once' || action === 'approve_session' || action === 'deny'
        || action === 'deny_feedback' || action === 'other'
        ? action
        : 'other';
    })
    : null;
  const waiting = row.waiting_on;
  const waitingOn: ConsolePendingInteraction['waiting_on'] =
    waiting === 'parent' || waiting === 'reviewer' || waiting === 'confirmation'
      ? waiting
      : null;
  const reviewRow = record(row.review);
  const review: PendingReviewSummary | null = reviewRow
    ? {
      summary: str(reviewRow.summary) ?? '',
      suggestion: reviewRow.suggestion === 'deny' ? 'deny' : null,
      decision: str(reviewRow.decision),
      reason_code: str(reviewRow.reason_code),
    }
    : null;
  return {
    request_id: requestId,
    session_id: str(row.session_id) ?? '',
    engine: str(row.engine) ?? '',
    kind,
    title: str(row.title) ?? '',
    summary: str(row.summary) ?? '',
    prompt: str(row.prompt) ?? '',
    source: str(row.source) ?? '',
    ...(row.plain_answers === true ? { plain_answers: true } : {}),
    ...(row.free_answer === false ? { free_answer: false } : {}),
    ...(Array.isArray(row.facts) && row.facts.length ? { facts: row.facts.map((fact) => ({
      label: str(record(fact)?.label) ?? '', value: str(record(fact)?.value) ?? '',
    })) } : {}),
    ...(str(row.notice) ? { notice: str(row.notice)! } : {}),
    ...(str(row.evidence) ? { evidence: str(row.evidence)! } : {}),
    created_at: num(row.created_at) ?? 0,
    waiting_on: waitingOn,
    // An older hub sends no `can_respond`; a parent-owned request is answerable by definition.
    can_respond: row.can_respond === undefined
      ? (waitingOn === null || waitingOn === 'parent')
      : bool(row.can_respond),
    options,
    option_actions: optionActions,
    escalated_by_reviewer: bool(row.escalated_by_reviewer),
    escalation_reason: str(row.escalation_reason),
    gate_stage: str(row.gate_stage) ?? str(row.stage) ?? str(reviewRow?.stage),
    gate_detail: str(row.gate_detail),
    subject_kind: str(row.subject_kind),
    subject_family: str(row.subject_family),
    subject_summary: str(row.subject_summary),
    principle_required: bool(row.principle_required),
    active_principles: normalizePrinciples(row.active_principles),
    review,
  };
}

function normalizeRouteStamp(raw: unknown): RouteStamp | null {
  if (!raw || typeof raw !== 'object') return null;
  const { id, name, source, revision } = raw as Record<string, unknown>;
  if (typeof id !== 'string' || typeof name !== 'string' || typeof source !== 'string'
      || typeof revision !== 'number') return null;
  return { id, name, source, revision };
}

function normalizeSpawnedBy(raw: unknown): SpawnedBy {
  const row = record(raw);
  if (!row) return null;
  if (typeof row.session_id === 'string' && row.session_id) {
    return { session_id: row.session_id, title: str(row.title) };
  }
  if (row.process !== undefined || row.pid !== undefined) {
    return { process: str(row.process), pid: num(row.pid) };
  }
  return null;
}

/** A queue block; `null` when the session is not waiting for a slot. */
export function normalizeQueueInfo(raw: unknown): QueueInfo | null {
  const row = record(raw);
  if (!row) return null;
  const position = num(row.position);
  const queuedAt = num(row.queued_at);
  return {
    position: position !== null && position > 0 ? Math.floor(position) : 0,
    ahead: Math.max(0, Math.floor(num(row.ahead) ?? 0)),
    engine: str(row.engine) ?? '',
    group: str(row.group) ?? '',
    engine_limit: num(row.engine_limit),
    engine_active: Math.max(0, Math.floor(num(row.engine_active) ?? 0)),
    engine_queued: Math.max(0, Math.floor(num(row.engine_queued) ?? 0)),
    group_limit: num(row.group_limit),
    group_active: Math.max(0, Math.floor(num(row.group_active) ?? 0)),
    group_queued: Math.max(0, Math.floor(num(row.group_queued) ?? 0)),
    queued_at: queuedAt,
  };
}

function normalizeTurnError(raw: unknown): TurnError | null {
  const row = record(raw);
  if (!row) return null;
  const error: TurnError = {};
  if (typeof row.kind === 'string') error.kind = row.kind;
  if (typeof row.retryable === 'boolean') error.retryable = row.retryable;
  if (typeof row.message === 'string') error.message = row.message;
  return error;
}

const STEER_STATES: readonly SteerDeliveryState[] = [
  'pending',
  'landed',
  'acknowledged',
  'failed',
  'unconfirmed',
];

/**
 * One delivery receipt. `submit_id` is the only field a reader may rely on: without it two receipts
 * could not be the same send, so a receipt without one is dropped rather than shown twice. An
 * unknown state degrades to `unconfirmed` — the honest reading of "the hub said something we cannot
 * classify" — never to `landed`.
 */
export function normalizeSteerDelivery(raw: unknown): SteerDelivery | null {
  const row = record(raw);
  if (!row) return null;
  const submitId = str(row.submit_id);
  if (!submitId) return null;
  const state = STEER_STATES.includes(row.state as SteerDeliveryState)
    ? (row.state as SteerDeliveryState)
    : 'unconfirmed';
  return {
    submit_id: submitId,
    state,
    at: num(row.at),
    reason: str(row.reason),
    retryable: bool(row.retryable),
    recovery_required: bool(row.recovery_required),
    text: str(row.text),
  };
}

/**
 * How far a receipt has got, as an order that only ever moves forward. A `POST /message` that
 * resolves after the transcript poller already reported `acknowledged` carries the state it saw at
 * submit time (`pending`); letting it overwrite the newer proof would walk 已读 back to 发送中.
 */
const DELIVERY_RANK: Record<SteerDeliveryState, number> = {
  pending: 0,
  landed: 1,
  unconfirmed: 2,
  failed: 2,
  acknowledged: 3,
};

export function steerDeliveryRank(state: SteerDeliveryState): number {
  return DELIVERY_RANK[state] ?? 0;
}

/** A newer receipt usually arrives without `text`; the earlier one's copy must survive. */
function keepDeliveryText(next: SteerDelivery, before: SteerDelivery | undefined): SteerDelivery {
  if (!before) return next;
  if (next.text !== null && next.text !== undefined) return next;
  return { ...next, text: before.text ?? null };
}

/** Fold one receipt onto the row it belongs to, keeping the newer text but never the older state. */
function foldDelivery(next: SteerDelivery, before: SteerDelivery | undefined): SteerDelivery {
  const merged = keepDeliveryText(next, before);
  if (!before || steerDeliveryRank(next.state) >= steerDeliveryRank(before.state)) return merged;
  // The downgrade is refused, but the newer row may still carry the only copy of the text.
  return {
    ...merged,
    state: before.state,
    reason: before.reason ?? merged.reason,
    retryable: before.retryable,
    recovery_required: before.recovery_required || merged.recovery_required,
    at: merged.at ?? before.at,
  };
}

/** A receipt list, in arrival order, with duplicate `submit_id`s folded onto their newest row. */
export function normalizeSteerDeliveries(raw: unknown): SteerDelivery[] {
  if (!Array.isArray(raw)) return [];
  const out: SteerDelivery[] = [];
  const index = new Map<string, number>();
  for (const entry of raw) {
    const delivery = normalizeSteerDelivery(entry);
    if (!delivery) continue;
    const at = index.get(delivery.submit_id);
    if (at === undefined) {
      index.set(delivery.submit_id, out.length);
      out.push(delivery);
    } else {
      out[at] = foldDelivery(delivery, out[at]);
    }
  }
  return out;
}

/**
 * Fold a newer receipt list over an older one: the same `submit_id` is one delivery whose state the
 * late proof owns, and a receipt list that only carries the newest send never erases the history.
 * The state itself is monotonic (see `DELIVERY_RANK`), so a late `pending` can never undo 已读.
 */
export function mergeSteerDeliveries(
  previous: readonly SteerDelivery[],
  incoming: readonly SteerDelivery[],
): SteerDelivery[] {
  const merged = [...previous];
  const index = new Map(merged.map((delivery, position) => [delivery.submit_id, position]));
  for (const delivery of incoming) {
    const at = index.get(delivery.submit_id);
    if (at === undefined) {
      index.set(delivery.submit_id, merged.length);
      merged.push(delivery);
      continue;
    }
    merged[at] = foldDelivery(delivery, merged[at]);
  }
  return merged;
}

/** The paths a session changed. Strings only: an object shape belongs to the entry, not the row. */
function normalizeFilesChanged(raw: unknown): string[] {
  if (!Array.isArray(raw)) return [];
  const out: string[] = [];
  const seen = new Set<string>();
  for (const entry of raw) {
    const path = typeof entry === 'string'
      ? entry
      : str(record(entry)?.path) ?? str(record(entry)?.file);
    if (!path || seen.has(path)) continue;
    seen.add(path);
    out.push(path);
  }
  return out;
}

function normalizeOptionalBool(value: unknown): boolean | null {
  return typeof value === 'boolean' ? value : null;
}

function normalizeConversationRef(value: unknown): Record<string, unknown> | string | null {
  if (typeof value === 'string') return value || null;
  return record(value);
}

function normalizeReviewerStatus(raw: unknown): ApprovalReviewerStatus | null {
  const row = record(raw);
  if (!row) return null;
  const status: ApprovalReviewerStatus = {};
  if (typeof row.requested === 'boolean') status.requested = row.requested;
  if (typeof row.active === 'boolean') status.active = row.active;
  if (row.reason === null || typeof row.reason === 'string') status.reason = str(row.reason);
  return status;
}

/** The context window reading, or `null` when neither the used count nor the window is known. */
export function normalizeContextWindow(raw: unknown): ContextWindowInfo | null {
  const row = record(raw);
  if (!row) return null;
  const size = num(row.window_tokens);
  const windowTokens = size !== null && size > 0 ? size : null;
  const used = num(row.used_tokens);
  if (windowTokens === null && used === null) return null;
  const compactTokens = num(row.compact_tokens);
  return {
    engine: str(row.engine),
    model: str(row.model),
    used_tokens: used === null ? null : Math.max(0, Math.round(used)),
    window_tokens: windowTokens,
    compact_tokens: compactTokens !== null && compactTokens > 0 ? compactTokens : null,
    used_pct: num(row.used_pct),
    compact_pct: num(row.compact_pct),
    window_estimated: bool(row.window_estimated),
    awaiting_post_compact: bool(row.awaiting_post_compact),
    compacted: bool(row.compacted),
    source: str(row.source),
    estimated_note: str(row.estimated_note),
    updated_at: num(row.updated_at),
  };
}

/**
 * One session row. `session_id` is the only field a reader may rely on: everything else degrades to
 * a neutral default (`status` becomes `unknown`) instead of `undefined` leaking into a component.
 */
export function normalizeSession(raw: unknown): HubSession | null {
  const row = record(raw);
  if (!row) return null;
  const sessionId = str(row.session_id);
  if (!sessionId) return null;
  return {
    session_id: sessionId,
    title: str(row.title),
    task: str(row.task) ?? str(row.last_task),
    engine: str(row.engine) ?? str(row.kind) ?? '',
    agent_type: str(row.agent_type),
    profile_id: str(row.profile_id),
    model: str(row.model),
    effective_model: str(row.effective_model),
    effective_model_label: str(row.effective_model_label),
    effective_thinking_level: str(row.effective_thinking_level),
    account: str(row.account),
    cwd: str(row.cwd),
    status: str(row.status) ?? 'unknown',
    end_reason: str(row.end_reason),
    process_alive: row.process_alive === true,
    turn_open: bool(row.turn_open),
    current_activity: str(row.current_activity),
    step_count: count(row.step_count),
    created_at: num(row.created_at),
    updated_at: num(row.updated_at),
    last_output_at: num(row.last_output_at),
    ended_at: num(row.ended_at),
    archived_at: num(row.archived_at),
    pending_interaction: normalizePendingInteraction(row.pending_interaction),
    routing_preset: normalizeRouteStamp(row.routing_preset),
    spawned_by: normalizeSpawnedBy(row.spawned_by ?? row.spawned_by_caller),
    git_root: str(row.git_root),
    worktree_name: str(row.worktree_name),
    git_project_root: str(row.git_project_root),
    git_repo_label: str(row.git_repo_label),
    undelivered_count: count(row.undelivered_count),
    undelivered_since: num(row.undelivered_since),
    last_turn_error: normalizeTurnError(row.last_turn_error),
    last_turn_outcome: str(row.last_turn_outcome),
    last_turn_error_at: num(row.last_turn_error_at),
    queue: normalizeQueueInfo(row.queue),
    launch_pending: bool(row.launch_pending),
    approval_principle_group: str(row.approval_principle_group),
    final_response_preview: str(row.final_response_preview),
    last_response: str(row.last_response),
    turn_id: str(row.turn_id),
    files_changed: normalizeFilesChanged(row.files_changed),
    steer_deliveries: normalizeSteerDeliveries(row.steer_deliveries),
    tui_draft_pending: normalizeOptionalBool(row.tui_draft_pending),
    conversation_ref: normalizeConversationRef(row.conversation_ref),
    resumable: normalizeOptionalBool(row.resumable),
    resume_block_reason: str(row.resume_block_reason),
    approval_reviewer: record(row.approval_reviewer),
    approval_reviewer_status: normalizeReviewerStatus(row.approval_reviewer_status),
    context_window: normalizeContextWindow(row.context_window),
    // `archived_at: 0` is an older payload's "unknown", not the epoch, so only a positive stamp counts.
    archived: bool(row.archived) || (num(row.archived_at) ?? 0) > 0,
    read_only: bool(row.read_only),
    owner: str(row.owner),
    task_id: str(row.task_id),
    needs_takeover: normalizeOptionalBool(row.needs_takeover),
    can_clear_draft: bool(row.can_clear_draft),
    paused_by: Array.isArray(row.paused_by) ? row.paused_by.filter((entry): entry is string => typeof entry === 'string') : [],
  };
}

function sessionList(raw: unknown): HubSession[] {
  if (!Array.isArray(raw)) return [];
  const out: HubSession[] = [];
  for (const entry of raw) {
    const session = normalizeSession(entry);
    if (session) out.push(session);
  }
  return out;
}

function normalizeRestartResult(raw: unknown): RestartResult | null {
  const row = record(raw);
  const restartId = str(row?.restart_id);
  const finishedAt = str(row?.finished_at);
  if (!row || !restartId || !finishedAt) return null;
  const count = (value: unknown) => Math.max(0, Math.floor(num(value) ?? 0));
  return {
    restart_id: restartId,
    finished_at: finishedAt,
    target_count: count(row.target_count),
    restored_count: count(row.restored_count),
    failed_count: count(row.failed_count),
    skipped_count: count(row.skipped_count),
    failed_sessions: (Array.isArray(row.failed_sessions) ? row.failed_sessions : []).flatMap((raw) => {
      const entry = record(raw);
      const session_id = str(entry?.session_id);
      const code = str(entry?.code);
      return session_id && code ? [{ session_id, code }] : [];
    }),
  };
}

/** `null` unless the hub reports `degraded: true`; every other field falls back to a neutral value. */
export function normalizeDoubaoDispatchDegraded(raw: unknown): DoubaoDispatchDegraded | null {
  const row = record(raw);
  if (!row || row.degraded !== true) return null;
  const ids = Array.isArray(row.affected_session_ids)
    ? row.affected_session_ids.filter((id): id is string => typeof id === 'string' && id !== '')
    : [];
  const count = num(row.affected_sessions);
  return {
    degraded: true,
    source: str(row.source) ?? 'dispatch_lifecycle',
    detected_at: num(row.detected_at),
    detected_at_text: str(row.detected_at_text) ?? '',
    stage: str(row.stage) ?? '',
    reason: str(row.reason) ?? '',
    worker: str(row.worker) ?? '',
    affected_sessions: Math.max(0, Math.floor(count ?? ids.length)),
    affected_session_ids: ids,
    recovery_command: str(row.recovery_command) ?? '',
  };
}

/**
 * `/api/sessions`. Live views come first, then persisted rows that are not already in the list (a
 * persisted row for a running session would otherwise shadow it and hide its live status).
 *
 * Every row that only exists in `persisted_sessions` is closed history — the hub cannot close it
 * again — so it is stamped `archived: true` here, once, where the two lists are split. A row that
 * appears in both lists keeps its live reading (`archived: false`) because live wins the dedupe.
 */
export function normalizeSessionsSnapshot(raw: unknown): SessionsSnapshotEnvelope {
  const row = record(raw) ?? {};
  const live = sessionList(row.sessions);
  const seen = new Set(live.map((session) => session.session_id));
  const persisted: HubSession[] = [];
  for (const session of sessionList(row.persisted_sessions)) {
    if (seen.has(session.session_id)) continue;
    seen.add(session.session_id);
    persisted.push({ ...session, archived: true });
  }
  return {
    global_seq: Math.max(0, Math.floor(num(row.global_seq) ?? 0)),
    sessions: live,
    persisted_sessions: persisted,
    restart_result: normalizeRestartResult(row.restart_result),
    archive_total: Math.max(0, Math.floor(num(row.archive_total) ?? 0)),
    recent_events: Array.isArray(row.recent_events) ? row.recent_events : [],
    default_cwd: str(row.default_cwd) ?? '',
    hub_port: num(row.hub_port),
    concurrency: record(row.concurrency),
    doubao_dispatch_degraded: normalizeDoubaoDispatchDegraded(row.doubao_dispatch_degraded),
  };
}

/** One archive row; `session_id` is required, every other field is presentation sugar. */
export function normalizeArchiveRecord(raw: unknown): ArchiveRecord | null {
  const row = record(raw);
  if (!row) return null;
  const sessionId = str(row.session_id);
  if (!sessionId) return null;
  return {
    session_id: sessionId,
    profile_id: str(row.profile_id),
    profile_name: str(row.profile_name),
    engine: str(row.engine),
    kind: str(row.kind),
    title: str(row.title),
    cwd: str(row.cwd),
    last_task: str(row.last_task),
    task_first_line: str(row.task_first_line),
    effective_model: str(row.effective_model),
    effective_model_label: str(row.effective_model_label),
    effective_thinking_level: str(row.effective_thinking_level),
    model_line: str(row.model_line),
    status: str(row.status),
    end_reason: str(row.end_reason),
    end_reason_label: str(row.end_reason_label),
    ended_at: num(row.ended_at),
    archived_at: num(row.archived_at),
    created_at: num(row.created_at),
    exit_code: num(row.exit_code),
    step_count: num(row.step_count),
    resume_count: num(row.resume_count),
    last_resumed_at: num(row.last_resumed_at),
    conversation_ref: row.conversation_ref ?? null,
    resumable: normalizeOptionalBool(row.resumable),
    resume_block_reason: str(row.resume_block_reason),
    read_only: bool(row.read_only),
    archived: bool(row.archived) || num(row.archived_at) !== null,
    has_final_response: bool(row.has_final_response),
    routing_preset: normalizeRouteStamp(row.routing_preset),
    spawned_by_caller: normalizeSpawnedBy(row.spawned_by ?? row.spawned_by_caller),
    context_window: normalizeContextWindow(row.context_window),
  };
}

/** `/api/archive`: tolerate a missing total by falling back to the page length. */
export function normalizeArchivePage(raw: unknown): ArchivePage {
  const row = record(raw) ?? {};
  const sessions: ArchiveRecord[] = [];
  for (const entry of Array.isArray(row.sessions) ? row.sessions : []) {
    const record2 = normalizeArchiveRecord(entry);
    if (record2) sessions.push(record2);
  }
  return {
    sessions,
    total: Math.max(0, Math.floor(num(row.total) ?? sessions.length)),
    limit: Math.max(1, Math.floor(num(row.limit) ?? 50)),
    offset: Math.max(0, Math.floor(num(row.offset) ?? 0)),
  };
}
