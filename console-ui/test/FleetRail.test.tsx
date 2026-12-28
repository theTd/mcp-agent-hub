/**
 * The Fleet rail: pinned 需要处理 zone, toolbar (menu / search / density), grouped list, hover actions
 * with a two-step 终止, the batch bar, the footer and the resizer.
 */
import { render } from 'preact';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { FleetRail } from '../src/FleetRail';
import { deriveFleetSections } from '../src/fleet-derivations';
import type { FleetActions, HubSnapshot } from '../src/hub-store';
import { FLEET_WIDTH } from '../src/hub-store';
import type { ConsolePendingInteraction, FleetSections, HubSession } from '../src/hub-types';

const NOW = 1_700_000_000_000;

async function flush(): Promise<void> {
  for (let index = 0; index < 8; index += 1) await Promise.resolve();
}

function row(patch: Partial<HubSession> = {}): HubSession {
  return {
    session_id: 's-a',
    title: 'Ship the rail',
    task: null,
    engine: 'codex',
    agent_type: null,
    profile_id: null,
    model: null,
    effective_model: null,
    effective_model_label: null,
    effective_thinking_level: null,
    cwd: 'E:\\repo',
    status: 'running',
    end_reason: null,
    process_alive: true,
    turn_open: false,
    current_activity: null,
    step_count: 0,
    created_at: Math.floor(NOW / 1000) - 120,
    updated_at: Math.floor(NOW / 1000) - 30,
    last_output_at: Math.floor(NOW / 1000) - 30,
    ended_at: null,
    pending_interaction: null,
    ...patch,
  };
}

function pending(
  kind: 'approval_request' | 'question',
  patch: Partial<ConsolePendingInteraction> = {},
): ConsolePendingInteraction {
  return {
    request_id: 'req-1',
    session_id: 's-a',
    engine: 'codex',
    kind,
    title: 'Approve',
    summary: 'rm -rf build',
    prompt: '',
    source: 'codex',
    created_at: Math.floor(NOW / 1000) - 30,
    waiting_on: 'parent',
    can_respond: true,
    options: [],
    option_actions: null,
    escalated_by_reviewer: false,
    escalation_reason: null,
    gate_stage: null,
    gate_detail: null,
    subject_kind: null,
    subject_family: null,
    subject_summary: null,
    principle_required: false,
    active_principles: { count: 0, items: [] },
    review: null,
    ...patch,
  };
}

function makeSnapshot(patch: Partial<HubSnapshot> = {}): HubSnapshot {
  return {
    status: 'ready',
    error: null,
    consecutiveErrors: 0,
    globalSeq: 3,
    restartResult: null,
    sessions: [],
    persistedSessions: [],
    archiveTotal: 0,
    recentEvents: [],
    defaultCwd: 'E:\\repo',
    hubPort: 8123,
    concurrency: null,
    fetchedAt: NOW,
    openTabs: [],
    activeSlot: 0,
    splitEnabled: false,
    splitSlots: [null, null],
    slotViews: ['transcript', 'transcript'],
    viewMode: 'workspace',
    fleetQuery: '',
    groupBy: 'project',
    density: 'compact',
    fleetWidth: 320,
    collapsedGroups: {},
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
    ...patch,
  };
}

function makeActions() {
  return {
    openSession: vi.fn(),
    openInOtherSlot: vi.fn(),
    terminateSession: vi.fn(async () => true),
    setFleetQuery: vi.fn(),
    setGroupBy: vi.fn(),
    setDensity: vi.fn(),
    toggleGroupCollapsed: vi.fn(),
    setFleetWidth: vi.fn(),
    toggleSelection: vi.fn(),
    clearSelection: vi.fn(),
    setArchiveOpen: vi.fn(),
    searchArchive: vi.fn(async () => undefined),
    loadMoreArchive: vi.fn(async () => undefined),
    batchArchiveCompleted: vi.fn(async () => undefined),
    batchArchiveSelected: vi.fn(async () => undefined),
    batchTerminateSelected: vi.fn(async () => undefined),
    jumpAttention: vi.fn(() => null),
  };
}

function sectionsFor(snapshot: HubSnapshot): FleetSections {
  return deriveFleetSections(snapshot.sessions, {
    query: snapshot.fleetQuery,
    groupBy: snapshot.groupBy,
    collapsedGroups: snapshot.collapsedGroups,
  });
}

let host: HTMLDivElement;

beforeEach(() => {
  document.body.textContent = '';
  host = document.createElement('div');
  document.body.appendChild(host);
});

afterEach(() => {
  render(null, host);
});

async function mount(
  patch: Partial<HubSnapshot> = {},
  props: { onNewSession?: () => void; onOpenArchiveRecord?: (sessionId: string) => void } = {},
) {
  const snapshot = makeSnapshot(patch);
  const actions = makeActions();
  render(
    <FleetRail
      snapshot={snapshot}
      sections={sectionsFor(snapshot)}
      actions={actions as unknown as FleetActions}
      now={NOW}
      onNewSession={props.onNewSession}
      onOpenArchiveRecord={props.onOpenArchiveRecord}
    />,
    host,
  );
  await flush();
  return { snapshot, actions };
}

function click(element: Element | null | undefined): void {
  (element as HTMLElement | null)?.dispatchEvent(new MouseEvent('click', { bubbles: true }));
}

function rowFor(sessionId: string): HTMLElement | null {
  return host.querySelector<HTMLElement>(`.fl-list .fl-row[data-id="${sessionId}"]`);
}

it('keeps worktree details in the row tooltip', async () => {
  await mount({ sessions: [row({ session_id: 'wt', git_repo_label: 'repo', worktree_name: 'feat-a' })] });
  expect(rowFor('wt')?.title).toContain(' · feat-a');
  expect(rowFor('wt')?.textContent).not.toContain('feat-a');
});

describe('FleetRail pinned zone', () => {
  const pins: HubSession[] = [
    row({
      session_id: 'esc',
      title: 'Delete build',
      pending_interaction: pending('approval_request', { escalated_by_reviewer: true }),
    }),
    row({
      session_id: 'app',
      title: 'Rewrite history',
      pending_interaction: pending('approval_request'),
    }),
    row({
      session_id: 'q',
      title: 'Which branch?',
      pending_interaction: pending('question', { summary: '' }),
    }),
    row({ session_id: 'und', title: 'Ready to send', undelivered_count: 2, final_response_preview: 'all green' }),
    row({ session_id: 'err', title: 'Crashed turn', status: 'crashed', process_alive: false }),
  ];

  it('renders one pinned row per tier, in tier order, each with its reason tag', async () => {
    await mount({ sessions: pins });

    const zone = host.querySelector('.na-zone');
    expect(zone).not.toBeNull();
    expect(host.querySelector('.na-title')?.textContent).toBe('需要处理 (5)');

    const items = Array.from(host.querySelectorAll<HTMLElement>('.na-item'));
    expect(items.map((item) => item.dataset.tier)).toEqual([
      'escalated',
      'approval',
      'question',
      'undelivered',
      'error',
    ]);
    expect(items.map((item) => item.querySelector('.na-tag')?.textContent)).toEqual([
      '原则建议',
      '待批准',
      '待回复',
      '未送达',
      '异常',
    ]);
    expect(items[0]?.querySelector('.na-ask')?.textContent).toBe('rm -rf build');
    expect(items[3]?.querySelector('.na-ask')?.textContent).toBe('all green');
    expect(items[0]?.querySelector('.na-glyph use')?.getAttribute('href')).toBe('#i-shield-alert');
    expect(items[1]?.querySelector('.na-glyph use')?.getAttribute('href')).toBe('#i-shield');
    expect(items[4]?.querySelector('.na-glyph use')?.getAttribute('href')).toBe('#i-alert');
    expect(items[0]?.dataset.tone).toBe('escalated');
  });

  it('steps the queue from the zone header and opens a pinned row on click', async () => {
    const { actions } = await mount({ sessions: pins });

    const steps = Array.from(host.querySelectorAll<HTMLElement>('.na-step'));
    expect(steps.map((step) => step.textContent?.trim())).toEqual(['[', ']']);
    click(steps[0]);
    click(steps[1]);
    expect(actions.jumpAttention.mock.calls).toEqual([['prev'], ['next']]);

    click(host.querySelector('.na-item[data-id="q"]'));
    expect(actions.openSession).toHaveBeenCalledWith('q');
  });

  it('stays absent when no session needs anything', async () => {
    await mount({ sessions: [row({ session_id: 'quiet' })] });
    expect(host.querySelector('.na-zone')).toBeNull();
  });
});

describe('FleetRail toolbar', () => {
  it('opens a five-option grouping menu and closes it after a choice', async () => {
    const { actions } = await mount({ sessions: [row()] });

    expect(host.querySelector('.fl-menu')).toBeNull();
    expect(host.querySelector('.fl-menu-btn')?.textContent).toContain('项目');

    click(host.querySelector('.fl-menu-btn'));
    await flush();

    const items = Array.from(host.querySelectorAll<HTMLElement>('[role="menuitemradio"]'));
    expect(items).toHaveLength(5);
    expect(items.map((item) => item.textContent?.trim())).toEqual([
      '✓项目',
      '父会话',
      '引擎',
      '状态',
      '不分组',
    ]);
    expect(items[0]?.getAttribute('aria-checked')).toBe('true');
    expect(host.querySelector('.fleet-rail select')).toBeNull();

    click(items[2]);
    await flush();
    expect(actions.setGroupBy).toHaveBeenCalledWith('engine');
    expect(host.querySelector('.fl-menu')).toBeNull();
  });

  it('searches sessions through the store, with the / hint in the field', async () => {
    const { actions } = await mount({ sessions: [row()], fleetQuery: 'rail' });

    const input = host.querySelector<HTMLInputElement>('#fleetSearch');
    expect(input?.value).toBe('rail');
    expect(host.querySelector('.fl-search-kbd')?.textContent).toBe('/');

    if (!input) throw new Error('missing search input');
    input.value = 'tree';
    input.dispatchEvent(new Event('input', { bubbles: true }));
    await flush();
    expect(actions.setFleetQuery).toHaveBeenCalledWith('tree');
  });

  it('routes the same field to the archive search while the archive is open', async () => {
    const { actions } = await mount({ sessions: [row()], archiveOpen: true, archiveQuery: 'old' });
    const input = host.querySelector<HTMLInputElement>('#fleetSearch');
    if (!input) throw new Error('missing search input');
    expect(input.value).toBe('old');
    expect(input.placeholder).toBe('搜索归档');

    input.value = 'older';
    input.dispatchEvent(new Event('input', { bubbles: true }));
    await flush();
    expect(actions.searchArchive).toHaveBeenCalledWith('older');
    expect(actions.setFleetQuery).not.toHaveBeenCalled();
  });

  it('flips the density and names the current one', async () => {
    const compact = await mount({ sessions: [row()] });
    const button = host.querySelector<HTMLElement>('.fl-density');
    expect(button?.textContent).toBe('紧凑');
    expect(button?.getAttribute('aria-pressed')).toBe('false');
    click(button);
    expect(compact.actions.setDensity).toHaveBeenCalledWith('comfortable');

    render(null, host);
    await mount({ sessions: [row()], density: 'comfortable' });
    expect(host.querySelector('.fl-density')?.textContent).toBe('宽松');
    expect(host.querySelector('.fl-density')?.getAttribute('aria-pressed')).toBe('true');
    expect(host.querySelector<HTMLElement>('.fleet-rail')?.dataset.density).toBe('comfortable');
  });
});

describe('FleetRail list', () => {
  const repoRows = [
    row({ session_id: 'new', title: 'Newest', cwd: 'E:\\a', created_at: 300 }),
    row({ session_id: 'old', title: 'Older', cwd: 'E:\\a', created_at: 200 }),
  ];

  it('renders a collapsible group head with its count', async () => {
    const { actions } = await mount({ sessions: repoRows });

    const head = host.querySelector<HTMLElement>('.fl-group-head');
    expect(head?.querySelector('.fl-group-label')?.textContent).toBe('a');
    expect(head?.querySelector('.fl-group-count')?.textContent).toBe('(2)');
    expect(head?.querySelector('.fl-caret')?.textContent).toBe('▼');
    expect(head?.querySelector('.fl-group-toggle')?.getAttribute('aria-expanded')).toBe('true');

    click(head?.querySelector('.fl-group-toggle'));
    expect(actions.toggleGroupCollapsed).toHaveBeenCalledWith('path:e:/a');

    render(null, host);
    await mount({ sessions: repoRows, collapsedGroups: { 'path:e:/a': true } });
    expect(host.querySelector('.fl-group-head .fl-caret')?.textContent).toBe('▶');
    expect(host.querySelectorAll('.fl-row')).toHaveLength(0);
  });

  it('shows the completed bucket collapsed with a 全部归档 shortcut', async () => {
    const { actions } = await mount({
      sessions: [
        row({ session_id: 'done', status: 'completed', process_alive: false, ended_at: 900 }),
      ],
    });

    const heads = Array.from(host.querySelectorAll<HTMLElement>('.fl-group-head'));
    expect(heads).toHaveLength(1);
    expect(heads[0]?.textContent).toContain('已完成');
    expect(heads[0]?.querySelector('.fl-caret')?.textContent).toBe('▶');

    click(heads[0]?.querySelector('.fl-archive-all'));
    expect(actions.batchArchiveCompleted).toHaveBeenCalledTimes(1);
  });

  it('offers no 全部归档 when every completed row is archived already', async () => {
    await mount({
      sessions: [
        row({ session_id: 'old', status: 'completed', process_alive: false, ended_at: 900, archived: true }),
      ],
    });
    expect(host.querySelector('.fl-group-head')?.textContent).toContain('已完成');
    expect(host.querySelector('.fl-archive-all')).toBeNull();
  });

  it('leaves the queued bucket open only after an explicit first toggle', async () => {
    const { actions } = await mount({
      sessions: [row({ session_id: 'q', title: 'Waiting', status: 'queued', process_alive: false })],
    });

    const head = host.querySelector<HTMLElement>('.fl-group-head');
    expect(head?.textContent).toContain('排队中');
    expect(head?.querySelector('.fl-caret')?.textContent).toBe('▶');
    expect(host.querySelectorAll('.fl-list .fl-row')).toHaveLength(0);

    click(head?.querySelector('.fl-group-toggle'));
    expect(actions.toggleGroupCollapsed).toHaveBeenCalledWith('__queued__');
  });

  it('pairs the shield icon with the 原则建议 tag on an escalated group row', async () => {
    await mount({
      sessions: [row({ session_id: 'esc', title: 'Delete build', pending_interaction: pending('approval_request', { escalated_by_reviewer: true }) })],
    });

    const element = rowFor('esc');
    expect(element?.querySelector('.fl-glyph use')?.getAttribute('href')).toBe('#i-shield-alert');
    expect(element?.querySelector('.fl-tag')?.textContent).toBe('原则建议');
    expect(element?.querySelector<HTMLElement>('.fl-tag')?.dataset.tier).toBe('escalated');
  });

  it('renders each row with its engine, name, steps and duration', async () => {
    await mount({
      sessions: [
        row({ session_id: 'a', engine: 'claude', title: 'Fix the feed', step_count: 3, created_at: Math.floor(NOW / 1000) - 60 }),
      ],
      unreadCounts: { a: 7 },
    });

    const element = rowFor('a');
    expect(element?.querySelector('.fl-engine')?.textContent).toBe('cl');
    expect(element?.querySelector('.fl-engine')?.getAttribute('title')).toBe('Claude');
    expect(element?.querySelector('.fl-title')?.textContent).toBe('Fix the feed');
    expect(element?.querySelector('.fl-step')?.textContent).toBe('3 步');
    expect(element?.querySelector('.fl-dur')?.textContent).toBe('1m');
    expect(element?.getAttribute('aria-selected')).toBe('false');
    expect(element?.dataset.status).toBe('running');
    expect(element?.dataset.tone).toBe('run');
  });

  it('never paints an unread pill on the row, so the duration owns the right edge', async () => {
    // The rail used to repeat the tab's unread count as a blue pill after the duration, which
    // pushed `1m` / `45m` off the shared right edge. Unread steps now stay in the store only, for
    // the quiet dot on background workspace tabs (`.ws-tab-unread`).
    await mount({
      sessions: [
        row({ session_id: 'a', engine: 'claude', title: 'Fix the feed', step_count: 3, created_at: Math.floor(NOW / 1000) - 60 }),
      ],
      unreadCounts: { a: 37 },
    });

    const element = rowFor('a');
    expect(element?.querySelector('.fl-unread')).toBeNull();
    expect(element?.querySelector('[aria-label*="未读"]')).toBeNull();
    expect(element?.textContent).not.toContain('未读');
    expect(element?.textContent).not.toContain('37');

    // The duration is the last in-flow node; only the absolutely positioned hover actions follow it.
    const duration = element?.querySelector('.fl-dur');
    expect(duration?.textContent).toBe('1m');
    const next = duration?.nextElementSibling as HTMLElement | null;
    expect(next?.classList.contains('fl-actions')).toBe(true);
    expect(next?.nextElementSibling).toBeNull();
  });

  it('opens on click, selects on ctrl-click and range-selects on shift-click', async () => {
    const { actions } = await mount({ sessions: repoRows });

    click(rowFor('new'));
    expect(actions.openSession).toHaveBeenCalledWith('new');

    rowFor('new')?.dispatchEvent(new MouseEvent('click', { bubbles: true, ctrlKey: true }));
    expect(actions.toggleSelection).toHaveBeenCalledWith('new');

    rowFor('new')?.dispatchEvent(new MouseEvent('click', { bubbles: true, shiftKey: true }));
    expect(actions.toggleSelection).toHaveBeenCalledWith('new', { range: true });
  });

  it('marks the panes that are already on screen and the rows that are selected', async () => {
    await mount({
      sessions: repoRows,
      splitSlots: ['new', null],
      selection: ['old'],
    });
    expect(rowFor('new')?.dataset.active).toBe('true');
    expect(rowFor('old')?.dataset.active).toBeUndefined();
    expect(rowFor('old')?.getAttribute('aria-selected')).toBe('true');
  });

  it('exposes hover actions for open, terminal and a two-step terminate', async () => {
    const { actions } = await mount({ sessions: [row({ session_id: 'a' })] });

    const buttons = Array.from(host.querySelectorAll<HTMLElement>('.fl-row .fl-act'));
    expect(buttons).toHaveLength(3);
    click(buttons[0]);
    expect(actions.openSession).toHaveBeenCalledWith('a');
    click(buttons[1]);
    expect(actions.openInOtherSlot).toHaveBeenCalledWith('a', 'terminal');

    click(buttons[2]);
    await flush();
    expect(actions.terminateSession).not.toHaveBeenCalled();
    expect(buttons[2]?.dataset.armed).toBe('true');
    expect(buttons[2]?.getAttribute('aria-label')).toBe('确认终止 Ship the rail');

    click(buttons[2]);
    await flush();
    expect(actions.terminateSession).toHaveBeenCalledTimes(1);
    expect(actions.terminateSession).toHaveBeenCalledWith('a');
  });

  it('disarms the terminate button after three seconds', async () => {
    vi.useFakeTimers();
    try {
      await mount({ sessions: [row({ session_id: 'a' })] });
      const button = host.querySelector<HTMLElement>('.fl-row .fl-act-danger');
      click(button);
      await flush();
      expect(button?.dataset.armed).toBe('true');

      vi.advanceTimersByTime(3_000);
      await flush();
      expect(button?.dataset.armed).toBeUndefined();
    } finally {
      vi.useRealTimers();
    }
  });

  it('moves roving focus with the arrows and opens with space', async () => {
    const { actions } = await mount({ sessions: repoRows });
    const rows = Array.from(host.querySelectorAll<HTMLElement>('.fl-list .fl-row'));
    expect(rows[0]?.tabIndex).toBe(0);
    expect(rows[1]?.tabIndex).toBe(-1);

    rows[0]?.focus();
    rows[0]?.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowDown', bubbles: true }));
    await flush();
    expect(document.activeElement).toBe(rows[1]);

    rows[1]?.dispatchEvent(new KeyboardEvent('keydown', { key: 'Home', bubbles: true }));
    await flush();
    expect(document.activeElement).toBe(rows[0]);

    rows[0]?.dispatchEvent(new KeyboardEvent('keydown', { key: ' ', bubbles: true }));
    expect(actions.openSession).toHaveBeenCalledWith('new');
  });

  it('leaves Enter to the global keybinds instead of opening twice', async () => {
    const { actions } = await mount({ sessions: repoRows });
    const rows = Array.from(host.querySelectorAll<HTMLElement>('.fl-list .fl-row'));
    rows[0]?.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }));
    await flush();
    expect(actions.openSession).not.toHaveBeenCalled();
  });

  it('explains an empty list in words that match the state', async () => {
    await mount({ sessions: [] });
    expect(host.querySelector('.fl-empty')?.textContent).toBe('还没有会话。按 Ctrl+N 启动一个 Sub-Agent。');

    render(null, host);
    await mount({ sessions: [], fleetQuery: 'zzz' });
    expect(host.querySelector('.fl-empty')?.textContent).toBe('没有符合筛选条件的会话');

    render(null, host);
    await mount({ sessions: [], status: 'error', error: 'hub down' });
    expect(host.querySelector('.fl-empty')?.textContent).toBe('无法读取会话：hub down');
  });
});

describe('FleetRail batch bar and footer', () => {
  it('shows the batch bar only while something is selected', async () => {
    await mount({ sessions: [row()] });
    expect(host.querySelector('.fl-batchbar')).toBeNull();

    render(null, host);
    const { actions } = await mount({ sessions: [row({ session_id: 'a' }), row({ session_id: 'b', title: 'Second' })], selection: ['a', 'b'] });

    expect(host.querySelector('.fl-batch-count')?.textContent).toBe('已选 2 项');
    const buttons = Array.from(host.querySelectorAll<HTMLElement>('.fl-batchbar .btn'));

    click(buttons[0]);
    expect(actions.batchArchiveSelected).toHaveBeenCalledTimes(1);
    // Exactly the two selected ids, not "every completed session".
    expect(actions.batchArchiveSelected).toHaveBeenCalledWith(['a', 'b']);
    expect(actions.batchArchiveCompleted).not.toHaveBeenCalled();

    click(buttons[1]);
    await flush();
    expect(actions.batchTerminateSelected).not.toHaveBeenCalled();
    expect(buttons[1]?.textContent).toBe('确认终止 2 项');

    click(buttons[1]);
    await flush();
    expect(actions.batchTerminateSelected).toHaveBeenCalledTimes(1);

    click(buttons[2]);
    expect(actions.clearSelection).toHaveBeenCalledTimes(1);
  });

  it('keeps a failed row selected and explains the failure inside the bar', async () => {
    await mount({
      sessions: [row({ session_id: 'a' }), row({ session_id: 'b', title: 'Second' })],
      selection: ['a'],
      batchFailures: [{ sessionId: 'a', message: '会话仍在运行，未归档（session restarted）' }],
    });

    expect(host.querySelector('.fl-batch-error')?.textContent)
      .toBe('会话仍在运行，未归档（session restarted）');
    expect(rowFor('a')?.dataset.failed).toBe('true');
    expect(rowFor('a')?.getAttribute('aria-selected')).toBe('true');
    expect(rowFor('b')?.dataset.failed).toBeUndefined();
  });

  it('disables both batch verbs while a batch runs', async () => {
    await mount({ sessions: [row({ session_id: 'a' })], selection: ['a'], batchBusy: true });
    const buttons = Array.from(host.querySelectorAll<HTMLButtonElement>('.fl-batchbar .btn'));
    expect(buttons[0]?.disabled).toBe(true);
    expect(buttons[1]?.disabled).toBe(true);
  });

  it('starts a new session and toggles the archive from the footer', async () => {
    const onNewSession = vi.fn();
    const { actions } = await mount({ sessions: [row()], archiveTotal: 4 }, { onNewSession });

    const footerButtons = Array.from(host.querySelectorAll<HTMLElement>('.fl-foot .btn'));
    expect(footerButtons[0]?.textContent).toContain('新建');
    expect(footerButtons[0]?.querySelector('kbd')?.textContent).toBe('Ctrl N');
    click(footerButtons[0]);
    expect(onNewSession).toHaveBeenCalledTimes(1);

    expect(footerButtons[1]?.textContent).toBe('归档 (4)');
    click(footerButtons[1]);
    expect(actions.setArchiveOpen).toHaveBeenCalledWith(true);
  });
});

describe('FleetRail archive list', () => {
  it('replaces the session list with archived rows and a way back', async () => {
    const onOpenArchiveRecord = vi.fn();
    const { actions } = await mount({
      archiveOpen: true,
      archiveTotal: 2,
      archiveCount: 2,
      archiveItems: [
        { effective_model_label: null, session_id: 'old-1', title: 'Yesterday', engine: 'claude', status: 'completed', archived_at: Math.floor(NOW / 1000) - 90 },
        { effective_model_label: null, session_id: 'old-2', title: 'Last week', engine: 'codex', status: 'exited', archived_at: Math.floor(NOW / 1000) - 8 * 86_400 },
      ],
    }, { onOpenArchiveRecord });

    expect(host.querySelector('.fl-list[role="listbox"]')).toBeNull();
    const archive = host.querySelector('.fl-archive');
    expect(archive).not.toBeNull();
    expect(archive?.querySelector('.fl-archive-title')?.textContent).toBe('归档 (2)');

    const rows = Array.from(host.querySelectorAll<HTMLElement>('.fl-archive-row'));
    expect(rows).toHaveLength(2);
    expect(rows[0]?.querySelector('.fl-title')?.textContent).toBe('Yesterday');
    expect(rows[1]?.querySelector('.fl-dur')?.textContent).toBe('1w');

    click(rows[1]);
    expect(onOpenArchiveRecord).toHaveBeenCalledWith('old-2');

    click(archive?.querySelector('.fl-archive-head .btn'));
    expect(actions.setArchiveOpen).toHaveBeenCalledWith(false);
  });

  it('shows loading, an error, an empty note and a load-more control', async () => {
    await mount({ archiveOpen: true, archiveLoading: true });
    expect(host.querySelector('.fl-archive-note')?.textContent).toBe('正在读取归档…');

    render(null, host);
    await mount({ archiveOpen: true, archiveError: 'archive offline' });
    expect(host.querySelector('.fl-archive-error')?.textContent).toBe('archive offline');

    render(null, host);
    await mount({ archiveOpen: true });
    expect(host.querySelector('.fl-archive-note')?.textContent).toBe('没有匹配的归档记录');

    render(null, host);
    const { actions } = await mount({
      archiveOpen: true,
      archiveHasMore: true,
      archiveItems: [{ effective_model_label: null, session_id: 'old-1', title: 'Yesterday' }],
    });
    const more = host.querySelector('.fl-archive-more');
    expect(more?.textContent).toBe('加载更多');
    click(more);
    expect(actions.loadMoreArchive).toHaveBeenCalledTimes(1);
  });
});

describe('FleetRail armed batch terminate', () => {
  /** Still running: a batch terminate has something to act on. */
  const live = (sessionId: string): HubSession => row({ session_id: sessionId, title: sessionId });
  /** Over: never a terminate target, so it is never captured into the arming. */
  const done = (sessionId: string): HubSession => row({
    session_id: sessionId,
    status: 'completed',
    process_alive: false,
    ended_at: 900,
  });

  function paint(snapshot: HubSnapshot, actions: ReturnType<typeof makeActions>): void {
    render(
      <FleetRail
        snapshot={snapshot}
        sections={sectionsFor(snapshot)}
        actions={actions as unknown as FleetActions}
        now={NOW}
      />,
      host,
    );
  }

  function confirmButton(): HTMLElement | null {
    return host.querySelector<HTMLElement>('.fl-batchbar .fl-batch-danger');
  }

  it('confirms exactly the ids it armed with', async () => {
    const actions = makeActions();
    const sessions = [live('a'), live('b')];
    paint(makeSnapshot({ sessions, selection: ['a', 'b'] }), actions);
    await flush();

    click(confirmButton());
    await flush();
    expect(confirmButton()?.dataset.armed).toBe('true');
    expect(confirmButton()?.textContent).toBe('确认终止 2 项');

    click(confirmButton());
    await flush();
    expect(actions.batchTerminateSelected).toHaveBeenCalledTimes(1);
    expect(actions.batchTerminateSelected).toHaveBeenCalledWith(['a', 'b']);
  });

  it('captures only the terminable ids of the selection', async () => {
    const actions = makeActions();
    // The selection mixes a running row with one that is already over: only the running one is a
    // target, and the count has to say so instead of promising to terminate two things.
    paint(makeSnapshot({ sessions: [live('a'), done('b')], selection: ['a', 'b'] }), actions);
    await flush();

    click(confirmButton());
    await flush();
    expect(confirmButton()?.dataset.armed).toBe('true');
    expect(confirmButton()?.textContent).toBe('确认终止 1 项');

    click(confirmButton());
    await flush();
    expect(actions.batchTerminateSelected).toHaveBeenCalledWith(['a']);
  });

  it('does not arm at all when nothing in the selection is terminable', async () => {
    const actions = makeActions();
    paint(makeSnapshot({ sessions: [done('a'), done('b')], selection: ['a', 'b'] }), actions);
    await flush();

    click(confirmButton());
    await flush();
    expect(confirmButton()?.dataset.armed).toBeUndefined();
    expect(confirmButton()?.textContent).toBe('终止所选');
    click(confirmButton());
    await flush();
    expect(actions.batchTerminateSelected).not.toHaveBeenCalled();
  });

  it('disarms when the selection changes before the confirm', async () => {
    const actions = makeActions();
    const sessions = [live('a'), live('b')];
    paint(makeSnapshot({ sessions, selection: ['a', 'b'] }), actions);
    await flush();
    click(confirmButton());
    await flush();
    expect(confirmButton()?.dataset.armed).toBe('true');

    paint(makeSnapshot({ sessions, selection: ['b'] }), actions);
    await flush();
    expect(confirmButton()?.dataset.armed).toBeUndefined();
    expect(confirmButton()?.textContent).toBe('终止所选');

    // The next click arms a fresh confirm instead of terminating the old, stale target list.
    click(confirmButton());
    await flush();
    expect(actions.batchTerminateSelected).not.toHaveBeenCalled();
    expect(confirmButton()?.dataset.armed).toBe('true');
  });

  it('never resurrects a stale confirm on A → B → A inside the arm window', async () => {
    const actions = makeActions();
    const sessions = [live('a'), live('b')];
    paint(makeSnapshot({ sessions, selection: ['a'] }), actions);
    await flush();

    click(confirmButton());
    await flush();
    expect(confirmButton()?.dataset.armed).toBe('true');
    expect(confirmButton()?.textContent).toBe('确认终止 1 项');

    paint(makeSnapshot({ sessions, selection: ['b'] }), actions);
    await flush();
    expect(confirmButton()?.dataset.armed).toBeUndefined();

    // Back to A, well within the 3 s window: the old arming is gone for good, so this click must
    // re-arm rather than fire the terminate it once stood for.
    paint(makeSnapshot({ sessions, selection: ['a'] }), actions);
    await flush();
    expect(confirmButton()?.dataset.armed).toBeUndefined();
    click(confirmButton());
    await flush();
    expect(actions.batchTerminateSelected).not.toHaveBeenCalled();
    expect(confirmButton()?.dataset.armed).toBe('true');
    expect(confirmButton()?.textContent).toBe('确认终止 1 项');
  });

  it('disarms when a target starts running before the confirm', async () => {
    const actions = makeActions();
    const sessions = [live('a'), live('b')];
    paint(makeSnapshot({ sessions, selection: ['a', 'b'] }), actions);
    await flush();
    click(confirmButton());
    await flush();
    expect(confirmButton()?.dataset.armed).toBe('true');

    paint(makeSnapshot({
      sessions: [live('a'), done('b')],
      selection: ['a', 'b'],
    }), actions);
    await flush();
    expect(confirmButton()?.dataset.armed).toBeUndefined();
    click(confirmButton());
    await flush();
    expect(actions.batchTerminateSelected).not.toHaveBeenCalled();
  });

  it('re-arms instead of terminating once the 3 s window has closed', async () => {
    vi.useFakeTimers();
    try {
      const actions = makeActions();
      paint(makeSnapshot({ sessions: [live('a'), live('b')], selection: ['a', 'b'] }), actions);
      await flush();
      click(confirmButton());
      await flush();
      expect(confirmButton()?.dataset.armed).toBe('true');
      expect(confirmButton()?.textContent).toBe('确认终止 2 项');

      // The arm window elapses, so the confirm has to have cleared itself before the next click
      // lands: a click after the window must count as a fresh arm, never as the confirmation.
      vi.advanceTimersByTime(3_001);
      await flush();
      expect(confirmButton()?.dataset.armed).toBeUndefined();
      expect(confirmButton()?.textContent).toBe('终止所选');

      click(confirmButton());
      await flush();
      expect(actions.batchTerminateSelected).not.toHaveBeenCalled();
      expect(confirmButton()?.dataset.armed).toBe('true');
      expect(confirmButton()?.textContent).toBe('确认终止 2 项');
    } finally {
      vi.useRealTimers();
    }
  });
});

describe('FleetRail resizer', () => {
  it('is a keyboard-operable separator with the width contract', async () => {
    const { actions } = await mount({ fleetWidth: 320 });
    const resizer = host.querySelector<HTMLElement>('.fleet-resizer');
    expect(resizer?.getAttribute('role')).toBe('separator');
    expect(resizer?.getAttribute('aria-orientation')).toBe('vertical');
    expect(resizer?.getAttribute('aria-valuemin')).toBe(String(FLEET_WIDTH.min));
    expect(resizer?.getAttribute('aria-valuemax')).toBe(String(FLEET_WIDTH.max));
    expect(resizer?.getAttribute('aria-valuenow')).toBe('320');
    expect(resizer?.tabIndex).toBe(0);

    resizer?.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true }));
    expect(actions.setFleetWidth).toHaveBeenLastCalledWith(336);
    resizer?.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowLeft', bubbles: true }));
    expect(actions.setFleetWidth).toHaveBeenLastCalledWith(304);
    resizer?.dispatchEvent(new KeyboardEvent('keydown', { key: 'Home', bubbles: true }));
    expect(actions.setFleetWidth).toHaveBeenLastCalledWith(FLEET_WIDTH.min);
    resizer?.dispatchEvent(new KeyboardEvent('keydown', { key: 'End', bubbles: true }));
    expect(actions.setFleetWidth).toHaveBeenLastCalledWith(FLEET_WIDTH.max);

    resizer?.dispatchEvent(new MouseEvent('dblclick', { bubbles: true }));
    expect(actions.setFleetWidth).toHaveBeenLastCalledWith(FLEET_WIDTH.default);
  });
});
