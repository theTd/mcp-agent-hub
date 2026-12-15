import { afterEach, expect, it, vi } from 'vitest';
import type { HubSnapshot } from '../src/hub-store';
import type { ArchiveRecord, HubSession } from '../src/hub-types';
import type { InspectorApi } from '../src/InspectorDrawer';
import { InspectorDrawer } from '../src/InspectorDrawer';
import { createPrinciplesCache } from '../src/principles-cache';
import { all, flush, makeHost, mount, unmount } from './settings/dom';

let host: HTMLDivElement | undefined;

afterEach(() => {
  if (host) unmount(host);
  host = undefined;
});

function makeSnapshot(patch: Partial<HubSnapshot> = {}): HubSnapshot {
  return {
    status: 'ready', error: null, consecutiveErrors: 0, globalSeq: 0, restartResult: null,
    sessions: [], persistedSessions: [], archiveTotal: 0, recentEvents: [], defaultCwd: 'E:/repo',
    hubPort: null, concurrency: null, fetchedAt: 0, openTabs: [], activeSlot: 0,
    splitEnabled: false, splitSlots: ['s1', null], slotViews: ['transcript', 'transcript'],
    viewMode: 'workspace', fleetQuery: '', groupBy: 'project', density: 'compact', fleetWidth: 320,
    collapsedGroups: {}, selection: [], selectionAnchor: null, unreadCounts: {}, attentionFocusId: null,
    archiveOpen: false, archiveQuery: '', archiveItems: [], archiveCount: 0, archiveOffset: 0,
    archiveLoading: false, archiveError: null, archiveHasMore: false, batchBusy: false,
    batchFailures: [], inspectorOpen: true, inspectorTab: 'overview',
    ...patch,
  };
}

function session(id: string, fields: Record<string, unknown> = {}) {
  return {
    session_id: id, title: id, task: id, engine: 'codex', agent_type: 'tui', profile_id: null,
    model: null, effective_model: null, effective_model_label: null, effective_thinking_level: null,
    cwd: 'E:/repo', status: 'running', end_reason: null, process_alive: true, turn_open: false,
    current_activity: null, step_count: 0, created_at: null, updated_at: null, last_output_at: null,
    ended_at: null, pending_interaction: null, files_changed: ['src/a.ts'], turn_id: null,
    conversation_ref: null,
    ...fields,
  };
}

function archive(id: string, fields: Record<string, unknown> = {}) {
  return {
    session_id: id, title: id, engine: 'codex', status: 'completed', effective_model_label: null,
    ...fields,
  };
}

function makeApi(overrides: Partial<InspectorApi> = {}): InspectorApi {
  return {
    listApprovalPrinciples: vi.fn(async () => ({ principles: [] })),
    revokeApprovalPrinciple: vi.fn(async () => undefined),
    ...overrides,
  };
}

function renderInspector(patch: Partial<HubSnapshot>, api: InspectorApi = makeApi()) {
  host = makeHost();
  mount(host, <InspectorDrawer snapshot={makeSnapshot(patch)} api={api}
    principles={createPrinciplesCache()} setTab={vi.fn()} close={vi.fn()}
    openSession={vi.fn()} openFile={vi.fn()} updateReviewer={vi.fn()} />);
  return host;
}

function presetCard(): HTMLElement {
  const card = all<HTMLElement>(host!, '.insp-card').find(
    node => node.querySelector('h3')?.textContent === '路由预设',
  );
  if (!card) throw new Error('missing routing preset card');
  return card;
}

it('translates routing_preset sources to Chinese on the session view', async () => {
  const labels: ReadonlyArray<readonly [string, string]> = [
    ['global', '全局'],
    ['project', '项目'],
    ['session', '会话'],
    ['temporary', '临时'],
    ['fallback', '回退'],
  ];
  for (const [source, label] of labels) {
    host = renderInspector({
      sessions: [session('s1', {
        routing_preset: { id: 'careful', name: '谨慎路由', source, revision: 4 },
      }) as unknown as HubSession],
    });
    await flush();
    const card = presetCard();
    expect(card.textContent).toContain('谨慎路由');
    expect(card.textContent).toContain(label);
    expect(card.textContent).toContain('4');
    expect(card.querySelector('code')?.textContent).toBe('careful');
    unmount(host);
    host = undefined;
  }
});

it('reads the routing preset from the raw detail response when the session row has none', async () => {
  const detail = session('s1', {
    files_changed: ['src/a.ts'],
    routing_preset: { id: 'tmp', name: '临时路由', source: 'temporary', revision: 9 },
  });
  const api = makeApi({
    getSessionDetail: vi.fn(async () => detail),
  });
  renderInspector({
    sessions: [session('s1', { files_changed: undefined }) as unknown as HubSession],
  }, api);
  await flush();
  expect(api.getSessionDetail).toHaveBeenCalledOnce();
  const card = presetCard();
  expect(card.textContent).toContain('临时路由');
  expect(card.textContent).toContain('临时');
  expect(card.textContent).toContain('9');
  expect(card.querySelector('code')?.textContent).toBe('tmp');
});

it('falls back to the archive routing preset when the session view has no snapshot', async () => {
  renderInspector({
    sessions: [],
    splitSlots: ['old', null],
    archiveItems: [archive('old', {
      routing_preset: { id: 'archive-preset', name: '归档预设', source: 'fallback', revision: 2 },
    }) as unknown as ArchiveRecord],
  });
  await flush();
  const card = presetCard();
  expect(card.textContent).toContain('归档预设');
  expect(card.textContent).toContain('回退');
  expect(card.textContent).toContain('2');
  expect(card.querySelector('code')?.textContent).toBe('archive-preset');
});

it('prefers the session view snapshot over the archive entry', async () => {
  renderInspector({
    sessions: [session('s1', {
      routing_preset: { id: 'live', name: '实时预设', source: 'global', revision: 5 },
    }) as unknown as HubSession],
    archiveItems: [archive('s1', {
      routing_preset: { id: 'old', name: '归档预设', source: 'global', revision: 1 },
    }) as unknown as ArchiveRecord],
  });
  await flush();
  const card = presetCard();
  expect(card.textContent).toContain('实时预设');
  expect(card.textContent).not.toContain('归档预设');
});

it('stays compatible with old records that lack routing_preset or store a legacy name string', async () => {
  host = renderInspector({
    sessions: [session('s1') as unknown as HubSession],
  });
  await flush();
  expect(presetCard().textContent).toContain('—');
  unmount(host);

  host = renderInspector({
    sessions: [session('s1', {
      routing_preset: '旧版预设',
    }) as unknown as HubSession],
  });
  await flush();
  const card = presetCard();
  expect(card.textContent).toContain('旧版预设');
  expect(card.textContent).toContain('—');

  unmount(host);
  host = renderInspector({
    sessions: [session('s1', {
      routing_preset: { id: 'plain', name: '无来源预设' },
    }) as unknown as HubSession],
  });
  await flush();
  expect(presetCard().textContent).toContain('无来源预设');
  expect(presetCard().textContent).toContain('—');
});
