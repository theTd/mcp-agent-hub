/**
 * The Doubao shared-service degradation banner: what it says, the copy button and its feedback, the
 * per-incident dismissal, and that a healthy hub (`doubao_dispatch_degraded: null`) leaves nothing
 * behind — in the component, in the `/api/sessions` normaliser and store, and mounted by Wave 1.
 */
import { render } from 'preact';
import { act } from 'preact/test-utils';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import {
  COPY_FEEDBACK_MS,
  DOUBAO_DEGRADED_DISMISS_KEY,
  DoubaoDegradedBanner,
  degradedIncidentKey,
  formatDegradedElapsed,
  formatDetectedClock,
} from '../src/DoubaoDegradedBanner';
import type { DismissStorage, DoubaoDegradedBannerProps } from '../src/DoubaoDegradedBanner';
import { createHubStore } from '../src/hub-store';
import { normalizeDoubaoDispatchDegraded, normalizeSessionsSnapshot } from '../src/hub-types';
import type { DoubaoDispatchDegraded } from '../src/hub-types';
import { stubClipboard } from './settings/dom';
import { harness, json, row } from './wave1-fixture';

const COMMAND = "Get-CimInstance Win32_Process -Filter \"Name='doubao.exe'\" | "
  + "Where-Object CommandLine -like '*--type=service*' | "
  + 'ForEach-Object { Stop-Process -Id $_.ProcessId -Force }';

const DETECTED = Date.UTC(2026, 11, 16, 1, 30, 15) / 1000;
const NOW_MS = (DETECTED + 5 * 60 + 12) * 1000;

function incident(fields: Partial<DoubaoDispatchDegraded> = {}): DoubaoDispatchDegraded {
  return {
    degraded: true,
    source: 'dispatch_lifecycle',
    detected_at: DETECTED,
    detected_at_text: '2026-12-16T09:30:15.000',
    stage: 'failed',
    reason: 'ws closed',
    worker: 'w9',
    affected_sessions: 2,
    affected_session_ids: ['db-1', 'db-2'],
    recovery_command: COMMAND,
    ...fields,
  };
}

class MemoryStorage implements DismissStorage {
  values = new Map<string, string>();
  getItem(key: string): string | null { return this.values.get(key) ?? null; }
  setItem(key: string, value: string): void { this.values.set(key, value); }
}

let host: HTMLDivElement;
let storage: MemoryStorage;

beforeEach(() => {
  document.body.textContent = '';
  host = document.createElement('div');
  document.body.appendChild(host);
  storage = new MemoryStorage();
});

afterEach(() => {
  render(null, host);
  vi.useRealTimers();
});

function show(props: Partial<DoubaoDegradedBannerProps>): void {
  act(() => {
    render(<DoubaoDegradedBanner degraded={null} storage={storage} now={() => NOW_MS} {...props} />, host);
  });
}

const banner = () => host.querySelector<HTMLElement>('.banner-doubao');
const copyButton = () => host.querySelector<HTMLButtonElement>('.dd-copy')!;
const visibleLabel = () => copyButton().querySelector('[data-on="true"]')?.textContent;

describe('DoubaoDegradedBanner', () => {
  it('renders the headline, stage, reason, worker, detection time and guidance in the warning tone', () => {
    show({ degraded: incident() });
    const node = banner()!;
    expect(node).toBeTruthy();
    expect(node.dataset.tone).toBe('warning');
    expect(node.classList.contains('banner')).toBe(true);
    expect(node.getAttribute('role')).toBe('status');
    expect(node.querySelector('.dd-title')?.textContent).toBe('豆包共享服务推送已降级（轮询兜底中）');
    const meta = node.querySelector('.dd-meta')!.textContent!;
    expect(meta).toContain('阶段 失败 failed');
    expect(meta).toContain('原因 ws closed');
    expect(meta).toContain('worker w9');
    expect(meta).toContain('已持续 5 分钟');
    expect(meta).toContain('检测于 ' + formatDetectedClock(DETECTED, NOW_MS));
    expect(node.querySelector('time')?.getAttribute('datetime')).toBe('2026-12-16T09:30:15.000');
    expect(node.querySelector('.dd-guide')?.textContent).toBe(
      '空闲时重启 doubao.exe --type=service 即可恢复，请勿在有活跃豆包任务时强杀。',
    );
    expect(copyButton().title).toBe(COMMAND);
  });

  it('counts the affected live Doubao sessions and says so plainly at zero', () => {
    show({ degraded: incident({ affected_sessions: 3 }) });
    expect(host.querySelector('.dd-affected')?.textContent).toBe('影响 3 个运行中的豆包会话');
    expect(host.querySelector('.dd-affected')?.hasAttribute('data-zero')).toBe(false);
    show({ degraded: incident({ affected_sessions: 0, affected_session_ids: [] }) });
    expect(host.querySelector('.dd-affected')?.textContent).toBe('当前没有运行中的豆包会话');
    expect(host.querySelector('.dd-affected')?.getAttribute('data-zero')).toBe('true');
  });

  it('names the objective fallback as a suspected degradation', () => {
    show({ degraded: incident({ source: 'objective_fallback', stage: 'objective_fallback', worker: '' }) });
    expect(host.querySelector('.dd-title')?.textContent).toBe('豆包共享服务推送疑似已降级（轮询兜底中）');
    expect(host.querySelector('.dd-meta')?.textContent).toContain('客观兜底检测');
    expect(host.querySelector('.dd-meta')?.textContent).not.toContain('worker');
  });

  it('copies the exact recovery command and shows 已复制 for a moment without resizing', async () => {
    vi.useFakeTimers();
    const copy = vi.fn(async () => true);
    show({ degraded: incident(), copy });
    expect(visibleLabel()).toBe('复制重启命令');
    // All three labels share one grid cell: the button's width never depends on the state.
    expect(copyButton().querySelectorAll('.dd-copy-label > span')).toHaveLength(3);
    await act(async () => { copyButton().click(); });
    expect(copy).toHaveBeenCalledWith(COMMAND);
    expect(copyButton().dataset.state).toBe('copied');
    expect(visibleLabel()).toBe('已复制');
    await act(async () => { vi.advanceTimersByTime(COPY_FEEDBACK_MS); });
    expect(copyButton().dataset.state).toBe('idle');
    expect(visibleLabel()).toBe('复制重启命令');
  });

  it('falls back to a selectable command when the clipboard refuses', async () => {
    const copy = vi.fn(async () => false);
    show({ degraded: incident(), copy });
    expect(host.querySelector('.dd-fallback')).toBeNull();
    await act(async () => { copyButton().click(); });
    expect(copyButton().dataset.state).toBe('failed');
    expect(visibleLabel()).toBe('复制失败，重试');
    expect(host.querySelector('.dd-command')?.textContent).toBe(COMMAND);
    const thrown = vi.fn(async () => { throw new Error('denied'); });
    show({ degraded: incident(), copy: thrown });
    await act(async () => { copyButton().click(); });
    expect(copyButton().dataset.state).toBe('failed');
  });

  it('uses the shared clipboard helper by default', async () => {
    const writeText = stubClipboard();
    show({ degraded: incident() });
    await act(async () => {
      copyButton().click();
      // copyText awaits the clipboard, then the banner awaits copyText: let both settle.
      for (let turn = 0; turn < 5; turn += 1) await Promise.resolve();
    });
    expect(writeText).toHaveBeenCalledWith(COMMAND);
    expect(copyButton().dataset.state).toBe('copied');
  });

  it('dismisses one incident, remembers it, and shows again for a new incident', () => {
    show({ degraded: incident() });
    act(() => { host.querySelector<HTMLButtonElement>('.dd-close')!.click(); });
    expect(banner()).toBeNull();
    expect(host.innerHTML).toBe('');
    expect(storage.getItem(DOUBAO_DEGRADED_DISMISS_KEY)).toBe(degradedIncidentKey(incident()));

    // The same incident on the next poll (and after a reload) stays hidden.
    show({ degraded: incident({ affected_sessions: 4 }) });
    expect(banner()).toBeNull();
    render(null, host);
    show({ degraded: incident() });
    expect(banner()).toBeNull();

    // A later degradation is a new incident.
    show({ degraded: incident({ detected_at: DETECTED + 600, stage: 'stopped' }) });
    expect(banner()).toBeTruthy();
    expect(host.querySelector('.dd-meta')?.textContent).toContain('已停止');
  });

  it('keeps a dismissal for the page when storage throws', () => {
    const broken: DismissStorage = {
      getItem: () => { throw new Error('blocked'); },
      setItem: () => { throw new Error('blocked'); },
    };
    show({ degraded: incident(), storage: broken });
    act(() => { host.querySelector<HTMLButtonElement>('.dd-close')!.click(); });
    expect(banner()).toBeNull();
  });

  it('clears itself as soon as the hub reports healthy, with no leftover chrome', () => {
    show({ degraded: incident() });
    expect(banner()).toBeTruthy();
    show({ degraded: null });
    expect(banner()).toBeNull();
    expect(host.childNodes).toHaveLength(0);
    // The next incident after recovery shows again with a fresh button.
    show({ degraded: incident({ detected_at: DETECTED + 900 }) });
    expect(visibleLabel()).toBe('复制重启命令');
  });

  it('formats the elapsed time at minute resolution', () => {
    expect(formatDegradedElapsed(100, 130_000)).toBe('不到 1 分钟');
    expect(formatDegradedElapsed(0, 12 * 60_000)).toBe('12 分钟');
    expect(formatDegradedElapsed(0, (2 * 3600 + 5 * 60) * 1000)).toBe('2 小时 5 分');
    expect(formatDegradedElapsed(0, 3 * 3600 * 1000)).toBe('3 小时');
    expect(formatDegradedElapsed(0, 27 * 3600 * 1000)).toBe('1 天 3 小时');
    expect(formatDegradedElapsed(500, 100_000)).toBe('不到 1 分钟');
  });
});

describe('the /api/sessions feed', () => {
  it('normalises the hub object and treats anything else as healthy', () => {
    expect(normalizeDoubaoDispatchDegraded(null)).toBeNull();
    expect(normalizeDoubaoDispatchDegraded({ degraded: false, stage: 'ready' })).toBeNull();
    expect(normalizeSessionsSnapshot({ sessions: [] }).doubao_dispatch_degraded).toBeNull();
    const parsed = normalizeDoubaoDispatchDegraded({
      degraded: true, stage: 'failed', detected_at: DETECTED, affected_session_ids: ['a', 3, ''],
      recovery_command: COMMAND,
    });
    expect(parsed).toMatchObject({
      degraded: true, source: 'dispatch_lifecycle', stage: 'failed', reason: '', worker: '',
      detected_at: DETECTED, affected_sessions: 1, affected_session_ids: ['a'], recovery_command: COMMAND,
    });
  });

  it('keeps one object across identical polls and drops it when the hub recovers', async () => {
    let degraded: unknown = incident();
    const store = createHubStore({
      api: { listSessions: async () => ({ sessions: [], doubao_dispatch_degraded: degraded }) },
      timers: { setTimeout: () => 0, clearTimeout: () => undefined },
    });
    store.start();
    for (let turn = 0; turn < 5; turn += 1) await Promise.resolve();
    const first = store.getSnapshot().doubaoDispatchDegraded;
    expect(first?.stage).toBe('failed');
    expect(Object.isFrozen(first)).toBe(true);
    await store.refreshSessions();
    expect(store.getSnapshot().doubaoDispatchDegraded).toBe(first);
    degraded = incident({ affected_sessions: 1 });
    await store.refreshSessions();
    expect(store.getSnapshot().doubaoDispatchDegraded?.affected_sessions).toBe(1);
    degraded = null;
    await store.refreshSessions();
    expect(store.getSnapshot().doubaoDispatchDegraded).toBeNull();
    store.stop();
  });
});

describe('mounted by Wave 1', () => {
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

  it('sits first in #bannerSlot while degraded and leaves when the hub reports ready', async () => {
    let degraded: unknown = incident();
    const sessions = [row('db-1', { engine: 'doubao' })];
    app = harness(sessions, (call) => call.url.pathname === '/api/sessions'
      ? json({ sessions, doubao_dispatch_degraded: degraded }) : undefined);
    await act(async () => { await vi.advanceTimersByTimeAsync(50); });
    const slot = document.getElementById('bannerSlot')!;
    expect(slot.firstElementChild?.classList.contains('doubao-banner-host')).toBe(true);
    expect(slot.querySelector('.banner-doubao .dd-affected')?.textContent).toBe('影响 2 个运行中的豆包会话');

    degraded = null;
    await act(async () => { await vi.advanceTimersByTimeAsync(3_000); });
    expect(slot.querySelector('.banner-doubao')).toBeNull();
    expect(slot.querySelector('.doubao-banner-host')?.childNodes).toHaveLength(0);

    app.destroy();
    app = undefined;
    expect(slot.querySelector('.doubao-banner-host')).toBeNull();
  });
});
