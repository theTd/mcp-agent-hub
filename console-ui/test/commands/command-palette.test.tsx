/**
 * `Ctrl+K`: grouped, already-cached results, fuzzy filtering with `<mark>` highlights, a fallback
 * that hands the query to Quick Launch, and the key contract (↑↓ wrap, Enter runs, Esc clears then
 * closes). Opening, filtering and moving the selection must never touch the network.
 */
import { render } from 'preact';
import { act } from 'preact/test-utils';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { CommandPalette } from '../../src/commands/CommandPalette';
import type {
  CommandPaletteProps,
  PaletteAction,
  PaletteArchiveSession,
  PaletteSession,
  PaletteSettingsPage,
} from '../../src/commands/types';

const NOW = 1_700_000_000_000;

async function flush(): Promise<void> {
  for (let index = 0; index < 8; index += 1) await Promise.resolve();
}

function session(patch: Partial<PaletteSession> = {}): PaletteSession {
  return {
    sessionId: 's-1',
    title: 'Fix the flaky test',
    task: null,
    engine: 'codex',
    status: 'running',
    pending: null,
    updatedAt: Math.floor(NOW / 1000) - 30,
    ...patch,
  };
}

function archived(patch: Partial<PaletteArchiveSession> = {}): PaletteArchiveSession {
  return {
    sessionId: 'a-1',
    title: 'Old migration',
    task: null,
    engine: 'claude',
    status: 'done',
    endedAt: Math.floor(NOW / 1000) - 900,
    ...patch,
  };
}

const ACTIONS: readonly PaletteAction[] = [
  { id: 'new-session', label: '新建会话', keys: ['Ctrl', 'N'] },
  { id: 'open-settings', label: '打开设置', keys: ['Ctrl', ','] },
];

const SETTINGS: readonly PaletteSettingsPage[] = [
  { id: 'general', label: '概览' },
  { id: 'profiles', label: 'Profile 与模型' },
  { id: 'reviewer', label: '审批代理' },
  { id: 'concurrency', label: '并发' },
  { id: 'mcp', label: 'MCP' },
  { id: 'appearance', label: '外观' },
  { id: 'about', label: '关于' },
];

let host: HTMLDivElement | undefined;

function mount(props: Partial<CommandPaletteProps> = {}): {
  root: HTMLDivElement;
  input: HTMLInputElement;
  onClose: ReturnType<typeof vi.fn>;
  draw: (next: Partial<CommandPaletteProps>) => void;
  base: CommandPaletteProps;
} {
  const onClose = vi.fn();
  const base: CommandPaletteProps = {
    open: true,
    sessions: [
      session({
        pending: { requestId: 'r-1', kind: 'approval_request', title: 'Approve', createdAt: Math.floor(NOW / 1000) - 60 },
      }),
      session({ sessionId: 's-2', title: 'Ship palette', engine: 'claude', status: 'idle' }),
    ],
    archiveRecords: [archived()],
    profiles: [
      { id: 'codex-default', name: 'Codex 默认', engine: 'codex', enabled: true },
      { id: 'claude-default', name: 'Claude 默认', engine: 'claude', enabled: true },
      { id: 'hidden', name: 'Hidden', engine: 'codex', enabled: false },
    ],
    actions: ACTIONS,
    settingsPages: SETTINGS,
    now: NOW,
    onClose,
    ...props,
  };
  host = document.createElement('div');
  document.body.appendChild(host);
  const draw = (next: Partial<CommandPaletteProps>): void => {
    act(() => {
      render(<CommandPalette {...base} {...next} />, host!);
    });
  };
  draw({});
  return { root: host, input: host.querySelector<HTMLInputElement>('.cp-search')!, onClose, draw, base };
}

function press(target: HTMLElement, key: string, patch: KeyboardEventInit = {}): KeyboardEvent {
  const event = new KeyboardEvent('keydown', { key, bubbles: true, cancelable: true, ...patch });
  target.dispatchEvent(event);
  return event;
}

function type(input: HTMLInputElement, value: string): void {
  input.value = value;
  input.dispatchEvent(new Event('input', { bubbles: true }));
}

beforeEach(() => {
  vi.stubGlobal('fetch', vi.fn(() => {
    throw new Error('the command palette must not fetch');
  }));
});

afterEach(() => {
  if (host) render(null, host);
  host = undefined;
  document.body.innerHTML = '';
  vi.unstubAllGlobals();
});

describe('CommandPalette', () => {
  it('shows the cached groups with the empty-query caps', async () => {
    const busy = Array.from({ length: 7 }, (_, index) => session({
      sessionId: `busy-${index}`,
      title: `Waiting ${index}`,
      updatedAt: Math.floor(NOW / 1000) - index,
      pending: { requestId: `r-${index}`, kind: 'question', title: 'Q', createdAt: Math.floor(NOW / 1000) - index },
    }));
    const live = Array.from({ length: 7 }, (_, index) => session({
      sessionId: `live-${index}`,
      title: `Recent ${index}`,
      updatedAt: Math.floor(NOW / 1000) - index * 10,
    }));
    const { root } = mount({ sessions: [...busy, ...live] });
    await flush();

    const labels = Array.from(root.querySelectorAll('.cp-group-label')).map((node) => node.textContent);
    expect(labels).toEqual(['需要处理', '会话', '快捷操作', '设置页面']);
    expect(labels).not.toContain('快速启动');

    const group = (name: string): Element | null => root.querySelector(`.cp-group[aria-label="${name}"]`);
    expect(group('需要处理')!.querySelectorAll('.cp-row')).toHaveLength(5);
    expect(group('会话')!.querySelectorAll('.cp-row')).toHaveLength(5);
    expect(group('快捷操作')!.querySelectorAll('.cp-row')).toHaveLength(ACTIONS.length);
    expect(group('设置页面')!.querySelectorAll('.cp-row')).toHaveLength(SETTINGS.length);
    expect(root.querySelectorAll('.cp-row .cp-kbd').length).toBeGreaterThan(0);
  });

  it('filters with the fuzzy matcher, highlights with <mark>, and adds the profile group', async () => {
    const { root, input } = mount();
    type(input, 'codex');
    await flush();

    const hit = root.querySelector('mark.cp-hit');
    expect(hit).not.toBeNull();
    expect(hit!.textContent?.toLowerCase()).toBe('codex');
    expect(root.textContent).toContain('Codex 默认');
    expect(root.querySelector('.cp-group[aria-label="快速启动"]')).not.toBeNull();
    expect(root.textContent).not.toContain('Hidden');
  });

  it('offers the launch-with-task fallback when nothing matches', async () => {
    const onLaunchWithTask = vi.fn();
    const { root, input, onClose } = mount({ onLaunchWithTask });
    type(input, 'zzzzq');
    await flush();

    expect(root.querySelector('.cp-empty')?.textContent).toContain('没有匹配');
    const fallback = root.querySelector('.cp-row[data-kind="fallback"]');
    expect(fallback?.textContent).toContain('新建会话并以此为任务');
    press(input, 'Enter');
    await flush();
    expect(onLaunchWithTask).toHaveBeenCalledWith('zzzzq');
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it('wraps ↑↓ and runs the selected row with Enter', async () => {
    const onFocusAttention = vi.fn();
    const onFocusSession = vi.fn();
    const { root, input, onClose } = mount({ onFocusAttention, onFocusSession });
    const selected = (): Element | null => root.querySelector('.cp-row[aria-selected="true"]');
    expect(selected()?.getAttribute('data-row-index')).toBe('0');

    press(input, 'ArrowUp');
    await flush();
    const total = root.querySelectorAll('.cp-row').length;
    expect(selected()?.getAttribute('data-row-index')).toBe(String(total - 1));

    press(input, 'ArrowDown');
    await flush();
    expect(selected()?.getAttribute('data-row-index')).toBe('0');

    press(input, 'ArrowDown');
    await flush();
    expect(selected()?.getAttribute('data-row-index')).toBe('1');

    press(input, 'ArrowDown');
    await flush();
    expect(selected()?.getAttribute('data-row-index')).toBe('2');

    press(input, 'Enter');
    await flush();
    expect(onFocusSession).toHaveBeenCalledWith('s-2');
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it('runs a 需要处理 row against the deck', async () => {
    const onFocusAttention = vi.fn();
    const { input, onClose } = mount({ onFocusAttention });
    press(input, 'Enter');
    await flush();
    expect(onFocusAttention).toHaveBeenCalledWith('s-1', 'r-1');
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it('clears the query on the first Escape and closes on the second', async () => {
    const { root, input, onClose } = mount();
    type(input, 'ship');
    await flush();
    expect(input.value).toBe('ship');

    press(input, 'Escape');
    await flush();
    expect(onClose).not.toHaveBeenCalled();
    expect(input.value).toBe('');
    expect(root.querySelector('.cp-modal')).not.toBeNull();
    expect(root.querySelector('.cp-clear')).toBeNull();

    press(input, 'Escape');
    await flush();
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it('closes on Ctrl+K itself', async () => {
    const { input, onClose } = mount();
    press(input, 'k', { ctrlKey: true });
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it('clears the query with its own button and refocuses the input', async () => {
    const { root, input } = mount();
    type(input, 'codex');
    await flush();
    root.querySelector<HTMLButtonElement>('.cp-clear')!.click();
    await flush();
    expect(input.value).toBe('');
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(document.activeElement).toBe(input);
  });

  it('never fetches while opening, filtering, moving or running', async () => {
    const onFocusSession = vi.fn();
    const { input } = mount({ onFocusSession });
    type(input, 'ship');
    await flush();
    press(input, 'ArrowDown');
    press(input, 'ArrowUp');
    press(input, 'Enter');
    await flush();
    expect(onFocusSession).toHaveBeenCalledWith('s-2');
    expect(globalThis.fetch).not.toHaveBeenCalled();
  });

  it('returns focus to the search field when Escape clears from the clear button', async () => {
    const { root, input, onClose } = mount();
    type(input, 'ship');
    await flush();
    const clear = root.querySelector<HTMLButtonElement>('.cp-clear');
    expect(clear).not.toBeNull();
    clear!.focus();
    expect(document.activeElement).toBe(clear);

    press(clear!, 'Escape');
    await flush();
    expect(input.value).toBe('');
    expect(root.querySelector('.cp-clear')).toBeNull();
    expect(document.activeElement).toBe(input);

    press(input, 'Escape');
    await flush();
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it('ignores Enter that only confirms an IME candidate', async () => {
    const onFocusSession = vi.fn();
    const { input, onClose } = mount({ onFocusSession });
    type(input, 'ship');
    await flush();

    press(input, 'Enter', { isComposing: true });
    await flush();
    press(input, 'Enter', { keyCode: 229 });
    await flush();
    expect(onFocusSession).not.toHaveBeenCalled();
    expect(onClose).not.toHaveBeenCalled();

    press(input, 'Enter');
    await flush();
    expect(onFocusSession).toHaveBeenCalledWith('s-2');
  });

  it('returns focus to the opener on close', async () => {
    const opener = document.createElement('button');
    document.body.appendChild(opener);
    opener.focus();
    const { draw } = mount({ returnFocusTo: opener });
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(document.activeElement).toBe(document.querySelector('.cp-search'));
    draw({ open: false, returnFocusTo: opener });
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(document.activeElement).toBe(opener);
  });
});
