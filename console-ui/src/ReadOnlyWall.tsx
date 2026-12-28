/**
 * The read-only thumbnail wall: one card per session, painted only from the 2.5 s snapshot.
 *
 * No xterm, no transcript request, no per-card fetch — a card can never run a command or hold a
 * socket. The pinned 需要处理 section comes first, then the same grouping the Fleet rail is using, so
 * switching views never rearranges the runner's mental model. Each card is a real button with roving
 * tabindex; Enter opens the session in the workspace.
 */
import type { JSX } from 'preact';
import { useState } from 'preact/hooks';

import {
  engineCode,
  engineLabel,
  formatDuration,
  sessionLabel,
  statusLabel,
  statusTone,
} from './fleet-derivations';
import type { WallActions, HubSnapshot } from './hub-store';
import type { AttentionItem, FleetSections, GroupByMode, HubSession, WallSection } from './hub-types';

export interface ReadOnlyWallProps {
  snapshot: HubSnapshot;
  sections: FleetSections;
  actions: WallActions;
  /** Epoch milliseconds; the shell passes the same clock the rail uses. */
  now?: number;
}

type WallFilter = 'all' | 'attention' | 'active' | 'queued' | 'completed';

const FILTERS: ReadonlyArray<{ key: WallFilter; label: string }> = [
  { key: 'all', label: '全部' },
  { key: 'attention', label: '需要处理' },
  { key: 'active', label: '运行中' },
  { key: 'queued', label: '排队' },
  { key: 'completed', label: '已完成' },
];

const GROUP_LABELS: Readonly<Record<GroupByMode, string>> = {
  project: '项目',
  parent: '父会话',
  engine: '引擎',
  status: '状态',
  none: '不分组',
};

/** Tiers whose card shows the callout instead of the transcript preview. */
const CALLOUT_TIERS: ReadonlySet<AttentionItem['tier']> = new Set(['escalated', 'approval', 'question']);

function clockLabel(ms: number | null): string {
  if (ms === null) return '--:--';
  const date = new Date(ms);
  const hours = String(date.getHours()).padStart(2, '0');
  const minutes = String(date.getMinutes()).padStart(2, '0');
  return `${hours}:${minutes}`;
}

function projectChip(session: HubSession): string {
  const repo = (session.git_repo_label ?? '').trim();
  const worktree = (session.worktree_name ?? '').trim();
  if (repo) return worktree && worktree !== repo ? `${repo} (${worktree})` : repo;
  const cwd = (session.cwd ?? '').trim();
  if (!cwd) return '';
  const parts = cwd.split(/[\\/]+/).filter(Boolean);
  return parts[parts.length - 1] ?? '';
}

/**
 * The one-line model readout the legacy session cards printed, rebuilt from the snapshot row.
 *
 * `effective_model` is what the engine actually launched with, `model` is only the request; the
 * thinking level rides along after a separator so `...-flash-261017 · max` reads as one fact.
 * Empty on both halves collapses to `''`, and the card then renders no line at all.
 */
export function modelLine(session: HubSession): string {
  return [session.effective_model_label || session.effective_model || session.model, session.effective_thinking_level]
    .map((value) => String(value ?? '').trim())
    .filter(Boolean)
    .join(' · ');
}

function previewText(session: HubSession): string {
  const candidate = session.final_response_preview
    || session.last_response
    || session.current_activity
    || session.task
    || '';
  const flat = String(candidate).replace(/\s+/g, ' ').trim();
  return flat || '（暂无输出）';
}

function durationSeconds(session: HubSession, clockMs: number): number | null {
  const created = session.created_at;
  if (typeof created !== 'number' || !Number.isFinite(created) || created <= 0) return null;
  const nowSeconds = clockMs / 1000;
  if (session.process_alive) return Math.max(0, nowSeconds - created);
  const ended = session.ended_at ?? session.last_output_at ?? nowSeconds;
  return Math.max(0, ended - created);
}

export function ReadOnlyWall({ snapshot, sections, actions, now }: ReadOnlyWallProps): JSX.Element {
  const clock = now ?? Date.now();
  const [filter, setFilter] = useState<WallFilter>('all');
  const [focusId, setFocusId] = useState<string | null>(null);

  const wallCounts: Record<WallFilter, number> = { all: 0, attention: 0, active: 0, queued: 0, completed: 0 };
  for (const section of sections.wallSections) {
    wallCounts.all += section.count;
    wallCounts[section.kind] += section.count;
  }

  const visible: WallSection[] = sections.wallSections.filter(
    (section) => filter === 'all' || section.kind === filter,
  );
  const attentionById = new Map(sections.attention.map((item) => [item.sessionId, item]));
  const orderedIds = visible.flatMap((section) => section.sessions.map((session) => session.session_id));
  const effectiveFocus = focusId && orderedIds.includes(focusId) ? focusId : (orderedIds[0] ?? null);
  const cardCount = visible.reduce((total, section) => total + section.count, 0);

  const syncParts: string[] = [];
  if (snapshot.fleetQuery.trim()) syncParts.push(`搜索“${snapshot.fleetQuery.trim()}”`);
  syncParts.push(`分组：${GROUP_LABELS[snapshot.groupBy]}`);

  const onBodyKeyDown = (event: JSX.TargetedKeyboardEvent<HTMLDivElement>): void => {
    if (event.key !== 'ArrowRight' && event.key !== 'ArrowDown'
      && event.key !== 'ArrowLeft' && event.key !== 'ArrowUp'
      && event.key !== 'Home' && event.key !== 'End') {
      return;
    }
    const cards = Array.from(event.currentTarget.querySelectorAll<HTMLElement>('.wall-card'));
    if (!cards.length) return;
    const current = (event.target as Element | null)?.closest?.('.wall-card') as HTMLElement | null;
    const index = current ? cards.indexOf(current) : -1;
    let next = 0;
    if (event.key === 'ArrowRight' || event.key === 'ArrowDown') next = Math.min(cards.length - 1, index + 1);
    else if (event.key === 'ArrowLeft' || event.key === 'ArrowUp') next = Math.max(0, index - 1);
    else if (event.key === 'End') next = cards.length - 1;
    event.preventDefault();
    const target = cards[Math.max(0, next)];
    if (!target) return;
    setFocusId(target.dataset.id ?? null);
    target.focus();
  };

  const renderCard = (session: HubSession): JSX.Element => {
    const attention = attentionById.get(session.session_id);
    const callout = attention && CALLOUT_TIERS.has(attention.tier) ? attention : null;
    const chip = projectChip(session);
    const steps = session.step_count > 0 ? `${session.step_count} 步` : '';
    const tone = attention?.tier === 'escalated' ? 'escalated' : statusTone(session.status);
    const label = sessionLabel(session);
    const model = modelLine(session);
    const rawId = session.effective_model || session.model;
    const modelTitle = session.effective_model_label && rawId && session.effective_model_label !== rawId
      ? `${model} (${rawId})` : model;
    const duration = durationSeconds(session, clock);
    return (
      <button
        key={session.session_id}
        type="button"
        class="wall-card status-rail-host"
        data-id={session.session_id}
        data-status={session.status}
        data-tone={tone}
        aria-label={`${label}，${statusLabel(session.status)}${steps ? `，${steps}` : ''}${model ? `，模型 ${model}` : ''}`}
        tabIndex={effectiveFocus === session.session_id ? 0 : -1}
        onClick={() => actions.openSession(session.session_id)}
        onFocus={() => setFocusId(session.session_id)}
      >
        <span class="wc-top">
          <span class="engine-badge wc-engine" title={engineLabel(session.engine)}>
            {engineCode(session.engine) || '—'}
          </span>
          <span class="wc-title">{label}</span>
          <span class="wc-dur">{duration === null ? '' : formatDuration(duration)}</span>
        </span>
        {model ? <span class="wc-model" title={modelTitle}>{model}</span> : null}
        {callout ? (
          <span class="wc-callout" data-tier={callout.tier}>
            <span class="wc-callout-kind">
              {callout.tier === 'escalated' ? (
                <svg class="icon wc-callout-icon" viewBox="0 0 24 24" aria-hidden="true" focusable="false">
                  <use href="#i-shield-alert" />
                </svg>
              ) : null}
              {callout.label}
            </span>
            <span class="wc-callout-text">{callout.ask}</span>
          </span>
        ) : (
          <span class="wc-preview">{previewText(session)}</span>
        )}
        <span class="wc-foot">
          {chip ? <span class="wc-chip" title={session.cwd ?? ''}>{chip}</span> : <span class="wc-chip wc-chip-empty">未分组</span>}
          {steps ? <span class="wc-steps">{steps}</span> : null}
          <span class="wc-status" data-tone={statusTone(session.status)}>{statusLabel(session.status)}</span>
        </span>
      </button>
    );
  };

  return (
    <section class="wall" id="sessionWall" aria-label="会话总览">
      <header class="wall-head">
        <div class="segmented wall-filters" role="group" aria-label="筛选会话">
          {FILTERS.map((entry) => (
            <button
              key={entry.key}
              type="button"
              aria-pressed={filter === entry.key}
              onClick={() => setFilter(entry.key)}
            >
              {entry.label}
              <span class="count-badge">{wallCounts[entry.key]}</span>
            </button>
          ))}
        </div>
        <div class="wall-sync">
          <span class="wall-sync-text">{syncParts.join(' · ')}</span>
          {snapshot.fleetQuery.trim() ? (
            <button
              type="button"
              class="wall-sync-clear"
              aria-label="清除搜索"
              title="清除搜索"
              onClick={() => actions.setFleetQuery('')}
            >
              ×
            </button>
          ) : null}
        </div>
        <span class="wall-meta">{cardCount} 个会话 · 快照 {clockLabel(snapshot.fetchedAt)}</span>
      </header>
      <div class="wall-body" onKeyDown={onBodyKeyDown}>
        {visible.length ? visible.map((section) => (
          <section
            key={section.key}
            class="wall-section"
            data-section={section.kind}
            aria-label={section.label}
          >
            <header class="wall-section-head">
              <h3 class="wall-section-title">{section.label}</h3>
              <span class="wall-section-count">{section.count}</span>
            </header>
            <div class="wall-grid">{section.sessions.map(renderCard)}</div>
          </section>
        )) : (
          <p class="wall-empty">没有符合筛选条件的会话</p>
        )}
      </div>
    </section>
  );
}
