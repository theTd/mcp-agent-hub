/**
 * `Ctrl+K`: the spotlight command palette.
 *
 * It consumes already-cached props only — sessions, cached archive rows, profiles, actions, settings
 * pages, recent choices — and performs **zero** network work on open, filter or highlight move. The
 * matching is `fuzzy.ts`, and highlights are Preact `<mark>` spans built from ranges, never markup.
 */
import type { JSX } from 'preact';
import { useEffect, useMemo, useRef, useState } from 'preact/hooks';

import { highlightSegments, matchText, rankItems } from './fuzzy';
import type { FuzzyRange } from './fuzzy';
import type {
  CommandPaletteProps,
  PaletteAction,
  PaletteArchiveSession,
  PaletteRecentChoice,
  PaletteSession,
  PaletteSettingsPage,
} from './types';
import './commands.css';

type GroupKey = 'attention' | 'sessions' | 'actions' | 'settings' | 'profiles';

const GROUP_LABELS: Readonly<Record<GroupKey, string>> = {
  attention: '需要处理',
  sessions: '会话',
  actions: '快捷操作',
  settings: '设置页面',
  profiles: '快速启动',
};

const GROUP_ORDER: readonly GroupKey[] = ['attention', 'sessions', 'actions', 'settings', 'profiles'];
const EMPTY_QUERY_ATTENTION = 5;
const EMPTY_QUERY_SESSIONS = 5;

interface Row {
  /** Unique in the whole list: React/DOM identity and the offset map key. */
  key: string;
  /** Recents identity, e.g. `session:s-1`; shared with `PaletteRecentChoice`. */
  boostKey: string;
  kind: 'attention' | 'session' | 'archive' | 'action' | 'settings' | 'profile' | 'fallback';
  label: string;
  meta: string;
  keys?: readonly string[];
  ranges: readonly FuzzyRange[];
  disabled: boolean;
  run(): void;
}

interface Group {
  key: GroupKey;
  label: string;
  rows: Row[];
}

interface Scored {
  row: Row;
  score: number;
}

function Icon({ href, className = 'icon' }: { href: string; className?: string }): JSX.Element {
  return (
    <svg className={className} viewBox="0 0 24 24" aria-hidden="true" focusable="false">
      <use href={href} />
    </svg>
  );
}

function focusables(root: HTMLElement): HTMLElement[] {
  const selector = 'button:not([disabled]), input:not([disabled]), textarea:not([disabled]), select:not([disabled]), [tabindex]:not([tabindex="-1"])';
  return Array.from(root.querySelectorAll<HTMLElement>(selector))
    .filter((element) => !element.closest('[hidden]'));
}

function firstLine(text: string | null | undefined, max = 72): string {
  if (!text) return '';
  const line = text.split(/\r?\n/, 1)[0]?.trim() ?? '';
  return line.length > max ? `${line.slice(0, max)}…` : line;
}

function sessionLabel(
  title: string | null | undefined,
  task: string | null | undefined,
  id: string,
): string {
  return firstLine(title) || firstLine(task) || id;
}

function ageText(seconds: number | null | undefined, nowMs: number): string {
  if (typeof seconds !== 'number' || !Number.isFinite(seconds) || seconds <= 0) return '';
  const delta = Math.max(0, Math.floor(nowMs / 1000 - seconds));
  if (delta < 60) return '刚刚';
  if (delta < 3_600) return `${Math.floor(delta / 60)} 分钟前`;
  if (delta < 86_400) return `${Math.floor(delta / 3_600)} 小时前`;
  return `${Math.floor(delta / 86_400)} 天前`;
}

function ageSeconds(seconds: number | null | undefined): number {
  return typeof seconds === 'number' && Number.isFinite(seconds) && seconds > 0 ? seconds : 0;
}

function boostOf(key: string, boost: ReadonlySet<string>): number {
  return boost.has(key) ? 60 : 0;
}

/** Highlight ranges for the visible label, whichever field produced the ranking score. */
function displayRanges(label: string, query: string): readonly FuzzyRange[] {
  const trimmed = query.trim();
  if (!trimmed) return [];
  return matchText(trimmed, label)?.ranges ?? [];
}

interface SessionEntry {
  kind: 'session' | 'archive';
  id: string;
  label: string;
  engine: string;
  status: string;
  at: number;
}

function liveEntries(sessions: readonly PaletteSession[]): SessionEntry[] {
  return sessions.map((session) => ({
    kind: 'session' as const,
    id: session.sessionId,
    label: sessionLabel(session.title, session.task, session.sessionId),
    engine: session.engine,
    status: session.status,
    at: session.updatedAt ?? 0,
  }));
}

function archiveEntries(archiveRecords: readonly PaletteArchiveSession[]): SessionEntry[] {
  return archiveRecords.map((archive) => ({
    kind: 'archive' as const,
    id: archive.sessionId,
    label: sessionLabel(archive.title, archive.task, archive.sessionId),
    engine: archive.engine ?? '',
    status: archive.status ?? '已归档',
    at: archive.endedAt ?? 0,
  }));
}

function attentionEntries(sessions: readonly PaletteSession[]): SessionEntry[] {
  return sessions
    .filter((session) => Boolean(session.pending))
    .map((session) => ({
      kind: 'session' as const,
      id: session.sessionId,
      label: sessionLabel(session.title, session.task, session.sessionId),
      engine: session.engine,
      status: session.pending?.kind === 'question' ? '提问' : '审批',
      at: ageSeconds(session.pending?.createdAt),
    }))
    .sort((left, right) => {
      const leftAt = left.at || Number.MAX_SAFE_INTEGER;
      const rightAt = right.at || Number.MAX_SAFE_INTEGER;
      return leftAt - rightAt;
    });
}

export function CommandPalette(props: CommandPaletteProps): JSX.Element | null {
  const {
    open,
    sessions,
    archiveRecords,
    profiles,
    actions,
    settingsPages,
    recentChoices,
    now,
    onClose,
    onFocusAttention,
    onFocusSession,
    onOpenArchiveSession,
    onRunAction,
    onOpenSettingsPage,
    onLaunchProfile,
    onLaunchWithTask,
    returnFocusTo,
  } = props;

  const [query, setQuery] = useState('');
  const [activeIndex, setActiveIndex] = useState(0);
  const dialogRef = useRef<HTMLDivElement | null>(null);
  const inputRef = useRef<HTMLInputElement | null>(null);
  const listRef = useRef<HTMLDivElement | null>(null);
  const openerRef = useRef<HTMLElement | null>(null);
  const wasOpen = useRef(false);

  const nowMs = useMemo(() => now ?? Date.now(), [now]);
  const trimmed = query.trim();
  const boost = useMemo(() => {
    // Recents only break ties between real matches; an empty query keeps the natural order.
    if (!trimmed) return new Set<string>();
    return new Set((recentChoices ?? []).map((choice: PaletteRecentChoice) => `${choice.kind}:${choice.id}`));
  }, [recentChoices, trimmed]);

  const groups = useMemo<Group[]>(() => {
    const built: Group[] = [];
    const add = (key: GroupKey, scored: readonly Scored[]): void => {
      if (!scored.length) return;
      built.push({
        key,
        label: GROUP_LABELS[key],
        rows: scored
          .slice()
          .sort((left, right) => right.score - left.score)
          // Ranking may win on the engine or the id; the visible text is the label, so its
          // highlight ranges must come from the label or a `<mark>` would cover the wrong letters.
          .map((entry) => ({ ...entry.row, ranges: displayRanges(entry.row.label, trimmed) })),
      });
    };

    // ------------------------------------------------------------------ 需要处理
    const pending = attentionEntries(sessions);
    const attentionScored: Scored[] = (trimmed
      ? rankItems(trimmed, pending, (entry) => [entry.label, entry.engine, entry.id])
        .map((ranked) => ({ entry: ranked.item, score: ranked.score, ranges: ranked.ranges }))
      : pending.map((entry) => ({ entry, score: 0, ranges: [] as readonly FuzzyRange[] }))
    ).map(({ entry, score, ranges }) => {
      const live = sessions.find((session) => session.sessionId === entry.id);
      const request = live?.pending;
      return {
        row: {
          key: `attention:${entry.id}`,
          boostKey: `session:${entry.id}`,
          kind: 'attention' as const,
          label: entry.label,
          meta: [
            request?.kind === 'question' ? '提问' : '审批',
            entry.engine,
            ageText(request?.createdAt ?? null, nowMs),
          ].filter(Boolean).join(' · '),
          ranges,
          disabled: false,
          run: () => {
            if (request) onFocusAttention?.(entry.id, request.requestId);
            else onFocusSession?.(entry.id);
          },
        },
        score: score + boostOf(`session:${entry.id}`, boost),
      };
    }).slice(0, trimmed ? undefined : EMPTY_QUERY_ATTENTION);
    add('attention', attentionScored);

    // ------------------------------------------------- 会话 (live + cached archive)
    const entries = [...liveEntries(sessions), ...archiveEntries(archiveRecords ?? [])];
    const sessionScored: Scored[] = (trimmed
      ? rankItems(trimmed, entries, (entry) => [entry.label, entry.engine, entry.id])
        .map((ranked) => ({ entry: ranked.item, score: ranked.score, ranges: ranked.ranges }))
      : entries
        .slice()
        .sort((left, right) => right.at - left.at)
        .map((entry) => ({ entry, score: 0, ranges: [] as readonly FuzzyRange[] }))
    ).map(({ entry, score, ranges }) => ({
      row: {
        key: `sessions:${entry.kind}:${entry.id}`,
        boostKey: `${entry.kind}:${entry.id}`,
        kind: entry.kind,
        label: entry.label,
        meta: [entry.engine, entry.status, entry.kind === 'archive' ? '已归档' : '']
          .filter(Boolean)
          .join(' · '),
        ranges,
        disabled: false,
        run: () => {
          if (entry.kind === 'archive') onOpenArchiveSession?.(entry.id);
          else onFocusSession?.(entry.id);
        },
      },
      score: score + boostOf(`${entry.kind}:${entry.id}`, boost),
    })).slice(0, trimmed ? undefined : EMPTY_QUERY_SESSIONS);
    add('sessions', sessionScored);

    // ------------------------------------------------------------------ 快捷操作
    const actionScored: Scored[] = (trimmed
      ? rankItems(trimmed, actions, (action: PaletteAction) => [
        action.label,
        action.id,
        ...(action.keywords ?? []),
      ]).map((ranked) => ({ action: ranked.item, score: ranked.score, ranges: ranked.ranges }))
      : actions.map((action) => ({ action, score: 0, ranges: [] as readonly FuzzyRange[] }))
    ).map(({ action, score, ranges }) => ({
      row: {
        key: `actions:${action.id}`,
        boostKey: `action:${action.id}`,
        kind: 'action' as const,
        label: action.label,
        meta: action.disabled ? action.disabledReason ?? '当前不可用' : '',
        keys: action.keys,
        ranges,
        disabled: action.disabled === true,
        run: () => onRunAction?.(action.id),
      },
      score: score + boostOf(`action:${action.id}`, boost),
    }));
    add('actions', actionScored);

    // ---------------------------------------------------------------- 设置页面
    const settingScored: Scored[] = (trimmed
      ? rankItems(trimmed, settingsPages, (page: PaletteSettingsPage) => [
        page.label,
        page.id,
        ...(page.keywords ?? []),
      ]).map((ranked) => ({ page: ranked.item, score: ranked.score, ranges: ranked.ranges }))
      : settingsPages.map((page) => ({ page, score: 0, ranges: [] as readonly FuzzyRange[] }))
    ).map(({ page, score, ranges }) => ({
      row: {
        key: `settings:${page.id}`,
        boostKey: `settings:${page.id}`,
        kind: 'settings' as const,
        label: page.label,
        meta: '设置',
        ranges,
        disabled: false,
        run: () => onOpenSettingsPage?.(page.id),
      },
      score: score + boostOf(`settings:${page.id}`, boost),
    }));
    add('settings', settingScored);

    // ---------------------------------------------------------------- 快速启动
    if (trimmed) {
      const launchable = profiles.filter((profile) => profile.enabled !== false);
      const profileScored: Scored[] = rankItems(trimmed, launchable, (profile) => [
        profile.name,
        profile.id,
        profile.engine,
      ]).map((ranked) => ({
        row: {
          key: `profiles:${ranked.item.id}`,
          boostKey: `profile:${ranked.item.id}`,
          kind: 'profile' as const,
          label: ranked.item.name || ranked.item.id,
          meta: [ranked.item.engine, '启动'].join(' · '),
          ranges: ranked.ranges,
          disabled: false,
          run: () => onLaunchProfile?.(ranked.item.id),
        },
        score: ranked.score + boostOf(`profile:${ranked.item.id}`, boost),
      }));
      add('profiles', profileScored);
    }

    return built;
  }, [
    sessions,
    archiveRecords,
    profiles,
    actions,
    settingsPages,
    boost,
    trimmed,
    nowMs,
    onFocusAttention,
    onFocusSession,
    onOpenArchiveSession,
    onRunAction,
    onOpenSettingsPage,
    onLaunchProfile,
  ]);

  const rows = useMemo(() => groups.flatMap((group) => group.rows), [groups]);
  const noMatch = Boolean(trimmed) && rows.length === 0;

  const fallbackRow: Row | null = useMemo(() => (noMatch
    ? {
      key: 'fallback:new-session',
      boostKey: 'fallback:new-session',
      kind: 'fallback',
      label: '新建会话并以此为任务…',
      meta: trimmed,
      ranges: [],
      disabled: false,
      run: () => onLaunchWithTask?.(trimmed),
    }
    : null), [noMatch, trimmed, onLaunchWithTask]);

  const activeRows = useMemo(() => (fallbackRow ? [fallbackRow] : rows), [fallbackRow, rows]);
  const offsets = useMemo(() => {
    const map = new Map<string, number>();
    activeRows.forEach((row, index) => map.set(row.key, index));
    return map;
  }, [activeRows]);

  useEffect(() => {
    if (activeIndex < activeRows.length) return;
    setActiveIndex(activeRows.length ? activeRows.length - 1 : 0);
  }, [activeRows.length, activeIndex]);

  useEffect(() => {
    if (!open) {
      wasOpen.current = false;
      return undefined;
    }
    if (wasOpen.current) return undefined;
    wasOpen.current = true;
    openerRef.current = returnFocusTo
      ?? (typeof document !== 'undefined' && document.activeElement instanceof HTMLElement
        ? document.activeElement
        : null);
    setQuery('');
    setActiveIndex(0);
    const timer = setTimeout(() => inputRef.current?.focus(), 0);
    return () => clearTimeout(timer);
  }, [open, returnFocusTo]);

  useEffect(() => {
    if (open) return;
    const opener = openerRef.current;
    openerRef.current = null;
    if (opener && opener.isConnected) opener.focus();
  }, [open]);

  useEffect(() => {
    if (!open) return;
    const list = listRef.current;
    if (!list) return;
    const selected = list.querySelector<HTMLElement>(`[data-row-index="${activeIndex}"]`);
    if (selected && typeof selected.scrollIntoView === 'function') {
      selected.scrollIntoView({ block: 'nearest' });
    }
  }, [open, activeIndex]);

  if (!open) return null;

  const runRow = (row: Row | undefined): void => {
    if (!row || row.disabled) return;
    row.run();
    onClose();
  };

  const onKeyDown = (event: JSX.TargetedKeyboardEvent<HTMLDivElement>): void => {
    // A Chinese IME candidate confirmation also reports Enter/Escape; those are not commands.
    if (event.isComposing || event.keyCode === 229) return;
    const key = event.key;
    if (key === 'Escape') {
      event.preventDefault();
      event.stopPropagation();
      if (query) {
        setQuery('');
        setActiveIndex(0);
        // The clear button is about to unmount; without this, focus falls to <body> and the next
        // Esc never reaches the dialog. The search field keeps the palette closable.
        inputRef.current?.focus();
      } else {
        onClose();
      }
      return;
    }
    if ((event.ctrlKey || event.metaKey) && !event.altKey && key.toLowerCase() === 'k') {
      event.preventDefault();
      onClose();
      return;
    }
    if (key === 'ArrowDown' || key === 'ArrowUp') {
      event.preventDefault();
      if (!activeRows.length) return;
      const delta = key === 'ArrowDown' ? 1 : -1;
      setActiveIndex((current) => (current + delta + activeRows.length) % activeRows.length);
      return;
    }
    if (key === 'Enter') {
      event.preventDefault();
      runRow(activeRows[activeIndex]);
      return;
    }
    if (key === 'Tab') {
      const root = dialogRef.current;
      if (!root) return;
      const items = focusables(root);
      if (!items.length) return;
      const first = items[0];
      const last = items[items.length - 1];
      const active = document.activeElement;
      if (event.shiftKey && (active === first || active === root)) {
        event.preventDefault();
        last.focus();
      } else if (!event.shiftKey && (active === last || active === root)) {
        event.preventDefault();
        first.focus();
      }
    }
  };

  const renderRow = (row: Row, index: number): JSX.Element => {
    const selected = index === activeIndex;
    return (
      <div
        key={row.key}
        id={`cp-row-${index}`}
        data-row-index={index}
        class="cp-row"
        data-kind={row.kind}
        role="option"
        aria-selected={selected}
        aria-disabled={row.disabled ? 'true' : undefined}
        onMouseDown={(event) => event.preventDefault()}
        onMouseEnter={() => setActiveIndex(index)}
        onClick={() => runRow(row)}
      >
        {row.kind === 'attention' ? <span class="cp-rail" aria-hidden="true" /> : null}
        <span class="cp-label">
          {highlightSegments(row.label, row.ranges).map((segment, at) => (
            segment.hit
              ? <mark key={at} class="cp-hit">{segment.text}</mark>
              : <span key={at}>{segment.text}</span>
          ))}
        </span>
        {row.meta ? <span class="cp-meta">{row.meta}</span> : null}
        {row.keys?.length ? (
          <span class="cp-keys">
            {row.keys.map((chord, at) => (
              <span key={`${chord}-${at}`} class="cp-chord">
                {at > 0 ? <span class="cp-plus" aria-hidden="true">+</span> : null}
                <kbd class="cp-kbd">{chord}</kbd>
              </span>
            ))}
          </span>
        ) : null}
      </div>
    );
  };

  return (
    <div
      class="modal-backdrop cp-backdrop"
      onMouseDown={(event) => {
        if (event.target === event.currentTarget) onClose();
      }}
    >
      <div
        class="modal cp-modal"
        role="dialog"
        aria-modal="true"
        aria-label="命令面板"
        tabIndex={-1}
        ref={dialogRef}
        onKeyDown={onKeyDown}
      >
        <div class="cp-search-row">
          <Icon href="#i-search" className="icon icon-sm cp-search-icon" />
          <input
            ref={inputRef}
            class="cp-search"
            role="combobox"
            aria-expanded="true"
            aria-controls="cp-list"
            aria-autocomplete="list"
            aria-activedescendant={activeRows.length
              ? `cp-row-${Math.min(activeIndex, activeRows.length - 1)}`
              : undefined}
            aria-label="搜索会话、操作与设置"
            placeholder="搜索会话、操作与设置…"
            autoComplete="off"
            spellcheck={false}
            value={query}
            onInput={(event) => {
              setQuery(event.currentTarget.value);
              setActiveIndex(0);
            }}
          />
          {query ? (
            <button
              type="button"
              class="icon-btn cp-clear"
              aria-label="清除搜索"
              onClick={() => {
                setQuery('');
                setActiveIndex(0);
                inputRef.current?.focus();
              }}
            >
              <Icon href="#i-x" />
            </button>
          ) : null}
        </div>

        <div class="cp-list" id="cp-list" role="listbox" aria-label="结果" ref={listRef}>
          {fallbackRow ? (
            <>
              <div class="cp-empty">没有匹配「{trimmed}」</div>
              {renderRow(fallbackRow, 0)}
            </>
          ) : (
            GROUP_ORDER.map((groupKey) => {
              const group = groups.find((entry) => entry.key === groupKey);
              if (!group) return null;
              const offset = offsets.get(group.rows[0].key) ?? 0;
              return (
                <div key={group.key} class="cp-group" role="group" aria-label={group.label}>
                  <div class="cp-group-label">{group.label}</div>
                  {group.rows.map((row, index) => renderRow(row, offset + index))}
                </div>
              );
            })
          )}
        </div>

        <div class="cp-foot">↑↓ 导航 · Enter 执行 · Esc 关闭</div>
      </div>
    </div>
  );
}
