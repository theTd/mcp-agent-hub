import type { ComponentChildren } from 'preact';
import { useEffect, useLayoutEffect, useRef, useState } from 'preact/hooks';
import type { ApprovalApi } from './approval-deck';
import { morph } from './feedback';
import { engineLabel, sessionLabel, statusLabel } from './fleet-derivations';
import type { HubSnapshot } from './hub-store';
import { COMPLETED_STATUSES, normalizeSession } from './hub-types';
import type { ApprovalReviewerStatus, ArchiveRecord, HubSession, InspectorTab } from './hub-types';
import { contextWindowText } from './ContextWindowChip';
import type { createPrinciplesCache, PrinciplesSnapshot } from './principles-cache';
import {
  decisionLabel, executedStateLabel, gateStageLabel, laneLabel, reasonCodeLabel, reviewerStatusLabel,
  reviewStateLabel, reviewVerdict, subjectKindLabel,
} from './review-labels';
import { SessionControl } from './SessionControl';
import type { SessionControlApi } from './SessionControl';
import { GitReading, RoutingReviewReading } from './SessionEvidence';
import type { SessionEvidenceApi } from './SessionEvidence';
interface ReviewRow {
  review_id?: string;
  created_at?: number;
  decision?: string | null;
  executed_state?: string | null;
  state?: string | null;
  gate_stage?: string | null;
  subject_kind?: string | null;
  subject_family?: string | null;
  reason_code?: string | null;
  lane?: string | null;
  summary?: string | null;
  gate_detail?: string | null;
  subject_json?: string | null;
}

interface Reviewer {
  approval_reviewer?: Record<string, unknown> | null;
  approval_reviewer_status?: ApprovalReviewerStatus | null;
}

/** What may answer for a person in one session. Absent where the Hub keeps no such settings. */
interface ApprovalSettings {
  gate_mode: string | null;
  prefixes: string[];
  rules: {
    rule_id: string; effect: string; tool: string[]; argv: string[][]; path_glob: string;
    remaining: number; expires_at_ms: number | null;
  }[];
}

interface ReviewList {
  reviews: ReviewRow[];
  reviewer?: Reviewer;
  settings?: ApprovalSettings;
}

export interface InspectorApi extends Pick<ApprovalApi, 'listApprovalPrinciples' | 'revokeApprovalPrinciple'>,
  SessionControlApi, SessionEvidenceApi {
  getSessionDetail?(id: string, signal: AbortSignal): Promise<unknown>;
  getSessionApprovalReviews?(id: string, limit: number, signal: AbortSignal): Promise<ReviewList>;
  configureSessionApprovals?(id: string, change: Record<string, unknown>): Promise<ReviewList>;
  removeSessionApprovalRule?(id: string, ruleId: string): Promise<ReviewList>;
  setSessionApprovalReviewer?(id: string, body: { enabled: boolean }): Promise<Reviewer>;
}

interface InspectorProps {
  snapshot: HubSnapshot;
  api: InspectorApi;
  principles: ReturnType<typeof createPrinciplesCache>;
  setTab(tab: InspectorTab): void;
  close(): void;
  openSession(id: string): void;
  openFile(id: string, path: string): void;
  updateReviewer(id: string, reviewer: Reviewer): void;
}

const TABS = [['overview', '概览'], ['approvals', '审批'], ['activity', '活动']] as const;
const EMPTY_PRINCIPLES: PrinciplesSnapshot = { rows: null, error: '' };
const formatTime = (seconds?: number | null) => seconds == null ? '—' : new Date(seconds * 1000).toLocaleString('zh-CN');
const errorText = (error: unknown) => error instanceof Error ? error.message : String(error);

interface RoutingPresetSnapshot {
  id: string;
  name: string;
  source: string;
  revision: number | null;
}

const ROUTING_SOURCE_LABELS: Readonly<Record<string, string>> = {
  global: '全局',
  project: '项目',
  session: '会话',
  temporary: '临时',
  fallback: '回退',
};

function routingSourceLabel(source: string): string {
  const key = source.trim().toLowerCase();
  return ROUTING_SOURCE_LABELS[key] ?? source.trim();
}

function readRoutingPreset(raw: unknown): RoutingPresetSnapshot | null {
  if (typeof raw === 'string') {
    const name = raw.trim();
    return name ? { id: '', name, source: '', revision: null } : null;
  }
  if (!raw || typeof raw !== 'object') return null;
  const row = raw as Record<string, unknown>;
  const id = typeof row.id === 'string' ? row.id.trim() : '';
  const name = typeof row.name === 'string' ? row.name.trim() : '';
  if (!id && !name) return null;
  const source = typeof row.source === 'string' ? row.source.trim() : '';
  const revision = typeof row.revision === 'number' && Number.isFinite(row.revision) ? row.revision : null;
  return { id, name: name || id, source, revision };
}

function recordRoutingPreset(record: unknown): RoutingPresetSnapshot | null {
  if (!record || typeof record !== 'object' || !('routing_preset' in record)) return null;
  return readRoutingPreset(record.routing_preset);
}

function Card({ title, children, action }: { title: string; children: ComponentChildren; action?: ComponentChildren }) {
  return <section class="insp-card"><header><h3>{title}</h3>{action}</header>{children}</section>;
}

function Field({ label, children }: { label: string; children: ComponentChildren }) {
  return <><dt>{label}</dt><dd>{children === null || children === undefined || children === '' ? '—' : children}</dd></>;
}

function CopyId({ label, value }: { label: string; value: string }) {
  const clear = useRef<() => void>();
  useEffect(() => () => clear.current?.(), []);
  return <Field label={label}><code>{value}</code>
    <button type="button" class="icon-btn insp-copy" aria-label={'复制 ' + label} onClick={async (event) => {
      const button = event.currentTarget;
      try {
        await navigator.clipboard.writeText(value);
        if (!button.isConnected) return;
        clear.current = morph(button, { state: 'success', text: '', timeoutMs: 1200 });
      } catch {
        if (button.isConnected) clear.current = morph(button, { state: 'error', text: '复制失败' });
      }
    }}>
      <svg class="icon insp-copy-idle" aria-hidden="true"><use href="#i-copy" /></svg>
      <svg class="icon insp-copy-done" aria-hidden="true"><use href="#i-check" /></svg>
    </button>
  </Field>;
}

function duration(start?: number | null, end?: number | null) {
  if (start == null) return '—';
  const seconds = Math.max(0, Math.floor((end ?? Date.now() / 1000) - start));
  return [Math.floor(seconds / 3600) + ' 小时', Math.floor(seconds / 60) % 60 + ' 分', seconds % 60 + ' 秒']
    .slice(seconds >= 3600 ? 0 : seconds >= 60 ? 1 : 2).join(' ');
}

function Overview({ id, api, session, archive, detail, detailError, openSession, openFile, routingPreset }: {
  id: string; api: InspectorApi; session?: HubSession; archive?: ArchiveRecord; detail?: HubSession | null; detailError?: string;
  openSession: InspectorProps['openSession']; openFile: InspectorProps['openFile'];
  routingPreset?: RoutingPresetSnapshot | null;
}) {
  const view = session ?? detail;
  const rawId = view?.effective_model ?? archive?.effective_model ?? view?.model;
  const displayLabel = view?.effective_model_label ?? archive?.effective_model_label ?? rawId;
  const status = view?.status ?? archive?.status ?? (archive ? 'completed' : '');
  const parent = view?.spawned_by ?? detail?.spawned_by ?? archive?.spawned_by_caller;
  const parentId = parent && 'session_id' in parent && typeof parent.session_id === 'string' ? parent.session_id : '';
  const parentTitle = parent && 'title' in parent && typeof parent.title === 'string' ? parent.title : parentId;
  const files = session?.files_changed?.length ? session.files_changed : detail?.files_changed ?? [];
  const ref = session?.conversation_ref ?? detail?.conversation_ref ?? archive?.conversation_ref;
  const ids = typeof ref === 'string' ? [['对话 ID', ref]] : ref && typeof ref === 'object'
    ? Object.entries(ref).filter(([, value]) => typeof value === 'string' && value.trim()) : [];
  const turn = session?.turn_id ?? detail?.turn_id;
  const old = view?.read_only || archive?.read_only;
  return <>
    {detailError && <p class="insp-inline-error" role="alert">{detailError}</p>}
    <Card title="引擎"><dl>
      <Field label="引擎">{engineLabel(view?.engine ?? archive?.engine)}</Field>
      <Field label="Profile">{archive?.profile_name ?? view?.profile_id ?? archive?.profile_id}</Field>
      <Field label="模型">{rawId && displayLabel !== rawId ? <span title={rawId}>{displayLabel}</span> : displayLabel}</Field>
      <Field label="思考级别">{view?.effective_thinking_level ?? archive?.effective_thinking_level}</Field>
      {view?.account && <Field label="登录账号">{view.account}</Field>}
    </dl></Card>
    {session && !session.archived && typeof session.needs_takeover === 'boolean'
      && <Card title="控制权"><SessionControl key={id} session={session} api={api} /></Card>}
    <Card title="路由预设"><dl>
      <Field label="预设">{routingPreset
        ? <span title={routingPreset.id || undefined}>{routingPreset.name}</span> : null}</Field>
      <Field label="来源">{routingPreset?.source
        ? <span title={routingPreset.source}>{routingSourceLabel(routingPreset.source)}</span> : null}</Field>
      <Field label="修订">{routingPreset?.revision ?? null}</Field>
      {routingPreset?.id && <Field label="预设 ID"><code>{routingPreset.id}</code></Field>}
    </dl>{!old && <RoutingReviewReading id={id} turnId={turn} api={api} />}</Card>
    <Card title="运行"><dl>
      <Field label="状态"><span class="status-dot" data-status={status} /> {statusLabel(status)}</Field>
      <Field label="时长">{duration(view?.created_at ?? archive?.created_at, view?.ended_at ?? archive?.ended_at)}</Field>
      <Field label="步骤">{(view?.step_count ?? archive?.step_count) || null}</Field>
      <Field label="上下文">{contextWindowText(view?.context_window ?? archive?.context_window)}</Field>
      {view?.queue && <Field label="排队">{[view.queue.position ? `第 ${view.queue.position} 位` : '',
        view.queue.engine, view.queue.group].filter(Boolean).join(' · ')}</Field>}
    </dl></Card>
    <Card title="位置"><dl>
      <Field label="Git 仓库">{view?.git_repo_label ?? detail?.git_repo_label ?? view?.git_root ?? detail?.git_root}</Field>
      <Field label="Worktree">{view?.worktree_name ?? detail?.worktree_name}</Field>
      <Field label="工作目录"><code>{view?.cwd ?? archive?.cwd ?? '—'}</code></Field>
    </dl></Card>
    <Card title="归属"><dl><Field label="父会话">
      {parentId ? <a class="insp-link" href={`?session=${encodeURIComponent(parentId)}`}
        onClick={(event) => {
          if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
          event.preventDefault();
          openSession(parentId);
        }}>{parentTitle || parentId}</a> : '—'}
    </Field>
      {parent && 'process' in parent && parent.process && <Field label="来自">{parent.process}</Field>}
    </dl></Card>
    <Card title="标识"><dl>
      <CopyId key={id} label="会话 ID" value={id} />
      {turn ? <CopyId key={turn} label="轮次 ID" value={turn} /> : <Field label="轮次 ID">{null}</Field>}
      {ids.map(([key, value]) => <CopyId key={key + value} label={key} value={String(value)} />)}
    </dl></Card>
    <Card title="改动文件">
      {files.length ? <ul class="insp-files">{files.map((path) => <li key={path}>
        <button type="button" class="insp-link" title={path} onClick={() => openFile(id, path)}>{path}</button>
      </li>)}</ul> : <p class="insp-muted">没有改动文件的记录</p>}
      {!old && <GitReading id={id} api={api} />}
    </Card>
  </>;
}

function ReviewerSwitch({ id, session, api, update }: {
  id: string; session?: HubSession; api: InspectorApi; update: InspectorProps['updateReviewer'];
}) {
  const [pending, setPending] = useState<boolean | null>(null);
  const [failed, setFailed] = useState<{ enabled: boolean; error: string } | null>(null);
  const busy = useRef(false);
  const status = session?.approval_reviewer_status;
  const enabled = pending ?? (session?.approval_reviewer?.enabled === true || status?.requested === true);
  async function toggle(next: boolean) {
    if (busy.current || !api.setSessionApprovalReviewer) return;
    busy.current = true;
    setPending(next);
    setFailed(null);
    try {
      update(id, await api.setSessionApprovalReviewer(id, { enabled: next }));
    } catch (error) {
      setFailed({ enabled: next, error: errorText(error) });
    } finally {
      busy.current = false;
      setPending(null);
    }
  }
  const disabled = !session || Boolean(session.ended_at || COMPLETED_STATUSES.includes(session.status))
    || !api.setSessionApprovalReviewer;
  return <Card title="会话审批员" action={<label class={`switch${disabled ? ' is-disabled' : ''}`}>
    <input type="checkbox" role="switch" aria-label="会话审批员" aria-busy={pending !== null}
      checked={enabled} disabled={disabled || pending !== null}
      onChange={(event) => void toggle(event.currentTarget.checked)} />
    <span class="switch-track" aria-hidden="true" />
  </label>}>
    <p class="insp-muted">{reviewerStatusLabel(status?.reason ?? (disabled && session ? 'session_inactive' : null))}</p>
    {failed && <div class="insp-inline-error" role="alert">{failed.error}{' '}
      <button type="button" class="insp-link" onClick={() => void toggle(failed.enabled)}>重试</button></div>}
  </Card>;
}

const GATE_MODES: Record<string, string> = { legacy: '旧版规则', shadow: '只记录不放行', layered: '分层判断' };

const ruleState = (rule: ApprovalSettings['rules'][number]) => rule.remaining < 1 ? '已用完'
  : rule.expires_at_ms !== null && rule.expires_at_ms <= Date.now() ? '已过期' : `剩余 ${rule.remaining} 次`;

/** The session's own prefixes and rules. */
function ApprovalRules({ id, engine, settings, disabled, api, show }: {
  id: string; engine: string; settings: ApprovalSettings; disabled: boolean; api: InspectorApi; show(data: ReviewList): void;
}) {
  const saved = settings.prefixes.join('\n');
  const [draft, setDraft] = useState(saved);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  useEffect(() => setDraft(saved), [saved]);
  async function apply(change: Promise<ReviewList>) {
    setBusy(true);
    setError('');
    try {
      show(await change);
    } catch (failure) {
      setError(errorText(failure));
    } finally {
      setBusy(false);
    }
  }
  const lines = draft.split('\n').map((line) => line.trim()).filter(Boolean);
  // Only these engines hand the Hub a prompt whose command it can match against a prefix.
  const prefixes = engine === 'omp' || engine === 'agy';
  return <Card title="会话规则">
    <dl><Field label="判断方式">{settings.gate_mode ? GATE_MODES[settings.gate_mode] ?? settings.gate_mode : '跟随全局'}</Field></dl>
    {prefixes && <label class="insp-prefixes">
      <span>放行前缀，每行一个</span>
      <textarea rows={3} spellcheck={false} value={draft} disabled={disabled || busy}
        placeholder="<程序的绝对路径> status"
        onInput={(event) => setDraft(event.currentTarget.value)} />
      <small class="insp-muted">以程序的绝对路径开头。符合的命令会直接批准一次，不再问人。</small>
      <button type="button" class="btn btn-sm" disabled={disabled || busy || lines.join('\n') === saved}
        onClick={() => void apply(api.configureSessionApprovals!(id, { auto_approve_once_prefixes: lines }))}>保存前缀</button>
    </label>}
    {settings.rules.map((rule) => <article class="insp-principle" key={rule.rule_id}>
      <div><span class="ad-verdict" data-decision={rule.effect === 'deny' ? 'forbid' : 'permit'}>
        {rule.effect === 'deny' ? '禁止' : '允许'}</span>{' '}
        <span class="ad-verdict insp-scope">{ruleState(rule)}</span></div>
      {rule.argv.map((argv) => <p key={argv.join(' ')}><code>{argv.join(' ')}</code></p>)}
      {rule.tool.length > 0 && <p class="insp-muted">工具：{rule.tool.join('、')}</p>}
      {rule.path_glob && <p class="insp-muted">路径：{rule.path_glob}</p>}
      {rule.expires_at_ms !== null && <p class="insp-muted">到期：<time>{formatTime(rule.expires_at_ms / 1000)}</time></p>}
      <footer><span>{rule.rule_id}</span>
        <button type="button" class="btn btn-sm" disabled={disabled || busy}
          onClick={() => void apply(api.removeSessionApprovalRule!(id, rule.rule_id))}>移除</button></footer>
    </article>)}
    {!settings.rules.length && <p class="insp-muted">没有会话规则。规则由父 Agent 用 configure_approvals 添加。</p>}
    {error && <p class="insp-inline-error" role="alert">{error}</p>}
  </Card>;
}

function PrincipleList({ id, group, api, cache, value }: {
  id: string; group: string | null; api: InspectorApi;
  cache: InspectorProps['principles']; value: PrinciplesSnapshot;
}) {
  const [armed, arm] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const lock = useRef(false);
  const timer = useRef<ReturnType<typeof setTimeout>>();
  const disarm = () => { clearTimeout(timer.current); arm(null); };
  useLayoutEffect(() => () => clearTimeout(timer.current), []);
  async function revoke(principleId: string, sharedGroup?: string | null) {
    if (lock.current) return;
    if (armed !== principleId) {
      clearTimeout(timer.current);
      arm(principleId);
      timer.current = setTimeout(disarm, 4000);
      return;
    }
    disarm();
    lock.current = true;
    setBusy(true);
    setError('');
    const affectedGroup = sharedGroup || group;
    try {
      await api.revokeApprovalPrinciple(id, principleId);
      cache.invalidate(id, affectedGroup);
    } catch (error) {
      if ((error as { status?: number } | null)?.status === 404) cache.invalidate(id, affectedGroup);
      setError(errorText(error));
    } finally {
      lock.current = false;
      setBusy(false);
    }
  }
  const active = value.rows?.filter((row) => row.active !== false);
  return <Card title="生效中的审批原则">
    {value.error && <div class="insp-inline-error" role="alert">{value.error}{' '}
      <button type="button" class="insp-link" onClick={() => cache.invalidate(id)}>重试</button></div>}
    {error && <p class="insp-inline-error" role="alert">{error}</p>}
    {!active && !value.error && <p role="status">正在读取原则…</p>}
    {active?.length === 0 && <p class="insp-muted">暂无生效原则</p>}
    {active?.map((row) => {
      // The scope flags are the hub's booleans (`group_shared` / `group_name` / `one_off`); there is
      // no `scope` string in a live principle row, so the old `row.scope === 'group'` never matched.
      const shared = Boolean(row.group_shared || row.group_name);
      const oneOff = Boolean(row.one_off);
      return <article class="insp-principle" key={row.principle_id}>
        <div><span class="ad-verdict" data-decision={row.decision}>{row.decision === 'permit' ? '允许' : '禁止'}</span>{' '}
          <span class="ad-verdict insp-scope">{shared ? '本组' : oneOff ? '仅这一次' : '本会话'}</span></div>
        <p>{row.text}</p>
        <footer>{row.created_at == null ? <span /> : <time>{formatTime(row.created_at)}</time>}
          <button type="button" class="btn btn-sm btn-confirm insp-revoke" disabled={busy}
            data-armed={armed === row.principle_id ? '' : undefined} onBlur={disarm}
            onClick={() => void revoke(row.principle_id, shared ? row.group_name ?? group : null)}>
            {armed === row.principle_id ? '确认撤销' : '撤销'}
          </button>
        </footer>
      </article>;
    })}
  </Card>;
}

function Reviews({ rows, error, loading, refresh }: {
  rows?: ReviewRow[]; error?: string; loading: boolean; refresh(): void;
}) {
  return <Card title="审批记录" action={<button type="button" class="btn btn-ghost btn-sm"
    onClick={refresh}>刷新</button>}>
    {error && <p class="insp-inline-error" role="alert">{error}</p>}
    {loading && <p role="status">正在读取审批记录…</p>}
    {rows?.length === 0 && !loading && <p class="insp-muted">暂无审批记录</p>}
    <div class="insp-timeline">{rows?.map((row, index) => {
      const verdict = reviewVerdict(row.decision, row.lane);
      const decision = row.decision === 'auto' || (!row.decision && verdict === 'passed')
        ? '规则自动审批' : row.decision ? decisionLabel(row.decision) : reviewStateLabel(row.state);
      return <article key={row.review_id ?? index}>
        <header><span class="ad-verdict" data-verdict={verdict}>{decision} · {executedStateLabel(row.executed_state)}</span>
          <time>{formatTime(row.created_at)}</time></header>
        <p>{row.gate_stage && `${gateStageLabel(row.gate_stage)} · `}{laneLabel(row.lane)}</p>
        <p>{subjectKindLabel(row.subject_kind)}{row.subject_family && ` · ${row.subject_family}`}</p>
        <p>{reasonCodeLabel(row.reason_code)}</p>
        <details class="insp-review-detail"><summary>详情</summary>
          <pre>{[row.summary, row.gate_detail, row.subject_json].filter(Boolean).join('\n') || '—'}</pre>
        </details>
      </article>;
    })}</div>
  </Card>;
}

interface ActivityEvent {
  seq: number;
  session_id: string;
  content?: unknown;
  type?: unknown;
  timestamp?: number;
}

function Activity({ id, events, openSession }: {
  id: string | null; events: readonly unknown[]; openSession: InspectorProps['openSession'];
}) {
  const [all, setAll] = useState(false);
  const rows = events.filter((entry): entry is ActivityEvent => {
    const row = entry as ActivityEvent | null;
    return typeof row?.seq === 'number' && typeof row.session_id === 'string' && (all || row.session_id === id);
  }).sort((a, b) => b.seq - a.seq);
  return <>
    <header class="insp-activity-bar">
      <div class="segmented seg-xs" role="group" aria-label="活动范围">
        <button type="button" aria-pressed={!all} onClick={() => setAll(false)}>当前会话</button>
        <button type="button" aria-pressed={all} onClick={() => setAll(true)}>全部</button>
      </div>
      <span>{rows.length} 条</span>
    </header>
    {rows.length === 0 && <p class="insp-muted">暂无活动</p>}
    <ul class="insp-events">{rows.map((row) => <li key={row.seq}>
      <button type="button" class="insp-link" onClick={() => openSession(row.session_id)}>
        <span>{String(row.content || row.type || row.session_id)}</span><time>{formatTime(row.timestamp)}</time>
      </button>
    </li>)}</ul>
  </>;
}

export function InspectorDrawer({ snapshot, api, principles, setTab, close, openSession, openFile, updateReviewer }: InspectorProps) {
  const id = snapshot.splitSlots[snapshot.activeSlot];
  const session = snapshot.sessions.find((row) => row.session_id === id);
  const archive = snapshot.archiveItems.find((row) => row.session_id === id);
  const open = snapshot.inspectorOpen && snapshot.viewMode === 'workspace';
  const tab = snapshot.inspectorTab ?? 'overview';
  const tabs = useRef<HTMLDivElement>(null);
  const detailCache = useRef(new Map<string, HubSession | null>());
  const rawPresetCache = useRef(new Map<string, RoutingPresetSnapshot | null>());
  const [detailError, setDetailError] = useState<{ id: string; message: string }>();
  const [, showDetail] = useState(0);
  const [count, setCount] = useState<{ id: string; count: number; total: number }>();
  const [principleValue, setPrincipleValue] = useState(EMPTY_PRINCIPLES);
  const [review, setReview] = useState<{
    id: string; rows?: ReviewRow[]; settings?: ApprovalSettings; error?: string; loading: boolean;
  }>();
  const [refresh, setRefresh] = useState(0);
  const group = session?.approval_principle_group ?? null;
  const approvalTab = open && tab === 'approvals';
  const needsDetail = !session || session.files_changed === undefined || (!session.process_alive
    && (!session.turn_id || !session.conversation_ref || !session.files_changed?.length));

  useLayoutEffect(() => {
    if (open) tabs.current?.querySelector<HTMLButtonElement>('[aria-selected="true"]')?.focus();
  }, [open, tab]);

  useLayoutEffect(() => {
    if (!open || tab !== 'overview' || !id || !needsDetail || detailCache.current.has(id) || !api.getSessionDetail) return;
    const controller = new AbortController();
    setDetailError(undefined);
    void api.getSessionDetail(id, controller.signal).then((raw) => {
      if (controller.signal.aborted) return;
      // `routing_preset` may be absent from an old hub or stripped by the session normalizer, so
      // read it from the raw detail before normalizing.
      rawPresetCache.current.set(id, recordRoutingPreset(raw));
      detailCache.current.set(id, normalizeSession(raw));
      showDetail((revision) => revision + 1);
    }, (error) => {
      if (!controller.signal.aborted) {
        setDetailError({ id, message: errorText(error) });
      }
    });
    return () => controller.abort();
  }, [open, tab, id, needsDetail, api]);

  useLayoutEffect(() => {
    if (!approvalTab || !id) return;
    return principles.subscribe(id, group, (id, signal) => api.listApprovalPrinciples(id, signal), (value) => {
      setPrincipleValue(value);
      if (value.rows) setCount({ id, count: value.rows.filter((row) => row.active !== false).length, total: value.rows.length });
    });
  }, [approvalTab, id, group, api, principles]);

  function showReviews(id: string, data: ReviewList) {
    // A save may answer after the reader has gone to another session.
    setReview((previous) => previous?.id === id
      ? { id, rows: data.reviews ?? [], settings: data.settings, loading: false } : previous);
    if (data.reviewer) updateReviewer(id, data.reviewer);
  }

  useLayoutEffect(() => {
    if (!approvalTab || !id || !api.getSessionApprovalReviews) return;
    const controller = new AbortController();
    setReview((previous) => ({ ...(previous?.id === id ? previous : { id }), error: undefined, loading: true }));
    void api.getSessionApprovalReviews(id, 50, controller.signal).then((data) => {
      if (!controller.signal.aborted) showReviews(id, data);
    }, (error) => {
      if (!controller.signal.aborted) setReview((previous) => ({ ...previous, id, error: errorText(error), loading: false }));
    });
    return () => controller.abort();
  }, [approvalTab, id, api, refresh]);

  const activePrinciples = count?.id === id ? count.count : session?.pending_interaction?.active_principles?.count ?? 0;
  const selectedReview = review?.id === id ? review : undefined;
  const detail = id ? detailCache.current.get(id) : undefined;
  const routingPreset = recordRoutingPreset(session)
    ?? recordRoutingPreset(detail)
    ?? (id ? rawPresetCache.current.get(id) : null)
    ?? recordRoutingPreset(archive);
  const title = session ? sessionLabel(session) : archive?.title || detail?.title || id;
  return <aside id="inspectorDrawer" class="insp" data-open={open} aria-labelledby="inspTitle"
    aria-hidden={!open} inert={!open}>
    <header class="insp-head">
      <div><h2 id="inspTitle" class="insp-title">检查器</h2>
        {id && <p class="insp-sub" title={title ?? undefined}>{engineLabel(session?.engine ?? archive?.engine ?? detail?.engine)} · {title}</p>}
      </div>
      <kbd class="insp-esc">Esc</kbd>
      <button type="button" class="icon-btn insp-close" aria-label="关闭检查器" onClick={close}>×</button>
    </header>
    <div class="insp-tabs" role="tablist" aria-label="检查器" ref={tabs} onKeyDown={(event) => {
      const index = TABS.findIndex(([key]) => key === tab);
      if (event.key === 'Home' || event.key === 'End') {
        event.preventDefault();
        setTab(event.key === 'Home' ? TABS[0][0] : TABS[TABS.length - 1][0]);
        return;
      }
      if (event.key !== 'ArrowLeft' && event.key !== 'ArrowRight') return;
      event.preventDefault();
      setTab(TABS[(index + (event.key === 'ArrowLeft' ? -1 : 1) + TABS.length) % TABS.length][0]);
    }}>
      {TABS.map(([key, label]) => <button type="button" role="tab" key={key} id={`insp-tab-${key}`}
        aria-selected={tab === key} aria-controls={`insp-panel-${key}`} tabIndex={tab === key ? 0 : -1}
        onClick={() => setTab(key)}>{label}{key === 'approvals' && activePrinciples > 0
          && <span class="insp-tab-count">{activePrinciples}</span>}</button>)}
    </div>
    <div class="insp-body" role="tabpanel" id={`insp-panel-${tab}`} aria-labelledby={`insp-tab-${tab}`} tabIndex={0}>
      {open && (tab === 'activity' ? <Activity id={id} events={snapshot.recentEvents} openSession={openSession} />
        : !id ? <p class="insp-muted">请选择会话</p>
          : tab === 'overview' ? <Overview id={id} api={api} session={session} archive={archive}
            detail={detail} detailError={detailError?.id === id ? detailError.message : undefined}
            routingPreset={routingPreset} openSession={openSession} openFile={openFile} />
            : <div key={id}>
              <ReviewerSwitch id={id} session={session} api={api} update={updateReviewer} />
              {selectedReview?.settings && api.configureSessionApprovals && <ApprovalRules key={id} id={id} api={api}
                engine={session?.engine ?? archive?.engine ?? ''} settings={selectedReview.settings}
                disabled={!session || session.archived === true}
                show={(data) => showReviews(id, data)} />}
              <PrincipleList id={id} group={group} api={api} cache={principles} value={principleValue} />
              <Reviews rows={selectedReview?.rows} error={selectedReview?.error} loading={selectedReview?.loading ?? false}
                refresh={() => setRefresh((value) => value + 1)} />
            </div>)}
    </div>
  </aside>;
}
