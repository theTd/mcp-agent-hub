import { act } from 'preact/test-utils';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { RoutingSwitcher } from '../src/RoutingSwitcher';
import type { PresetState, RoutingPreset } from '../src/settings/types';
import { all, flush, makeHost, mount, setValue, unmount, within } from './settings/dom';

const ITEMS: RoutingPreset[] = [
  { id: 'A', name: '默认路由', description: '日常任务', instructions: '', version: 1 },
  { id: 'B', name: '谨慎路由', description: '高风险任务先调研', instructions: '', version: 1 },
  { id: 'C', name: '快速路由', description: '小改动直接执行', instructions: '', version: 1 },
];

function presetState(patch: Partial<PresetState> = {}): PresetState {
  return { items: ITEMS, active: 'A', previous: null, version: 5, revision: 2, ...patch };
}

function keydown(target: EventTarget, key: string, init: KeyboardEventInit = {}) {
  const event = new KeyboardEvent('keydown', { key, bubbles: true, cancelable: true, ...init });
  target.dispatchEvent(event);
  return event;
}

let host: HTMLDivElement;
afterEach(() => {
  unmount(host);
});

type ActivateFn = (id: string, version: number) => Promise<void>;
type ManageFn = () => void;
type TemporaryFn = (id: string, minutes: number) => Promise<void>;

function mountSwitcher(state: PresetState, overrides: {
  activate?: ActivateFn;
  manage?: ManageFn;
  onTemporary?: TemporaryFn;
} = {}) {
  host = makeHost();
  const activate = overrides.activate ?? vi.fn(async () => {});
  const manage = overrides.manage ?? vi.fn();
  // Preact defers passive effects to a rAF / 35 ms fallback + setTimeout(0) turn; under load that
  // can land after a fixed sleep. act() flushes the global keydown listener before mount returns.
  act(() => {
    mount(host, <RoutingSwitcher state={state} activate={activate} manage={manage}
      onTemporary={overrides.onTemporary} />);
  });
  return { activate, manage, onTemporary: overrides.onTemporary };
}

describe('RoutingSwitcher basics', () => {
  it('shows the active route, switches back using the displayed version and opens management', async () => {
    const { activate, manage } = mountSwitcher(presetState({ active: 'B', previous: 'A' }));
    const trigger = within(host, '[aria-expanded]');
    expect(trigger.textContent).toContain('谨慎路由');
    trigger.click();
    await flush();
    expect(within(host, '[aria-pressed=true]').textContent).toContain('谨慎路由');
    within(host, 'section > button').click();
    await flush();
    expect(activate).toHaveBeenCalledWith('A', 5);
    trigger.click();
    await flush();
    within(host, 'section > button:last-child').click();
    expect(manage).toHaveBeenCalledOnce();
  });

  it('keeps ordinary clicks usable after opening via the keyboard', async () => {
    const activate = vi.fn(async () => {});
    const manage = vi.fn();
    mountSwitcher(presetState(), { activate, manage });
    const trigger = within(host, '[aria-expanded]');
    trigger.click();
    await flush();
    const option = host.querySelector<HTMLButtonElement>('[data-preset-id="B"]')!;
    option.click();
    await flush();
    expect(activate).toHaveBeenCalledWith('B', 5);
  });
});

describe('RoutingSwitcher effective preset', () => {
  it('shows the effective preset and temporary source in the trigger, menu, and title', async () => {
    const activate = vi.fn(async () => {});
    mountSwitcher(presetState({
      active: 'A',
      effective: { id: 'B', name: 'B 临时', source: 'temporary', revision: 7 },
    }), { activate });
    const trigger = within(host, '[aria-expanded]');
    expect(trigger.textContent).toContain('B 临时');
    expect(trigger.textContent).toContain('临时');
    expect(trigger.getAttribute('title')).toContain('Ctrl+Alt+P');
    expect(trigger.getAttribute('title')).toContain('临时');
    expect(trigger.getAttribute('aria-keyshortcuts')).toBe('Control+Alt+P');

    trigger.click();
    await flush();
    expect(within(host, '.route-effective').textContent).toContain('当前生效');
    expect(within(host, '.route-effective').textContent).toContain('B 临时');
    expect(within(host, '.route-effective').textContent).toContain('临时');
    expect(within(host, '.route-effective').textContent).toContain('r7');
    expect(within(host, '.route-hint').textContent).toContain('临时覆盖');
    expect(host.querySelector<HTMLButtonElement>('[data-preset-id="B"]')!.getAttribute('aria-pressed')).toBe('true');
    expect(host.querySelector<HTMLButtonElement>('[data-preset-id="A"]')!.getAttribute('aria-pressed')).toBe('false');
    expect(within(host, '[aria-pressed=true]').textContent).toContain('B 临时');
  });

  it('cancels the override by activating even the current active or effective preset', async () => {
    const activate = vi.fn(async () => {});
    mountSwitcher(presetState({
      active: 'A',
      effective: { id: 'B', name: 'B 临时', source: 'temporary', revision: 7 },
    }), { activate });
    within(host, '[aria-expanded]').click();
    await flush();
    host.querySelector<HTMLButtonElement>('[data-preset-id="A"]')!.click();
    await flush();
    expect(activate).toHaveBeenLastCalledWith('A', 5);

    activate.mockClear();
    unmount(host);
    mountSwitcher(presetState({
      active: 'A',
      effective: { id: 'B', name: 'B 临时', source: 'temporary', revision: 7 },
    }), { activate });
    within(host, '[aria-expanded]').click();
    await flush();
    host.querySelector<HTMLButtonElement>('[data-preset-id="B"]')!.click();
    await flush();
    expect(activate).toHaveBeenLastCalledWith('B', 5);
  });

  it('marks fallback sources and explains how a permanent switch clears the fallback', async () => {
    mountSwitcher(presetState({
      active: 'A',
      effective: { id: 'gone', name: '回退预设', source: 'fallback', revision: 3 },
    }));
    const trigger = within(host, '[aria-expanded]');
    expect(trigger.textContent).toContain('回退预设');
    expect(trigger.textContent).toContain('回退');
    trigger.click();
    await flush();
    expect(within(host, '.route-hint').textContent).toContain('自动回退');
    expect(within(host, '.route-hint').textContent).toContain('清除目标的回退');
  });

  it('does nothing when clicking the already active preset without an override', async () => {
    const activate = vi.fn(async () => {});
    mountSwitcher(presetState(), { activate });
    within(host, '[aria-expanded]').click();
    await flush();
    host.querySelector<HTMLButtonElement>('[data-preset-id="A"]')!.click();
    await flush();
    expect(activate).not.toHaveBeenCalled();
  });
});

describe('RoutingSwitcher keyboard shortcut', () => {
  it('opens on Ctrl+Alt+P, focuses search, and Esc closes and restores focus', async () => {
    mountSwitcher(presetState());
    const trigger = within(host, '[aria-expanded]');
    trigger.focus();
    const event = keydown(document.body, 'p', { ctrlKey: true, altKey: true });
    expect(event.defaultPrevented).toBe(true);
    await flush();
    const input = within(host, 'input[aria-label="搜索路由预设"]');
    expect(document.activeElement).toBe(input);
    keydown(input, 'Escape');
    await flush();
    expect(host.querySelector('.route-options')).toBeNull();
    expect(document.activeElement).toBe(trigger);
  });

  it('ignores conflicting chords, AltGr, and typing surfaces outside the switcher', async () => {
    mountSwitcher(presetState());
    expect(keydown(document.body, 'p', { ctrlKey: true, shiftKey: true }).defaultPrevented).toBe(false);
    expect(keydown(document.body, 'p', { ctrlKey: true }).defaultPrevented).toBe(false);
    expect(keydown(document.body, 'p', { altKey: true }).defaultPrevented).toBe(false);
    expect(keydown(document.body, 'p', { ctrlKey: true, altKey: true, shiftKey: true }).defaultPrevented).toBe(false);
    expect(keydown(document.body, 'p', { ctrlKey: true, altKey: true, repeat: true }).defaultPrevented).toBe(false);
    const altGraph = new KeyboardEvent('keydown', { key: 'p', ctrlKey: true, altKey: true, bubbles: true, cancelable: true });
    Object.defineProperty(altGraph, 'getModifierState', { value: (name: string) => name === 'AltGraph' });
    document.body.dispatchEvent(altGraph);
    expect(altGraph.defaultPrevented).toBe(false);
    await flush();
    expect(host.querySelector('.route-options')).toBeNull();

    const editor = document.createElement('textarea');
    document.body.appendChild(editor);
    editor.focus();
    const inEditor = keydown(editor, 'p', { ctrlKey: true, altKey: true });
    expect(inEditor.defaultPrevented).toBe(false);
    editor.remove();
    await flush();
    expect(host.querySelector('.route-options')).toBeNull();

    const terminal = document.createElement('div');
    terminal.className = 'xterm';
    const terminalInput = document.createElement('textarea');
    terminal.appendChild(terminalInput);
    document.body.appendChild(terminal);
    terminalInput.focus();
    const inTerminal = keydown(terminalInput, 'p', { ctrlKey: true, altKey: true });
    expect(inTerminal.defaultPrevented).toBe(false);
    terminal.remove();
    await flush();
    expect(host.querySelector('.route-options')).toBeNull();
  });
});

describe('RoutingSwitcher search and keyboard navigation', () => {
  it('filters by name and description and selects the highlighted item with Enter', async () => {
    const activate = vi.fn(async () => {});
    mountSwitcher(presetState(), { activate });
    within(host, '[aria-expanded]').click();
    await flush();
    const input = within(host, 'input[aria-label="搜索路由预设"]');
    setValue(input as HTMLInputElement, '高风险');
    await flush();
    expect(all(host, '.route-list button').map(node => node.getAttribute('data-preset-id'))).toEqual(['B']);
    keydown(input, 'Enter');
    await flush();
    expect(activate).toHaveBeenCalledWith('B', 5);
    expect(host.querySelector('.route-options')).toBeNull();
  });

  it('moves the highlight with ArrowDown/ArrowUp and selects on Enter', async () => {
    const activate = vi.fn(async () => {});
    mountSwitcher(presetState(), { activate });
    within(host, '[aria-expanded]').click();
    await flush();
    const input = within(host, 'input[aria-label="搜索路由预设"]');
    keydown(input, 'ArrowDown');
    await flush();
    expect(host.querySelector('[data-highlighted]')?.getAttribute('data-preset-id')).toBe('B');
    keydown(input, 'ArrowUp');
    await flush();
    expect(host.querySelector('[data-highlighted]')?.getAttribute('data-preset-id')).toBe('A');
    keydown(input, 'ArrowUp');
    await flush();
    expect(host.querySelector('[data-highlighted]')?.getAttribute('data-preset-id')).toBe('C');
    keydown(input, 'Enter');
    await flush();
    expect(activate).toHaveBeenCalledWith('C', 5);
  });

  it('shows an empty state when nothing matches and keeps filtering by name', async () => {
    const activate = vi.fn(async () => {});
    mountSwitcher(presetState(), { activate });
    within(host, '[aria-expanded]').click();
    await flush();
    const input = within(host, 'input[aria-label="搜索路由预设"]');
    setValue(input as HTMLInputElement, '不存在的预设');
    await flush();
    expect(all(host, '.route-list button')).toHaveLength(0);
    expect(within(host, '.route-empty').textContent).toContain('没有匹配');
    keydown(input, 'Enter');
    await flush();
    expect(activate).not.toHaveBeenCalled();
    setValue(input as HTMLInputElement, '快速');
    await flush();
    expect(all(host, '.route-list button').map(node => node.getAttribute('data-preset-id'))).toEqual(['C']);
  });
});

describe('RoutingSwitcher temporary enable', () => {
  it('quickly enables a selected preset for a bounded duration with a 60 minute default', async () => {
    const onTemporary = vi.fn(async () => {});
    mountSwitcher(presetState(), { onTemporary });
    within(host, '[aria-expanded]').click();
    await flush();
    const select = within(host, 'select[aria-label="临时启用预设"]') as HTMLSelectElement;
    const duration = within(host, 'input[aria-label="临时启用时长（分钟）"]') as HTMLInputElement;
    expect(select.value).toBe('A');
    expect(duration.value).toBe('60');
    setValue(select, 'B');
    await flush();
    within(host, '.route-temp button[type="submit"]').click();
    await flush();
    expect(onTemporary).toHaveBeenCalledWith('B', 60);
    expect(host.querySelector('.route-options')).toBeNull();
  });

  it('rejects out-of-range or malformed durations and accepts the boundaries', async () => {
    const onTemporary = vi.fn(async () => {});
    mountSwitcher(presetState(), { onTemporary });
    within(host, '[aria-expanded]').click();
    await flush();
    const duration = within(host, 'input[aria-label="临时启用时长（分钟）"]') as HTMLInputElement;
    for (const bad of ['0', '10081', '1.5', '', 'abc', '-3']) {
      setValue(duration, bad);
      await flush();
      within(host, '.route-temp button[type="submit"]').click();
      await flush();
      expect(within(host, '.route-error').textContent).toContain('1–10080');
      expect(onTemporary).not.toHaveBeenCalled();
    }
    setValue(duration, '1');
    await flush();
    within(host, '.route-temp button[type="submit"]').click();
    await flush();
    expect(onTemporary).toHaveBeenLastCalledWith('A', 1);

    onTemporary.mockClear();
    unmount(host);
    mountSwitcher(presetState(), { onTemporary });
    within(host, '[aria-expanded]').click();
    await flush();
    setValue(within(host, 'input[aria-label="临时启用时长（分钟）"]') as HTMLInputElement, '10080');
    await flush();
    within(host, '.route-temp button[type="submit"]').click();
    await flush();
    expect(onTemporary).toHaveBeenLastCalledWith('A', 10080);
  });

  it('shows failures inline and can cancel an active temporary override', async () => {
    const onTemporary = vi.fn()
      .mockRejectedValueOnce(new Error('临时启用失败'))
      .mockResolvedValueOnce(undefined);
    mountSwitcher(presetState({
      effective: { id: 'B', name: 'B 临时', source: 'temporary', revision: 7 },
    }), { onTemporary });
    within(host, '[aria-expanded]').click();
    await flush();
    setValue(within(host, 'input[aria-label="临时启用时长（分钟）"]') as HTMLInputElement, '15');
    await flush();
    within(host, '.route-temp button[type="submit"]').click();
    await flush();
    expect(within(host, '.route-error').textContent).toContain('临时启用失败');
    expect(host.querySelector('.route-options')).not.toBeNull();

    const cancel = all<HTMLButtonElement>(host, '.route-temp-actions button')
      .find(node => node.textContent?.includes('取消临时覆盖'));
    expect(cancel).toBeTruthy();
    cancel!.click();
    await flush();
    expect(onTemporary).toHaveBeenLastCalledWith('', 0);
    expect(host.querySelector('.route-options')).toBeNull();
  });

  it('hides temporary controls when no handler is provided', async () => {
    mountSwitcher(presetState());
    within(host, '[aria-expanded]').click();
    await flush();
    expect(host.querySelector('.route-temp')).toBeNull();
  });
});
