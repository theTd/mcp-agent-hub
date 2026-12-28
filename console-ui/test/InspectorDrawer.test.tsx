import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { element, harness, json, pending, press, row, settle } from './wave1-fixture';

let app: ReturnType<typeof harness> | undefined;
const principle = { principle_id: 'p', decision: 'permit', text: '仅查状态', scope: 'group', created_at: 100 };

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

const click = (selector: string) => element<HTMLButtonElement>(selector).click();

it('follows the active slot, roves tabs, and restores focus when the invoking menu disappears', async () => {
  app = harness([row('first'), row('second')]);
  await settle();
  app.openTab('first');
  app.store.openInOtherSlot('second', 'transcript');
  click('[data-pane-slot="1"] .ws-more-btn');
  click('[data-pane-slot="1"] .ws-menu-item:nth-child(2)');
  expect(document.activeElement).toBe(element('#insp-tab-overview'));
  expect(element('.insp-sub').textContent).toContain('first');
  press('ArrowRight');
  expect(document.activeElement).toBe(element('#insp-tab-approvals'));
  press('ArrowRight');
  expect(document.activeElement).toBe(element('#insp-tab-activity'));
  app.store.closeTab('first');
  expect(element('.insp-sub').textContent).toContain('second');
  press('Escape');
  expect(element('#inspectorDrawer').getAttribute('aria-hidden')).toBe('true');
  expect(document.activeElement).toBe(element('.ws-tab[data-id="second"]'));
});

it('loads an archived overview once, copies identifiers, and opens the archived transcript on a file', async () => {
  const old = row('old', {
    process_alive: false, status: 'completed', ended_at: 200,
    effective_model: '9', effective_model_label: '豆包 2.1 Lite',
  });
  app = harness([old], ({ url }) => {
    if (url.pathname === '/api/archive/old') return json(old);
    if (url.pathname === '/api/sessions/old') return json({ ...old, turn_id: 't1',
      conversation_ref: { thread_id: 'native-thread' }, files_changed: ['src/file.ts'] });
    if (url.pathname.endsWith('/transcript')) return json({ entries: [
      { id: 'older-tool', kind: 'tool', tool: { name: 'edit', files_changed: ['src/file.ts'] } },
      { id: 'latest-tool', kind: 'tool', tool: { name: 'edit', files_changed: ['src/file.ts'] } },
    ] });
    return undefined;
  });
  const writeText = vi.fn(async () => undefined);
  Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText } });
  try {
    await settle();
    app.openTab('old');
    app.store.openInspector('overview');
    await settle();
    expect(element('.insp-body').textContent).toContain('t1');
    expect(element('.insp-body [title="9"]').textContent).toBe('豆包 2.1 Lite');
    click('.insp-copy[aria-label="复制 thread_id"]');
    await settle();
    expect(writeText).toHaveBeenCalledWith('native-thread');
    expect(element('.insp-copy[aria-label="复制 thread_id"]').dataset.morphState).toBe('success');
    await vi.advanceTimersByTimeAsync(1200);
    expect(element('.insp-copy[aria-label="复制 thread_id"]').dataset.morphState).toBeUndefined();
    app.store.closeInspector();
    app.store.openInspector();
    expect(app.calls.filter(({ url }) => url.pathname === '/api/sessions/old')).toHaveLength(1);
    click('.insp-files button');
    await settle();
    expect(element('#historyModal').hidden).toBe(false);
    expect(element('#historyComposerMount .sc-pill').textContent).toBe('继续');
    expect(element('#historyTranscriptHost [data-key="latest-tool"]').hasAttribute('data-flash')).toBe(true);
    expect(element('#historyTranscriptHost [data-key="older-tool"]').hasAttribute('data-flash')).toBe(false);
  } finally {
    Reflect.deleteProperty(navigator, 'clipboard');
  }
});

it('treats the archive modal as the active surface and disposes read-only xterm on view switch and close', async () => {
  const modalRecord = row('old', { process_alive: false, status: 'completed', ended_at: 200, resumable: true });
  app = harness([row('live'), modalRecord], ({ url }) => {
    if (url.pathname === '/api/archive/old') return json(modalRecord);
    if (url.pathname.endsWith('/scrollback')) return new Response('archived terminal output');
    if (url.pathname.endsWith('/message')) return json({ ok: true });
    return undefined;
  });
  await settle();
  app.openTab('live');
  app.store.setSlotView(0, 'terminal');
  app.store.openInOtherSlot('old', 'transcript');
  await settle();
  click('.ws-placeholder button');
  await settle();
  expect(element('.ws-shell').hasAttribute('inert')).toBe(true);
  expect(document.querySelector('.ws-shell .sc.is-suspended')).toBeTruthy();
  click('[data-history-view="terminal"]');
  await settle();
  expect(app.terminals).toHaveLength(2);
  click('[data-history-view="transcript"]');
  expect(app.terminals[1].dispose).toHaveBeenCalledOnce();
  click('[data-history-view="terminal"]');
  expect(app.terminals).toHaveLength(3);
  const input = element<HTMLTextAreaElement>('#historyComposerMount textarea');
  input.value = '继续任务';
  input.dispatchEvent(new Event('input', { bubbles: true }));
  await settle();
  click('#historyComposerMount [type="submit"]');
  await settle();
  const send = app.calls.find(({ url }) => url.pathname.endsWith('/old/message'));
  expect(JSON.parse(String(send?.init.body))).toEqual({ text: '继续任务', intent: 'steer' });
  expect(app.terminals[2].dispose).toHaveBeenCalledOnce();
  expect(app.terminals[0].dispose).not.toHaveBeenCalled();
  expect(element('#historyModal').hidden).toBe(true);
  expect(element('.ws-shell').hasAttribute('inert')).toBe(false);
});

it('aborts an obsolete archived detail request on Wall entry', async () => {
  const archived = row('archived', { process_alive: false, status: 'completed', ended_at: 200 });
  let reply!: (response: Response) => void;
  app = harness([archived], ({ url }) => url.pathname === '/api/sessions/archived'
    ? new Promise((resolve) => { reply = resolve; }) : undefined);
  await settle();
  app.openTab('archived');
  app.store.openInspector('overview');
  const request = app.calls.find(({ url }) => url.pathname === '/api/sessions/archived');
  app.store.setViewMode('wall');
  expect(request?.init.signal?.aborted).toBe(true);
  reply(json({ ...archived, turn_id: 'obsolete' }));
  await settle();
  expect(element('#inspectorDrawer').dataset.open).toBe('false');
  expect(element('#inspectorDrawer').textContent).not.toContain('obsolete');
});

it('rolls back a failed reviewer toggle, retries, and renders the committed effective status', async () => {
  let reply!: (response: Response) => void;
  const initial = row('a', {
    approval_reviewer: { enabled: false }, approval_reviewer_status: { requested: false, reason: 'not_opted_in' },
  });
  app = harness([initial], ({ url }) => url.pathname.endsWith('/approval-reviewer')
    ? new Promise((resolve) => { reply = resolve; }) : undefined);
  await settle();
  app.openTab('a');
  app.store.openInspector('approvals');
  const toggle = element<HTMLInputElement>('.insp [role="switch"]');
  toggle.click();
  await settle();
  expect(toggle.checked).toBe(true);
  expect(toggle.getAttribute('aria-busy')).toBe('true');
  toggle.click();
  expect(app.calls.filter(({ method }) => method === 'PUT')).toHaveLength(1);
  reply(json({ detail: '更新失败' }, 500));
  await settle();
  expect(toggle.checked).toBe(false);
  expect(element('.insp-inline-error').textContent).toContain('更新失败');
  click('.insp-inline-error button');
  reply(json({ approval_reviewer: { enabled: true }, approval_reviewer_status: { requested: true, reason: 'active' } }));
  await settle();
  expect(toggle.checked).toBe(true);
  expect(element('.insp-card p').textContent).toBe('已生效');
});

it('shares a principles request with the Deck and refreshes both on a confirmed revoke with a 404', async () => {
  let deleted = false;
  app = harness([row('a', { approval_principle_group: 'team', pending_interaction: pending('r') })], ({ url, method }) => {
    if (method === 'DELETE' && url.pathname.endsWith('/approval-principles/p')) {
      deleted = true;
      return json({ detail: '原则已撤销' }, 404);
    }
    if (url.pathname.endsWith('/approval-principles')) return json({ principles: deleted ? [] : [principle] });
    return undefined;
  });
  await settle();
  app.openTab('a');
  app.store.openInspector('approvals');
  const deckList = element<HTMLDetailsElement>('.ad-principles');
  deckList.open = true;
  deckList.dispatchEvent(new Event('toggle'));
  await vi.advanceTimersByTimeAsync(35);
  expect(app.calls.filter(({ url }) => url.pathname.endsWith('/approval-principles'))).toHaveLength(1);
  expect(deckList.textContent).toContain('仅查状态');
  click('.insp-revoke');
  await settle();
  expect(element('.insp-revoke').textContent).toBe('确认撤销');
  await vi.advanceTimersByTimeAsync(4000);
  expect(element('.insp-revoke').textContent).toBe('撤销');
  click('.insp-revoke');
  element('.insp-revoke').dispatchEvent(new FocusEvent('blur'));
  await settle();
  expect(element('.insp-revoke').textContent).toBe('撤销');
  click('.insp-revoke');
  await settle();
  click('.insp-revoke');
  await settle();
  expect(app.calls.filter(({ url }) => url.pathname.endsWith('/approval-principles'))).toHaveLength(2);
  expect(element('.insp-inline-error').textContent).toContain('原则已撤销');
  expect(deckList.textContent).not.toContain('仅查状态');
  expect(document.querySelector('.insp-revoke')).toBeNull();
});

it('localizes review receipts, aborts stale reads, and renders activity entirely from the snapshot', async () => {
  let stale!: (response: Response) => void;
  app = harness([row('a'), row('b')], ({ url }) => {
    if (url.pathname === '/api/sessions') return json({ sessions: [row('a'), row('b')], recent_events: [
      { seq: 1, session_id: 'b', content: '旧活动' }, { seq: 2, session_id: 'a', content: '新活动' },
    ] });
    if (url.pathname === '/api/sessions/a/approval-reviews') return new Promise((resolve) => { stale = resolve; });
    if (url.pathname === '/api/sessions/b/approval-reviews') return json({ reviews: [{
      review_id: 'b1', decision: 'approve_once', reason_code: 'missing_credentials', executed_state: 'unknown',
      gate_stage: 'L3', lane: 'model', subject_kind: 'exec', summary: '详情文字',
    }] });
    return undefined;
  });
  await settle();
  app.openTab('a');
  app.store.openInspector('approvals');
  const request = app.calls.find(({ url }) => url.pathname.endsWith('/a/approval-reviews'));
  app.openTab('b');
  expect(request?.init.signal?.aborted).toBe(true);
  stale(json({ reviews: [{ summary: '过时结果' }] }));
  await settle();
  expect(element('[data-verdict="approved"]').textContent).toBe('本次批准 · 执行结果未知');
  expect(element('.insp-timeline').textContent).toContain('原则与边界核验');
  expect(element('.insp-timeline').textContent).toContain('缺少评审服务凭据');
  expect(element('.insp-timeline').textContent).not.toContain('过时结果');
  expect(element('.insp-review-detail pre').textContent).toBe('详情文字');
  // One review, no live principle: a "0" badge would be a claim about a list that is empty.
  expect(document.querySelector('.insp-tab-count')).toBeNull();
  const calls = app.calls.length;
  app.store.setInspectorTab('activity');
  expect(element('.insp-events').textContent).not.toContain('新活动');
  click('.insp-activity-bar button:last-child');
  await settle();
  expect(element('.insp-events li:first-child').textContent).toContain('新活动');
  click('.insp-events button');
  expect(app.store.getSnapshot().splitSlots[app.store.getSnapshot().activeSlot]).toBe('a');
  expect(app.calls).toHaveLength(calls);
});

it('gates the 审批 badge on live principles, reads scope from the hub flags, and roves with Home/End', async () => {
  app = harness([row('a', { approval_principle_group: 'team', pending_interaction: pending('r') })], ({ url }) => {
    if (url.pathname.endsWith('/approval-principles')) return json({ principles: [
      { principle_id: 'p1', decision: 'permit', text: '只读仓库', group_shared: true, group_name: 'team', created_at: 100 },
      { principle_id: 'p2', decision: 'deny', text: '不推送远端', one_off: true, created_at: 101 },
    ] });
    return undefined;
  });
  await settle();
  app.openTab('a');
  app.store.openInspector('approvals');
  await vi.advanceTimersByTimeAsync(35);

  // Two live principles: the badge counts them, and each row names its own scope.
  expect(element('.insp-tab-count').textContent).toBe('2');
  const scopes = [...document.querySelectorAll('.insp-scope')].map((node) => node.textContent);
  expect(scopes).toEqual(['本组', '仅这一次']);

  press('Home');
  expect(app.store.getSnapshot().inspectorTab).toBe('overview');
  expect(document.activeElement).toBe(element('#insp-tab-overview'));
  press('End');
  expect(app.store.getSnapshot().inspectorTab).toBe('activity');
  expect(document.activeElement).toBe(element('#insp-tab-activity'));
});

it('closes only the pane ⋯ menu on Escape, leaving an open Inspector open', async () => {
  app = harness([row('a')]);
  await settle();
  app.openTab('a');
  app.store.openInspector('overview');
  await settle();
  expect(element('#inspectorDrawer').dataset.open).toBe('true');

  const trigger = element<HTMLButtonElement>('[data-pane-slot="1"] .ws-more-btn');
  trigger.click();
  await vi.advanceTimersByTimeAsync(20);
  expect(app.store.getSnapshot().paneMenu).not.toBeNull();
  const item = element<HTMLButtonElement>('[data-pane-slot="1"] .ws-menu-item');
  item.focus();
  expect(document.activeElement).toBe(item);

  // One keystroke, one layer: the menu is on top, so the drawer behind it must survive.
  expect(press('Escape')).toBe(true);
  expect(app.store.getSnapshot().paneMenu).toBeNull();
  expect(app.store.getSnapshot().inspectorOpen).toBe(true);
  expect(element('#inspectorDrawer').dataset.open).toBe('true');

  // The next Escape belongs to the drawer, which is now the topmost surface.
  expect(press('Escape')).toBe(true);
  expect(app.store.getSnapshot().inspectorOpen).toBe(false);
});
