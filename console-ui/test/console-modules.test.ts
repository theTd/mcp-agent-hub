/** What the page offers once the Hub has its control, review and evidence modules, on the in-memory v1 Hub. */
import { beforeAll, describe, expect, it, vi } from 'vitest';
import html from '../../static/index.html?raw';
// @ts-expect-error A plain ES module shared with the render check.
import { createV1Hub, demoRequest } from './v1-hub.mjs';

vi.mock('../../static/dist/wave0.mjs', () => import('../src/wave0'));

const over = { status: 'done', archived: true, engine: 'codex', final_response: '完成' };
const old = { ...over, session_id: 'legacy_1', read_only: true, task: '旧任务' };
const hub = createV1Hub({
  token: 'page-token',
  sessions: [
    { session_id: 'work', task: '整理日志', engine: 'codex', agent_type: 'codex' },
    { session_id: 'card', task: '安装依赖', engine: 'codex',
      requests: [demoRequest('card', 'q1', { command: 'npm ci', options: ['approve', 'approve_session', 'deny'], details: { session_scope: 'npm ci' } })] },
    { ...over, session_id: 'gone', task: '已结束' }, old,
  ],
  archives: {
    gone: { ...over, v: 1, session_id: 'gone', revision: 1, needs_takeover: false, events: [], terminal: { text: '<b>尾部</b>', rev: 1, truncated: true } },
    legacy_1: { ...old, v: 1, revision: 1, needs_takeover: false, events: [], terminal_text: '旧终端' },
  },
  reviews: { 'u-work': { status: 'complete', verdict: 'WARNING', reason: '模型偏弱', disposition: { value: 'kept_with_reason', reason: '只是整理' } } },
  git: { work: { ok: true, branch: 'main', status: 'changed', changed_files: [{ path: 'src/a.ts', status: ' M' }], truncated: true } },
});

const $ = <T extends HTMLElement = HTMLElement>(selector: string) => {
  const node = document.querySelector<T>(selector);
  if (!node) throw new Error(`Missing element ${selector}`);
  return node;
};
const text = (selector: string) => document.querySelector(selector)?.textContent ?? '';
const until = (check: () => void) => vi.waitFor(check, { timeout: 4000, interval: 20 });
const commands = () => hub.calls.filter((call: any) => call.path === '/api/commands').map((call: any) => call.body);
const reads = (part: string) => hub.calls.filter((call: any) => call.path.endsWith(part)).length;
const open = (id: string) => (window as any).openHubSession(id);
const button = (label: string, root = 'body') => {
  const found = [...$(root).querySelectorAll<HTMLButtonElement>('button')].find((item) => item.textContent?.trim() === label);
  if (!found) throw new Error(`Missing button ${label}`);
  return found;
};
const press = (label: string, root?: string) => until(() => {
  const found = button(label, root);
  expect(found.disabled).toBe(false);
  found.click();
});

const narrow = Object.assign(new EventTarget(), { matches: true });
beforeAll(async () => {
  vi.stubGlobal('fetch', vi.fn(hub.fetch));
  vi.stubGlobal('matchMedia', (query: string) => query === '(max-width: 560px)' ? narrow : new EventTarget());
  document.body.replaceChildren(...new DOMParser().parseFromString(html, 'text/html').body.childNodes);
  // @ts-expect-error Production adapters are browser ES modules.
  await import('../../static/js/hub-console.js');
  await until(() => $('.conn-token input'));
  $<HTMLInputElement>('.conn-token input').value = 'page-token';
  $<HTMLFormElement>('.conn-token').requestSubmit();
  await until(() => expect(text('#fleetRailMount')).toContain('整理日志'));
});

// One page, in the order a person would use it.
describe('control, review and evidence', () => {
  it('keeps narrow rail toggles temporary and restores the last wide choice on resize', () => {
    const toggle = $('.tb-fleet-toggle');
    const resize = (width: number) => {
      narrow.matches = width <= 560;
      narrow.dispatchEvent(new Event('change'));
    };
    const expectRail = (state: 'open' | 'closed', savedCollapsed: boolean | undefined) => {
      expect($('#fleetRailMount').hidden).toBe(state === 'closed');
      expect(toggle.getAttribute('aria-expanded')).toBe(String(state === 'open'));
      const prefs = JSON.parse(localStorage.getItem('subAgentHub.console.prefs.v1') ?? '{}');
      expect(prefs.fleetCollapsed).toBe(savedCollapsed);
    };

    expectRail('closed', undefined);
    toggle.click();
    expectRail('open', undefined);
    toggle.click();
    expectRail('closed', undefined);

    resize(1360);
    expectRail('open', undefined);
    toggle.click();
    expectRail('closed', true);
    resize(480);
    expectRail('closed', true);
    toggle.click();
    expectRail('open', true);
    resize(1360);
    expectRail('closed', true);

    toggle.click();
    expectRail('open', false);
    resize(480);
    expectRail('closed', false);
    toggle.click();
    expectRail('open', false);
    toggle.click();
    expectRail('closed', false);
    resize(1360);
    expectRail('open', false);
  });

  it('gives up control after a confirmation, says so, and takes it back', async () => {
    open('work');
    await until(() => $('.ws-more-btn'));
    $('.ws-more-btn').click();
    await until(() => button('打开检查器'));
    button('打开检查器').click();
    await until(() => expect(text('.insp-control')).toContain('控制者owner'));
    // 「处理」 leads here, so the card stays above the fold.
    expect([...document.querySelectorAll('.insp-card h3')].map((node) => node.textContent).slice(0, 2)).toEqual(['引擎', '控制权']);
    const before = commands().length;
    await press('解除控制', '.insp-control');
    await until(() => expect(text('.insp-control')).toContain('会话不会停止'));
    expect(commands()).toHaveLength(before);
    await press('确认解除控制', '.insp-control');
    await until(() => expect(text('.ws-notice')).toContain('等待接管'));
    expect(commands().at(-1)).toMatchObject({ action: 'release_control', payload: { expected_revision: 1 } });
    await press('由我接管', '.insp-control');
    await until(() => expect(commands().at(-1)).toMatchObject({ action: 'handoff', payload: { expected_revision: 2, owner: 'owner' } }));
    await until(() => expect(document.querySelector('.ws-notice')).toBeNull());
  });

  it('pauses one task and lifts it in the settings', async () => {
    await press('暂停本任务派发', '.insp-control');
    await until(() => expect(text('.ws-notice')).toContain('派发已暂停（本任务）'));
    document.body.dispatchEvent(new KeyboardEvent('keydown', { key: ',', ctrlKey: true, bubbles: true }));
    await until(() => $('#swb-tab-concurrency'));
    $('#swb-tab-concurrency').click();
    await until(() => expect($('[data-scope="t-work"]').dataset.paused).toBe('true'));
    await press('恢复', '[data-scope="t-work"]');
    await until(() => expect(commands().at(-1)).toMatchObject({
      action: 'resume_dispatch', target: { scope_kind: 'task', scope_id: 't-work' }, payload: { expected_revision: 1 } }));
    await until(() => expect(document.querySelector('[data-scope="t-work"]')).toBeNull());
    await until(() => expect(document.querySelector('.ws-notice')).toBeNull());
  });

  it('reads the review and the working tree only on request', async () => {
    document.body.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
    expect([reads('/git'), reads('/routing-review')]).toEqual([0, 0]);
    await press('查询本轮路由审查', '.insp-body');
    await until(() => expect(text('.insp-body')).toContain('只是整理'));
    await press('读取工作目录当前改动', '.insp-body');
    await until(() => expect(text('.insp-body')).toContain('src/a.ts'));
    expect(text('.insp-body')).toContain('不一定来自这个会话');
    expect(text('.insp-body')).toContain('只列出一部分');
    hub.git.work = { ok: false, status: 'unknown', changed_files: null };
    await press('重新读取工作目录当前改动', '.insp-body');
    await until(() => expect(text('.insp-body')).toContain('改动情况未知'));
    expect(text('.insp-body')).not.toContain('没有看到改动');
    expect([reads('/git'), reads('/routing-review')]).toEqual([2, 1]);
  });

  it('voids a written reason when the request changes under the same id, then approves for the session', async () => {
    open('card');
    await until(() => expect(text('.approval-deck')).toContain('npm ci'));
    $('.ad-deny').click();
    await until(() => $('#adDenyReason'));
    const reason = $<HTMLTextAreaElement>('#adDenyReason');
    reason.value = '先看清单';
    reason.dispatchEvent(new Event('input', { bubbles: true }));
    const changed = demoRequest('card', 'q1', { command: 'npm publish', options: ['approve', 'approve_session', 'deny'], details: { session_scope: 'npm publish' } });
    hub.set('card', { requests: [changed] });
    await until(() => expect(text('.ad-error')).toContain('请求内容已更新'));
    expect(document.querySelector<HTMLTextAreaElement>('#adDenyReason')?.value ?? '').toBe('');
    await press('批准本会话', '.approval-deck');
    await until(() => expect(commands().at(-1)).toMatchObject({
      action: 'respond_to_subagent', target: { session_id: 'card', request_id: 'q1' }, payload: { decision: 'approve_session' } }));
    expect(text('.approval-deck')).not.toContain('总是允许');
  });

  it('shows the cleaned terminal text as text and deletes a record only after the confirmation', async () => {
    open('gone');
    await until(() => expect($('#historyModal').hidden).toBe(false));
    $('[data-history-view="terminal"]').click();
    await until(() => expect(text('#historyTermHost pre')).toContain('<b>尾部</b>'));
    expect(text('#historyTermHost pre')).toContain('只保留了最后一部分');
    await until(() => expect($('#historyDeleteBtn').hidden).toBe(false));
    const before = commands().length;
    $('#historyDeleteBtn').click();
    await press('取消');
    expect(commands()).toHaveLength(before);
    $('#historyDeleteBtn').click();
    await press('删除记录', '.modal-backdrop:not([hidden]):not(#historyModal)');
    await until(() => expect(commands().at(-1)).toMatchObject({ action: 'delete_archive', target: { session_id: 'gone' }, payload: { expected_revision: 1 } }));
    await until(() => expect($('#historyModal').hidden).toBe(true));
  });

  it('offers nothing that changes an imported record', async () => {
    open('legacy_1');
    await until(() => expect(text('#historyMeta')).toContain('旧版历史，只读'));
    expect([$('#historyDeleteBtn').hidden, $('#historyResumeBtn').hidden]).toEqual([true, true]);
  });
});
