/**
 * Settings › `更新与应用` in the DOM: the pane is padded, its three sections are cards, and the
 * `检查更新` control is a bordered button instead of borderless text pinned to the modal edge.
 */
import { readFileSync } from 'node:fs';
import path from 'node:path';
import process from 'node:process';

import { render } from 'preact';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { UpdateSettingsIsland } from '../src/UpdateSettingsIsland';
import type { ThemeController, ThemeState } from '../src/theme';
import type { ActOutcome, UpdateController, UpdateViewState } from '../src/update-controller';
import { deriveUpdateButton, type DesktopUpdateStatus } from '../src/update-state';

const NOW = 1_767_323_045_000;

function statusOf(patch: Partial<DesktopUpdateStatus> = {}): DesktopUpdateStatus {
  return {
    schema_version: 1,
    supported: true,
    current_version: '1.0.3',
    activity: 'idle',
    busy: false,
    enabled_actions: ['check', 'clear_skipped_versions'],
    checked_at: '2026-01-02T03:04:05Z',
    last_check_result: 'up_to_date',
    skipped_versions: [],
    console_results: [],
    ...patch,
  } as DesktopUpdateStatus;
}

function viewFor(status: DesktopUpdateStatus): UpdateViewState {
  return {
    status,
    button: deriveUpdateButton(status, { kind: 'desktop' }, { nowMs: NOW }),
    pending: null,
    unconfirmed: false,
    conflict: false,
    rateLimitedSeconds: null,
    justUpdatedVersion: null,
    receipt: null,
    checking: false,
    checkOutcome: null,
  };
}

class FakeController implements UpdateController {
  view: UpdateViewState;
  readonly actMock = vi.fn<(action: string) => Promise<ActOutcome>>(async () => ({ ok: true, requestId: 'req-1' }));
  private listeners = new Set<(view: UpdateViewState) => void>();

  constructor(view: UpdateViewState) {
    this.view = view;
  }

  start(): void {}
  stop(): void {}
  async refresh(): Promise<UpdateViewState> {
    return this.view;
  }
  act(action: Parameters<UpdateController['act']>[0]): Promise<ActOutcome> {
    return this.actMock(action);
  }
  subscribe(listener: (view: UpdateViewState) => void): () => void {
    this.listeners.add(listener);
    listener(this.view);
    return () => {
      this.listeners.delete(listener);
    };
  }
  getView(): UpdateViewState {
    return this.view;
  }
  state(): UpdateViewState {
    return this.view;
  }
  dismissJustUpdated(): void {}
  dismissConflict(): void {}
  clearReceipt(): void {}
}

function fakeTheme(): ThemeController {
  const state: ThemeState = { preference: 'system', resolved: 'dark' };
  const listeners = new Set<(next: ThemeState) => void>();
  return {
    getState: () => state,
    subscribe(listener) {
      listeners.add(listener);
      return () => listeners.delete(listener);
    },
    setPreference: async () => undefined,
    cycle: async () => undefined,
    init: async () => undefined,
    destroy: () => listeners.clear(),
    getError: () => null,
    dismissError: () => undefined,
  };
}

async function flush(): Promise<void> {
  for (let index = 0; index < 6; index += 1) await Promise.resolve();
  await new Promise((resolve) => setTimeout(resolve, 60));
}

let host: HTMLDivElement;

beforeEach(() => {
  document.body.textContent = '';
  host = document.createElement('div');
  document.body.appendChild(host);
});

afterEach(() => {
  render(null, host);
  vi.restoreAllMocks();
});

async function mount(patch: Partial<DesktopUpdateStatus> = {}): Promise<HTMLElement> {
  const controller = new FakeController(viewFor(statusOf(patch)));
  render(<UpdateSettingsIsland controller={controller} theme={fakeTheme()} />, host);
  await flush();
  const pane = host.querySelector<HTMLElement>('.settings-update');
  if (!pane) throw new Error('settings pane missing');
  return pane;
}

describe('settings 更新与应用', () => {
  it('wraps 外观主题 / 桌面更新 / 已跳过的版本 in three cards inside a padded pane', async () => {
    const pane = await mount({ skipped_versions: ['2.0.0'] });

    expect(pane.classList.contains('settings-pane')).toBe(true);
    const cards = pane.querySelectorAll('.settings-card');
    expect(cards).toHaveLength(3);
    expect([...cards].map((card) => card.querySelector('.settings-subtitle')?.textContent)).toEqual([
      '外观主题',
      '桌面更新',
      '已跳过的版本',
    ]);
    // No card may keep the old flat block, which is what hugged the modal edge.
    expect(pane.querySelector('.settings-block')).toBeNull();
  });

  it('gives 检查更新 a bordered button and keeps 清除跳过记录 a ghost button', async () => {
    const pane = await mount({ skipped_versions: ['2.0.0'] });

    expect(pane.querySelector('[data-action="settings-check"]')?.className).toBe('btn btn-sm');
    expect(pane.querySelector('[data-action="settings-clear-skipped"]')?.className).toBe('btn btn-ghost btn-sm');
  });

  it('keeps the pane padding, the card surface and the token-only colours in the stylesheet', () => {
    const css = readFileSync(path.resolve(process.cwd(), 'src/wave0.css'), 'utf8');
    // The island's own class carries the inset: the mount point in `index.html` also has
    // `settings-update`, and padding both would double it.
    const paneRule = css.match(/\.settings-pane\.settings-update \{([^}]*)\}/)?.[1] ?? '';
    expect(paneRule).toContain('padding: var(--sp-4) var(--sp-5)');
    expect(paneRule).toContain('display: flex');
    expect(paneRule).toContain('flex-direction: column');
    expect(paneRule).toContain('gap: var(--sp-4)');
    expect(paneRule).toContain('max-width: 680px');

    const cardRule = css.match(/\.settings-card \{([^}]*)\}/)?.[1] ?? '';
    expect(cardRule).toContain('background: var(--bg-1)');
    expect(cardRule).toContain('border: 1px solid var(--line-1)');
    expect(cardRule).toContain('border-radius: var(--r-3)');
    expect(cardRule).toContain('padding: var(--sp-4)');

    // Zero raw colour: the settings block reads tokens only (a hex here is a theme-drift bug).
    const settings = css.slice(css.indexOf('settings pane'), css.indexOf('engine-badge'));
    expect(settings).not.toMatch(/#[0-9a-fA-F]{3,8}\b/);
    expect(settings).not.toMatch(/rgba?\(/);
  });
});
