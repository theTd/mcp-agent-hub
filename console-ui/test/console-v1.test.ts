/** The shipped page (`static/js/hub-console.js` and all it loads) against the in-memory v1 Hub. */
import { beforeAll, describe, expect, it, vi } from 'vitest';
import html from '../../static/index.html?raw';
// @ts-expect-error A plain ES module shared with the render check.
import { createV1Hub, demoRequest } from './v1-hub.mjs';

// The page loads the built bundle; the test runs the source it is built from.
vi.mock('../../static/dist/wave0.mjs', () => import('../src/wave0'));

const legacy = {
  session_id: 'legacy_1', agent_type: 'claude', engine: 'claude', status: 'done', archived: true, read_only: true, task: '旧任务',
};
const hub = createV1Hub({
  token: 'page-token',
  sessions: [
    { session_id: 'ask', task: '检查仓库', requests: [demoRequest('ask', 'q1', { command: 'git status' })] },
    { session_id: 'cut', task: '清理目录', requests: [demoRequest('cut', 'q2', { command: 'Remove-Item …', incomplete_command: true })] },
    { session_id: 'pick', task: '选择方案', requests: [demoRequest('pick', 'q3', { command: '选哪个？', options: ['Alpha', 'answer', 'deny'] })] },
    legacy,
  ],
  archives: { legacy_1: { ...legacy, v: 1, revision: 1, final_response: '旧回复', events: [], terminal_text: '旧终端' } },
});

const $ = <T extends HTMLElement>(selector: string) => {
  const node = document.querySelector<T>(selector);
  if (!node) throw new Error(`Missing element ${selector}`);
  return node;
};
const text = (selector: string) => document.querySelector(selector)?.textContent ?? '';
const until = (check: () => void) => vi.waitFor(check, { timeout: 3000, interval: 20 });
const commands = () => hub.calls.filter((call: any) => call.path === '/api/commands').map((call: any) => call.body);
const open = (id: string) => (window as any).openHubSession(id);
const type = (selector: string, value: string) => {
  const input = $<HTMLInputElement>(selector);
  input.value = value;
  input.dispatchEvent(new Event('input', { bubbles: true }));
};

const narrow = Object.assign(new EventTarget(), { matches: false });
beforeAll(async () => {
  vi.stubGlobal('matchMedia', (query: string) => query === '(max-width: 560px)' ? narrow : new EventTarget());
  vi.stubGlobal('fetch', vi.fn(hub.fetch));
  document.body.replaceChildren(...new DOMParser().parseFromString(html, 'text/html').body.childNodes);
  // @ts-expect-error Production adapters are browser ES modules.
  await import('../../static/js/hub-console.js');
});

// One page, in the order a person would use it.
describe('the console on the v1 interface', () => {
  it('collapses the overlay without changing either wide-screen preference', () => {
    const resize = (matches: boolean) => {
      narrow.matches = matches;
      narrow.dispatchEvent(new Event('change'));
    };
    const toggle = $('.tb-fleet-toggle');
    const rail = $('#fleetRailMount');
    for (const collapsed of [false, true]) {
      expect(rail.hidden).toBe(collapsed);
      resize(true);
      expect(rail.hidden).toBe(true);
      toggle.click();
      expect(rail.hidden).toBe(false);
      resize(false);
      expect(rail.hidden).toBe(collapsed);
      toggle.click();
    }
  });

  it('asks for a credential, then loads everything without a leftover error', async () => {
    await until(() => expect(text('#connBanner')).toContain('需要访问凭据'));
    expect(hub.calls).toEqual([]);
    expect(document.body.textContent).not.toContain('无法读取 Profile');
    $<HTMLInputElement>('.conn-token input').value = 'page-token';
    $<HTMLFormElement>('.conn-token').requestSubmit();
    await until(() => expect($('#connBanner').hidden).toBe(true));
    await until(() => expect(hub.calls.some((call: any) => call.path === '/api/profiles')).toBe(true));
    expect(text('#fleetRailMount')).toContain('检查仓库');
    expect([...document.querySelectorAll('.fl-dur')].map((node) => node.textContent)).not.toContain('0s');
  });

  it('denies only with a reason, through a command', async () => {
    open('ask');
    await until(() => $('.ad-deny'));
    $('.ad-deny').click();
    await until(() => expect($<HTMLButtonElement>('.ad-deny-submit').disabled).toBe(true));
    type('#adDenyReason', '只允许读取文件');
    await until(() => expect($<HTMLButtonElement>('.ad-deny-submit').disabled).toBe(false));
    $<HTMLButtonElement>('.ad-deny-submit').click();
    await until(() => expect(commands().at(-1)).toMatchObject({
      v: 1, action: 'respond_to_subagent', target: { session_id: 'ask', request_id: 'q1' },
      payload: { decision: 'deny', deny_reason: '只允许读取文件' },
    }));
  });

  it('says why a clipped command cannot be approved', async () => {
    open('cut');
    await until(() => expect(text('.ad-notice')).toContain('命令没有完整显示'));
    expect(document.querySelector('.ad-approve')).toBeNull();
  });

  it('shows and changes what may answer for a person', async () => {
    const rule = { rule_id: 'R', effect: 'approve', tool: [], argv: [['git', 'status']], path_glob: '', remaining: 2, expires_at_ms: null };
    Object.assign(hub.approvals('cut'), { rules: [rule], audit: [{ decision_id: 'd', state: 'confirmed', source: 'rule',
      reason: 'rule_matched', decision: 'approve', subject: { kind: 'exec', summary: 'git status' }, at_ms: Date.now() }] });
    $('.ws-more-btn').click();
    await until(() => $('.ws-menu-item'));
    [...document.querySelectorAll<HTMLButtonElement>('.ws-menu-item')].find((item) => item.textContent?.includes('检查器'))!.click();
    await until(() => $('#insp-tab-approvals'));
    $('#insp-tab-approvals').click();
    await until(() => expect(text('.insp-body')).toContain('剩余 2 次'));
    expect(text('.insp-timeline')).toContain('符合会话规则');
    const button = (label: string) => [...document.querySelectorAll<HTMLButtonElement>('.insp-body button')]
      .find((item) => item.textContent === label)!;
    await until(() => {
      type('.insp-prefixes textarea', 'W:/tools/git.exe status');
      expect(button('保存前缀').disabled).toBe(false);
    });
    button('保存前缀').click();
    await until(() => expect(hub.approvals('cut').approve_once_prefixes).toEqual(['W:/tools/git.exe status']));
    await until(() => expect(button('移除').disabled).toBe(false));
    button('移除').click();
    await until(() => expect(text('.insp-body')).toContain('没有会话规则'));
    expect(hub.approvals('cut').rules).toEqual([]);
  });

  it('denies a question with a reason and answers it with free text', async () => {
    open('pick');
    await until(() => expect(text('.ad-title')).toBe('需要回答'));
    const button = (label: string) => [...document.querySelectorAll<HTMLButtonElement>('.ad-actions button')]
      .find((item) => !item.hidden && item.textContent === label)!;
    expect([button('Alpha').disabled, Boolean(button('批准一次'))]).toEqual([false, false]);
    button('拒绝').click();
    await until(() => $('#adDenyReason'));
    button('自定义回复').click();
    await until(() => expect(document.querySelector('#adDenyReason')).toBeNull());
    type('.ad-feedback textarea', '用 Beta');
    await until(() => expect($<HTMLTextAreaElement>('.ad-feedback textarea').value).toBe('用 Beta'));
    button('发送回复').click();
    await until(() => expect(commands().at(-1)).toMatchObject({
      target: { session_id: 'pick', request_id: 'q3' }, payload: { decision: 'answer', text: '用 Beta' } }));
  });

  it('shows imported history read-only', async () => {
    open('legacy_1');
    await until(() => expect(text('#historyMeta')).toContain('旧版历史，只读'));
    // The link opens the record itself, and nothing on it offers to go on with the session.
    expect($('#historyModal').hidden).toBe(false);
    expect($('#historyResumeBtn').hidden).toBe(true);
    expect($('#historyDeleteBtn').hidden).toBe(true);
    expect(document.querySelector('#historyComposerMount textarea')).toBeNull();
    $('[data-history-view="terminal"]').click();
    await until(() => expect(text('#historyTermHost')).toContain('旧终端'));
    const before = commands().length;
    document.body.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', ctrlKey: true, bubbles: true }));
    expect(commands()).toHaveLength(before);
  });

  it('lets any Profile launch without a task, and asks before queueing behind a full engine', async () => {
    const before = commands().length;
    document.body.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
    await until(() => expect($('#historyModal').hidden).toBe(true));
    document.body.dispatchEvent(new KeyboardEvent('keydown', { key: 'n', ctrlKey: true, bubbles: true }));
    await until(() => $('[data-ql-field="task"] textarea'));
    expect(text('[data-ql-field="task"] .field-label')).toContain('可选');
    const launch = [...document.querySelectorAll<HTMLButtonElement>('[role=dialog] .btn-primary')]
      .find((button) => button.textContent?.includes('启动'))!;
    await until(() => expect(launch.disabled).toBe(false));

    // An empty task needs no filling in: omp is full here, so the person is asked before the launch goes out.
    launch.click();
    const join = () => [...document.querySelectorAll<HTMLButtonElement>('.ql-capacity button')]
      .find((button) => button.textContent?.trim() === '加入队列');
    await until(() => expect(join()).toBeTruthy());
    expect(text('[data-ql-field="task"] .field-error')).toBe('');
    expect(commands()).toHaveLength(before);
    join()!.click();
    await until(() => expect(document.querySelector('.ql-modal')).toBeNull());
    expect(commands()).toHaveLength(before + 1);
    expect(commands().at(-1)).toMatchObject({
      v: 1, action: 'spawn_subagent', payload: { agent_type: 'omp', leaf_worker: false, task: '' },
    });

    // A working directory outside the Profile is refused with its own words.
    document.body.dispatchEvent(new KeyboardEvent('keydown', { key: 'n', ctrlKey: true, bubbles: true }));
    await until(() => $('[data-ql-field="task"] textarea'));
    const again = [...document.querySelectorAll<HTMLButtonElement>('[role=dialog] .btn-primary')]
      .find((button) => button.textContent?.includes('启动'))!;
    await until(() => expect(again.disabled).toBe(false));
    type('[data-ql-field="task"] textarea', '检查');
    type('#ql-cwd-input', 'X:/outside');
    await until(() => expect(text('[data-ql-field="task"] .field-error')).toBe(''));
    again.click(); // omp is still full here, so the person is asked before the launch goes out.
    await until(() => expect(join()).toBeTruthy());
    join()!.click();
    await until(() => expect(text('.ql-error-line')).toContain('不在这个 Profile 允许的范围内'));

    // A refusal for another reason is not reported as a full engine.
    hub.concurrency.engines.omp = 9;
    hub.profiles[0].enabled = false;
    again.click();
    await until(() => expect(text('.ql-error-line')).toContain('这个 Profile 已停用'));
    hub.profiles[0].enabled = true;
    hub.concurrency.engines.omp = 2;
  });

  it('calls nothing outside the v1 interface, and asks for the desktop once', () => {
    const known = /^\/api\/(sessions|profiles|settings|commands|wait|archive|dispatch-pauses|routing-critic)(\/|$)/;
    expect(hub.calls.map((call: any) => call.path).filter((path: string) => !known.test(path))).toEqual(['/api/hub/desktop-update/status']);
    expect($('#updateIsland').textContent).toBe('');
  });
});
