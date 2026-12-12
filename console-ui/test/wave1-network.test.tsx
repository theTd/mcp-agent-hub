import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { element, harness, json, pending, row, settle } from './wave1-fixture';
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

describe('production Wave 2 network composition', () => {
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
    expect(rollingPeak).toBeLessThanOrEqual(10);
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
    expect(maxRollingSecond(app.calls)).toBe(10);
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
