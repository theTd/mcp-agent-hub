import { act } from 'preact/test-utils';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { element, harness, json, pending, press, row, settle } from './wave1-fixture';
import type { RecordedRequest } from './wave1-fixture';

const fleet = Array.from({ length: 30 }, (_, index) => {
  const id = 's' + index;
  if (index < 18) return row(id);
  if (index < 22) return row(id, { status: 'waiting_parent', pending_interaction: pending('r' + index, {
    escalated_by_reviewer: index % 2 === 0,
  }) });
  if (index < 26) return row(id, { status: 'queued', process_alive: false, queue: { position: index - 21 } });
  return row(id, { status: 'completed', process_alive: false, ended_at: 200 });
});

let app: ReturnType<typeof harness> | undefined;
beforeEach(() => {
  vi.useFakeTimers();
  localStorage.clear();
  vi.spyOn(document, 'hidden', 'get').mockReturnValue(false);
  vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('visible');
});
afterEach(() => {
  app?.destroy();
  app = undefined;
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

function snapshots(calls: RecordedRequest[]) {
  return calls.filter((call) => call.url.pathname === '/api/sessions' && call.method === 'GET');
}
function transcripts(calls: RecordedRequest[]) {
  return calls.filter((call) => call.url.pathname.endsWith('/transcript'));
}
function tickets(calls: RecordedRequest[]) {
  return calls.filter((call) => call.url.pathname.endsWith('/terminal-ticket'));
}
async function measureWindow(current: ReturnType<typeof harness>, ms = 60_000) {
  const start = Date.now();
  await vi.advanceTimersByTimeAsync(ms);
  return current.calls.filter((call) => call.at >= start && call.at < start + ms);
}

function maxRollingSecond(calls: RecordedRequest[]) {
  const starts = calls.filter(({ method }) => method === 'GET').map(({ at }) => at);
  let left = 0;
  let max = 0;
  for (let right = 0; right < starts.length; right++) {
    while (starts[right] - starts[left] >= 1000) left++;
    max = Math.max(max, right - left + 1);
  }
  return max;
}

const inspectorReads = (calls: RecordedRequest[]) => calls.filter(({ url, method }) => method === 'GET'
  && /\/api\/sessions\/[^/]+(?:\/approval-(?:principles|reviews))?$/.test(url.pathname));

describe('production Wave 3 network composition', () => {
  it('30 sessions, 60 seconds, two Transcript slots and an open Inspector within the rolling request budget', async () => {
    app = harness(fleet);
    await settle();
    app.openTab('s0');
    app.store.openInOtherSlot('s1', 'transcript');
    app.store.openInspector('approvals');
    await vi.advanceTimersByTimeAsync(750);
    expect(inspectorReads(app.calls)).toHaveLength(2);
    const window = await measureWindow(app);
    const snapshotCount = snapshots(window).length;
    const bySession = transcripts(window).reduce<Record<string, number>>((counts, call) => {
      const id = call.url.pathname.split('/')[3];
      counts[id] = (counts[id] ?? 0) + 1;
      return counts;
    }, {});
    expect(Object.keys(bySession).sort()).toEqual(['s0', 's1']);
    expect(bySession.s0).toBeGreaterThan(0);
    expect(bySession.s1).toBeGreaterThan(0);
    expect(snapshotCount).toBeLessThanOrEqual(24);
    expect(transcripts(window).length).toBeLessThanOrEqual(480);
    expect(window.length).toBeLessThanOrEqual(504);
    expect(tickets(window)).toHaveLength(0);
    expect(inspectorReads(window)).toHaveLength(0);
    const rollingPeak = maxRollingSecond(app.calls);
    expect(rollingPeak).toBeLessThanOrEqual(9);
    app.store.setInspectorTab('activity');
    element<HTMLButtonElement>('.insp-activity-bar button:last-child').click();
    const activity = await measureWindow(app, 1000);
    const activityRequests = activity.length - snapshots(activity).length - transcripts(activity).length;
    expect(activityRequests).toBe(0);
    console.log('30-session rate gate', { snapshots: snapshotCount, transcriptBySession: bySession,
      total: window.length, rollingPeak, recurringInspector: inspectorReads(window).length, activityRequests });
  }, 15_000);

  it('caps bursts across Inspector refreshes and session switches and drops aborted queued reads', async () => {
    app = harness(fleet);
    await settle();
    app.openTab('s0');
    app.store.openInOtherSlot('s1', 'transcript');
    app.store.openInspector('approvals');
    await settle();
    for (let index = 0; index < 20; index++) {
      const refresh = Array.from(document.querySelectorAll<HTMLButtonElement>('.insp-card header button'))
        .find((button) => button.textContent === '刷新');
      refresh?.click();
      app.store.setActiveSlot(index % 2 === 0 ? 0 : 1);
      await settle();
    }
    expect(maxRollingSecond(app.calls)).toBe(9);
    expect(snapshots(app.calls)).toHaveLength(1);
    app.store.setViewMode('wall');
    const opened = inspectorReads(app.calls).length;
    await vi.advanceTimersByTimeAsync(1100);
    expect(inspectorReads(app.calls)).toHaveLength(opened);
  });

  it('polls one visible Transcript while the same session uses Terminal in the other slot', async () => {
    app = harness(fleet);
    await settle();
    app.openTab('s0');
    await settle();
    expect(transcripts(app.calls)).toHaveLength(1);
    expect(tickets(app.calls)).toHaveLength(0);
    app.store.toggleSplit();
    await settle();
    const window = await measureWindow(app, 1000);
    expect(transcripts(window)).toHaveLength(4);
    expect(tickets(app.calls)).toHaveLength(1);
    expect(app.terminals).toHaveLength(1);
    expect(app.sockets).toHaveLength(1);
    app.store.setSlotView(0, 'terminal', { moveTerminal: true });
    expect(app.store.getSnapshot().slotViews).toEqual(['terminal', 'transcript']);
    expect(app.terminals[0].dispose).toHaveBeenCalledTimes(1);
    expect(app.sockets[0].close).toHaveBeenCalledTimes(1);
  });

  it('keeps Wall at 24 snapshots and zero transcript reads, tickets, terminals or sockets', async () => {
    app = harness(fleet);
    await settle();
    app.store.setViewMode('wall');
    await vi.advanceTimersByTimeAsync(500);
    const window = await measureWindow(app);
    expect(snapshots(window)).toHaveLength(24);
    expect(transcripts(window)).toHaveLength(0);
    expect(tickets(window)).toHaveLength(0);
    expect(app.terminals).toHaveLength(0);
    expect(app.sockets).toHaveLength(0);
    expect(window).toHaveLength(24);
  }, 15_000);

  it('ignores a late ticket after entering Wall and tears down the attached xterm immediately', async () => {
    let deliver: (response: Response) => void = () => undefined;
    app = harness(fleet, ({ url }) => url.pathname.endsWith('terminal-ticket')
      ? new Promise((resolve) => { deliver = resolve; }) : undefined);
    await settle();
    app.openTab('s1');
    app.store.setSlotView(0, 'terminal');
    const [ticket] = tickets(app.calls);
    expect(ticket.init.signal?.aborted).toBe(false);
    expect(app.terminals).toHaveLength(1);
    app.store.setViewMode('wall');
    expect(ticket.init.signal?.aborted).toBe(true);
    expect(app.terminals[0].dispose).toHaveBeenCalledTimes(1);
    deliver(json({ url: 'ws://localhost/late' }));
    await vi.advanceTimersByTimeAsync(5000);
    expect(app.sockets).toHaveLength(0);
    expect(app.terminals).toHaveLength(1);
    expect(tickets(app.calls)).toHaveLength(1);
    expect(transcripts(app.calls)).toHaveLength(0);
  });

  it('keeps queued and unregistered starting panes off-network until the chosen view can mount', async () => {
    app = harness(fleet);
    await settle();
    app.openTab('s22');
    app.store.setSlotView(0, 'terminal');
    await vi.advanceTimersByTimeAsync(500);
    app.setRows([row('s22', { status: 'starting', process_alive: false, launch_pending: true })]);
    await app.store.refreshSessions();
    await vi.advanceTimersByTimeAsync(500);
    expect(transcripts(app.calls)).toHaveLength(0);
    expect(tickets(app.calls)).toHaveLength(0);
    expect(app.terminals).toHaveLength(0);
    app.setRows([row('s22')]);
    await app.store.refreshSessions();
    await settle();
    expect(app.store.getSnapshot().openTabs).toEqual(['s22']);
    expect(tickets(app.calls)).toHaveLength(1);
    expect(app.sockets).toHaveLength(1);
    expect(transcripts(app.calls)).toHaveLength(0);
  });

  it('switches to 10-second snapshots and aborts the transcript when the document is hidden', async () => {
    app = harness(fleet, ({ url }) => url.pathname.endsWith('/transcript')
      ? new Promise<Response>(() => undefined) : undefined);
    await settle();
    app.openTab('s0');
    await settle();
    const [ongoing] = transcripts(app.calls);
    vi.spyOn(document, 'hidden', 'get').mockReturnValue(true);
    vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('hidden');
    document.dispatchEvent(new Event('visibilitychange'));
    expect(ongoing.init.signal?.aborted).toBe(true);
    await vi.advanceTimersByTimeAsync(500);
    const window = await measureWindow(app);
    expect(snapshots(window)).toHaveLength(6);
    expect(transcripts(window)).toHaveLength(0);
    expect(tickets(window)).toHaveLength(0);
  });

  it('coalesces transcript mismatch hints and ignores delayed replies across rapid tab changes', async () => {
    let deliver: (response: Response) => void = () => undefined;
    app = harness(fleet, ({ url }) => {
      if (url.pathname === '/api/sessions/s0/transcript') return new Promise((resolve) => { deliver = resolve; });
      if (url.pathname === '/api/sessions/s2/transcript') return json({
        status: 'running', entries: [], pending_interaction: pending('stale-request'),
      });
      return undefined;
    });
    await settle();
    app.openTab('s0');
    await settle();
    app.openTab('s1');
    app.openTab('s2');
    for (let i = 0; i < 5; i++) app.openTab(i % 2 === 0 ? 's2' : 's1');
    await vi.advanceTimersByTimeAsync(250);
    const [older, newer] = transcripts(app.calls);
    expect(older.init.signal?.aborted).toBe(true);
    expect(newer.at - older.at).toBeGreaterThanOrEqual(250);
    expect(newer.url.pathname).toBe('/api/sessions/s2/transcript');
    deliver(json({ entries: [{ id: 'late', kind: 'message', text: 'obsolete' }], status: 'waiting_parent' }));
    await vi.advanceTimersByTimeAsync(2000);
    expect(snapshots(app.calls)).toHaveLength(2);
    expect(document.querySelector('.approval-deck')).toBeNull();
    expect(element('#workspaceMount').textContent).not.toContain('obsolete');
  });

  it('aborts explicit archive transcript, final, metadata and scrollback reads on Wall entry', async () => {
    const blocking = [
      '/api/sessions/s29/transcript', '/api/sessions/s29/final', '/api/archive/s29', '/api/archive/s29/scrollback',
    ];
    app = harness(fleet, ({ url }) => blocking.includes(url.pathname)
      ? new Promise<Response>(() => undefined) : undefined);
    await settle();
    app.openTab('s29');
    await settle();
    expect(transcripts(app.calls)).toHaveLength(0);
    element<HTMLButtonElement>('.ws-placeholder button').click();
    element<HTMLButtonElement>('[data-history-view="terminal"]').click();
    const requests = app.calls.filter(({ url }) => blocking.includes(url.pathname));
    expect(requests).toHaveLength(4);
    app.store.setViewMode('wall');
    expect(element('#historyModal').hidden).toBe(true);
    expect(requests.every(({ init }) => init.signal?.aborted)).toBe(true);
    expect(app.terminals).toHaveLength(0);
  });
});

describe('Wave 3 surface wiring', () => {
  const reads = (calls: RecordedRequest[]) => calls.filter((call) => call.method === 'GET');
  const payload = (call: RecordedRequest) => JSON.parse(String(call.init.body));
  function typeInto(selector: string, value: string) {
    const input = element<HTMLInputElement | HTMLTextAreaElement>(selector);
    input.value = value;
    input.dispatchEvent(new Event('input', { bubbles: true }));
  }

  it('pauses both transcripts in MCP Settings and opens, filters and highlights the palette with zero reads', async () => {
    app = harness(fleet);
    await vi.advanceTimersByTimeAsync(120);
    app.openTab('s0');
    app.store.openInOtherSlot('s1', 'transcript');
    await vi.advanceTimersByTimeAsync(350);
    expect(transcripts(app.calls).map(({ url }) => url.pathname)).toEqual(expect.arrayContaining([
      '/api/sessions/s0/transcript', '/api/sessions/s1/transcript',
    ]));

    let start = app.calls.length;
    await act(() => { app!.openSettings('mcp'); });
    await vi.advanceTimersByTimeAsync(150);
    expect(reads(app.calls.slice(start))).toEqual([]);
    expect(element('.swb').dataset.activePage).toBe('mcp');
    expect(element('#fleetRailMount').hasAttribute('inert')).toBe(true);
    expect(element('#workspaceRoot').hasAttribute('inert')).toBe(true);
    for (const selector of ['.topbar', '#bannerSlot', '#settingsWorkbenchMount']) {
      expect(element(selector).hasAttribute('inert')).toBe(false);
    }

    start = app.calls.length;
    await act(() => { expect(press('k', { ctrlKey: true })).toBe(true); });
    await vi.advanceTimersByTimeAsync(150);
    await act(() => typeInto('.cp-search', 's1'));
    await settle();
    press('ArrowDown', {}, element('.cp-search'));
    expect(element('.cp-list [aria-selected="true"]')).toBeTruthy();
    expect(reads(app.calls.slice(start))).toEqual([]);
    await act(() => { press('Escape', {}, element('.cp-search')); });
    expect(element<HTMLInputElement>('.cp-search').value).toBe('');
    await act(() => { press('Escape', {}, element('.cp-search')); });
    expect(document.querySelector('.cp-modal')).toBeNull();
    expect(element('.swb').dataset.activePage).toBe('mcp');

    const covered = await measureWindow(app, 3000);
    expect(snapshots(covered).length).toBeGreaterThan(0);
    expect(transcripts(covered)).toHaveLength(0);
    await act(() => { press('Escape', {}, element('.swb')); });
    expect(document.querySelector('.swb')).toBeNull();
    expect(element('#workspaceRoot').hasAttribute('inert')).toBe(false);
    expect(transcripts(await measureWindow(app, 1000)).length).toBeGreaterThan(0);
  });

  it('reopens directly to MCP after visiting Updates without profile, reviewer or update reads', async () => {
    app = harness(fleet);
    await vi.advanceTimersByTimeAsync(150);
    await act(() => { app!.openSettings('update'); });
    await vi.advanceTimersByTimeAsync(300);
    expect(app.calls.some(({ url }) => url.pathname === '/api/hub/desktop-update/status')).toBe(true);
    await act(() => { press('Escape', {}, element('.swb')); });
    await vi.advanceTimersByTimeAsync(150);
    const start = app.calls.length;
    await act(() => { app!.openSettings('mcp'); });
    await vi.advanceTimersByTimeAsync(300);
    expect(element('.swb').dataset.activePage).toBe('mcp');
    expect(reads(app.calls.slice(start))).toEqual([]);
  });

  it('seeds a Quick Launch from the palette, preserves its draft across modals and submits a queued ticket', async () => {
    const task = '拆分独立回归用例';
    const capacity = { engine: 'claude', at_capacity: true, engine_limit: 2, engine_active: 2,
      engine_queued: 0, queue_depth: 0, max_queue: 3 };
    const prefsKey = 'subAgentHub.console.prefs.v1';
    localStorage.setItem(prefsKey, JSON.stringify({ lastProfileId: 'code-reviewer', recentCwds: ['E:\\old'] }));
    app = harness(fleet, (call) => {
      if (call.url.pathname === '/api/launch-preview') return json({ ok: true, concurrency: capacity });
      if (call.method !== 'POST' || call.url.pathname !== '/api/sessions') return;
      if (!payload(call).queue_if_full) return json({ error: 'capacity_full', capacity }, 409);
      const ticket = row('ticket', { status: 'queued', process_alive: false, queue: { position: 1 } });
      app?.setRows([...fleet, ticket]);
      return json({ session: ticket }, 202);
    });
    await vi.advanceTimersByTimeAsync(150);
    await act(() => { app!.openPalette(); });
    await vi.advanceTimersByTimeAsync(150);
    await act(() => typeInto('.cp-search', task));
    await settle();
    await act(() => { press('Enter', {}, element('.cp-search')); });
    await vi.advanceTimersByTimeAsync(350);
    const taskField = '[data-ql-field="task"] textarea';
    expect(element<HTMLTextAreaElement>(taskField).value).toBe(task);
    expect(document.querySelector('.cp-modal')).toBeNull();

    await act(() => { press('k', { ctrlKey: true }, element(taskField)); });
    expect(document.querySelector('.ql-modal')).toBeNull();
    await act(() => { press('n', { ctrlKey: true }, element('.cp-search')); });
    await vi.advanceTimersByTimeAsync(350);
    expect(element<HTMLTextAreaElement>(taskField).value).toBe(task);
    await act(() => typeInto('#ql-cwd-input', 'E:\\repo'));
    await settle();
    const preview = app.calls.find(({ url }) => url.pathname === '/api/launch-preview');
    expect(preview).toBeDefined();
    expect(payload(preview!)).not.toHaveProperty('task');

    await act(() => { press('Enter', { ctrlKey: true }, element(taskField)); });
    await settle();
    expect(element('.ql-capacity').textContent).toContain('加入队列');
    const join = [...element('.ql-capacity').querySelectorAll('button')].find((button) => button.textContent === '加入队列');
    expect(join).toBeDefined();
    await act(() => { join?.click(); });
    await settle();
    const posts = app.calls.filter(({ method, url }) => method === 'POST' && url.pathname === '/api/sessions');
    expect(posts.map((call) => payload(call).queue_if_full)).toEqual([false, true]);
    expect(payload(posts[1]).task).toBe(task);
    expect(app.store.getSnapshot().openTabs).toContain('ticket');
    expect(app.terminals).toHaveLength(0);
    expect(tickets(app.calls)).toHaveLength(0);
    expect(document.querySelector('.ql-modal')).toBeNull();
    expect(JSON.parse(localStorage.getItem(prefsKey) ?? '{}')).toMatchObject({
      recentProfileIds: ['code-reviewer'], recentCwds: ['E:\\repo', 'E:\\old'],
    });
  });

  it('sends a note-only model write and rescans through the live Settings ports', async () => {
    app = harness(fleet);
    await vi.advanceTimersByTimeAsync(150);
    await act(() => { app!.openSettings('engines', 'engine-claude'); });
    await act(async () => { await settle(); });
    const model = [...element('#engine-card-claude').querySelectorAll<HTMLElement>('.swb-model')]
      .find((row) => row.textContent?.includes('claude/haiku-4'));
    expect(model?.querySelector<HTMLInputElement>('input')?.checked).toBe(false);
    await act(() => { model?.querySelector('button')?.click(); });
    await act(() => typeInto('input[aria-label="claude/haiku-4 的备注"]', '备用模型'));
    await act(async () => {
      element<HTMLButtonElement>('[data-action="save-note"]').click();
      await settle();
    });
    const note = app.calls.find(({ url }) => url.pathname === '/api/engines/claude/models/toggle');
    expect(note?.method).toBe('POST');
    expect(payload(note!)).toEqual({ model: 'claude/haiku-4', note: '备用模型' });
    expect(model?.querySelector<HTMLInputElement>('input')?.checked).toBe(false);

    const start = app.calls.length;
    await act(async () => {
      element<HTMLButtonElement>('[data-action="rescan"]').click();
      await settle();
    });
    const rescans = app.calls.slice(start).filter(({ url }) => url.pathname === '/api/profiles/rescan');
    expect(rescans).toHaveLength(1);
    expect(rescans[0]!.method).toBe('POST');
    expect(reads(app.calls.slice(start)).map(({ url }) => url.pathname + url.search)).not.toContain('/api/profiles?refresh=true');
  });

  it('opens Concurrency Settings on queue_full and launches immediately on a successful retry', async () => {
    let full = true;
    app = harness(fleet, (call) => {
      if (call.method !== 'POST' || call.url.pathname !== '/api/sessions') return;
      if (full) return json({ error: 'queue_full', capacity: { engine: 'claude', max_queue: 1, queue_depth: 1 } }, 409);
      const started = row('new-live-session');
      app?.setRows([...fleet, started]);
      return json({ session: started });
    });
    await vi.advanceTimersByTimeAsync(150);
    await act(() => { app!.openLaunch({ task: '保留任务草稿' }); });
    await act(async () => {
      element<HTMLButtonElement>('.ql-modal .modal-foot .btn-primary').click();
      await settle();
    });
    expect(element('.ql-capacity').textContent).toContain('队列已满');
    expect(element('.ql-capacity').textContent).not.toContain('加入队列');
    await act(async () => {
      element<HTMLButtonElement>('.ql-capacity button').click();
    });
    await act(async () => { await settle(); });
    expect(document.querySelector('.ql-modal')).toBeNull();
    expect(element('.swb').dataset.activePage).toBe('concurrency');
    expect(element('#engine-claude')).toBeTruthy();

    full = false;
    await act(() => { press('n', { ctrlKey: true }, element('.swb')); });
    expect(element<HTMLTextAreaElement>('[data-ql-field="task"] textarea').value).toBe('保留任务草稿');
    await act(async () => {
      element<HTMLButtonElement>('.ql-modal .modal-foot .btn-primary').click();
      await settle();
    });
    expect(document.querySelector('.ql-modal')).toBeNull();
    expect(element('.swb').dataset.activePage).toBe('concurrency');
    expect(app.store.getSnapshot().openTabs).toContain('new-live-session');
    expect(app.terminals).toHaveLength(0);
  });

  it('shows restart results, opens a cached archive and never clears a newer result on a failed ACK', async () => {
    let restartId = 'latest-1';
    let finishAck: (response: Response) => void = () => undefined;
    const ackEndpoint = '/api/hub/restart-result/ack';
    app = harness(fleet, (call) => {
      if (call.method === 'POST' && call.url.pathname === ackEndpoint) {
        return new Promise<Response>((resolve) => { finishAck = resolve; });
      }
      if (call.url.pathname !== '/api/sessions') return;
      return json({
        sessions: [],
        persisted_sessions: [row('failed-archive', { process_alive: false, status: 'failed' })],
        restart_result: {
          restart_id: restartId, finished_at: '2026-12-13T02:00:00Z', target_count: 4, restored_count: 2,
          failed_count: restartId === 'latest-1' ? 1 : 0, skipped_count: 1,
          failed_sessions: [{ session_id: 'failed-archive', code: 'resume_failed' }],
        },
      });
    });
    await settle();
    const selector = '[data-banner-id="hub-restart"]';
    expect(element(selector).dataset.tone).toBe('warning');
    expect(element(selector).textContent).toContain('Hub 已重启：恢复 2/4，1 个失败 · 1 个跳过');
    element<HTMLElement>(selector + ' summary').click();
    expect(element<HTMLDetailsElement>(selector + ' details').open).toBe(true);
    element<HTMLButtonElement>(selector + ' details button').click();
    expect(element('#historyModal').hidden).toBe(false);
    press('Escape', {}, element('#historyModal'));
    element<HTMLButtonElement>(selector + ' .banner-close').click();
    await settle();
    const oldAck = app.calls.find(({ url }) => url.pathname === ackEndpoint);
    expect(oldAck).toBeDefined();
    expect(payload(oldAck!)).toEqual({ restart_id: 'latest-1' });
    expect((oldAck!.init.headers as Record<string, string>)['Content-Type']).toBe('application/json');
    expect(document.querySelector(selector)).toBeNull();
    restartId = 'latest-2';
    await app.store.refreshSessions();
    finishAck(json({ detail: 'request failed' }, 503));
    await settle();
    expect(element(selector).dataset.tone).toBe('run');
    expect(element(selector).textContent).toContain('Hub 已重启：已恢复 2/4 个会话 · 1 个跳过');
    expect(reads(app.calls).every(({ url }) => !url.pathname.includes('restart'))).toBe(true);
  });
});
