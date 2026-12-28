/**
 * The Fleet rail: the pinned 需要处理 zone, the list toolbar, the grouped session list (or the archive
 * list), the batch bar, the footer and the drag/keyboard resizer.
 *
 * The rail owns no data. It renders `sections` (one derivation pass the shell also hands to the wall)
 * and calls the store through `actions`; the only local state is what a person is doing right now —
 * which menu is open, which 终止 is armed, which row holds focus.
 */
import type { JSX } from 'preact';
import { useEffect, useRef, useState } from 'preact/hooks';

import {
  engineCode,
  engineLabel,
  formatAge,
  formatDuration,
  isGroupCollapsed,
  QUEUED_GROUP_KEY,
  sessionLabel,
  statusLabel,
  statusTone,
} from './fleet-derivations';
import type { FleetActions, HubSnapshot } from './hub-store';
import { FLEET_WIDTH, isTerminable } from './hub-store';
import type {
  AttentionItem,
  AttentionTier,
  FleetGroup,
  FleetSections,
  GroupByMode,
  HubSession,
} from './hub-types';

export interface FleetRailProps {
  snapshot: HubSnapshot;
  sections: FleetSections;
  actions: FleetActions;
  /** Epoch milliseconds for ages/durations; the shell passes a ticking clock, tests pass a fixed one. */
  now?: number;
  onNewSession?: () => void;
  onOpenArchiveRecord?: (sessionId: string) => void;
}

const GROUP_MODES: readonly GroupByMode[] = ['project', 'parent', 'engine', 'status', 'none'];

const GROUP_LABELS: Readonly<Record<GroupByMode, string>> = {
  project: '项目',
  parent: '父会话',
  engine: '引擎',
  status: '状态',
  none: '不分组',
};

const TIER_GLYPH: Readonly<Record<AttentionTier, string>> = {
  escalated: '#i-shield-alert',
  approval: '#i-shield',
  question: '#i-help-circle',
  undelivered: '#i-rotate-ccw',
  error: '#i-alert',
};

const TIER_TONE: Readonly<Record<AttentionTier, string>> = {
  escalated: 'escalated',
  approval: 'warning',
  question: 'warning',
  undelivered: 'warning',
  error: 'danger',
};

/** Both two-step 终止 controls disarm themselves after this long. */
const ARM_MS = 3_000;

/**
 * The live facts a batch terminate is about to act on. Captured when the confirm is armed, re-read
 * every render: if any of them moved, the arming is stale and is dropped before it can bite.
 */
function liveSignature(session: HubSession | undefined): string {
  if (!session) return 'gone';
  return [
    session.process_alive ? 'alive' : 'dead',
    session.status,
    session.launch_pending ? 'pending' : 'ready',
    session.queue ? 'queued' : 'direct',
  ].join('/');
}

function batchSignature(sessions: readonly HubSession[], ids: readonly string[]): string {
  return ids
    .map((id) => `${id}=${liveSignature(sessions.find((session) => session.session_id === id))}`)
    .join('\n');
}

/**
 * The ids a batch terminate would actually act on: sorted, and only the ones still terminable.
 *
 * An ended row in the selection is not a target — `batchTerminateSelected` would skip it anyway —
 * so it is never captured into the confirm, and the count on the button says what it will really do.
 */
function terminableIdsOf(sessions: readonly HubSession[], selection: readonly string[]): string[] {
  const ids: string[] = [];
  for (const sessionId of selection) {
    const session = sessions.find((entry) => entry.session_id === sessionId);
    if (session && isTerminable(session)) ids.push(sessionId);
  }
  return ids.sort();
}

function selectionKey(ids: readonly string[]): string {
  return [...ids].sort().join('\n');
}

interface ArmedBatch {
  /** The exact eligible ids the person selected when the confirm was armed. */
  ids: string[];
  /** The whole selection and those targets' live state at that moment. */
  selection: string;
  signature: string;
}

function secondsStamp(value: number | null | undefined): number | null {
  return typeof value === 'number' && Number.isFinite(value) && value > 0 ? value : null;
}

/** `null` when the Hub reports no start time: the row then shows no duration instead of `0s`. */
function rowDuration(session: HubSession, clockMs: number): number | null {
  const started = secondsStamp(session.created_at);
  if (started === null) return null;
  const latest = clockMs / 1000;
  if (session.process_alive) return Math.max(0, latest - started);
  const ended = secondsStamp(session.ended_at) ?? secondsStamp(session.last_output_at) ?? latest;
  return Math.max(0, ended - started);
}

function queueAge(session: HubSession, clockMs: number): number | null {
  const queuedAt = secondsStamp(session.queue?.queued_at) ?? secondsStamp(session.created_at);
  if (queuedAt === null) return null;
  return Math.max(0, clockMs / 1000 - queuedAt);
}

function isErrorStatus(status: string): boolean {
  return status === 'crashed' || status === 'error' || status === 'failed';
}

/** The row's rail tone: the one colour that is never asked to carry the meaning alone. */
function rowTone(session: HubSession): string {
  if (isErrorStatus(session.status)) return 'danger';
  if (session.pending_interaction || session.status === 'waiting_parent' || session.status === 'interrupted') {
    return 'warning';
  }
  if (session.status === 'queued' || session.queue) return 'queued';
  if ((session.undelivered_count ?? 0) > 0) return 'warning';
  if (session.status === 'completed' || session.status === 'exited' || session.status === 'terminated') return 'done';
  return 'run';
}

function glyphFor(session: HubSession, attention: AttentionItem | undefined): string | null {
  if (attention) return TIER_GLYPH[attention.tier];
  if (session.pending_interaction) return TIER_GLYPH.approval;
  if ((session.undelivered_count ?? 0) > 0) return TIER_GLYPH.undelivered;
  if (isErrorStatus(session.status)) return TIER_GLYPH.error;
  if (session.status === 'queued' || session.queue) return '#i-refresh';
  return null;
}

function glyphTone(session: HubSession, attention: AttentionItem | undefined): string {
  if (attention) return TIER_TONE[attention.tier];
  if ((session.undelivered_count ?? 0) > 0) return 'warning';
  if (isErrorStatus(session.status)) return 'danger';
  if (session.status === 'queued' || session.queue) return 'queued';
  return 'warning';
}

export function FleetRail({
  snapshot,
  sections,
  actions,
  now,
  onNewSession,
  onOpenArchiveRecord,
}: FleetRailProps): JSX.Element {
  const clock = now ?? Date.now();
  const [menuOpen, setMenuOpen] = useState(false);
  const [armedId, setArmedId] = useState<string | null>(null);
  // The armed batch lives in a ref: whether it still applies is derived from the snapshot on every
  // render, so a stale arming cannot be confirmed even before a repaint lands.
  const armedRef = useRef<ArmedBatch | null>(null);
  const [, setArmedRevision] = useState(0);
  const [focusId, setFocusId] = useState<string | null>(null);
  const menuRef = useRef<HTMLDivElement | null>(null);
  const armTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const batchTimer = useRef<ReturnType<typeof setTimeout> | null>(null);

  useEffect(() => () => {
    if (armTimer.current !== null) clearTimeout(armTimer.current);
    if (batchTimer.current !== null) clearTimeout(batchTimer.current);
  }, []);

  /**
   * The arming still in force, or `null`.
   *
   * Recomputed from the current snapshot on every render *and* again inside the click handler, so
   * neither a repaint nor a click that lands in the same tick as a snapshot change can confirm an
   * arming whose selection, eligible set or target state has moved since it was armed.
   */
  const armedBatchNow = (): ArmedBatch | null => {
    const armed = armedRef.current;
    if (!armed) return null;
    if (selectionKey(snapshot.selection) !== armed.selection) return null;
    if (terminableIdsOf(snapshot.sessions, snapshot.selection).join('\n') !== armed.ids.join('\n')) return null;
    if (batchSignature(snapshot.sessions, armed.ids) !== armed.signature) return null;
    return armed;
  };

  const armedConfirm = armedBatchNow();

  const setBatchArm = (next: ArmedBatch | null): void => {
    armedRef.current = next;
    setArmedRevision((revision) => revision + 1);
  };

  // A stale arming is not merely ignored, it is dropped — during this very render, not in an effect.
  // Selection A → B → A inside the 3 s window matches again, and a confirm that only "did not apply
  // in between" would come back to life on the third click; an effect would also judge the arming by
  // whatever render it was queued in. Clearing the ref (and its timer) here means the next click
  // always re-arms instead of firing at a remembered target list.
  if (armedRef.current !== null && armedConfirm === null) {
    armedRef.current = null;
    if (batchTimer.current !== null) {
      clearTimeout(batchTimer.current);
      batchTimer.current = null;
    }
  }

  useEffect(() => {
    if (!menuOpen) return undefined;
    const onPointerDown = (event: Event): void => {
      const root = menuRef.current;
      const target = event.target;
      if (root && target instanceof Node && root.contains(target)) return;
      setMenuOpen(false);
    };
    const doc = typeof document === 'undefined' ? null : document;
    doc?.addEventListener('pointerdown', onPointerDown, true);
    return () => doc?.removeEventListener('pointerdown', onPointerDown, true);
  }, [menuOpen]);

  const attentionBySession = new Map(sections.attention.map((item) => [item.sessionId, item]));
  const selected = new Set(snapshot.selection);
  const effectiveFocus = focusId
    ?? sections.activeGroups[0]?.sessions[0]?.session_id
    ?? sections.queued[0]?.session_id
    ?? sections.completed[0]?.session_id
    ?? null;
  const emptyText = snapshot.status === 'error'
    ? `无法读取会话：${snapshot.error ?? '未知错误'}`
    : snapshot.fleetQuery.trim()
      ? '没有符合筛选条件的会话'
      : snapshot.status === 'ready'
        ? '还没有会话。按 Ctrl+N 启动一个 Sub-Agent。'
        : '正在连接 Hub…';

  const armTerminate = (sessionId: string): void => {
    if (armTimer.current !== null) clearTimeout(armTimer.current);
    if (armedId === sessionId) {
      setArmedId(null);
      void actions.terminateSession(sessionId);
      return;
    }
    setArmedId(sessionId);
    armTimer.current = setTimeout(() => {
      armTimer.current = null;
      setArmedId(null);
    }, ARM_MS);
  };

  const terminateSelected = (): void => {
    if (batchTimer.current !== null) {
      clearTimeout(batchTimer.current);
      batchTimer.current = null;
    }
    // Re-check the arming at click time, not just at render time: this handler may have been built
    // by a render that predates the snapshot the click lands on.
    const armed = armedBatchNow();
    if (armed) {
      setBatchArm(null);
      void actions.batchTerminateSelected(armed.ids);
      return;
    }
    // Capture only what is terminable: the confirm fires exactly this list, never the live
    // selection (which may have grown, or gained rows that ended since the click).
    const ids = terminableIdsOf(snapshot.sessions, snapshot.selection);
    if (!ids.length) return;
    const capture: ArmedBatch = {
      ids,
      selection: selectionKey(snapshot.selection),
      signature: batchSignature(snapshot.sessions, ids),
    };
    setBatchArm(capture);
    batchTimer.current = setTimeout(() => {
      batchTimer.current = null;
      // Only the arming that started this timer may end it: a newer arm keeps its own window.
      if (armedRef.current === capture) setBatchArm(null);
    }, ARM_MS);
  };

  const collapsedFor = (key: string): boolean => isGroupCollapsed(snapshot.collapsedGroups, key);

  const onListKeyDown = (event: JSX.TargetedKeyboardEvent<HTMLDivElement>): void => {
    if (event.key !== 'ArrowDown' && event.key !== 'ArrowUp'
      && event.key !== 'Home' && event.key !== 'End' && event.key !== ' ') {
      return;
    }
    const rows = Array.from(event.currentTarget.querySelectorAll<HTMLElement>('.fl-row'));
    if (!rows.length) return;
    const current = (event.target as Element | null)?.closest?.('.fl-row') as HTMLElement | null;
    if (event.key === ' ') {
      if (!current) return;
      event.preventDefault();
      actions.openSession(current.dataset.id ?? '');
      return;
    }
    const index = current ? rows.indexOf(current) : -1;
    let next = 0;
    if (event.key === 'ArrowDown') next = Math.min(rows.length - 1, index + 1);
    else if (event.key === 'ArrowUp') next = Math.max(0, index - 1);
    else if (event.key === 'End') next = rows.length - 1;
    event.preventDefault();
    const target = rows[Math.max(0, next)];
    if (!target) return;
    setFocusId(target.dataset.id ?? null);
    target.focus();
  };

  const renderRow = (session: HubSession): JSX.Element => {
    const sessionId = session.session_id;
    const label = sessionLabel(session);
    const worktree = session.worktree_name !== session.git_repo_label ? session.worktree_name : null;
    const attention = attentionBySession.get(sessionId);
    const glyph = glyphFor(session, attention);
    const tone = rowTone(session);
    const active = snapshot.splitSlots[0] === sessionId || snapshot.splitSlots[1] === sessionId;
    const queued = session.status === 'queued' || Boolean(session.queue);
    const duration = queued ? queueAge(session, clock) : rowDuration(session, clock);
    const armed = armedId === sessionId;
    const escalated = attention?.tier === 'escalated';
    const failure = snapshot.batchFailures.find((entry) => entry.sessionId === sessionId);
    return (
      <div
        key={sessionId}
        class="fl-row status-rail-host"
        role="option"
        data-id={sessionId}
        data-status={session.status}
        data-tone={tone}
        data-active={active ? 'true' : undefined}
        data-failed={failure ? 'true' : undefined}
        aria-selected={selected.has(sessionId)}
        tabIndex={effectiveFocus === sessionId ? 0 : -1}
        title={`${label} · ${statusLabel(session.status)}${failure ? ` · ${failure.message}` : ''}${worktree ? ` · ${worktree}` : ''}`}
        onClick={(event) => {
          if (event.shiftKey) {
            actions.toggleSelection(sessionId, { range: true });
            return;
          }
          if (event.ctrlKey || event.metaKey) {
            actions.toggleSelection(sessionId);
            return;
          }
          setFocusId(sessionId);
          actions.openSession(sessionId);
        }}
        onFocus={() => setFocusId(sessionId)}
      >
        <span class="engine-badge fl-engine" title={engineLabel(session.engine)}>
          {engineCode(session.engine) || '—'}
        </span>
        <span class="fl-glyph" data-tone={glyphTone(session, attention)} aria-hidden="true">
          {glyph ? (
            <svg class="icon" viewBox="0 0 24 24" focusable="false">
              <use href={glyph} />
            </svg>
          ) : null}
        </span>
        <span class="fl-title">{label}</span>
        {escalated ? <span class="fl-tag" data-tier="escalated">原则建议</span> : null}
        {queued && session.queue?.position ? (
          <span class="fl-step">#{session.queue.position}</span>
        ) : session.step_count > 0 ? (
          <span class="fl-step">{session.step_count} 步</span>
        ) : null}
        <span class="fl-dur">{duration === null ? '' : formatDuration(duration)}</span>
        <span class="fl-actions">
          <button
            type="button"
            class="fl-act"
            tabIndex={-1}
            title="打开"
            aria-label={`打开 ${label}`}
            onClick={(event) => {
              event.stopPropagation();
              actions.openSession(sessionId);
            }}
          >
            <svg class="icon" viewBox="0 0 24 24" aria-hidden="true" focusable="false">
              <use href="#i-window" />
            </svg>
          </button>
          <button
            type="button"
            class="fl-act"
            tabIndex={-1}
            title="在另一栏打开终端"
            aria-label={`在另一栏打开 ${label} 的终端`}
            onClick={(event) => {
              event.stopPropagation();
              actions.openInOtherSlot(sessionId, 'terminal');
            }}
          >
            <svg class="icon" viewBox="0 0 24 24" aria-hidden="true" focusable="false">
              <use href="#i-terminal" />
            </svg>
          </button>
          <button
            type="button"
            class="fl-act fl-act-danger"
            tabIndex={-1}
            data-armed={armed ? 'true' : undefined}
            title={armed ? '确认终止' : '终止'}
            aria-label={armed ? `确认终止 ${label}` : `终止 ${label}`}
            onClick={(event) => {
              event.stopPropagation();
              armTerminate(sessionId);
            }}
          >
            <svg class="icon" viewBox="0 0 24 24" aria-hidden="true" focusable="false">
              <use href="#i-x-circle" />
            </svg>
          </button>
        </span>
      </div>
    );
  };

  const renderGroup = (group: FleetGroup, completed: boolean): JSX.Element | null => {
    if (!group.count) return null;
    const collapsed = collapsedFor(group.key);
    return (
      <div class="fl-group" key={group.key} data-group={group.key}>
        <div class="fl-group-head">
          <button
            type="button"
            class="fl-group-toggle"
            aria-expanded={!collapsed}
            onClick={() => actions.toggleGroupCollapsed(group.key)}
          >
            <span class="fl-caret" aria-hidden="true">{collapsed ? '▶' : '▼'}</span>
            <span class="fl-group-label">{group.label}</span>
            <span class="fl-group-count">({group.count})</span>
          </button>
          {completed && group.sessions.some((session) => !session.archived) ? (
            <button
              type="button"
              class="btn btn-ghost btn-sm fl-archive-all"
              title="归档所有已完成且没有进程的会话"
              onClick={() => void actions.batchArchiveCompleted()}
            >
              全部归档
            </button>
          ) : null}
        </div>
        {collapsed ? null : group.sessions.map(renderRow)}
      </div>
    );
  };

  const queuedGroup: FleetGroup = {
    key: QUEUED_GROUP_KEY,
    label: '排队中',
    sessions: sections.queued,
    count: sections.queued.length,
    defaultCollapsed: false,
  };

  const attentionZone = sections.attention.length ? (
    <section class="na-zone" aria-label="需要处理">
      <header class="na-head">
        <span class="na-title">需要处理 ({sections.attention.length})</span>
        <span class="na-steps">
          <button
            type="button"
            class="na-step"
            title="上一个待处理（[）"
            aria-label="上一个待处理"
            onClick={() => actions.jumpAttention('prev')}
          >
            [
          </button>
          <button
            type="button"
            class="na-step"
            title="下一个待处理（]）"
            aria-label="下一个待处理"
            onClick={() => actions.jumpAttention('next')}
          >
            ]
          </button>
        </span>
      </header>
      <div class="na-list">
        {sections.attention.map((item) => (
          <button
            key={item.sessionId}
            type="button"
            class="na-item status-rail-host"
            data-tier={item.tier}
            data-tone={TIER_TONE[item.tier]}
            data-id={item.sessionId}
            title={`${item.title} · ${item.label}`}
            onClick={() => actions.openSession(item.sessionId)}
          >
            <span class="na-glyph" aria-hidden="true">
              <svg class="icon" viewBox="0 0 24 24" focusable="false">
                <use href={TIER_GLYPH[item.tier]} />
              </svg>
            </span>
            <span class="na-main">
              <span class="na-line">
                <span class="engine-badge" title={engineLabel(item.engine)}>
                  {engineCode(item.engine) || '—'}
                </span>
                <span class="na-name">{item.title}</span>
                <span class="na-tag">{item.label}</span>
                <span class="na-age">
                  {formatAge(item.timestamp === null ? null : clock / 1000 - item.timestamp)}
                </span>
              </span>
              <span class="na-ask">{item.ask}</span>
            </span>
          </button>
        ))}
      </div>
    </section>
  ) : null;

  const toolbar = (
    <div class="fl-toolbar">
      <div class="fl-menu-wrap" ref={menuRef}>
        <button
          type="button"
          class="fl-menu-btn"
          aria-haspopup="menu"
          aria-expanded={menuOpen}
          title="会话分组方式"
          onClick={() => setMenuOpen((open) => !open)}
        >
          分组: <b>{GROUP_LABELS[snapshot.groupBy]}</b> <span class="fl-caret" aria-hidden="true">▾</span>
        </button>
        {menuOpen ? (
          <div class="fl-menu" role="menu" aria-label="会话分组方式">
            {GROUP_MODES.map((mode) => (
              <button
                key={mode}
                type="button"
                role="menuitemradio"
                aria-checked={snapshot.groupBy === mode}
                class="fl-menu-item"
                onClick={() => {
                  actions.setGroupBy(mode);
                  setMenuOpen(false);
                }}
              >
                <span class="fl-menu-check" aria-hidden="true">
                  {snapshot.groupBy === mode ? '✓' : ''}
                </span>
                {GROUP_LABELS[mode]}
              </button>
            ))}
          </div>
        ) : null}
      </div>
      <label class="fl-search">
        <svg class="icon fl-search-icon" viewBox="0 0 24 24" aria-hidden="true" focusable="false">
          <use href="#i-search" />
        </svg>
        <input
          id="fleetSearch"
          type="search"
          class="fl-search-input"
          value={snapshot.archiveOpen ? snapshot.archiveQuery : snapshot.fleetQuery}
          placeholder={snapshot.archiveOpen ? '搜索归档' : '搜索会话'}
          aria-label={snapshot.archiveOpen ? '搜索归档记录' : '搜索会话'}
          autocomplete="off"
          onInput={(event) => {
            const value = (event.currentTarget as HTMLInputElement).value;
            if (snapshot.archiveOpen) void actions.searchArchive(value);
            else actions.setFleetQuery(value);
          }}
        />
        <kbd class="fl-search-kbd" aria-hidden="true">/</kbd>
      </label>
      <button
        type="button"
        class="fl-density"
        aria-pressed={snapshot.density === 'comfortable'}
        title={snapshot.density === 'compact' ? '切换为宽松行高' : '切换为紧凑行高'}
        onClick={() => actions.setDensity(snapshot.density === 'compact' ? 'comfortable' : 'compact')}
      >
        {snapshot.density === 'compact' ? '紧凑' : '宽松'}
      </button>
    </div>
  );

  const sessionList = (
    <div class="fl-list" role="listbox" aria-label="会话列表" aria-multiselectable="true" onKeyDown={onListKeyDown}>
      {sections.activeGroups.map((group) => renderGroup(group, false))}
      {renderGroup(queuedGroup, false)}
      {renderGroup(sections.completedGroup, true)}
      {!sections.counts.all && !sections.attention.length ? (
        <p class="fl-empty">{emptyText}</p>
      ) : null}
    </div>
  );

  const archiveList = (
    <div class="fl-list fl-archive" aria-label="归档会话">
      <div class="fl-archive-head">
        <span class="fl-archive-title">归档 ({snapshot.archiveCount})</span>
        <button
          type="button"
          class="btn btn-ghost btn-sm"
          onClick={() => actions.setArchiveOpen(false)}
        >
          返回会话
        </button>
      </div>
      {snapshot.archiveItems.map((record) => {
        const when = record.archived_at ?? record.ended_at ?? record.created_at;
        return (
          <button
            key={record.session_id}
            type="button"
            class="fl-row fl-archive-row status-rail-host"
            data-status={record.status ?? 'completed'}
            data-tone={statusTone(record.status)}
            data-id={record.session_id}
            title={`${record.title ?? record.task_first_line ?? record.session_id} · ${record.end_reason_label || statusLabel(record.status)}`}
            onClick={() => onOpenArchiveRecord?.(record.session_id)}
          >
            <span class="engine-badge fl-engine" title={engineLabel(record.engine)}>
              {engineCode(record.engine) || '—'}
            </span>
            <span class="fl-title">{record.title || record.task_first_line || record.session_id}</span>
            <span class="fl-dur">{when === null || when === undefined ? '' : formatAge(clock / 1000 - when)}</span>
          </button>
        );
      })}
      {snapshot.archiveLoading ? <p class="fl-archive-note" role="status">正在读取归档…</p> : null}
      {snapshot.archiveError ? <p class="fl-archive-error" role="status">{snapshot.archiveError}</p> : null}
      {!snapshot.archiveLoading && !snapshot.archiveError && !snapshot.archiveItems.length ? (
        <p class="fl-archive-note">没有匹配的归档记录</p>
      ) : null}
      {snapshot.archiveHasMore && !snapshot.archiveLoading ? (
        <button
          type="button"
          class="btn btn-ghost btn-sm fl-archive-more"
          onClick={() => void actions.loadMoreArchive()}
        >
          加载更多
        </button>
      ) : null}
    </div>
  );

  const batchFailures = snapshot.batchFailures;
  const batchError = batchFailures.length
    ? (batchFailures.find((entry) => snapshot.selection.includes(entry.sessionId)) ?? batchFailures[0])?.message ?? ''
    : '';
  const batchBar = snapshot.selection.length ? (
    <div class="fl-batchbar" role="region" aria-label="批量操作">
      <span class="fl-batch-count">已选 {snapshot.selection.length} 项</span>
      <button
        type="button"
        class="btn btn-ghost btn-sm"
        disabled={snapshot.batchBusy}
        title="只归档所选会话中已完成且没有进程的部分"
        onClick={() => void actions.batchArchiveSelected([...snapshot.selection])}
      >
        归档已完成
      </button>
      <button
        type="button"
        class="btn btn-sm fl-batch-danger"
        data-armed={armedConfirm ? 'true' : undefined}
        disabled={snapshot.batchBusy}
        onClick={terminateSelected}
      >
        {armedConfirm ? `确认终止 ${armedConfirm.ids.length} 项` : '终止所选'}
      </button>
      <button
        type="button"
        class="btn btn-ghost btn-sm"
        onClick={() => actions.clearSelection()}
      >
        取消
      </button>
      {batchError ? <p class="fl-batch-error" role="alert">{batchError}</p> : null}
    </div>
  ) : null;

  const onResizePointerDown = (event: JSX.TargetedPointerEvent<HTMLDivElement>): void => {
    if (typeof window === 'undefined') return;
    const startX = event.clientX;
    const startWidth = snapshot.fleetWidth;
    const onMove = (move: PointerEvent): void => {
      actions.setFleetWidth(startWidth + (move.clientX - startX));
    };
    const onUp = (): void => {
      window.removeEventListener('pointermove', onMove);
      window.removeEventListener('pointerup', onUp);
      window.removeEventListener('pointercancel', onUp);
    };
    window.addEventListener('pointermove', onMove);
    window.addEventListener('pointerup', onUp);
    window.addEventListener('pointercancel', onUp);
    event.preventDefault();
  };

  const onResizerKeyDown = (event: JSX.TargetedKeyboardEvent<HTMLDivElement>): void => {
    if (event.key === 'ArrowLeft') {
      event.preventDefault();
      actions.setFleetWidth(snapshot.fleetWidth - FLEET_WIDTH.step);
    } else if (event.key === 'ArrowRight') {
      event.preventDefault();
      actions.setFleetWidth(snapshot.fleetWidth + FLEET_WIDTH.step);
    } else if (event.key === 'Home') {
      event.preventDefault();
      actions.setFleetWidth(FLEET_WIDTH.min);
    } else if (event.key === 'End') {
      event.preventDefault();
      actions.setFleetWidth(FLEET_WIDTH.max);
    }
  };

  return (
    <aside
      class="fleet-rail"
      id="fleetRail"
      aria-label="会话"
      data-density={snapshot.density}
      style={{ width: `${snapshot.fleetWidth}px` }}
    >
      {attentionZone}
      {toolbar}
      {snapshot.archiveOpen ? archiveList : sessionList}
      {batchBar}
      <footer class="fl-foot">
        <button type="button" class="btn fl-new" onClick={onNewSession}>
          <svg class="icon" viewBox="0 0 24 24" aria-hidden="true" focusable="false">
            <use href="#i-plus" />
          </svg>
          <span class="fl-new-label">新建</span>
          <kbd>Ctrl N</kbd>
        </button>
        <button
          type="button"
          class="btn btn-ghost btn-sm fl-archive-toggle"
          aria-pressed={snapshot.archiveOpen}
          onClick={() => actions.setArchiveOpen(!snapshot.archiveOpen)}
        >
          归档 ({snapshot.archiveTotal})
        </button>
      </footer>
      <div
        class="fleet-resizer"
        role="separator"
        aria-orientation="vertical"
        aria-label="调整会话栏宽度"
        aria-valuemin={FLEET_WIDTH.min}
        aria-valuemax={FLEET_WIDTH.max}
        aria-valuenow={snapshot.fleetWidth}
        tabIndex={0}
        onPointerDown={onResizePointerDown}
        onKeyDown={onResizerKeyDown}
        onDblClick={() => actions.setFleetWidth(FLEET_WIDTH.default)}
      />
    </aside>
  );
}
