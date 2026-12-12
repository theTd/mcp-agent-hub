import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { element, harness, json, pending, press, row, settle } from './wave1-fixture';

let app: ReturnType<typeof harness> | undefined;
beforeEach(() => {
  vi.useFakeTimers();
  vi.spyOn(document, 'hidden', 'get').mockReturnValue(false);
});
afterEach(() => {
  app?.destroy();
  app = undefined;
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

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
    expect(document.querySelectorAll('.tx-compose textarea:disabled')).toHaveLength(2);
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
    expect(element('#inspectorDrawer').textContent).toContain('检查器 · Wave 2 交付');
    expect(document.activeElement).toBe(element('#inspectorDrawer button'));
    expect(press('Escape')).toBe(true);
    expect(document.querySelector('#inspectorDrawer')).toBeNull();
    expect(document.activeElement).toBe(trigger);
    app.store.setViewMode('wall');
    expect(press('Escape', {}, document.body)).toBe(true);
    expect(app.store.getSnapshot().viewMode).toBe('workspace');
    expect(press('Escape')).toBe(false);
  });
});
