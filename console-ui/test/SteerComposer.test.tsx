/**
 * The pane's one message box: the four modes and their precedence, the delivery strip fed by real
 * receipts, the draft that outlives the component, and the Codex 清空终端草稿 repair flow.
 */
import { render } from 'preact';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import {
  SteerComposer,
  defaultClearDraft,
  lastSteerSubmission,
  resetSteerComposerState,
  resolveSteerMode,
  steerDraftFor,
  type SteerComposerProps,
  type SteerSendPayload,
  type SteerSendResult,
} from '../src/SteerComposer';
import type { HubSession, SteerDelivery } from '../src/hub-types';

/**
 * Preact flushes effects on a `requestAnimationFrame`, which the fake clock answers at ~16ms, so
 * every step advances two frames and then drains microtasks.
 */
async function flush(rounds = 2): Promise<void> {
  for (let index = 0; index < rounds; index += 1) {
    await vi.advanceTimersByTimeAsync(20);
    for (let micro = 0; micro < 4; micro += 1) await Promise.resolve();
  }
}

function row(patch: Partial<HubSession> = {}): HubSession {
  return {
    session_id: 's-a',
    title: 'Ship the composer',
    task: null,
    engine: 'claude',
    agent_type: null,
    profile_id: null,
    model: null,
    effective_model: null,
    effective_model_label: null,
    effective_thinking_level: null,
    cwd: 'E:\\repo',
    status: 'running',
    end_reason: null,
    process_alive: true,
    turn_open: false,
    current_activity: null,
    step_count: 0,
    created_at: 1_700_000_000,
    updated_at: 1_700_000_030,
    last_output_at: 1_700_000_030,
    ended_at: null,
    pending_interaction: null,
    ...patch,
  };
}

function delivery(patch: Partial<SteerDelivery> & { submit_id: string }): SteerDelivery {
  return {
    state: 'pending',
    at: null,
    reason: null,
    retryable: false,
    recovery_required: false,
    ...patch,
  };
}

let host: HTMLDivElement;

beforeEach(() => {
  resetSteerComposerState();
  vi.useFakeTimers();
  document.body.textContent = '';
  host = document.createElement('div');
  document.body.appendChild(host);
});

afterEach(() => {
  render(null, host);
  vi.useRealTimers();
});

async function mount(props: Partial<SteerComposerProps> = {}): Promise<void> {
  render(
    <SteerComposer session={row()} sessionId="s-a" {...props} />,
    host,
  );
  await flush();
}

function textarea(): HTMLTextAreaElement | null {
  return host.querySelector<HTMLTextAreaElement>('textarea.tx-compose-input');
}

function sendButton(): HTMLButtonElement | null {
  return host.querySelector<HTMLButtonElement>('button.sc-send');
}

function type(el: HTMLTextAreaElement, text: string): void {
  el.value = text;
  el.dispatchEvent(new Event('input', { bubbles: true }));
}

function press(el: Element, key: string, init: KeyboardEventInit = {}): void {
  el.dispatchEvent(new KeyboardEvent('keydown', { key, bubbles: true, cancelable: true, ...init }));
}

function click(el: Element | null | undefined): void {
  (el as HTMLElement | null)?.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true }));
}

function strip(): HTMLElement | null {
  return host.querySelector<HTMLElement>('.sc-delivery');
}

describe('resolveSteerMode precedence', () => {
  it('disables a queued session even when it also reports a pending interaction', () => {
    const session = row({
      status: 'queued',
      queue: { position: 2 } as HubSession['queue'],
      process_alive: false,
      pending_interaction: { request_id: 'r', kind: 'question' } as HubSession['pending_interaction'],
    });
    expect(resolveSteerMode(session)).toBe('disabled');
  });

  it('disables a starting session that has no process yet, but not one that already runs', () => {
    expect(resolveSteerMode(row({ status: 'starting', process_alive: false }))).toBe('disabled');
    expect(resolveSteerMode(row({ status: 'starting', process_alive: true, turn_open: true })))
      .toBe('interject');
  });

  it('disables a recovering session', () => {
    expect(resolveSteerMode(row({ status: 'recovering', process_alive: true }))).toBe('disabled');
  });

  it('reads a live pending interaction as context, ahead of an open turn', () => {
    const session = row({
      process_alive: true,
      turn_open: true,
      pending_interaction: { request_id: 'r', kind: 'approval_request' } as HubSession['pending_interaction'],
    });
    expect(resolveSteerMode(session)).toBe('context');
  });

  it('separates interject from followup by whether the turn is open', () => {
    expect(resolveSteerMode(row({ process_alive: true, turn_open: true }))).toBe('interject');
    expect(resolveSteerMode(row({ process_alive: true, turn_open: false }))).toBe('followup');
  });

  it('resumes an ended session, and stays disabled with nothing to show', () => {
    expect(resolveSteerMode(row({ process_alive: false, status: 'ended' }))).toBe('resume');
    expect(resolveSteerMode(null, { ended: true })).toBe('resume');
    expect(resolveSteerMode(null)).toBe('disabled');
  });
});

describe('mode copy and controls', () => {
  it('offers 插话 as the primary action while a turn is open', async () => {
    const modes: string[] = [];
    await mount({ session: row({ turn_open: true }), onModeChange: (mode) => modes.push(mode) });
    expect(host.querySelector('.sc-pill')?.textContent).toBe('插话');
    expect(textarea()?.getAttribute('aria-label')).toBe('插话给正在进行的这一轮');
    expect(textarea()?.disabled).toBe(false);
    expect(sendButton()?.textContent).toBe('插话');
    expect(sendButton()?.disabled).toBe(false);
    expect(sendButton()?.classList.contains('btn-primary')).toBe(true);
    expect(modes).toEqual(['interject']);
  });

  it('offers 发送 for an idle live session and 继续 for a resume', async () => {
    await mount({ session: row({ turn_open: false }) });
    expect(host.querySelector('.sc-pill')?.textContent).toBe('追问');
    expect(sendButton()?.textContent).toBe('发送');

    render(null, host);
    await mount({ session: row({ process_alive: false, status: 'ended' }) });
    expect(host.querySelector('.sc-pill')?.textContent).toBe('继续');
    expect(sendButton()?.textContent).toBe('继续');
    expect(host.querySelector('.sc-hint')?.textContent).toContain('自动恢复');
  });

  it('locks the box while queued and says which place in line the session holds', async () => {
    await mount({
      session: row({ status: 'queued', process_alive: false, queue: { position: 3 } as HubSession['queue'] }),
    });
    expect(textarea()?.disabled).toBe(true);
    expect(sendButton()?.disabled).toBe(true);
    expect(host.querySelector('.sc-hint')?.textContent).toBe('排队中（第 3 位），启动后可发送');
    expect(host.querySelector('.sc')?.className).toContain('sc-mode-disabled');
  });

  it('keeps the resume blocked case disabled and shows the hub`s reason', async () => {
    await mount({
      session: row({
        process_alive: false,
        status: 'ended',
        resumable: false,
        resume_block_reason: '工作目录已删除',
      }),
    });
    expect(textarea()?.disabled).toBe(true);
    expect(host.querySelector('.sc-hint')?.textContent).toBe('工作目录已删除');
  });
});

describe('context mode collapse', () => {
  const asking = row({
    pending_interaction: { request_id: 'r', kind: 'question' } as HubSession['pending_interaction'],
  });

  it('collapses to a bar and expands on request', async () => {
    await mount({ session: asking });
    expect(host.querySelector('.sc-mode-context.sc-collapsed')).not.toBeNull();
    expect(host.querySelector('.sc-pending-expand')?.textContent).toBe('展开 Alt+S');
    expect(textarea()).toBeNull();

    click(host.querySelector('.sc-pending-expand'));
    await flush();
    expect(host.querySelector('.sc-pending-bar')).toBeNull();
    expect(textarea()?.placeholder).toBe('补充上下文，不作为回答发送');
    // 补充 is not a send: the button stays disabled until the request is handled.
    expect(sendButton()?.disabled).toBe(true);
  });

  it('collapses again on Escape while the box is empty, but not while it holds text', async () => {
    await mount({ session: asking });
    click(host.querySelector('.sc-pending-expand'));
    await flush();

    type(textarea() as HTMLTextAreaElement, 'wait for me');
    await flush();
    press(textarea() as HTMLTextAreaElement, 'Escape');
    await flush();
    // Text in the box means the reader means it: Escape leaves the box alone.
    expect(textarea()?.value).toBe('wait for me');
    expect(host.querySelector('.sc-pending-bar')).toBeNull();

    type(textarea() as HTMLTextAreaElement, '');
    await flush();
    press(textarea() as HTMLTextAreaElement, 'Escape');
    await flush();
    expect(host.querySelector('.sc-pending-bar')).not.toBeNull();
  });

  it('forgets the expansion when the mode changes away and back', async () => {
    await mount({ session: asking });
    click(host.querySelector('.sc-pending-expand'));
    await flush();
    expect(textarea()).not.toBeNull();

    render(null, host);
    await mount({ session: row({ turn_open: true }) });
    render(null, host);
    await mount({ session: asking });
    expect(host.querySelector('.sc-pending-bar')).not.toBeNull();
  });
});

describe('delivery strip', () => {
  it('names each receipt state from the hub, not from a timer', async () => {
    const cases: Array<[SteerDelivery, string]> = [
      [delivery({ submit_id: 'd1', state: 'pending' }), '发送中…'],
      [delivery({ submit_id: 'd2', state: 'landed' }), '已落框'],
      [delivery({ submit_id: 'd3', state: 'landed', reason: 'live_write_unchecked' }), '已落框 · 提交未确认'],
      [delivery({ submit_id: 'd4', state: 'landed', reason: 'argv_launch' }), '已交给引擎'],
      [delivery({ submit_id: 'd5', state: 'acknowledged' }), '已读'],
      [delivery({ submit_id: 'd6', state: 'unconfirmed' }), '送达未确认'],
      [delivery({ submit_id: 'd7', state: 'failed' }), '未送达'],
    ];
    for (const [receipt, label] of cases) {
      render(null, host);
      resetSteerComposerState();
      await mount({ deliveries: [receipt] });
      expect(strip()?.textContent).toContain(label);
      expect(strip()?.getAttribute('data-state')).toBe(receipt.state);
    }
  });

  it('holds 已读 for 2400ms and then fades it', async () => {
    vi.useFakeTimers();
    await mount({ deliveries: [delivery({ submit_id: 'd1', state: 'acknowledged' })] });
    expect(strip()?.getAttribute('data-fading')).toBe('false');
    await vi.advanceTimersByTimeAsync(2400);
    await flush();
    expect(strip()?.getAttribute('data-fading')).toBe('true');
  });

  it('offers 重试 only for a retryable failure, and the retry resends the same text', async () => {
    const onSend = vi.fn(async (_id: string, _payload: SteerSendPayload): Promise<SteerSendResult> => ({ ok: true }));
    await mount({
      deliveries: [delivery({ submit_id: 'd1', state: 'failed', retryable: false })],
      onSend,
    });
    expect(host.querySelector('.sc-retry')).toBeNull();

    render(null, host);
    resetSteerComposerState();
    // Retryable, but this receipt never carried its text: there is nothing safe to resend.
    await mount({
      deliveries: [delivery({ submit_id: 'd3', state: 'failed', retryable: true })],
      onSend,
    });
    expect(host.querySelector('.sc-retry')).toBeNull();

    render(null, host);
    resetSteerComposerState();
    await mount({
      deliveries: [delivery({ submit_id: 'd2', state: 'failed', retryable: true, text: 'still there?' })],
      onSend,
    });
    click(host.querySelector('.sc-retry'));
    await flush();
    expect(onSend).toHaveBeenCalledTimes(1);
    expect(onSend.mock.calls[0][1]).toEqual({ text: 'still there?', intent: 'steer' });
  });

  it('merges a later poll into the receipt already shown instead of replacing it', async () => {
    await mount({ deliveries: [delivery({ submit_id: 'd1', state: 'pending' })] });
    render(
      <SteerComposer
        session={row()}
        sessionId="s-a"
        deliveries={[delivery({ submit_id: 'd1', state: 'landed' })]}
      />,
      host,
    );
    await flush();
    expect(host.querySelectorAll('.sc-delivery')).toHaveLength(1);
    expect(strip()?.getAttribute('data-state')).toBe('landed');
  });

  it('never lets a late POST walk 已读 back down to 发送中', async () => {
    let release: (result: SteerSendResult) => void = () => {};
    const onSend = vi.fn((): Promise<SteerSendResult> => new Promise((resolve) => { release = resolve; }));
    await mount({ onSend });
    type(textarea() as HTMLTextAreaElement, 'check the log');
    await flush();
    press(textarea() as HTMLTextAreaElement, 'Enter');
    await flush();

    // The poller already brought the hub's proof for this very submit_id…
    render(
      <SteerComposer
        session={row()}
        sessionId="s-a"
        onSend={onSend}
        deliveries={[delivery({ submit_id: 'late-1', state: 'acknowledged' })]}
      />,
      host,
    );
    await flush();
    expect(strip()?.getAttribute('data-state')).toBe('acknowledged');
    expect(strip()?.textContent).toContain('已读');

    // …and the POST resolves last with the state it saw when it started.
    release({ ok: true, delivery: delivery({ submit_id: 'late-1', state: 'pending', text: 'check the log' }) });
    await flush();
    expect(strip()?.getAttribute('data-state')).toBe('acknowledged');
    expect(strip()?.textContent).toContain('已读');
  });
});

describe('clear transport', () => {
  it('reads a clear response`s ok flag and nested delivery reason, never mistaking 未确认 for 已清空', async () => {
    const respond = (body: unknown) => vi.fn(async () => new Response(JSON.stringify(body), {
      status: 200, headers: { 'Content-Type': 'application/json' },
    }));
    vi.stubGlobal('fetch', respond({ ok: false, delivery: { reason: 'clear_unconfirmed' } }));
    await expect(defaultClearDraft('s-a')).resolves.toMatchObject({ ok: false, code: 'clear_unconfirmed' });

    vi.stubGlobal('fetch', respond({ ok: true, delivery: { reason: 'input_already_empty' } }));
    await expect(defaultClearDraft('s-a')).resolves.toMatchObject({ ok: true, code: 'input_already_empty' });

    vi.stubGlobal('fetch', respond({ ok: false, delivery: { reason: 'input_already_empty', note: '没有输入' } }));
    await expect(defaultClearDraft('s-a')).resolves.toMatchObject({
      ok: false, code: 'input_already_empty', error: '没有输入',
    });
    vi.unstubAllGlobals();
  });
});

describe('sending and drafts', () => {
  it('sends on Enter, keeps Shift+Enter and Ctrl+Enter for the textarea', async () => {
    const onSend = vi.fn(async (_id: string, _payload: SteerSendPayload): Promise<SteerSendResult> => ({ ok: true }));
    await mount({ session: row({ turn_open: true }), onSend });
    type(textarea() as HTMLTextAreaElement, 'look at line 40');
    await flush();

    press(textarea() as HTMLTextAreaElement, 'Enter', { shiftKey: true });
    press(textarea() as HTMLTextAreaElement, 'Enter', { ctrlKey: true });
    await flush();
    expect(onSend).not.toHaveBeenCalled();

    press(textarea() as HTMLTextAreaElement, 'Enter');
    await flush();
    expect(onSend).toHaveBeenCalledTimes(1);
    expect(onSend.mock.calls[0][1].text).toBe('look at line 40');
    expect(textarea()?.value).toBe('');
    expect(lastSteerSubmission('s-a')).toBe('look at line 40');
  });

  it('refuses an empty send and marks the box', async () => {
    const onSend = vi.fn(async (): Promise<SteerSendResult> => ({ ok: true }));
    await mount({ onSend });
    press(textarea() as HTMLTextAreaElement, 'Enter');
    await flush();
    expect(onSend).not.toHaveBeenCalled();
    expect(textarea()?.className).toContain('is-invalid');
  });

  it('keeps the draft and explains a refused send', async () => {
    const onSend = vi.fn(async (): Promise<SteerSendResult> => ({ ok: false, status: 409, code: 'capacity_full' }));
    await mount({ onSend });
    type(textarea() as HTMLTextAreaElement, 'one more thing');
    await flush();
    press(textarea() as HTMLTextAreaElement, 'Enter');
    await flush();

    expect(textarea()?.value).toBe('one more thing');
    expect(steerDraftFor('s-a')).toBe('one more thing');
    expect(host.querySelector('.sc-error')?.textContent).toBe('引擎已满，消息未发送');
  });

  it('keeps text typed while the POST is still in flight', async () => {
    let release: (result: SteerSendResult) => void = () => {};
    const onSend = vi.fn((): Promise<SteerSendResult> => new Promise((resolve) => { release = resolve; }));
    await mount({ onSend });
    type(textarea() as HTMLTextAreaElement, 'first');
    await flush();
    press(textarea() as HTMLTextAreaElement, 'Enter');
    await flush();

    type(textarea() as HTMLTextAreaElement, 'second');
    await flush();
    release({ ok: true });
    await flush();

    expect(onSend).toHaveBeenCalledTimes(1);
    expect(textarea()?.value).toBe('second');
  });

  it('keeps the send locked across a remount mid-POST and clears the draft on the resolution only', async () => {
    let release: (result: SteerSendResult) => void = () => {};
    const onSend = vi.fn((): Promise<SteerSendResult> => new Promise((resolve) => { release = resolve; }));
    await mount({ onSend });
    type(textarea() as HTMLTextAreaElement, 'hold on');
    await flush();
    press(textarea() as HTMLTextAreaElement, 'Enter');
    await flush();
    expect(onSend).toHaveBeenCalledTimes(1);

    // A tab switch (or a Wall round trip, or a split move) unmounts the box while the POST is open.
    render(null, host);
    await flush();
    await mount({ onSend });

    // The remounted instance inherits the send: busy, locked, and it must not start a second one.
    expect(sendButton()?.disabled).toBe(true);
    expect(sendButton()?.textContent).toBe('发送中…');
    expect(textarea()?.readOnly).toBe(true);
    press(textarea() as HTMLTextAreaElement, 'Enter');
    await flush();
    expect(onSend).toHaveBeenCalledTimes(1);

    release({ ok: true, delivery: delivery({ submit_id: 'r1', state: 'pending', text: 'hold on' }) });
    await flush();

    // The resolution reaches the instance that is mounted now, and clears the shared draft once.
    expect(textarea()?.value).toBe('');
    expect(steerDraftFor('s-a')).toBe('');
    expect(sendButton()?.disabled).toBe(false);
    expect(sendButton()?.textContent).toBe('发送');
  });

  it('shows a late failure receipt, and a working 重试, on the composer mounted after the POST', async () => {
    let release: (result: SteerSendResult) => void = () => {};
    const onSend = vi.fn((_id: string, _payload: SteerSendPayload): Promise<SteerSendResult> =>
      new Promise((resolve) => { release = resolve; }));
    await mount({ onSend });
    type(textarea() as HTMLTextAreaElement, 'ship it now');
    await flush();
    press(textarea() as HTMLTextAreaElement, 'Enter');
    await flush();
    expect(onSend).toHaveBeenCalledTimes(1);

    render(null, host);
    await flush();
    await mount({ onSend });
    expect(strip()).toBeNull();

    // The POST the unmounted instance started resolves with a retryable failure, and no poll follows.
    release({
      ok: true,
      delivery: delivery({
        submit_id: 'late-fail',
        state: 'failed',
        retryable: true,
        at: 1_700_000_100,
        reason: 'write_failed',
        text: 'ship it now',
      }),
    });
    await flush();

    // The draft was still this submit's generation: the box is cleared, and the receipt is already up.
    expect(textarea()?.value).toBe('');
    expect(steerDraftFor('s-a')).toBe('');
    expect(strip()?.getAttribute('data-state')).toBe('failed');
    expect(strip()?.textContent).toContain('未送达');
    expect(sendButton()?.disabled).toBe(false);

    const retry = host.querySelector<HTMLButtonElement>('.sc-retry');
    expect(retry?.textContent).toBe('重试');
    click(retry);
    await flush();
    expect(onSend).toHaveBeenCalledTimes(2);
    expect(onSend.mock.calls[1][1]).toEqual({ text: 'ship it now', intent: 'steer' });
  });

  it('shows a 409 refused by a late POST on the remounted composer and keeps the draft', async () => {
    let release: (result: SteerSendResult) => void = () => {};
    const onSend = vi.fn((): Promise<SteerSendResult> => new Promise((resolve) => { release = resolve; }));
    await mount({ onSend });
    type(textarea() as HTMLTextAreaElement, 'one more thing');
    await flush();
    press(textarea() as HTMLTextAreaElement, 'Enter');
    await flush();
    expect(onSend).toHaveBeenCalledTimes(1);

    render(null, host);
    await flush();
    await mount({ onSend });
    expect(host.querySelector('.sc-error')).toBeNull();

    release({ ok: false, status: 409, code: 'capacity_full' });
    await flush();

    expect(host.querySelector('.sc-error')?.textContent).toBe('引擎已满，消息未发送');
    expect(textarea()?.value).toBe('one more thing');
    expect(steerDraftFor('s-a')).toBe('one more thing');
    expect(sendButton()?.disabled).toBe(false);
  });

  it('keeps the draft in the box while an older failed receipt is retried', async () => {
    const onSend = vi.fn(async (_id: string, _payload: SteerSendPayload): Promise<SteerSendResult> => ({ ok: true }));
    await mount({
      deliveries: [delivery({ submit_id: 'd-old', state: 'failed', retryable: true, text: 'the old text' })],
      onSend,
    });
    type(textarea() as HTMLTextAreaElement, 'a brand new draft');
    await flush();

    click(host.querySelector('.sc-retry'));
    await flush();
    expect(onSend).toHaveBeenCalledTimes(1);
    expect(onSend.mock.calls[0][1]).toEqual({ text: 'the old text', intent: 'steer' });

    // Before and after the acceptance the reader's own text is untouched — the retry is a resend.
    expect(textarea()?.value).toBe('a brand new draft');
    expect(steerDraftFor('s-a')).toBe('a brand new draft');
  });

  it('brings each session`s own draft back after a remount', async () => {
    await mount({ sessionId: 's-a' });
    type(textarea() as HTMLTextAreaElement, 'draft for a');
    await flush();

    render(null, host);
    await mount({ sessionId: 's-b', session: row({ session_id: 's-b' }) });
    expect(textarea()?.value).toBe('');

    render(null, host);
    await mount({ sessionId: 's-a' });
    expect(textarea()?.value).toBe('draft for a');
  });

  it('drops the draft once the send lands, and reports the receipt', async () => {
    const onDelivered = vi.fn();
    const onSend = vi.fn(async (): Promise<SteerSendResult> => ({
      ok: true,
      delivery: delivery({ submit_id: 'd9', state: 'pending', text: 'ok go' }),
    }));
    await mount({ onSend, onDelivered });
    type(textarea() as HTMLTextAreaElement, 'ok go');
    await flush();
    press(textarea() as HTMLTextAreaElement, 'Enter');
    await flush();

    expect(steerDraftFor('s-a')).toBe('');
    expect(onDelivered).toHaveBeenCalledTimes(1);
    expect(strip()?.getAttribute('data-state')).toBe('pending');
  });
});

describe('Codex 清空终端草稿', () => {
  const codex = row({ engine: 'codex', tui_draft_pending: true });

  it('shows the draft banner for a live Codex session holding half-typed input', async () => {
    await mount({ session: codex });
    const banner = host.querySelector('.sc-draft-banner');
    expect(banner).not.toBeNull();
    expect(banner?.textContent).toContain('终端里有未提交的输入草稿');
  });

  it('stays quiet for a non-Codex engine, for a dead session, and while suspended', async () => {
    await mount({ session: row({ engine: 'claude', tui_draft_pending: true }) });
    expect(host.querySelector('.sc-draft-banner')).toBeNull();

    render(null, host);
    await mount({ session: row({ engine: 'codex', tui_draft_pending: true, process_alive: false, status: 'ended' }) });
    expect(host.querySelector('.sc-draft-banner')).toBeNull();

    render(null, host);
    await mount({ session: codex, suspended: true });
    expect(host.querySelector('.sc-draft-banner')).toBeNull();
  });

  it('clears through the hub and holds 已清空 before closing', async () => {
    vi.useFakeTimers();
    const onClearDraft = vi.fn(async () => ({ ok: true }));
    await mount({ session: codex, onClearDraft });

    click(host.querySelector('.sc-draft-clear'));
    await flush();
    expect(onClearDraft).toHaveBeenCalledWith('s-a');
    expect(host.querySelector('.sc-draft-clear')?.textContent).toBe('已清空');

    await vi.advanceTimersByTimeAsync(1200);
    await flush();
    expect(host.querySelector('.sc-draft-banner')).toBeNull();
  });

  it('opens the banner and clears when the pane menu asks', async () => {
    const onClearDraft = vi.fn(async () => ({ ok: true }));
    await mount({ session: row({ engine: 'codex' }), onClearDraft, clearRequest: 0 });
    expect(host.querySelector('.sc-draft-banner')).toBeNull();

    render(
      <SteerComposer session={row({ engine: 'codex' })} sessionId="s-a" onClearDraft={onClearDraft} clearRequest={1} />,
      host,
    );
    await flush();
    expect(onClearDraft).toHaveBeenCalledTimes(1);
    expect(host.querySelector('.sc-draft-banner')).not.toBeNull();
  });

  it('surfaces an unconfirmed clear instead of pretending it worked', async () => {
    const onClearDraft = vi.fn(async () => ({ ok: false, code: 'clear_unconfirmed' }));
    await mount({ session: codex, onClearDraft });
    click(host.querySelector('.sc-draft-clear'));
    await flush();
    expect(host.querySelector('.sc-error')?.textContent).toBe('清空未确认，请查看终端');
    expect(host.querySelector('.sc-draft-clear')?.textContent).toBe('清空草稿');
  });

  it('says the same thing through the default transport, which reads ok and delivery.reason', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({
      ok: false, delivery: { reason: 'clear_unconfirmed' },
    }), { status: 200, headers: { 'Content-Type': 'application/json' } })));
    try {
      await mount({ session: codex });
      click(host.querySelector('.sc-draft-clear'));
      await flush();
      expect(host.querySelector('.sc-draft-clear')?.textContent).toBe('清空草稿');
      expect(host.querySelector('.sc-error')?.textContent).toBe('清空未确认，请查看终端');
    } finally {
      vi.unstubAllGlobals();
    }
  });
});

describe('module-level draft registry', () => {
  it('forgets every draft when the registry is reset', () => {
    resetSteerComposerState();
    expect(steerDraftFor('s-seed')).toBe('');
    expect(lastSteerSubmission('s-seed')).toBe('');
  });
});
