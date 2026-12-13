/**
 * The feedback layer: banner priority, one snackbar with a three-deep queue and a once-only undo,
 * morph that keeps the control's listeners, and inline field errors that share the field's tokens.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import {
  activeSnackbarEntry,
  banner,
  bannerEntries,
  fieldError,
  morph,
  mountFeedbackLayer,
  queuedSnackbarCount,
  resetFeedback,
  setSnackbarPaused,
  snackbar,
} from '../src/feedback';

let bannerHost: HTMLElement;
let snackbarHost: HTMLElement;

beforeEach(() => {
  document.body.textContent = '';
  bannerHost = document.createElement('div');
  bannerHost.id = 'bannerSlot';
  snackbarHost = document.createElement('div');
  snackbarHost.id = 'snackbarSlot';
  document.body.append(bannerHost, snackbarHost);
  mountFeedbackLayer({ banner: bannerHost, snackbar: snackbarHost });
});

afterEach(() => {
  resetFeedback();
  vi.useRealTimers();
});

describe('banner (L2)', () => {
  it('orders the stack by severity and keeps every entry scoped', () => {
    banner({ id: 'warn', message: '服务重启中', tone: 'warning' });
    banner({ id: 'bad', message: 'Profile 加载失败', tone: 'danger' });
    banner({ id: 'ok', message: '已恢复', tone: 'success' });

    const tones = [...bannerHost.querySelectorAll('.banner')].map((node) => node.getAttribute('data-tone'));
    expect(tones).toEqual(['danger', 'warning', 'success']);
    expect(bannerEntries()[0]?.tone).toBe('danger');
    expect(bannerHost.querySelector('.banner[data-tone="danger"]')?.getAttribute('role')).toBe('alert');
    expect(bannerHost.querySelector('.banner[data-tone="warning"]')?.getAttribute('role')).toBe('status');
  });

  it('updates a repeated id in place instead of stacking a copy', () => {
    banner({ id: 'conn', message: '正在连接', tone: 'warning' });
    banner({ id: 'conn', message: '连接已恢复', tone: 'success' });
    expect(bannerEntries()).toHaveLength(1);
    expect(bannerEntries()[0]?.message).toBe('连接已恢复');
  });

  it('auto-clears after the requested window', () => {
    vi.useFakeTimers();
    banner({ id: 'temp', message: '保存失败', tone: 'danger', autoClearMs: 1_000 });
    expect(bannerEntries()).toHaveLength(1);
    vi.advanceTimersByTime(999);
    expect(bannerEntries()).toHaveLength(1);
    vi.advanceTimersByTime(1);
    expect(bannerEntries()).toHaveLength(0);
  });

  it('runs its action once and can be dismissed', () => {
    const run = vi.fn();
    const dismiss = banner({ id: 'act', message: '加载归档失败', tone: 'danger', action: { label: '重试', run } });
    (bannerHost.querySelector('.banner-action') as HTMLButtonElement).click();
    expect(run).toHaveBeenCalledTimes(1);
    expect(bannerEntries()).toHaveLength(1);
    dismiss();
    expect(bannerEntries()).toHaveLength(0);
  });

  it('routes a failing action into a new danger banner', () => {
    banner({
      id: 'act',
      message: '重试',
      action: {
        label: '重试',
        run: () => {
          throw new Error('还是失败');
        },
      },
    });
    (bannerHost.querySelector('.banner-action') as HTMLButtonElement).click();
    expect(bannerEntries().some((entry) => entry.message === '还是失败' && entry.tone === 'danger')).toBe(true);
  });
});

describe('snackbar (L3)', () => {
  it('shows one bar, queues at most three behind it, and dismisses in order', () => {
    vi.useFakeTimers();
    snackbar({ message: '第一条', durationMs: 4_000 });
    snackbar({ message: '第二条', durationMs: 4_000 });
    snackbar({ message: '第三条', durationMs: 4_000 });
    snackbar({ message: '第四条', durationMs: 4_000 });
    snackbar({ message: '第五条', durationMs: 4_000 });

    expect(activeSnackbarEntry()?.message).toBe('第一条');
    expect(queuedSnackbarCount()).toBe(3);
    expect(snackbarHost.querySelectorAll('.snackbar:not([hidden])')).toHaveLength(1);

    vi.advanceTimersByTime(4_000);
    expect(activeSnackbarEntry()?.message).toBe('第二条');
  });

  it('runs undo at most once and never replays it', () => {
    vi.useFakeTimers();
    const run = vi.fn();
    snackbar({ message: '已删除归档记录', undo: { label: '撤销', run }, durationMs: 4_000 });
    snackbar({ message: '下一条', durationMs: 4_000 });

    const undo = snackbarHost.querySelector('.snackbar-undo') as HTMLButtonElement;
    undo.click();
    undo.click();
    expect(run).toHaveBeenCalledTimes(1);
    expect(activeSnackbarEntry()?.message).toBe('下一条');
  });

  it('pauses its dismissal clock while the pointer or focus rests on it', () => {
    vi.useFakeTimers();
    snackbar({ message: '已终止会话', durationMs: 4_000 });
    vi.advanceTimersByTime(2_000);
    setSnackbarPaused(true);
    vi.advanceTimersByTime(10_000);
    expect(activeSnackbarEntry()).not.toBeNull();
    setSnackbarPaused(false);
    vi.advanceTimersByTime(4_000);
    expect(activeSnackbarEntry()).toBeNull();
  });

  it('reports a failing undo as a danger banner', () => {
    snackbar({
      message: '已删除',
      undo: {
        label: '撤销',
        run: () => {
          throw new Error('撤销失败');
        },
      },
    });
    (snackbarHost.querySelector('.snackbar-undo') as HTMLButtonElement).click();
    expect(bannerEntries()[0]?.tone).toBe('danger');
    expect(bannerEntries()[0]?.message).toBe('撤销失败');
  });
});

describe('morph (L1)', () => {
  it('shows a state without replacing the control or its listeners', () => {
    vi.useFakeTimers();
    const button = document.createElement('button');
    const label = document.createElement('span');
    label.textContent = '保存';
    button.appendChild(label);
    document.body.appendChild(button);
    let clicks = 0;
    label.addEventListener('click', () => {
      clicks += 1;
    });

    morph(button, { state: 'success', text: '已保存 ✓' });
    expect(button.dataset.morphState).toBe('success');
    expect(button.classList.contains('morph-anchor')).toBe(true);
    expect(button.querySelector('.morph-status')?.textContent).toBe('已保存 ✓');

    label.click();
    expect(clicks).toBe(1);

    vi.advanceTimersByTime(1_200);
    expect(button.dataset.morphState).toBeUndefined();
    expect(button.querySelector('.morph-status')).toBeNull();
    expect(button.querySelector('span')?.textContent).toBe('保存');
    expect(button.classList.contains('morph-anchor')).toBe(false);
  });

  it('replaces the previous state instead of stacking a second face', () => {
    const button = document.createElement('button');
    button.textContent = '检查更新';
    document.body.appendChild(button);
    morph(button, { state: 'pending', text: '检查中…' });
    morph(button, { state: 'error', text: '检查失败', timeoutMs: 2_000 });
    expect(button.querySelectorAll('.morph-status')).toHaveLength(1);
    expect(button.dataset.morphState).toBe('error');
  });

  it('hides bare text instead of letting it show under the morphed label', () => {
    const button = document.createElement('button');
    button.textContent = '保存配置';
    document.body.appendChild(button);

    const clear = morph(button, { state: 'pending', text: '保存中…' });
    expect(button.querySelector('.morph-bare')?.textContent).toBe('保存配置');
    // Every child a stylesheet can hide is an element now: the label is not a loose text node.
    expect([...button.childNodes].filter((node) => node.nodeType === 3 && node.textContent?.trim())).toHaveLength(0);
    expect(button.querySelectorAll('.morph-status')).toHaveLength(1);

    clear();
    expect(button.querySelector('.morph-bare')).toBeNull();
    expect(button.textContent).toBe('保存配置');
    expect(button.dataset.morphState).toBeUndefined();
  });
});

describe('fieldError (L1)', () => {
  it('marks the field, owns its describedby token and clears on the next edit', () => {
    const container = document.createElement('div');
    container.className = 'field';
    const input = document.createElement('input');
    input.id = 'editArgs';
    const legacy = document.createElement('p');
    legacy.id = 'editArgsHint';
    input.setAttribute('aria-describedby', 'editArgsHint');
    container.append(input, legacy);
    document.body.appendChild(container);

    const result = fieldError(input, '参数里不要写模型或思考等级');
    expect(result.message).toBe('参数里不要写模型或思考等级');
    expect(input.classList.contains('is-invalid')).toBe(true);
    expect(input.getAttribute('aria-invalid')).toBe('true');
    const error = container.querySelector('.field-error') as HTMLParagraphElement;
    expect(error.textContent).toBe('参数里不要写模型或思考等级');
    expect(error.hidden).toBe(false);
    expect(input.getAttribute('aria-describedby')?.split(' ')).toEqual(['editArgsHint', error.id]);

    input.dispatchEvent(new Event('input'));
    expect(input.classList.contains('is-invalid')).toBe(false);
    expect(input.hasAttribute('aria-invalid')).toBe(false);
    expect(error.hidden).toBe(true);
    expect(input.getAttribute('aria-describedby')).toBe('editArgsHint');
  });

  it('reuses one element when the message changes', () => {
    const input = document.createElement('input');
    document.body.appendChild(input);
    fieldError(input, '第一条');
    const first = input.nextElementSibling as HTMLElement;
    fieldError(input, '第二条');
    expect(input.nextElementSibling).toBe(first);
    expect(first.textContent).toBe('第二条');
    fieldError(input, null);
    expect(first.hidden).toBe(true);
  });
});
