import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { render } from 'preact';
import { ApprovalDeck } from '../src/ApprovalDeck';
import { createApprovalState, deriveApprovalDeck } from '../src/approval-deck';
import type { ApprovalApi, ApprovalState, ConsolePrincipleRow } from '../src/approval-deck';
import { normalizeSession } from '../src/hub-types';
import type { HubSession } from '../src/hub-types';
import { element, harness, json, pending, press, row, settle } from './wave1-fixture';
import type { RecordedRequest } from './wave1-fixture';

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

const escalated = (fields = {}) => row('a', { status: 'waiting_parent', pending_interaction: pending('ra', {
  escalated_by_reviewer: true, escalation_reason: '需要确认范围', gate_stage: 'file', gate_detail: 'outside',
  principle_required: true, subject_family: 'file_delete|outside_workspace',
  review: { summary: '删除任务产生的目录', suggestion: 'deny' },
  ...fields,
}) });
const approval = (fields = {}) => row('b', { status: 'waiting_parent', pending_interaction: pending('rb', fields) });
const question = () => row('q', { status: 'waiting_parent', pending_interaction: pending('rq', {
  kind: 'question', options: ['继续', '', '暂停'], option_actions: null,
}) });

function body(call: RecordedRequest) {
  return JSON.parse(String(call.init.body));
}
function replies() {
  return app!.calls.filter(({ url }) => url.pathname.endsWith('/respond'));
}
function deckButton(selector: string) {
  return element<HTMLButtonElement>('.approval-deck ' + selector);
}
function key(letter: string) {
  deckButton('.ad-collapse').focus();
  return press(letter);
}
function type(selector: string, value: string) {
  const input = element<HTMLInputElement>(selector);
  input.value = value;
  input.dispatchEvent(new Event('input', { bubbles: true }));
  return input;
}
function openDrawer() {
  const details = element<HTMLDetailsElement>('.ad-principles');
  details.open = true;
  details.dispatchEvent(new Event('toggle'));
}

describe('Approval Deck', () => {
  it('renders escalation, approval and question variations and steps the parent queue', async () => {
    app = harness([escalated(), approval(), question()]);
    await settle();
    app.openTab('a');
    expect(element('.ad-title').textContent).toBe('审批升级');
    expect(element('.ad-grid').textContent).toContain('为何升级');
    expect(element('.ad-grid').textContent).toContain('摘要');
    expect(element('.ad-chips').textContent).toContain('工作区外');
    expect(element('.ad-stepper').textContent).toContain('1 / 3');
    deckButton('.ad-stepper button:last-child').click();
    expect(element('.ad-title').textContent).toBe('需要审批');
    expect(element('.ad-grid').textContent).not.toContain('为何升级');
    expect(element('.ad-stepper').textContent).toContain('2 / 3');
    press(']');
    expect(element('.ad-title').textContent).toBe('需要回答');
    expect(document.querySelector('.ad-principle')).toBeNull();
    press('[');
    expect(element('.ad-title').textContent).toBe('需要审批');
  });

  it('keeps human approve enabled, deduplicates requests and advances after the 900 ms settled hold', async () => {
    let deliver: (response: Response) => void = () => undefined;
    app = harness([escalated(), approval()], ({ url }) => url.pathname.endsWith('/respond')
      ? new Promise((resolve) => { deliver = resolve; }) : undefined);
    await settle();
    app.openTab('a');
    const button = deckButton('.ad-approve');
    expect(button.hasAttribute('disabled')).toBe(false);
    key('a');
    button.click();
    await settle();
    expect(element('.approval-deck').getAttribute('aria-busy')).toBe('true');
    expect(button.hasAttribute('disabled')).toBe(false);
    expect(button.dataset.morphState).toBe('pending');
    expect(replies()).toHaveLength(1);
    expect(body(replies()[0])).toEqual({ request_id: 'ra', decision: 'approve' });
    expect(new Headers(replies()[0].init.headers).has('X-Hub-Agent-Entry')).toBe(false);
    app.setRows([row('a'), approval()]);
    deliver(json({ accepted: true, response: { principle_recorded: false } }));
    await vi.advanceTimersByTimeAsync(0);
    expect(element('.ad-settled').textContent).toContain('已批准一次');
    expect(element('.ad-settled').textContent).not.toContain('已记录');
    await vi.advanceTimersByTimeAsync(899);
    expect(element('.ad-settled')).toBeTruthy();
    await vi.advanceTimersByTimeAsync(1);
    expect(document.querySelector('.ad-settled')).toBeNull();
    expect(element('.ws-tab[aria-selected="true"]').dataset.id).toBe('b');
  });

  it('handles S and P, sends approve once with the chosen scope, and only confirms a recorded principle on receipt', async () => {
    app = harness([row('a', {
      status: 'waiting_parent', approval_principle_group: 'group', pending_interaction: pending('ra'),
    })], ({ url }) => url.pathname.endsWith('/respond')
      ? json({ accepted: true, response: { principle_recorded: true } }) : undefined);
    await settle();
    app.openTab('a');
    key('p');
    await settle();
    expect(document.activeElement).toBe(element('.ad-principle-input'));
    key('s');
    await settle();
    expect(document.activeElement).toBe(element('.ad-principle-input'));
    expect(replies()).toHaveLength(0);
    type('.ad-principle-input', 'Allow this one bounded action');
    deckButton('[role="radio"]:nth-child(2)').click();
    key('s');
    await settle();
    expect(body(replies()[0])).toEqual({
      request_id: 'ra', decision: 'approve', approval_principle: 'Allow this one bounded action',
      principle_group_scope: true, principle_one_off: false,
    });
    expect(element('.ad-settled').textContent).toContain('已批准并记原则');
    expect(element('.ad-recorded').textContent).toContain('已记录');
  });

  it('allows immediate one-click deny on R, opens optional reason panel on C, preserves drafts on error, and keeps session-wide approval explicit', async () => {
    app = harness([escalated()], ({ url }) => url.pathname.endsWith('/respond')
      ? json({ error: 'request_changed', detail: '', message: '请求已变化' }, 400) : undefined);
    await settle();
    app.openTab('a');
    // Shows 拒绝 and 拒绝并填原因; no redundant "拒绝并反馈" button.
    expect(deckButton('.ad-deny').textContent).toBe('拒绝');
    expect(deckButton('.ad-deny-with-reason').textContent).toBe('拒绝并填原因');
    expect(Array.from(document.querySelectorAll('.ad-actions button:not([hidden])'))
      .some((btn) => btn.textContent?.includes('拒绝并反馈'))).toBe(false);

    type('.ad-principle-input', 'draft principle');
    // R submits a bare deny immediately (including any filled approval_principle), no panel required.
    key('r');
    await settle();
    expect(document.querySelector('.ad-deny-panel')).toBeNull();
    expect(replies()).toHaveLength(1);
    expect(body(replies()[0])).toEqual({
      request_id: 'ra',
      decision: 'deny',
      approval_principle: 'draft principle',
      principle_one_off: false,
      principle_group_scope: false,
    });
    // hub-api.js surfaces `message` cleanly even when `detail` is "".
    expect(element('.ad-error').textContent).toContain('请求已变化');
    expect(element<HTMLInputElement>('.ad-principle-input').value).toBe('draft principle');

    // C opens and focuses the optional reason panel and clears the previous error.
    key('c');
    await settle();
    expect(document.querySelector('.ad-error')).toBeNull();
    expect(element('.ad-deny-head label').textContent).toBe('拒绝原因（选填）');
    const textarea = element<HTMLTextAreaElement>('#adDenyReason');
    expect(document.activeElement).toBe(textarea);
    expect(textarea.hasAttribute('required')).toBe(false);
    expect(textarea.getAttribute('aria-required')).toBeNull();
    // Leaving blank shows "直接拒绝" and submits a bare deny without client-side blocking.
    expect(deckButton('.ad-deny-submit').textContent).toBe('直接拒绝');
    element<HTMLFormElement>('.ad-deny-panel').requestSubmit();
    await settle();
    expect(replies()).toHaveLength(2);
    expect(body(replies()[1])).toEqual({
      request_id: 'ra',
      decision: 'deny',
      approval_principle: 'draft principle',
      principle_one_off: false,
      principle_group_scope: false,
    });

    // Cancel closes the panel and clears the error; clicking 拒绝并填原因 re-opens it.
    deckButton('.ad-deny-cancel').click();
    await settle();
    expect(document.querySelector('.ad-deny-panel')).toBeNull();
    expect(document.querySelector('.ad-error')).toBeNull();
    deckButton('.ad-deny-with-reason').click();
    await settle();
    expect(document.activeElement).toBe(element('#adDenyReason'));

    // Typing a reason switches the submit button to "确认拒绝并发送" and includes deny_reason.
    type('#adDenyReason', 'use a narrower operation');
    await settle();
    expect(deckButton('.ad-deny-submit').textContent).toBe('确认拒绝并发送');
    element<HTMLFormElement>('.ad-deny-panel').requestSubmit();
    await settle();
    expect(replies()).toHaveLength(3);
    expect(body(replies()[2])).toEqual({
      request_id: 'ra',
      decision: 'deny',
      deny_reason: 'use a narrower operation',
      approval_principle: 'draft principle',
      principle_one_off: false,
      principle_group_scope: false,
    });
    expect(element<HTMLTextAreaElement>('#adDenyReason').value).toBe('use a narrower operation');

    // Clicking 拒绝 while a reason is already typed includes deny_reason so text is never dropped.
    deckButton('.ad-deny').click();
    await settle();
    expect(replies()).toHaveLength(4);
    expect(body(replies()[3])).toMatchObject({
      request_id: 'ra', decision: 'deny', deny_reason: 'use a narrower operation',
    });

    deckButton('[data-ad-choice="3"]').click();
    await settle();
    expect(body(replies()[4]).option_index).toBe(3);
    expect(body(replies()[4]).decision).toBeUndefined();
    expect(app.calls.filter(({ url }) => url.pathname === '/api/sessions').length).toBeGreaterThan(1);
  });

  it('shows settled deny receipt labels for bare deny, deny with reason (Ctrl+Enter), and unconfirmed deny', async () => {
    app = harness([
      row('a', { status: 'waiting_parent', pending_interaction: pending('ra') }),
      approval(),
      row('c', { status: 'waiting_parent', pending_interaction: pending('rc') }),
    ], ({ url }) => {
      if (!url.pathname.endsWith('/respond')) return undefined;
      if (url.pathname.includes('/a/')) {
        return json({ accepted: true, response: { approval_action: 'deny', response_state: 'sent' } });
      }
      if (url.pathname.includes('/b/')) {
        return json({ accepted: true, response: { approval_action: 'deny_feedback', response_state: 'sent', deny_reason_delivery: 'scheduled' } });
      }
      return json({ accepted: true, response: { approval_action: 'deny', response_state: 'unconfirmed', deny_reason_delivery: 'pending_confirmation' } });
    });
    await settle();

    // 1. One-click bare 拒绝 settles as "✗ 已拒绝" (without "并发送原因").
    app.openTab('a');
    deckButton('.ad-deny').click();
    await settle();
    expect(body(replies()[0])).toEqual({ request_id: 'ra', decision: 'deny' });
    expect(element('.ad-settled').textContent).toContain('✗ 已拒绝');
    expect(element('.ad-settled').textContent).not.toContain('并发送原因');
    await vi.advanceTimersByTimeAsync(900);

    // 2. 拒绝并填原因 + Ctrl+Enter sends deny_reason and settles as "✗ 已拒绝并发送原因".
    app.openTab('b');
    deckButton('.ad-deny-with-reason').click();
    await settle();
    const area = type('#adDenyReason', '先不要执行，改用只读命令');
    press('Enter', { ctrlKey: true }, area);
    await settle();
    expect(body(replies()[1])).toEqual({
      request_id: 'rb', decision: 'deny', deny_reason: '先不要执行，改用只读命令',
    });
    expect(element('.ad-settled').textContent).toContain('✗ 已拒绝并发送原因');
    await vi.advanceTimersByTimeAsync(900);

    // 3. Unconfirmed deny settles as "✗ 已拒绝 · 等待终端确认".
    app.openTab('c');
    deckButton('.ad-deny-with-reason').click();
    await settle();
    type('#adDenyReason', '等卡片关闭后改用局部检查');
    deckButton('.ad-deny-submit').click();
    await settle();
    expect(element('.ad-settled').textContent).toContain('✗ 已拒绝 · 等待终端确认');
  });

  it('answers questions through an offered original index or custom reply', async () => {
    app = harness([question()], ({ url }) => url.pathname.endsWith('/respond')
      ? json({ detail: 'try again' }, 404) : undefined);
    await settle();
    app.openTab('q');
    expect(Array.from(document.querySelectorAll('.ad-actions button:not([hidden])'))
      .some((btn) => btn.textContent?.trim() === '自定义回复')).toBe(true);
    expect(document.querySelector('.ad-deny-with-reason')).toBeNull();
    key('3');
    await settle();
    expect(body(replies()[0])).toEqual({ request_id: 'rq', option_index: 3 });
    key('c');
    await settle();
    type('.ad-feedback textarea', 'Pause until tomorrow');
    element<HTMLFormElement>('.ad-feedback').requestSubmit();
    await settle();
    expect(body(replies()[1])).toEqual({ request_id: 'rq', custom_input: 'Pause until tomorrow' });
  });

  it('renders native confirmation read-only and allows human takeover from the reviewer', async () => {
    app = harness([approval({ waiting_on: 'confirmation' })]);
    await settle();
    app.openTab('b');
    expect(element('.ad-wait').textContent).toBe('等待终端确认');
    expect(document.querySelector('.ad-actions')).toBeNull();
    app.setRows([approval({ waiting_on: 'reviewer', can_respond: true })]);
    await app.store.refreshSessions();
    expect(element('.ad-wait').textContent).toContain('可接管');
    expect(document.querySelector('.ad-stepper')).toBeNull();
    expect(deckButton('.ad-approve').hasAttribute('disabled')).toBe(false);
    deckButton('.ad-approve').click();
    await settle();
    expect(body(replies()[0])).toEqual({ request_id: 'rb', decision: 'approve' });
  });

  it('lazy loads principles and revokes in two steps, invalidating other group members’ cached lists', async () => {
    let removed = false;
    app = harness([
      row('a', { status: 'waiting_parent', approval_principle_group: 'group', pending_interaction: pending('ra') }),
      row('b', { status: 'waiting_parent', approval_principle_group: 'group', pending_interaction: pending('rb') }),
    ], ({ method, url }) => {
      if (!url.pathname.includes('/approval-principles')) return undefined;
      if (method === 'DELETE') { removed = true; return json({ ok: true }); }
      return json({ principles: removed ? [] : [{
        principle_id: 'p1', decision: 'permit', text: 'group rule', group_shared: true,
      }] });
    });
    await settle();
    const principleCalls = () => app!.calls.filter(({ url }) => url.pathname.includes('/approval-principles'));
    app.openTab('b');
    expect(principleCalls()).toHaveLength(0);
    openDrawer();
    await settle();
    expect(principleCalls()).toHaveLength(1);
    app.openTab('a');
    openDrawer();
    await settle();
    expect(element('.ad-principle-entry').textContent).toContain('本组');
    deckButton('.ad-principle-entry button').click();
    await settle();
    expect(deckButton('.ad-principle-entry button').textContent).toBe('确认撤销');
    expect(principleCalls().map(({ method }) => method)).toEqual(['GET', 'GET']);
    deckButton('.ad-principle-entry button').click();
    await settle();
    expect(principleCalls().map(({ method }) => method)).toEqual(['GET', 'GET', 'DELETE', 'GET']);
    expect(element('.ad-principles').textContent).toContain('暂无原则');
    app.openTab('b');
    openDrawer();
    await settle();
    expect(principleCalls().at(-1)?.url.pathname).toBe('/api/sessions/b/approval-principles');
    expect(element('.ad-principles').textContent).toContain('暂无原则');
  });
});

describe('ApprovalDeck click guards', () => {
  let host: HTMLDivElement;

  beforeEach(() => {
    host = document.createElement('div');
    document.body.appendChild(host);
  });

  afterEach(() => {
    render(null, host);
    host.remove();
  });

  async function flush(): Promise<void> {
    for (let index = 0; index < 8; index += 1) await Promise.resolve();
  }

  function subject(fields: Record<string, unknown> = {}, options: Record<string, unknown> = {}): HubSession {
    return normalizeSession({
      session_id: 'session',
      status: 'waiting_parent',
      process_alive: true,
      pending_interaction: {
        request_id: 'req',
        kind: 'approval_request',
        waiting_on: 'parent',
        options: ['Yes, proceed', '', 'For this session', 'Reject'],
        option_actions: ['approve_once', 'other', 'approve_session', 'deny'],
        subject_family: 'exec|git',
        ...fields,
      },
      ...options,
    })!;
  }

  function apiStub(principles: ConsolePrincipleRow[] = []) {
    return {
      respondInteraction: vi.fn(async () => ({ accepted: true })),
      listApprovalPrinciples: vi.fn(async () => ({ principles })),
      revokeApprovalPrinciple: vi.fn(async () => ({})),
    } satisfies ApprovalApi;
  }

  function deck(session: HubSession, api: ApprovalApi, state: ApprovalState, owns: () => boolean) {
    const model = deriveApprovalDeck(session);
    if (!model) throw new Error('no deck model');
    return (
      <ApprovalDeck model={model} session={session} api={api} state={state}
        refresh={() => undefined} accept={() => undefined} step={() => undefined} ownsRequest={owns} />
    );
  }

  it('explains a click that outlived its request instead of swallowing it', async () => {
    const state = createApprovalState();
    const api = apiStub();
    const session = subject();
    let owned = true;
    render(deck(session, api, state, () => owned), host);
    await flush();

    owned = false;
    host.querySelector<HTMLElement>('.ad-approve')!.click();
    await flush();
    expect(api.respondInteraction).not.toHaveBeenCalled();
    expect(host.querySelector('.ad-error')?.textContent).toBe('请求已切换，请在新卡片上处理');

    owned = true;
    host.querySelector<HTMLElement>('.ad-approve')!.click();
    await flush();
    expect(api.respondInteraction).toHaveBeenCalledTimes(1);
  });

  it('drops a group scope the moment the session has no group left', async () => {
    const state = createApprovalState();
    const api = apiStub();
    const grouped = subject({}, { approval_principle_group: 'g-1' });
    render(deck(grouped, api, state, () => true), host);
    await flush();

    const radios = () => Array.from(host.querySelectorAll<HTMLElement>('.ad-principle-row [role="radio"]'));
    expect(radios()).toHaveLength(3);
    radios()[1]!.click();
    await flush();
    expect(radios()[1]?.getAttribute('aria-checked')).toBe('true');

    const plain = subject();
    render(deck(plain, api, state, () => true), host);
    await flush();
    expect(radios()[0]?.getAttribute('aria-checked')).toBe('true');
    expect(radios()[1]?.getAttribute('aria-checked')).toBe('false');
    expect(radios()[1]?.hasAttribute('disabled')).toBe(true);

    const input = host.querySelector<HTMLInputElement>('.ad-principle-input')!;
    input.value = '只允许读取仓库内文件';
    input.dispatchEvent(new Event('input', { bubbles: true }));
    await flush();
    host.querySelector<HTMLElement>('.ad-approve')!.click();
    await flush();
    expect(api.respondInteraction).toHaveBeenCalledWith('session', expect.objectContaining({
      approval_principle: '只允许读取仓库内文件',
      principle_group_scope: false,
      principle_one_off: false,
    }));
  });

  it('keeps 本组 selectable on a plain-answers Hub when the session has a principle group', async () => {
    const state = createApprovalState();
    const api = apiStub();
    const grouped = subject({ plain_answers: true }, { approval_principle_group: 'g-1' });
    expect(grouped.pending_interaction?.plain_answers).toBe(true);
    render(deck(grouped, api, state, () => true), host);
    await flush();
    const radios = Array.from(host.querySelectorAll<HTMLElement>('.ad-principle-row [role="radio"]'));
    expect(radios[1]?.hasAttribute('disabled')).toBe(false);
    expect(radios[1]?.getAttribute('title')).toBeNull();
    radios[1]!.click();
    await flush();
    expect(radios[1]?.getAttribute('aria-checked')).toBe('true');
  });

  it('scrolls the opened principles list into view once it has something to show', async () => {
    const original = Element.prototype.scrollIntoView;
    const scrollIntoView = vi.fn();
    Element.prototype.scrollIntoView = scrollIntoView;
    try {
      const state = createApprovalState();
      const api = apiStub([{
        principle_id: 'p-1',
        decision: 'permit',
        subject_kind: 'file_read',
        subject_family: 'file_read|repo',
        text: '只允许读取',
        scope: 'group',
        created_at: 1,
      }]);
      render(deck(subject(), api, state, () => true), host);
      await flush();

      const details = host.querySelector<HTMLDetailsElement>('.ad-principles')!;
      details.open = true;
      details.dispatchEvent(new Event('toggle'));
      await flush();
      await vi.advanceTimersByTimeAsync(50);
      expect(api.listApprovalPrinciples).toHaveBeenCalledTimes(1);
      expect(scrollIntoView).toHaveBeenCalledWith({ block: 'nearest' });
    } finally {
      Element.prototype.scrollIntoView = original;
    }
  });
});
