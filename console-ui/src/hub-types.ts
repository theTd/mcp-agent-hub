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

/**
 * One session row: a live shell, a queued launch, or a persisted record folded into the same shape.
 * The list is exactly what `/api/sessions` returns in `sessions` / `persisted_sessions`.
 */
export interface HubSession {
  session_id: string;
  title: string | null;
  task: string | null;
  engine: string;
  agent_type: string | null;
  profile_id: string | null;
  model: string | null;
  effective_model: string | null;
  effective_thinking_level: string | null;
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
  pending_interaction: ConsolePendingInteraction | null;
  spawned_by?: SpawnedBy;
  git_root?: string | null;
  worktree_name?: string | null;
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
}

/** The concurrency block `/api/sessions` already carries (saved caps + live counts). */
export interface ConcurrencySnapshot {
  config?: Record<string, unknown>;
  usage?: Record<string, unknown>;
  [key: string]: unknown;
}

/** `/api/sessions`: one envelope holds the whole console snapshot. */
export interface SessionsSnapshotEnvelope {
  global_seq: number;
  sessions: HubSession[];
  persisted_sessions: HubSession[];
  archive_total: number;
  recent_events: unknown[];
  default_cwd: string;
  hub_port: number | null;
  concurrency: ConcurrencySnapshot | null;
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
  resumable?: boolean;
  resume_block_reason?: string | null;
  archived?: boolean;
  has_final_response?: boolean;
  /** Summary rows the sessions envelope still carries (older hubs) keep the raw caller record. */
  spawned_by_caller?: SpawnedBy | Record<string, unknown> | null;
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
    gate_stage: str(row.gate_stage),
    gate_detail: str(row.gate_detail),
    subject_kind: str(row.subject_kind),
    subject_family: str(row.subject_family),
    subject_summary: str(row.subject_summary),
    principle_required: bool(row.principle_required),
    active_principles: normalizePrinciples(row.active_principles),
    review,
  };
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
    effective_thinking_level: str(row.effective_thinking_level),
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
    pending_interaction: normalizePendingInteraction(row.pending_interaction),
    spawned_by: normalizeSpawnedBy(row.spawned_by ?? row.spawned_by_caller),
    git_root: str(row.git_root),
    worktree_name: str(row.worktree_name),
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

/**
 * `/api/sessions`. Live views come first, then persisted rows that are not already in the list (a
 * persisted row for a running session would otherwise shadow it and hide its live status).
 */
export function normalizeSessionsSnapshot(raw: unknown): SessionsSnapshotEnvelope {
  const row = record(raw) ?? {};
  const live = sessionList(row.sessions);
  const seen = new Set(live.map((session) => session.session_id));
  const persisted: HubSession[] = [];
  for (const session of sessionList(row.persisted_sessions)) {
    if (seen.has(session.session_id)) continue;
    seen.add(session.session_id);
    persisted.push(session);
  }
  return {
    global_seq: Math.max(0, Math.floor(num(row.global_seq) ?? 0)),
    sessions: live,
    persisted_sessions: persisted,
    archive_total: Math.max(0, Math.floor(num(row.archive_total) ?? 0)),
    recent_events: Array.isArray(row.recent_events) ? row.recent_events : [],
    default_cwd: str(row.default_cwd) ?? '',
    hub_port: num(row.hub_port),
    concurrency: record(row.concurrency),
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
    resumable: bool(row.resumable),
    resume_block_reason: str(row.resume_block_reason),
    archived: bool(row.archived) || num(row.archived_at) !== null,
    has_final_response: bool(row.has_final_response),
    spawned_by_caller: normalizeSpawnedBy(row.spawned_by ?? row.spawned_by_caller),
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
