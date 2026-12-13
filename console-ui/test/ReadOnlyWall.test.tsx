/**
 * The read-only wall: filter chips with live counts, the search echo, the pinned 需要处理 section and
 * cards that only ever paint what the snapshot holds.
 */
import { render } from 'preact';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { ReadOnlyWall } from '../src/ReadOnlyWall';
import { deriveFleetSections } from '../src/fleet-derivations';
import type { HubSnapshot, WallActions } from '../src/hub-store';
import type { ConsolePendingInteraction, FleetSections, HubSession } from '../src/hub-types';

const NOW = new Date(2026, 0, 2, 9, 5, 0).getTime();
const NOW_SECONDS = Math.floor(NOW / 1000);

async function flush(): Promise<void> {
  for (let index = 0; index < 8; index += 1) await Promise.resolve();
}

function row(patch: Partial<HubSession> = {}): HubSession {
  return {
    session_id: 's-a',
    title: 'Ship the wall',
    task: null,
    engine: 'codex',
    agent_type: null,
    profile_id: null,
    model: null,
    effective_model: null,
    effective_model_label: null,
    effective_thinking_level: null,
    cwd: 'E:\\misc\\mcp-agent-hub',
    status: 'running',
    end_reason: null,
    process_alive: true,
    turn_open: false,
    current_activity: null,
    step_count: 0,
    created_at: NOW_SECONDS - 125,
    updated_at: NOW_SECONDS - 30,
    last_output_at: NOW_SECONDS - 30,
    ended_at: null,
    pending_interaction: null,
    ...patch,
  };
}

function pending(kind: 'approval_request' | 'question'): ConsolePendingInteraction {
  return {
    request_id: 'req-1',
    session_id: 's-a',
    engine: 'codex',
    kind,
    title: 'Approve',
    summary: 'rm -rf dist',
    prompt: '',
    source: 'codex',
    created_at: NOW_SECONDS - 15,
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
    defaultCwd: 'E:\\misc\\mcp-agent-hub',
    hubPort: 8123,
    concurrency: null,
    fetchedAt: NOW,
    openTabs: [],
    activeSlot: 0,
    splitEnabled: false,
    splitSlots: [null, null],
    slotViews: ['transcript', 'transcript'],
    viewMode: 'wall',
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

async function mount(patch: Partial<HubSnapshot> = {}) {
  const snapshot = makeSnapshot(patch);
  const actions = { openSession: vi.fn(), setFleetQuery: vi.fn() };
  render(
    <ReadOnlyWall
      snapshot={snapshot}
      sections={sectionsFor(snapshot)}
      actions={actions as unknown as WallActions}
      now={NOW}
    />,
    host,
  );
  await flush();
  return { snapshot, actions };
}

function click(element: Element | null | undefined): void {
  (element as HTMLElement | null)?.dispatchEvent(new MouseEvent('click', { bubbles: true }));
}

function filterButton(label: string): HTMLElement | null {
  const buttons = Array.from(host.querySelectorAll<HTMLElement>('.wall-filters button'));
  return buttons.find((button) => button.textContent?.startsWith(label)) ?? null;
}

const mixed = (): HubSession[] => [
  row({
    session_id: 'esc',
    title: 'Delete dist',
    engine: 'codex',
    pending_interaction: { ...pending('approval_request'), escalated_by_reviewer: true },
    cwd: 'E:\\misc\\mcp-agent-hub',
    git_repo_label: 'mcp-agent-hub',
    worktree_name: 'feat-uiux-wave1',
    step_count: 12,
  }),
  row({ session_id: 'live', title: 'Live turn', engine: 'claude', last_output_at: NOW_SECONDS - 5, step_count: 4 }),
  row({
    session_id: 'queued',
    title: 'Waiting for a slot',
    engine: 'doubao',
    status: 'queued',
    process_alive: false,
    queue: {
      position: 2,
      ahead: 1,
      engine: 'doubao',
      group: 'default',
      engine_limit: 2,
      engine_active: 1,
      engine_queued: 2,
      group_limit: null,
      group_active: 1,
      group_queued: 2,
      queued_at: NOW_SECONDS - 40,
    },
  }),
  row({
    session_id: 'done',
    title: 'Finished turn',
    engine: 'pwsh',
    status: 'completed',
    process_alive: false,
    ended_at: NOW_SECONDS - 60,
    final_response_preview: 'all tests green',
  }),
];

describe('ReadOnlyWall header', () => {
  it('offers five filters, each with the count of what it shows', async () => {
    await mount({ sessions: mixed() });

    const buttons = Array.from(host.querySelectorAll<HTMLElement>('.wall-filters button'));
    expect(buttons).toHaveLength(5);
    expect(buttons.map((button) => button.textContent)).toEqual([
      '全部4',
      '需要处理1',
      '运行中1',
      '排队1',
      '已完成1',
    ]);
    expect(buttons[0]?.getAttribute('aria-pressed')).toBe('true');
    expect(buttons[1]?.getAttribute('aria-pressed')).toBe('false');
  });

  it('keeps project sections and cards in place when only output timestamps change', async () => {
    const sessions = [
      row({ session_id: 'old', cwd: '/a', created_at: 10, last_output_at: 11 }),
      row({ session_id: 'mid', cwd: '/a', created_at: 20, last_output_at: 21 }),
      row({ session_id: 'new', cwd: '/b', created_at: 30, last_output_at: 31 }),
    ];
    const refreshed = sessions.map((item) =>
      item.session_id === 'old' ? { ...item, last_output_at: 40 } : item,
    );
    for (const snapshot of [sessions, refreshed]) {
      await mount({ sessions: snapshot });
      const order = Array.from(host.querySelectorAll('.wall-section'), (section) =>
        Array.from(section.querySelectorAll<HTMLElement>('.wall-card'), (card) => card.dataset.id),
      );
      expect(order).toEqual([['new'], ['mid', 'old']]);
    }
  });

  it('narrows the body to one section per filter', async () => {
    await mount({ sessions: mixed() });

    click(filterButton('已完成'));
    await flush();

    const sections = Array.from(host.querySelectorAll<HTMLElement>('.wall-section'));
    expect(sections.map((section) => section.dataset.section)).toEqual(['completed']);
    expect(host.querySelectorAll('.wall-card')).toHaveLength(1);
    expect(filterButton('已完成')?.getAttribute('aria-pressed')).toBe('true');
    expect(host.querySelector('.wall-meta')?.textContent).toContain('1 个会话');
  });

  it('echoes the search and grouping, and clears the search without leaving the wall', async () => {
    const { actions } = await mount({ sessions: mixed(), fleetQuery: 'rail', groupBy: 'engine' });

    expect(host.querySelector('.wall-sync-text')?.textContent).toBe('搜索“rail” · 分组：引擎');
    click(host.querySelector('.wall-sync-clear'));
    expect(actions.setFleetQuery).toHaveBeenCalledWith('');

    render(null, host);
    await mount({ sessions: mixed() });
    expect(host.querySelector('.wall-sync-text')?.textContent).toBe('分组：项目');
    expect(host.querySelector('.wall-sync-clear')).toBeNull();
  });

  it('dates the snapshot from the envelope, and says so when there is none', async () => {
    await mount({ sessions: mixed() });
    expect(host.querySelector('.wall-meta')?.textContent).toBe('4 个会话 · 快照 09:05');

    render(null, host);
    await mount({ sessions: mixed(), fetchedAt: null });
    expect(host.querySelector('.wall-meta')?.textContent).toBe('4 个会话 · 快照 --:--');
  });
});

describe('ReadOnlyWall sections', () => {
  it('pins 需要处理 first, with a callout instead of a transcript preview', async () => {
    await mount({ sessions: mixed() });

    const sections = Array.from(host.querySelectorAll<HTMLElement>('.wall-section'));
    expect(sections[0]?.dataset.section).toBe('attention');
    expect(sections[0]?.querySelector('.wall-section-title')?.textContent).toBe('需要处理');

    const card = sections[0]?.querySelector<HTMLElement>('.wall-card');
    expect(card?.dataset.id).toBe('esc');
    expect(card?.dataset.tone).toBe('escalated');
    expect(card?.querySelector('.wc-callout')?.getAttribute('data-tier')).toBe('escalated');
    expect(card?.querySelector('.wc-callout-kind')?.textContent).toBe('原则建议');
    expect(card?.querySelector('.wc-callout-kind use')?.getAttribute('href')).toBe('#i-shield-alert');
    expect(card?.querySelector('.wc-callout-text')?.textContent).toBe('rm -rf dist');
    expect(card?.querySelector('.wc-preview')).toBeNull();

    // The same session is not repeated in the active section.
    const ids = Array.from(host.querySelectorAll<HTMLElement>('.wall-card')).map((element) => element.dataset.id);
    expect(ids.filter((id) => id === 'esc')).toHaveLength(1);
  });

  it('paints an ordinary card from the snapshot alone', async () => {
    await mount({ sessions: mixed() });

    const card = host.querySelector<HTMLElement>('.wall-card[data-id="live"]');
    expect(card?.querySelector('.wc-engine')?.textContent).toBe('cl');
    expect(card?.querySelector('.wc-engine')?.getAttribute('title')).toBe('Claude');
    expect(card?.querySelector('.wc-title')?.textContent).toBe('Live turn');
    expect(card?.querySelector('.wc-preview')?.textContent).toBe('（暂无输出）');
    expect(card?.querySelector('.wc-chip')?.textContent).toBe('mcp-agent-hub');
    expect(card?.querySelector('.wc-steps')?.textContent).toBe('4 步');
    expect(card?.querySelector('.wc-status')?.textContent).toBe('运行中');
    expect(card?.querySelector('.wc-status')?.getAttribute('data-tone')).toBe('run');
    expect(card?.querySelector('.wc-dur')?.textContent).toBe('2m');
  });

  it('labels a worktree, a queue and a finished card', async () => {
    await mount({ sessions: mixed() });

    const escalated = host.querySelector<HTMLElement>('.wall-card[data-id="esc"]');
    expect(escalated?.querySelector('.wc-chip')?.textContent).toBe('mcp-agent-hub (feat-uiux-wave1)');

    const queued = host.querySelector<HTMLElement>('.wall-card[data-id="queued"]');
    expect(queued?.closest('.wall-section')?.getAttribute('data-section')).toBe('queued');
    expect(queued?.querySelector('.wc-status')?.textContent).toBe('排队中');

    const done = host.querySelector<HTMLElement>('.wall-card[data-id="done"]');
    expect(done?.querySelector('.wc-preview')?.textContent).toBe('all tests green');
    expect(done?.querySelector('.wc-status')?.textContent).toBe('已完成');
    expect(done?.querySelector('.wc-status')?.getAttribute('data-tone')).toBe('done');
  });

  it('explains an empty filter instead of rendering an empty grid', async () => {
    await mount({ sessions: [row({ session_id: 'live' })] });
    click(filterButton('已完成'));
    await flush();
    expect(host.querySelector('.wall-empty')?.textContent).toBe('没有符合筛选条件的会话');
    expect(host.querySelectorAll('.wall-card')).toHaveLength(0);
  });
});

describe('ReadOnlyWall model line', () => {
  it('reads the effective model and thinking level as one line, with the full string in the tooltip', async () => {
    await mount({
      sessions: [
        row({
          session_id: 'model',
          effective_model: 'person-deepseek-v4-1-flash-261017',
          effective_model_label: 'DeepSeek V4.1 Flash',
          effective_thinking_level: 'max',
        }),
      ],
    });

    const card = host.querySelector<HTMLElement>('.wall-card[data-id="model"]');
    const line = card?.querySelector<HTMLElement>('.wc-model');
    expect(line?.textContent).toBe('DeepSeek V4.1 Flash · max');
    expect(line?.getAttribute('title')).toBe('DeepSeek V4.1 Flash · max (person-deepseek-v4-1-flash-261017)');
    expect(card?.getAttribute('aria-label')).toBe(
      'Ship the wall，运行中，模型 DeepSeek V4.1 Flash · max',
    );

    // Directly beneath the engine/title/duration row, above whatever the body of the card holds.
    expect(Array.from(card?.children ?? []).map((child) => child.className))
      .toEqual(['wc-top', 'wc-model', 'wc-preview', 'wc-foot']);
  });

  it('falls back to the requested model when the hub reports no effective one', async () => {
    await mount({
      sessions: [
        row({ session_id: 'null-fallback', model: 'gpt-5-codex', effective_model: null, effective_thinking_level: 'high' }),
        row({ session_id: 'blank-fallback', model: 'gpt-5-codex', effective_model: '', effective_thinking_level: 'high' }),
      ],
    });

    for (const id of ['null-fallback', 'blank-fallback']) {
      const line = host.querySelector<HTMLElement>(`.wall-card[data-id="${id}"] .wc-model`);
      expect(line?.textContent).toBe('gpt-5-codex · high');
      expect(line?.getAttribute('title')).toBe('gpt-5-codex · high');
    }
  });

  it('omits the line when the snapshot carries no model and no thinking level', async () => {
    await mount({
      sessions: [
        row({ session_id: 'bare', model: null, effective_model: null, effective_thinking_level: null }),
        row({ session_id: 'spaced', model: '   ', effective_model: '  ', effective_thinking_level: '' }),
        row({ session_id: 'level-only', model: null, effective_model: null, effective_thinking_level: 'medium' }),
      ],
    });

    expect(host.querySelector('.wall-card[data-id="bare"] .wc-model')).toBeNull();
    expect(host.querySelector('.wall-card[data-id="spaced"] .wc-model')).toBeNull();
    expect(host.querySelector('.wall-card[data-id="level-only"] .wc-model')?.textContent).toBe('medium');

    // A bare card keeps the original label, with no dangling separator.
    expect(host.querySelector('.wall-card[data-id="bare"]')?.getAttribute('aria-label')).toBe('Ship the wall，运行中');
  });

  it('carries the line on callout cards and preview cards alike', async () => {
    await mount({
      sessions: [
        row({
          session_id: 'esc',
          title: 'Delete dist',
          pending_interaction: { ...pending('approval_request'), escalated_by_reviewer: true },
          step_count: 12,
          effective_model: 'claude-opus-4-1',
          effective_thinking_level: 'medium',
        }),
        row({
          session_id: 'live',
          title: 'Live turn',
          engine: 'claude',
          last_output_at: NOW_SECONDS - 5,
          effective_model: 'claude-opus-4-1',
          effective_thinking_level: 'medium',
        }),
      ],
    });

    const callout = host.querySelector<HTMLElement>('.wall-card[data-id="esc"]');
    expect(callout?.querySelector('.wc-callout')).not.toBeNull();
    expect(callout?.querySelector('.wc-preview')).toBeNull();
    expect(callout?.querySelector('.wc-model')?.textContent).toBe('claude-opus-4-1 · medium');
    expect(callout?.getAttribute('aria-label')).toBe('Delete dist，运行中，12 步，模型 claude-opus-4-1 · medium');

    const preview = host.querySelector<HTMLElement>('.wall-card[data-id="live"]');
    expect(preview?.querySelector('.wc-callout')).toBeNull();
    expect(preview?.querySelector('.wc-preview')).not.toBeNull();
    expect(preview?.querySelector('.wc-model')?.textContent).toBe('claude-opus-4-1 · medium');
  });
});

describe('ReadOnlyWall interaction', () => {
  it('opens a session on click and never runs a terminal', async () => {
    const fetchSpy = typeof globalThis.fetch === 'function' ? vi.spyOn(globalThis, 'fetch') : null;
    const { actions } = await mount({ sessions: mixed() });

    click(host.querySelector('.wall-card[data-id="live"]'));
    expect(actions.openSession).toHaveBeenCalledWith('live');

    expect(host.querySelector('.xterm')).toBeNull();
    expect(host.querySelector('canvas')).toBeNull();
    expect(fetchSpy?.mock.calls.length ?? 0).toBe(0);
  });

  it('keeps one tabbable card and moves it with the arrows', async () => {
    await mount({ sessions: mixed() });
    const cards = Array.from(host.querySelectorAll<HTMLElement>('.wall-card'));
    expect(cards[0]?.tabIndex).toBe(0);
    expect(cards.slice(1).every((card) => card.tabIndex === -1)).toBe(true);

    cards[0]?.focus();
    cards[0]?.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true }));
    await flush();
    expect(document.activeElement).toBe(cards[1]);

    cards[1]?.dispatchEvent(new KeyboardEvent('keydown', { key: 'End', bubbles: true }));
    await flush();
    expect(document.activeElement).toBe(cards[cards.length - 1]);

    cards[cards.length - 1]?.dispatchEvent(new KeyboardEvent('keydown', { key: 'Home', bubbles: true }));
    await flush();
    expect(document.activeElement).toBe(cards[0]);
  });

  it('names each card with its status and step count', async () => {
    await mount({ sessions: mixed() });
    const card = host.querySelector<HTMLElement>('.wall-card[data-id="esc"]');
    expect(card?.getAttribute('aria-label')).toBe('Delete dist，运行中，12 步');
  });
});
