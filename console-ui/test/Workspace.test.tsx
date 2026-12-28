import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { element, harness, json, pending, press, row, settle } from './wave1-fixture';
import { createWorkspaceRuntime } from '../src/Workspace';
import { resetSteerComposerState } from '../src/SteerComposer';
import type { HubSnapshot } from '../src/hub-store';

let app: ReturnType<typeof harness> | undefined;
beforeEach(() => {
  vi.useFakeTimers();
  vi.spyOn(document, 'hidden', 'get').mockReturnValue(false);
  resetSteerComposerState();
});
afterEach(() => {
  app?.destroy();
  app = undefined;
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

/** Preact flushes effects on a frame; `settle()` alone only moves the clock by 1ms. */
async function frames(rounds = 2): Promise<void> {
  for (let index = 0; index < rounds; index += 1) {
    await vi.advanceTimersByTimeAsync(20);
    for (let micro = 0; micro < 4; micro += 1) await Promise.resolve();
  }
}

describe('Workspace', () => {
  it('opens tabs, roves by arrows, and closes tabs only with a button, middle click or shortcut', async () => {
    app = harness([row('a'), row('b'), row('c')]);
    await settle();
    expect(press('w', { ctrlKey: true })).toBe(true);
    app.openTab('a');
    app.openTab('b');
    app.openTab('c');
    expect(element('[role="tablist"]').getAttribute('aria-label')).toBe('打开的会话');
    expect(element('.ws-tab[data-id="c"]').getAttribute('aria-selected')).toBe('true');
    press('ArrowLeft');
    expect(document.activeElement).toBe(element('.ws-tab[data-id="b"]'));
    element<HTMLButtonElement>('.ws-tab-wrap[data-selected="true"] .ws-tab-close').click();
    expect(app.store.getSnapshot().openTabs).toEqual(['a', 'c']);
    element('.ws-tab[data-id="a"]').dispatchEvent(new MouseEvent('auxclick', { bubbles: true, button: 1 }));
    expect(app.store.getSnapshot().openTabs).toEqual(['c']);
    expect(press('w', { altKey: true })).toBe(true);
    expect(app.store.getSnapshot().openTabs).toEqual([]);
    expect(document.activeElement).toBe(element('.ws-tab-new'));
    expect(app.calls.filter((call) => call.method === 'DELETE')).toHaveLength(0);
  });

  it('moves the terminal to the selected split pane and keeps one xterm per session', async () => {
    app = harness([row('same')]);
    await settle();
    app.openTab('same');
    press('\\', { ctrlKey: true });
    await settle();
    expect(element('.ws-stage').dataset.split).toBe('2');
    expect(document.querySelectorAll('.ws-pane[data-pane-slot]')).toHaveLength(2);
    expect(document.querySelectorAll('.xterm')).toHaveLength(1);
    element<HTMLButtonElement>('[data-pane-slot="1"] .ws-pane-views button:last-child').click();
    expect(app.store.getSnapshot().slotViews).toEqual(['terminal', 'transcript']);
    expect(document.querySelectorAll('.xterm')).toHaveLength(1);
    expect(element('[data-pane-slot="1"] .xterm')).toBeTruthy();
    expect(app.terminals[0].dispose).toHaveBeenCalledOnce();
  });

  it('keeps the mounted terminal on screen when its process ends', async () => {
    app = harness([row('a')]);
    await settle();
    app.openTab('a');
    element<HTMLButtonElement>('[data-pane-slot="1"] .ws-pane-views button:last-child').click();
    await settle();
    expect(element('[data-pane-slot="1"] .xterm')).toBeTruthy();

    app.setRows([row('a', { status: 'completed', process_alive: false, ended_at: 1 })]);
    await app.store.refreshSessions();
    await settle();

    // The last screenful stays readable; the pane must not swap itself for the archive placeholder.
    expect(element('[data-pane-slot="1"] .xterm')).toBeTruthy();
    expect(document.querySelector('[data-pane-slot="1"] .ws-placeholder')).toBeNull();

    // A fresh mount of the same finished session is still the archive placeholder, not a dead terminal.
    app.store.closeTab('a');
    await settle();
    app.openTab('a');
    await settle();
    expect(document.querySelector('[data-pane-slot="1"] .xterm')).toBeNull();
    expect(element('[data-pane-slot="1"] .ws-placeholder').textContent).toContain('会话已结束');
  });

  it('retains a queued tab through registration and shows a missing tab after a cancelled launch', async () => {
    app = harness([row('launch', { status: 'queued', queue: { position: 3 }, process_alive: false }), row('cancel', {
      status: 'queued', process_alive: false,
    })], ({ method, url }) => {
      if (method !== 'DELETE' || url.pathname !== '/api/sessions/cancel') return undefined;
      app!.setRows([row('launch')]);
      return json({ cancelled: true });
    });
    await settle();
    app.openTab('launch');
    expect(element('.ws-placeholder').textContent).toContain('排队第 3 位');
    const tab = element('.ws-tab[data-id="launch"]');
    app.setRows([row('launch', { status: 'starting', process_alive: false }), row('cancel', {
      status: 'queued', process_alive: false,
    })]);
    await app.store.refreshSessions();
    expect(element('.ws-placeholder').textContent).toContain('正在启动');
    expect(document.querySelector('.transcript-slot .tx')).toBeNull();
    app.setRows([row('launch'), row('cancel', { status: 'queued', process_alive: false })]);
    await app.store.refreshSessions();
    await settle();
    expect(element('.ws-tab[data-id="launch"]')).toBe(tab);
    expect(element('.ws-pane .tx')).toBeTruthy();
    app.openTab('cancel');
    element<HTMLButtonElement>('.ws-placeholder button').click();
    await settle();
    expect(element('.ws-placeholder').textContent).toBe('找不到会话 cancel');
    expect(app.store.getSnapshot().openTabs).toEqual(['launch', 'cancel']);
  });

  it('keeps history pending rows and locks both composers while only the focused pane owns a Deck', async () => {
    app = harness([
      row('a', { status: 'waiting_parent', pending_interaction: pending('r-a') }),
      row('b', { status: 'waiting_parent', pending_interaction: pending('r-b') }),
    ], ({ url }) => {
      if (!url.pathname.endsWith('/transcript')) return undefined;
      const id = url.pathname.split('/')[3];
      const interaction = pending('r-' + id);
      return json({
        entries: [{ id: 'event-' + id, kind: 'interaction', interaction, pending: true }],
        status: 'waiting_parent', pending_interaction: interaction,
      });
    });
    await settle();
    app.openTab('a');
    app.store.openInOtherSlot('b', 'transcript');
    await settle();
    expect(document.querySelectorAll('.tx-ask[data-state="pending"]')).toHaveLength(2);
    expect(document.querySelector('.tx-pending, .tx-choices, .tx-reply')).toBeNull();
    // Both panes are waiting on the engine: each composer is the collapsed 补充上下文 bar, not a
    // disabled textarea (the legacy compose form is gone).
    expect(document.querySelectorAll('.sc-pending-bar')).toHaveLength(2);
    expect(document.querySelectorAll('form.tx-compose')).toHaveLength(0);
    expect(document.querySelectorAll('.sc-pending-expand')).toHaveLength(2);
    expect(document.querySelectorAll('.approval-deck')).toHaveLength(1);
    expect(element('[data-pane-slot="1"] .approval-deck')).toBeTruthy();
    element<HTMLButtonElement>('[data-pane-slot="2"] .ws-passive').click();
    expect(element('[data-pane-slot="2"] .approval-deck')).toBeTruthy();
    expect(element('[data-pane-slot="1"] .ws-passive')).toBeTruthy();
  });

  it('restores a transcript draft after remount and returns Inspector focus on Escape', async () => {
    app = harness([row('a'), row('b')]);
    await settle();
    app.openTab('a');
    await settle();
    const input = element<HTMLTextAreaElement>('.tx-compose textarea');
    input.value = 'partially written';
    input.dispatchEvent(new Event('input', { bubbles: true }));
    app.openTab('b');
    app.openTab('a');
    expect(element<HTMLTextAreaElement>('.tx-compose textarea').value).toBe('partially written');
    const trigger = element<HTMLButtonElement>('.ws-inspector-toggle');
    trigger.click();
    expect(element('#inspTitle').textContent).toBe('检查器');
    expect(document.activeElement).toBe(element('#insp-tab-overview'));
    expect(press('Escape')).toBe(true);
    expect(element('#inspectorDrawer').dataset.open).toBe('false');
    expect(document.activeElement).toBe(trigger);
    app.store.setViewMode('wall');
    expect(press('Escape', {}, document.body)).toBe(true);
    expect(app.store.getSnapshot().viewMode).toBe('workspace');
    expect(press('Escape')).toBe(false);
  });
});

describe('Wave 2 pane chrome', () => {
  async function openOne(id = 'a', fields = {}): Promise<void> {
    app = harness([row(id, fields)]);
    await frames();
    app.openTab(id);
    await frames();
  }

  function menuOf(slot = 1): HTMLElement {
    return element(`[data-pane-slot="${slot}"] .ws-menu`);
  }

  async function openMenu(slot = 1): Promise<HTMLElement> {
    element<HTMLButtonElement>(`[data-pane-slot="${slot}"] .ws-more-btn`).click();
    await frames();
    return menuOf(slot);
  }

  it('moves the tab to the other pane from the ⋯ menu, and disables the item once it is there', async () => {
    await openOne('a', { can_clear_draft: true });
    const menu = await openMenu();
    expect(menu.getAttribute('role')).toBe('menu');
    expect(element('[data-pane-slot="1"] .ws-more-btn').getAttribute('aria-expanded')).toBe('true');
    const labels = Array.from(menu.querySelectorAll('.ws-menu-label')).map((node) => node.textContent);
    // The Hub says that it holds a draft it can clear, so the repair is offered too.
    expect(labels).toEqual(['在另一栏打开', '打开检查器', '审批记录', '清空终端草稿']);

    (menu.querySelector('.ws-menu-item') as HTMLButtonElement).click();
    await frames();
    const snap = app!.store.getSnapshot();
    expect(snap.splitEnabled).toBe(true);
    expect(snap.splitSlots).toEqual(['a', 'a']);
    // A single-pane move takes the complementary view, so the same session is readable twice.
    expect(snap.slotViews).toEqual(['transcript', 'terminal']);

    const reopened = await openMenu(1);
    const first = reopened.querySelector('.ws-menu-item') as HTMLButtonElement;
    expect(first.getAttribute('aria-disabled')).toBe('true');
    expect(first.getAttribute('title')).toBe('已在另一栏显示');
  });

  it('opens the inspector on the tab the menu item names', async () => {
    await openOne('a');
    const menu = await openMenu();
    (menu.querySelectorAll('.ws-menu-item')[2] as HTMLButtonElement).click();
    await frames();

    expect(app!.store.getSnapshot().inspectorOpen).toBe(true);
    expect(app!.store.getSnapshot().inspectorTab).toBe('approvals');
    expect(document.querySelector('#inspectorDrawer')).toBeTruthy();

    // 打开检查器 is the overview reading.
    const again = await openMenu();
    (again.querySelectorAll('.ws-menu-item')[1] as HTMLButtonElement).click();
    await frames();
    expect(app!.store.getSnapshot().inspectorTab).toBe('overview');
  });

  it('asks the pane to clear a Codex TUI draft from the menu, without resending anything', async () => {
    await openOne('a', { can_clear_draft: true });
    const menu = await openMenu();
    const clear = Array.from(menu.querySelectorAll<HTMLButtonElement>('.ws-menu-item'))
      .find((item) => item.textContent?.includes('清空终端草稿'));
    expect(clear).toBeTruthy();
    clear?.click();
    await frames();

    expect(document.querySelector('.sc-draft-banner')).not.toBeNull();
    const calls = app!.calls.filter((call) => call.url.pathname === '/api/sessions/a/input');
    expect(calls).toHaveLength(1);
    expect(calls[0].method).toBe('POST');
    expect(JSON.parse(String(calls[0].init.body))).toEqual({ text: '', clear_input: true });
  });

  it('flips the active pane with Ctrl+Alt+T and toggles the inspector with Ctrl+I', async () => {
    await openOne('a');
    press('t', { ctrlKey: true, altKey: true }, document.body);
    await frames();
    expect(app!.store.getSnapshot().slotViews[0]).toBe('terminal');
    expect(element('[data-pane-slot="1"] .xterm')).toBeTruthy();

    press('t', { ctrlKey: true, altKey: true }, document.body);
    await frames();
    expect(app!.store.getSnapshot().slotViews[0]).toBe('transcript');

    press('i', { ctrlKey: true }, document.body);
    await frames();
    expect(app!.store.getSnapshot().inspectorOpen).toBe(true);
    expect(document.querySelector('#inspectorDrawer')).toBeTruthy();

    press('i', { ctrlKey: true }, document.body);
    await frames();
    expect(app!.store.getSnapshot().inspectorOpen).toBe(false);
    expect(element('#inspectorDrawer').dataset.open).toBe('false');
  });

  it('expands the collapsed 补充上下文 bar with Alt+S', async () => {
    await openOne('ask', {
      status: 'waiting_parent',
      pending_interaction: pending('r-ask'),
    });
    expect(element('[data-pane-slot="1"] .sc-pending-bar')).toBeTruthy();
    expect(document.querySelector('[data-pane-slot="1"] form.tx-compose')).toBeNull();

    press('s', { altKey: true }, document.body);
    await frames();
    expect(document.querySelector('[data-pane-slot="1"] .sc-pending-bar')).toBeNull();
    expect(element('[data-pane-slot="1"] form.tx-compose textarea')).toBeTruthy();
  });

  it('splits a dragged tab only when it is dropped on the right half of the stage', async () => {
    app = harness([row('a'), row('b')]);
    await frames();
    app.openTab('a');
    app.openTab('b');
    await frames();

    const stage = element('.ws-stage');
    const zone = element('.ws-drop-zone');
    expect(zone.getAttribute('data-visible')).toBeNull();

    element('.ws-tab[data-id="a"]').dispatchEvent(new MouseEvent('dragstart', { bubbles: true }));
    await frames();
    expect(element('.ws-drop-zone').getAttribute('data-visible')).toBe('true');
    expect(element('.ws-drop-zone').textContent).toBe('拖到此处分屏打开');

    // Left half: no target, and a drop there changes nothing.
    stage.dispatchEvent(new MouseEvent('dragover', { bubbles: true, clientX: -10 }));
    await frames();
    expect(element('.ws-drop-zone').getAttribute('data-active')).toBeNull();
    stage.dispatchEvent(new MouseEvent('drop', { bubbles: true, clientX: -10 }));
    await frames();
    expect(app.store.getSnapshot().splitEnabled).toBe(false);

    element('.ws-tab[data-id="a"]').dispatchEvent(new MouseEvent('dragstart', { bubbles: true }));
    await frames();
    stage.dispatchEvent(new MouseEvent('dragover', { bubbles: true, clientX: 40 }));
    await frames();
    expect(element('.ws-drop-zone').getAttribute('data-active')).toBe('true');

    stage.dispatchEvent(new MouseEvent('drop', { bubbles: true, clientX: 40 }));
    await frames();
    const snap = app.store.getSnapshot();
    expect(snap.splitEnabled).toBe(true);
    expect(snap.splitSlots).toEqual(['b', 'a']);
    expect(element('.ws-drop-zone').getAttribute('data-visible')).toBeNull();
  });

  it('keeps one transcript per pane and leaves the other pane mounted when one flips', async () => {
    app = harness([row('a'), row('b')]);
    await frames();
    app.openTab('a');
    app.store.openInOtherSlot('b', 'transcript');
    await frames();

    expect(document.querySelectorAll('.ws-pane .transcript-slot')).toHaveLength(2);
    const other = element('[data-pane-slot="2"] .tx');
    expect(document.querySelectorAll('[data-pane-slot="2"] .tx')).toHaveLength(1);

    element<HTMLButtonElement>('[data-pane-slot="1"] .ws-pane-views button:last-child').click();
    await frames();
    expect(app.store.getSnapshot().slotViews[0]).toBe('terminal');
    expect(element('[data-pane-slot="2"] .tx')).toBe(other);
  });
});

describe('Wave 2 post-review', () => {
  function runtimeForTests() {
    return createWorkspaceRuntime({
      createTranscriptUiState: () => ({}),
      mountTranscript: () => ({
        update() {}, reveal() {}, dispose() {},
      }),
      mountTerminal: () => undefined,
      openArchive: () => undefined,
      closeArchive: () => undefined,
      cancelSession: async () => ({}),
    });
  }

  function snapshotWith(slots: [string | null, string | null]): HubSnapshot {
    return {
      viewMode: 'workspace',
      splitEnabled: Boolean(slots[1]),
      splitSlots: slots,
      activeSlot: 0,
      slotViews: ['transcript', 'transcript'],
      openTabs: slots.filter((id): id is string => Boolean(id)),
      sessions: [],
      archiveItems: [],
      persistedSessions: [],
      recentEvents: [],
    } as unknown as HubSnapshot;
  }

  it('drops a pending file jump as soon as its session leaves the visible slots', () => {
    const runtime = runtimeForTests();
    runtime.setFileReader('a', { jump: () => false, refresh: () => undefined });
    runtime.jumpToFile('a', 'src/x.ts');
    // The transcript has not loaded yet, so the jump is still waiting for it.
    expect(runtime.revealFile('a', false)).toBe(false);
    runtime.reconcile(snapshotWith(['a', null]));
    expect(runtime.revealFile('a', false)).toBe(false);

    // Switching away before it loads must not fire the outdated jump on a later visit.
    runtime.reconcile(snapshotWith(['b', null]));
    expect(runtime.revealFile('a', false)).toBe(true);
  });

  it('mounts the composer on the reading surfaces only, never under a live terminal', async () => {
    app = harness([row('live', { tui_draft_pending: true })]);
    await frames();
    app.openTab('live');
    await frames();
    expect(document.querySelector('[data-pane-slot="1"] .tx-compose')).toBeTruthy();

    element<HTMLButtonElement>('[data-pane-slot="1"] .ws-pane-views button:last-child').click();
    await frames();
    expect(element('[data-pane-slot="1"] .xterm')).toBeTruthy();
    expect(document.querySelector('[data-pane-slot="1"] .tx-compose')).toBeNull();
    expect(document.querySelector('[data-pane-slot="1"] .sc-pending-bar')).toBeNull();
    // A Codex TUI draft banner beneath xterm was the live catch: the terminal keeps the pane alone.
    expect(document.querySelector('[data-pane-slot="1"] .sc-draft-banner')).toBeNull();

    element<HTMLButtonElement>('[data-pane-slot="1"] .ws-pane-views button:first-child').click();
    await frames();
    expect(document.querySelector('[data-pane-slot="1"] .tx-compose')).toBeTruthy();
  });

  it('keeps the composer on an ended session`s archive placeholder', async () => {
    app = harness([row('old', { status: 'completed', process_alive: false, ended_at: 200 })]);
    await frames();
    app.openTab('old');
    await frames();
    expect(element('[data-pane-slot="1"] .ws-placeholder').textContent).toContain('会话已结束');
    expect(element('[data-pane-slot="1"] .tx-compose')).toBeTruthy();
    expect(element('[data-pane-slot="1"] .sc-pill').textContent).toBe('继续');
  });

  it('still runs 清空终端草稿 from a terminal pane that mounts no composer', async () => {
    app = harness([row('live', { can_clear_draft: true })]);
    await frames();
    app.openTab('live');
    element<HTMLButtonElement>('[data-pane-slot="1"] .ws-pane-views button:last-child').click();
    await frames();
    element<HTMLButtonElement>('[data-pane-slot="1"] .ws-more-btn').click();
    await frames();
    const clear = [...document.querySelectorAll<HTMLButtonElement>('[data-pane-slot="1"] .ws-menu-item')]
      .find((item) => item.textContent?.includes('清空终端草稿'));
    expect(clear).toBeTruthy();
    clear?.click();
    await frames();

    const calls = app.calls.filter((call) => call.url.pathname === '/api/sessions/live/input');
    expect(calls).toHaveLength(1);
    expect(JSON.parse(String(calls[0].init.body))).toEqual({ text: '', clear_input: true });
    expect(document.querySelector('[data-pane-slot="1"] .tx-compose')).toBeNull();
    expect(document.querySelector('[data-pane-slot="1"] .sc-draft-banner')).toBeNull();
  });
});
