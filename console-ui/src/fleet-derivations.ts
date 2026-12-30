/**
 * Pure derivations for the Wave 1 Fleet rail, the pinned 需要处理 zone, the attention pill and the
 * read-only wall.
 *
 * Nothing in this module reads the DOM, the clock or a store: every function maps a session list (plus
 * the Fleet's filter state) to a plain value. That is what lets the rail, the wall, the pill and the
 * `[` / `]` queue all agree on one ordering instead of each re-sorting the list their own way.
 */
import { COMPLETED_STATUSES } from './hub-types';
import type {
  AttentionItem,
  AttentionTier,
  FleetGroup,
  FleetSections,
  GroupByMode,
  HubSession,
  WallSection,
} from './hub-types';

// ------------------------------------------------------------------------------- engines

/** Two letters is all a 28px row can carry; the full name stays in the badge's `title`. */
const ENGINE_CODES: Readonly<Record<string, string>> = {
  codex: 'cx',
  claude: 'cl',
  doubao: 'db',
  agy: 'ag',
  omp: 'om',
  kimi: 'km',
  pwsh: 'ps',
};

const ENGINE_LABELS: Readonly<Record<string, string>> = {
  codex: 'Codex',
  claude: 'Claude',
  doubao: '豆包',
  agy: 'AGY',
  omp: 'OMP',
  kimi: 'Kimi',
  pwsh: 'PowerShell',
};

function text(value: string | null | undefined): string {
  return typeof value === 'string' ? value.trim() : '';
}

/** `codex → cx`. Unknown engines keep their first two characters; empty stays empty. */
export function engineCode(engine: string | null | undefined): string {
  const key = text(engine).toLowerCase();
  if (!key) return '';
  return ENGINE_CODES[key] ?? key.slice(0, 2);
}

/** The engine's display name; an unknown engine reads as its own id. */
export function engineLabel(engine: string | null | undefined): string {
  const key = text(engine).toLowerCase();
  if (!key) return '未知引擎';
  return ENGINE_LABELS[key] ?? key;
}

// ------------------------------------------------------------------------------- time

function wholeSeconds(sec: number | null | undefined): number {
  return typeof sec === 'number' && Number.isFinite(sec) && sec > 0 ? Math.floor(sec) : 0;
}

/**
 * A compact `tabular-nums` duration: `45s` · `5m` · `1h04` · `3d`. Hours keep their minutes so two
 * rows an hour apart never look identical.
 */
export function formatDuration(sec: number | null | undefined): string {
  const value = wholeSeconds(sec);
  if (value < 60) return `${value}s`;
  const minutes = Math.floor(value / 60);
  if (minutes < 60) return `${minutes}m`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return `${hours}h${String(minutes % 60).padStart(2, '0')}`;
  return `${Math.floor(hours / 24)}d`;
}

/**
 * The same ladder for "how long has this been waiting": `45s` · `5m` · `1h04` · `3d` · `2w`.
 * Weeks are the only place age reads differently from duration — a 30-day runtime is still `30d`.
 */
export function formatAge(sec: number | null | undefined): string {
  const value = wholeSeconds(sec);
  if (value < 60) return `${value}s`;
  const minutes = Math.floor(value / 60);
  if (minutes < 60) return `${minutes}m`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return `${hours}h${String(minutes % 60).padStart(2, '0')}`;
  const days = Math.floor(hours / 24);
  if (days < 7) return `${days}d`;
  return `${Math.floor(days / 7)}w`;
}

function firstLine(value: string | null | undefined): string {
  for (const line of String(value ?? '').split(/\r?\n/)) {
    const trimmed = line.trim();
    if (trimmed) return trimmed;
  }
  return '';
}

/** What a row shows as its name: the title, else the task's first line, else the id. */
export function sessionLabel(session: HubSession): string {
  const title = text(session.title);
  if (title) return title;
  const task = firstLine(session.task);
  if (task) return task.length > 60 ? `${task.slice(0, 59).trimEnd()}…` : task;
  return session.session_id.slice(0, 12);
}

const STATUS_LABELS: Readonly<Record<string, string>> = {
  idle: '待命',
  starting: '启动中',
  running: '运行中',
  resumed: '已恢复',
  waiting_parent: '等待主 Agent',
  interrupted: '已中断',
  recovering: '恢复中',
  queued: '排队中',
  completed: '已完成',
  exited: '已退出',
  terminated: '已终止',
  crashed: '异常退出',
  error: '错误',
  failed: '失败',
};

/** The console's word for a status; unknown statuses pass through instead of reading "未知". */
export function statusLabel(status: string | null | undefined): string {
  const key = text(status);
  if (!key) return '未知';
  return STATUS_LABELS[key] ?? key;
}

export type StatusTone = 'run' | 'warning' | 'danger' | 'done' | 'muted';

/** The four-word tone vocabulary the rail and the wall share; never colour alone, always with a word. */
export function statusTone(status: string | null | undefined): StatusTone {
  const key = text(status);
  if (key === 'crashed' || key === 'error' || key === 'failed') return 'danger';
  if (key === 'waiting_parent' || key === 'interrupted') return 'warning';
  if (key === 'terminated' || key === 'completed' || key === 'exited') return 'done';
  if (key === 'starting' || key === 'running' || key === 'resumed' || key === 'recovering') return 'run';
  return 'muted';
}

function clip(value: string, max = 120): string {
  const flat = value.replace(/\s+/g, ' ').trim();
  return flat.length > max ? `${flat.slice(0, max - 1).trimEnd()}…` : flat;
}

// ---------------------------------------------------------------------------- attention

const TIER_RANK: Readonly<Record<AttentionTier, number>> = {
  escalated: 1,
  approval: 2,
  question: 3,
  undelivered: 4,
  error: 5,
};

const TIER_LABELS: Readonly<Record<AttentionTier, string>> = {
  escalated: '原则建议',
  approval: '待批准',
  question: '待回复',
  undelivered: '未送达',
  error: '异常',
};

/** A timestamp that exists, or `null`; `0` from an old payload is "unknown", not 1970. */
function stamp(value: number | null | undefined): number | null {
  return typeof value === 'number' && Number.isFinite(value) && value > 0 ? value : null;
}

function firstStamp(...values: Array<number | null | undefined>): number | null {
  for (const value of values) {
    const found = stamp(value);
    if (found !== null) return found;
  }
  return null;
}

/**
 * Statuses and end reasons that mean the session is over for good. Once a row is here, nothing on it
 * can still be answered or retried from the console, so an earlier failed turn is history, not work.
 */
const ENDED_STATUSES: ReadonlySet<string> = new Set(['terminated', 'exited']);

const ENDED_END_REASONS: ReadonlySet<string> = new Set([
  'terminated',
  'aborted',
  'user_closed',
  'auto_cleanup',
]);

/**
 * `true` once the session can no longer change: an archived history row (`persisted_sessions`, or a
 * live row carrying `archived_at`), or a row the hub reports as terminated/exited. Such a row must
 * never sit in 需要处理 — a crash from an hour ago on a closed session is not something to act on.
 */
export function isClosedSession(session: HubSession): boolean {
  if (session.archived === true) return true;
  if (ENDED_STATUSES.has(text(session.status))) return true;
  return ENDED_END_REASONS.has(text(session.end_reason));
}

/**
 * The tier a session qualifies for, if any. One session, one row: the highest tier wins so a session
 * with an escalated approval never also shows as a generic "undelivered".
 */
export function deriveAttentionItem(session: HubSession): AttentionItem | null {
  // A closed session has no one left to answer: no stale error, no stale undelivered output, no
  // request the hub can no longer accept an answer for. Live, open rows keep every existing rule.
  if (isClosedSession(session)) return null;

  const pending = session.pending_interaction;
  const base = {
    sessionId: session.session_id,
    title: sessionLabel(session),
    engine: session.engine,
    status: session.status,
    escalated: false,
    canRespond: false,
    waitingOn: pending?.waiting_on ?? null,
  } satisfies Omit<AttentionItem, 'tier' | 'timestamp' | 'requestId' | 'kind' | 'label' | 'ask'>;

  if (pending) {
    // `waiting_on` is the authority; an older payload that omits it still counts as parent-owned
    // only when it also says the console may answer.
    const parentOwned = pending.waiting_on === 'parent'
      || (pending.waiting_on === null && pending.can_respond);
    const answerable = pending.can_respond && parentOwned;
    if (
      pending.kind === 'approval_request'
      && answerable
      && pending.waiting_on === 'parent'
      && pending.escalated_by_reviewer
    ) {
      return {
        ...base,
        tier: 'escalated',
        timestamp: firstStamp(pending.created_at),
        requestId: pending.request_id,
        kind: 'approval_request',
        label: TIER_LABELS.escalated,
        ask: clip(pending.summary || pending.prompt || pending.title || session.current_activity || ''),
        escalated: true,
        canRespond: true,
      };
    }
    if (pending.kind === 'approval_request' && answerable) {
      return {
        ...base,
        tier: 'approval',
        timestamp: firstStamp(pending.created_at),
        requestId: pending.request_id,
        kind: 'approval_request',
        label: TIER_LABELS.approval,
        ask: clip(pending.summary || pending.prompt || pending.title || session.current_activity || ''),
        canRespond: true,
      };
    }
    if (pending.kind === 'question' && answerable) {
      return {
        ...base,
        tier: 'question',
        timestamp: firstStamp(pending.created_at),
        requestId: pending.request_id,
        kind: 'question',
        label: TIER_LABELS.question,
        ask: clip(pending.prompt || pending.summary || pending.title || session.current_activity || ''),
        canRespond: true,
      };
    }
  }

  if ((session.undelivered_count ?? 0) > 0) {
    return {
      ...base,
      tier: 'undelivered',
      timestamp: firstStamp(session.undelivered_since, session.ended_at, session.created_at),
      requestId: null,
      kind: null,
      label: TIER_LABELS.undelivered,
      ask: clip(session.final_response_preview || session.last_response || '有输出尚未送达主 Agent'),
    };
  }

  const crashed = session.status === 'crashed' || session.end_reason === 'crashed';
  const failed = session.status === 'error'
    || session.status === 'failed'
    || session.last_turn_outcome === 'error'
    || Boolean(session.last_turn_error);
  // A plain `aborted` is a person's own choice, not something that needs attention.
  if (crashed || failed) {
    return {
      ...base,
      tier: 'error',
      timestamp: crashed
        ? firstStamp(session.ended_at, session.last_turn_error_at, session.created_at)
        : firstStamp(session.last_turn_error_at, session.ended_at, session.created_at),
      requestId: null,
      kind: null,
      label: TIER_LABELS.error,
      ask: clip(session.last_turn_error?.message || session.end_reason || session.current_activity || '会话异常结束'),
    };
  }

  return null;
}

function compareAttention(left: AttentionItem, right: AttentionItem): number {
  const byTier = TIER_RANK[left.tier] - TIER_RANK[right.tier];
  if (byTier) return byTier;
  const leftAt = left.timestamp;
  const rightAt = right.timestamp;
  if (leftAt === null && rightAt !== null) return 1;
  if (leftAt !== null && rightAt === null) return -1;
  if (leftAt !== null && rightAt !== null && leftAt !== rightAt) return leftAt - rightAt;
  return left.sessionId.localeCompare(right.sessionId);
}

/** Deduplicated per session (`session_id` first occurrence wins), then tier → oldest → id. */
export function deriveAttentionItems(sessions: readonly HubSession[]): AttentionItem[] {
  const seen = new Set<string>();
  const items: AttentionItem[] = [];
  for (const session of sessions) {
    if (seen.has(session.session_id)) continue;
    seen.add(session.session_id);
    const item = deriveAttentionItem(session);
    if (item) items.push(item);
  }
  return items.sort(compareAttention);
}

/**
 * The parent-actionable queue behind `[` / `]` and the Deck's `k / N`: only requests that can be
 * answered here and now, in the same order as the pinned list.
 */
export function deriveAttentionQueue(items: readonly AttentionItem[]): AttentionItem[] {
  return items.filter((item) => (
    (item.tier === 'escalated' || item.tier === 'approval' || item.tier === 'question')
    && Boolean(item.requestId)
  ));
}

// ---------------------------------------------------------------------------- fleet groups

/** Everything the rail's toolbar holds; the wall echoes the same query and grouping. */
export interface FleetFilterState {
  query?: string | null;
  groupBy?: GroupByMode | null;
  collapsedGroups?: Readonly<Record<string, boolean>> | null;
}

const GROUP_BY_MODES: readonly GroupByMode[] = ['project', 'parent', 'engine', 'status', 'none'];

/** The two synthesised buckets that are not a real session group key. */
export const QUEUED_GROUP_KEY = '__queued__';
export const COMPLETED_GROUP_KEY = '__completed__';

/**
 * Groups that start collapsed. `FleetRail` renders from this set and `hub-store.toggleGroupCollapsed`
 * flips the same value, so a group that looks collapsed is also collapsed for the first click.
 */
export const DEFAULT_COLLAPSED_GROUPS: ReadonlySet<string> = new Set([
  QUEUED_GROUP_KEY,
  COMPLETED_GROUP_KEY,
]);

/** The effective collapsed state: an explicit preference wins, otherwise the shared default. */
export function isGroupCollapsed(
  collapsed: Readonly<Record<string, boolean>> | null | undefined,
  key: string,
): boolean {
  const explicit = collapsed?.[key];
  return explicit === undefined ? DEFAULT_COLLAPSED_GROUPS.has(key) : explicit;
}

function resolveGroupBy(value: GroupByMode | null | undefined): GroupByMode {
  return value && GROUP_BY_MODES.includes(value) ? value : 'project';
}

function folderBase(cwd: string | null | undefined): string {
  const parts = String(cwd ?? '').split(/[\\/]+/).filter(Boolean);
  return parts.length ? (parts[parts.length - 1] ?? '') : '';
}

function spawnedByLabel(session: HubSession): string {
  const spawned = session.spawned_by;
  if (!spawned) return '';
  if ('session_id' in spawned) return text(spawned.title) || spawned.session_id;
  const process = text(spawned.process);
  if (process && spawned.pid !== null && spawned.pid !== undefined) return `${process} (${spawned.pid})`;
  if (process) return process;
  if (spawned.pid !== null && spawned.pid !== undefined) return `进程 (${spawned.pid})`;
  return '';
}

type GroupIdentity = { key: string; label: string; disambiguator?: string };

function normalizePathKey(path: string): string {
  const value = path.trim().replace(/\\/g, '/').toLowerCase();
  const base = value.replace(/\/+$/, '');
  if (!base) return '/';
  return /^[a-z]:$/.test(base) && value.endsWith('/') ? base + '/' : base;
}

function parentFolderBase(path: string): string {
  const parts = path.split(/[\\/]+/).filter(Boolean);
  return parts[parts.length - 2] ?? '';
}

function projectGroup(session: HubSession): GroupIdentity {
  const project = text(session.git_project_root);
  const repo = text(session.git_repo_label);
  // Older hubs only share a repository label across linked checkouts.
  if (!project && repo) return { key: 'repo:' + repo.toLowerCase(), label: repo };
  const root = project || text(session.git_root) || text(session.cwd);
  if (!root) return { key: '__other__', label: '未分组' };
  return {
    key: (project ? 'git:' : 'path:') + normalizePathKey(root),
    label: repo || folderBase(root) || '未分组',
    disambiguator: parentFolderBase(root),
  };
}

function parentGroup(session: HubSession): { key: string; label: string } {
  const spawned = session.spawned_by;
  if (!spawned) return { key: '__root__', label: '控制台直接启动' };
  if ('session_id' in spawned) {
    return { key: spawned.session_id, label: text(spawned.title) || spawned.session_id };
  }
  return {
    key: `proc:${text(spawned.process)}:${spawned.pid ?? ''}`,
    label: spawnedByLabel(session) || '外部进程',
  };
}

function statusBucket(session: HubSession): string {
  if (
    session.pending_interaction
    || session.status === 'waiting_parent'
    || session.status === 'interrupted'
  ) {
    return '等待处理';
  }
  if (
    session.status === 'starting'
    || session.status === 'recovering'
    || session.launch_pending
  ) {
    return '启动中';
  }
  return '运行中';
}

const STATUS_BUCKET_RANK: Readonly<Record<string, number>> = {
  等待处理: 0,
  运行中: 1,
  启动中: 2,
};

function groupOf(session: HubSession, groupBy: GroupByMode): GroupIdentity {
  if (groupBy === 'none') return { key: '__all__', label: '全部会话' };
  if (groupBy === 'parent') return parentGroup(session);
  if (groupBy === 'engine') {
    const engine = text(session.engine);
    return { key: engine || 'unknown', label: engineLabel(engine) };
  }
  if (groupBy === 'status') {
    const bucket = statusBucket(session);
    return { key: bucket, label: bucket };
  }
  return projectGroup(session);
}

function createdAt(session: HubSession): number {
  return firstStamp(session.created_at) ?? 0;
}

function compareCreated(left: HubSession, right: HubSession): number {
  const delta = createdAt(right) - createdAt(left);
  if (delta) return delta;
  return left.session_id.localeCompare(right.session_id);
}

function completedAt(session: HubSession): number {
  return firstStamp(session.ended_at, session.archived_at, session.created_at) ?? 0;
}

function compareCompleted(left: HubSession, right: HubSession): number {
  return completedAt(right) - completedAt(left) || left.session_id.localeCompare(right.session_id);
}

function compareQueued(left: HubSession, right: HubSession): number {
  const leftAt = firstStamp(left.queue?.queued_at, left.created_at) ?? 0;
  const rightAt = firstStamp(right.queue?.queued_at, right.created_at) ?? 0;
  if (leftAt !== rightAt) return leftAt - rightAt;
  return left.session_id.localeCompare(right.session_id);
}

function matchesQuery(session: HubSession, needle: string): boolean {
  if (!needle) return true;
  const haystack = [
    session.title,
    session.task,
    session.session_id,
    session.engine,
    session.profile_id,
    session.model,
    session.effective_model,
    session.effective_model_label,
    session.effective_thinking_level,
    session.cwd,
    session.git_project_root,
    session.git_repo_label,
    session.worktree_name,
    session.status,
    spawnedByLabel(session),
  ]
    .map((value) => text(value))
    .join(' ')
    .toLowerCase();
  return haystack.includes(needle);
}

function isQueued(session: HubSession): boolean {
  return session.status === 'queued' || Boolean(session.queue);
}

function isCompleted(session: HubSession): boolean {
  return COMPLETED_STATUSES.includes(session.status);
}

/** The wall's cards must each appear once, so a session pinned above is not repeated below. */
function withoutSeen(
  sessions: readonly HubSession[],
  seen: ReadonlySet<string>,
): HubSession[] {
  return sessions.filter((session) => !seen.has(session.session_id));
}

function groupActive(
  sessions: readonly HubSession[],
  groupBy: GroupByMode,
): FleetGroup[] {
  const buckets = new Map<string, FleetGroup & GroupIdentity>();
  for (const session of sessions) {
    const identity = groupOf(session, groupBy);
    const { key } = identity;
    let group = buckets.get(key);
    if (!group) {
      group = { ...identity, sessions: [], count: 0, defaultCollapsed: false };
      buckets.set(key, group);
    }
    group.sessions.push(session);
    group.count += 1;
  }
  const groups = [...buckets.values()];
  if (groupBy === 'project') {
    const counts = new Map<string, number>();
    for (const { label } of groups) counts.set(label, (counts.get(label) ?? 0) + 1);
    for (const group of groups) {
      if (group.disambiguator && (counts.get(group.label) ?? 0) > 1) {
        group.label += ` (${group.disambiguator})`;
      }
    }
  }
  for (const group of groups) group.sessions.sort(compareCreated);
  groups.sort((left, right) => {
    const leftRank = groupBy === 'status' ? (STATUS_BUCKET_RANK[left.label] ?? 9) : 0;
    const rightRank = groupBy === 'status' ? (STATUS_BUCKET_RANK[right.label] ?? 9) : 0;
    if (leftRank !== rightRank) return leftRank - rightRank;
    const leftAt = Math.max(...left.sessions.map(createdAt), 0);
    const rightAt = Math.max(...right.sessions.map(createdAt), 0);
    if (leftAt !== rightAt) return rightAt - leftAt;
    return left.label.localeCompare(right.label, 'zh-CN');
  });
  return groups;
}

/**
 * One pass over the session list: the pinned attention items, the grouped active sessions, the queue,
 * the completed bucket, and the wall's sections. The search filter never touches the attention zone.
 */
export function deriveFleetSections(
  sessions: readonly HubSession[],
  filterState: FleetFilterState = {},
): FleetSections {
  const unique = new Map<string, HubSession>();
  for (const session of sessions) {
    if (!unique.has(session.session_id)) unique.set(session.session_id, session);
  }
  const all = [...unique.values()];
  const groupBy = resolveGroupBy(filterState.groupBy);
  const needle = text(filterState.query ?? '').toLowerCase();

  const attention = deriveAttentionItems(all);
  const attentionQueue = deriveAttentionQueue(attention);

  const filtered = all.filter((session) => matchesQuery(session, needle));

  const queued = filtered.filter(isQueued).sort(compareQueued);
  const completed = filtered.filter((session) => !isQueued(session) && isCompleted(session)).sort(compareCompleted);
  const active = filtered
    .filter((session) => !isQueued(session) && !isCompleted(session))
    .sort(compareCreated);

  const activeGroups = groupActive(active, groupBy);
  const completedGroup: FleetGroup = {
    key: COMPLETED_GROUP_KEY,
    label: '已完成',
    sessions: completed,
    count: completed.length,
    defaultCollapsed: true,
  };
  const collapsed = filterState.collapsedGroups ?? {};
  // Only an explicit `false` opens a default-closed bucket: untouched, it starts collapsed.
  const completedCollapsed = isGroupCollapsed(collapsed, COMPLETED_GROUP_KEY);

  const attentionSessions: HubSession[] = [];
  for (const item of attention) {
    const session = unique.get(item.sessionId);
    if (session) attentionSessions.push(session);
  }
  const pinned = new Set(attentionSessions.map((session) => session.session_id));
  const attentionMap = Object.fromEntries(attention.map((item) => [item.sessionId, item]));

  const wallSections: WallSection[] = [];
  if (attentionSessions.length) {
    wallSections.push({
      key: '__attention__',
      kind: 'attention',
      label: '需要处理',
      count: attentionSessions.length,
      sessions: attentionSessions,
      attention: attentionMap,
      defaultCollapsed: false,
    });
  }
  for (const group of activeGroups) {
    const rows = withoutSeen(group.sessions, pinned);
    if (!rows.length) continue;
    wallSections.push({
      key: group.key,
      kind: 'active',
      label: group.label,
      count: rows.length,
      sessions: rows,
      attention: attentionMap,
      defaultCollapsed: false,
    });
  }
  const queuedRows = withoutSeen(queued, pinned);
  if (queuedRows.length) {
    wallSections.push({
      key: QUEUED_GROUP_KEY,
      kind: 'queued',
      label: '排队中',
      count: queuedRows.length,
      sessions: queuedRows,
      attention: attentionMap,
      defaultCollapsed: false,
    });
  }
  const completedRows = withoutSeen(completed, pinned);
  if (completedRows.length) {
    wallSections.push({
      key: COMPLETED_GROUP_KEY,
      kind: 'completed',
      label: '已完成',
      count: completedRows.length,
      sessions: completedRows,
      attention: attentionMap,
      defaultCollapsed: true,
    });
  }

  const activeCount = active.length;
  return {
    attention,
    attentionQueue,
    activeGroups,
    activeCount,
    queued,
    completed,
    completedGroup,
    completedCollapsed,
    wallSections,
    counts: {
      all: activeCount + queued.length + completed.length,
      attention: attention.length,
      active: activeCount,
      queued: queued.length,
      completed: completed.length,
    },
    filteredCount: filtered.length,
  };
}

/** The Fleet list flattened for range selection and `Alt+Arrow` stepping: visual order, no repeats. */
export function flattenFleetOrder(sections: FleetSections): string[] {
  const order: string[] = [];
  const seen = new Set<string>();
  const push = (session: HubSession): void => {
    if (seen.has(session.session_id)) return;
    seen.add(session.session_id);
    order.push(session.session_id);
  };
  for (const item of sections.attention) {
    if (seen.has(item.sessionId)) continue;
    seen.add(item.sessionId);
    order.push(item.sessionId);
  }
  for (const group of sections.activeGroups) for (const session of group.sessions) push(session);
  for (const session of sections.queued) push(session);
  for (const session of sections.completed) push(session);
  return order;
}
