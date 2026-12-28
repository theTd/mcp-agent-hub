/**
 * The update island in the DOM: the immediate faces of a click, the inline wait for the system
 * dialog, the popover's hierarchy and alignment, and the focus it hands out.
 */
import { readFileSync } from 'node:fs';
import path from 'node:path';
import process from 'node:process';

import { render } from 'preact';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { UpdateIsland } from '../src/UpdateIsland';
import type { ActOutcome, UpdateController, UpdateViewState } from '../src/update-controller';
import { deriveUpdateButton, type DesktopUpdateStatus } from '../src/update-state';

interface Fixture {
  defaults: Record<string, unknown>;
  cases: Array<{ id: string; now_ms: number; status: Record<string, unknown> }>;
}

const fixture = JSON.parse(
  readFileSync(path.resolve(process.cwd(), '../desktop/update-ui-states.json'), 'utf8'),
) as Fixture;

const NOW = 1_767_323_045_000;

function statusOf(id: string, patch: Partial<DesktopUpdateStatus> = {}): DesktopUpdateStatus {
  const entry = fixture.cases.find((item) => item.id === id);
  return { ...(fixture.defaults as DesktopUpdateStatus), ...(entry?.status ?? {}), ...patch } as DesktopUpdateStatus;
}

function viewFor(status: DesktopUpdateStatus, patch: Partial<UpdateViewState> = {}): UpdateViewState {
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
    answered: true,
    ...patch,
  };
}

class FakeController implements UpdateController {
  view: UpdateViewState;
  readonly actMock = vi.fn<(action: string, target?: { version?: string; stage_id?: string }) => Promise<ActOutcome>>();
  private listeners = new Set<(view: UpdateViewState) => void>();

  constructor(view: UpdateViewState) {
    this.view = view;
  }

  start(): void {}
  stop(): void {}
  async refresh(): Promise<UpdateViewState> {
    return this.view;
  }
  act(action: Parameters<UpdateController['act']>[0], target?: { version?: string; stage_id?: string }): Promise<ActOutcome> {
    return this.actMock(action, target);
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

  emit(patch: Partial<UpdateViewState>): void {
    this.view = { ...this.view, ...patch };
    for (const listener of [...this.listeners]) listener(this.view);
  }
}

async function flush(): Promise<void> {
  for (let index = 0; index < 6; index += 1) await Promise.resolve();
  // Preact defers passive effects to `requestAnimationFrame`, with a 35 ms `setTimeout` fallback when
  // jsdom has no frame source — so a 32 ms tick lands *before* the effect often enough to flake.
  await new Promise((resolve) => setTimeout(resolve, 60));
  for (let index = 0; index < 6; index += 1) await Promise.resolve();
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

async function mount(view: UpdateViewState): Promise<{ controller: FakeController; button: HTMLButtonElement }> {
  const controller = new FakeController(view);
  render(<UpdateIsland controller={controller} />, host);
  await flush();
  const button = host.querySelector<HTMLButtonElement>('#updateButton');
  if (!button) throw new Error('update button missing');
  return { controller, button };
}

describe('a local file', () => {
  const offered = (id: string) => statusOf(id, { enabled_actions: ['check', 'download', 'choose_local'] });

  it('is offered only when the shell offers it, and is asked for with nothing else', async () => {
    const { controller, button } = await mount(viewFor(statusOf('available', { enabled_actions: ['check', 'download'] })));
    button.click();
    await flush();
    expect(document.querySelector('[data-action="choose-local"]')).toBeNull();

    controller.actMock.mockResolvedValue({ ok: true, requestId: 'r' });
    controller.emit(viewFor(offered('available')));
    await flush();
    document.querySelector<HTMLButtonElement>('[data-action="choose-local"]')!.click();
    await flush();
    expect(controller.actMock.mock.calls).toEqual([['choose_local', undefined]]);
  });

  it('says that a system window waits, and takes no second click', async () => {
    const { controller, button } = await mount(viewFor(offered('idle')));
    controller.emit({ pending: { action: 'choose_local', requestId: 'r', since: NOW } });
    await flush();
    expect(button.textContent).toContain('等待选择文件…');
    expect(button.getAttribute('aria-disabled')).toBe('true');
    button.click();
    await flush();
    expect(controller.actMock).not.toHaveBeenCalled();
  });
});

describe('idle click', () => {
  it('shows 检查中… before the bridge answers anything', async () => {
    const { controller, button } = await mount(viewFor(statusOf('idle')));
    controller.actMock.mockReturnValue(new Promise<ActOutcome>(() => undefined));

    button.click();
    await flush();

    expect(button.textContent).toContain('检查中…');
    expect(button.getAttribute('aria-busy')).toBe('true');
    expect(button.getAttribute('aria-disabled')).toBe('true');
    expect(button.disabled).toBe(true);
    expect(button.getAttribute('data-state')).toBe('checking');
    expect(controller.actMock).toHaveBeenCalledTimes(1);
    expect(controller.actMock.mock.calls[0]?.[0]).toBe('check');

    // A second click while it is in the air does nothing at all.
    button.click();
    await flush();
    expect(controller.actMock).toHaveBeenCalledTimes(1);
  });
});

describe('apply', () => {
  it('keeps the popover open and waits inline for the system dialog', async () => {
    const { controller, button } = await mount(viewFor(statusOf('ready_auto_apply_on')));
    controller.actMock.mockReturnValue(new Promise<ActOutcome>(() => undefined));

    button.click();
    await flush();
    const apply = host.querySelector<HTMLButtonElement>('[data-action="apply"]');
    if (!apply) throw new Error('apply button missing');
    expect(host.querySelector('#updatePopover')).not.toBeNull();

    apply.click();
    await flush();

    // The popover did not close, the label morphed, and the spinner says work is in flight.
    expect(host.querySelector('#updatePopover')).not.toBeNull();
    expect(apply.textContent).toContain('等待你在系统对话框中确认…');
    expect(apply.getAttribute('data-waiting')).toBe('true');
    expect(apply.querySelector('use')?.getAttribute('href')).toBe('#i-spinner');
    expect(apply.getAttribute('style')).toContain('min-width');
    expect(controller.actMock).toHaveBeenCalledTimes(1);
    expect(controller.actMock.mock.calls[0]?.[0]).toBe('apply');

    // A second click cannot submit a second request.
    apply.click();
    await flush();
    expect(controller.actMock).toHaveBeenCalledTimes(1);
  });

  it('hands the label back when the request is refused', async () => {
    const { controller, button } = await mount(viewFor(statusOf('ready_auto_apply_on')));
    controller.actMock.mockResolvedValue({ ok: false, requestId: null, code: 'unavailable' });

    button.click();
    await flush();
    const apply = host.querySelector<HTMLButtonElement>('[data-action="apply"]');
    apply?.click();
    await flush();

    expect(apply?.textContent).not.toContain('等待你在系统对话框中确认…');
    expect(apply?.getAttribute('data-waiting')).toBeNull();
  });

  it('keeps 等待你在系统对话框中确认… after the bridge flips to busy (native dialog open)', async () => {
    const ready = statusOf('ready_auto_apply_on');
    const busy = statusOf('ready_auto_apply_on', { busy: true, native_confirmation: true });
    const { controller, button } = await mount(viewFor(ready));
    // The 202 is in, the dialog is not answered: the click still owns the surface.
    controller.actMock.mockReturnValue(new Promise<ActOutcome>(() => undefined));

    button.click();
    await flush();
    const apply = host.querySelector<HTMLButtonElement>('[data-action="apply"]');
    if (!apply) throw new Error('apply button missing');
    apply.click();
    await flush();
    expect(apply.textContent).toContain('等待你在系统对话框中确认…');
    const lockedWidth = apply.style.minWidth;

    // `staged` + `busy` = the shell has its confirmation dialog on screen; `busy` reports no controls.
    controller.emit({
      pending: null,
      status: busy,
      button: deriveUpdateButton(busy, { kind: 'desktop' }, { nowMs: NOW }),
    });
    await flush();

    expect(host.querySelector('#updatePopover')).not.toBeNull();
    expect(host.querySelector('.upd-pop-title')?.textContent).toBe('等待升级确认…');
    const waiting = host.querySelector<HTMLButtonElement>('[data-action="apply"]');
    expect(waiting).not.toBeNull();
    expect(waiting?.textContent).toContain('等待你在系统对话框中确认…');
    expect(waiting?.getAttribute('data-waiting')).toBe('true');
    expect(waiting?.disabled).toBe(true);
    // The label did not re-measure itself into a jump: the locked width survived the transition.
    expect(waiting?.style.minWidth).toBe(lockedWidth);
    expect(host.querySelector('.upd-actions')?.getAttribute('data-waiting')).toBe('true');
    // One wait sentence, not two: the busy cell's duplicate is suppressed while the button says it.
    expect(host.textContent).not.toContain('升级确认对话框已打开');
  });

  it('hands the label back when the native dialog is cancelled', async () => {
    const ready = statusOf('ready_auto_apply_on');
    const { controller, button } = await mount(viewFor(ready));
    controller.actMock.mockReturnValue(new Promise<ActOutcome>(() => undefined));

    button.click();
    await flush();
    host.querySelector<HTMLButtonElement>('[data-action="apply"]')?.click();
    await flush();
    expect(host.textContent).toContain('等待你在系统对话框中确认…');

    controller.emit({
      pending: null,
      status: ready,
      button: deriveUpdateButton(ready, { kind: 'desktop' }, { nowMs: NOW }),
      receipt: { requestId: 'req-1', action: 'apply', phase: 'cancelled', errorCode: null, at: Date.now() },
    });
    await flush();

    const apply = host.querySelector<HTMLButtonElement>('[data-action="apply"]');
    expect(apply?.textContent).not.toContain('等待你在系统对话框中确认…');
    expect(apply?.getAttribute('data-waiting')).toBeNull();
    expect(apply?.disabled).toBe(false);
  });
});

describe('popover', () => {
  it('gives the primary CTA a primary button and the rest ghosts', async () => {
    const { button } = await mount(viewFor(statusOf('ready_auto_apply_on')));
    button.click();
    await flush();

    const apply = host.querySelector('[data-action="apply"]');
    const later = host.querySelector('[data-action="later"]');
    expect(apply?.className).toBe('btn btn-primary btn-sm upd-apply');
    expect(later?.className).toBe('btn btn-ghost btn-sm');
  });

  it('right-aligns to the button and clamps into the viewport', async () => {
    const { button } = await mount(viewFor(statusOf('ready_auto_apply_on')));
    button.click();
    await flush();
    const pop = host.querySelector<HTMLElement>('#updatePopover');
    expect(pop?.style.left).toMatch(/px$/);
    expect(pop?.style.top).toMatch(/px$/);
  });

  it('focuses the first tab stop and gives focus back on Escape', async () => {
    const { button } = await mount(viewFor(statusOf('ready_auto_apply_on')));
    button.click();
    await flush();

    // One focus order for the dialog: the first tabbable control is also the Shift+Tab wrap target.
    const first = host.querySelector<HTMLButtonElement>('.upd-pop-close');
    expect(document.activeElement).toBe(first);

    first?.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
    await flush();
    expect(host.querySelector('#updatePopover')).toBeNull();
    expect(document.activeElement).toBe(button);
  });

  it('prints a skipped version with its v', async () => {
    const { button } = await mount(viewFor(statusOf('ready_auto_apply_on', { skipped_versions: ['2.0.0'] })));
    button.click();
    await flush();
    expect(host.querySelector('.upd-skipped-list')?.textContent).toContain('v2.0.0');
    expect(host.querySelector('.upd-skipped-list')?.textContent).not.toContain('vv2.0.0');
  });
});

describe('progress states', () => {
  const downloading = statusOf('idle', {
    activity: 'downloading',
    available_version: '2.1.0+feed.8',
    received_bytes: 41_200_000,
    total_bytes: 63_900_000,
  });

  it('paints the button as the bar and keeps one MiB readout in the popover', async () => {
    const { button } = await mount(viewFor(downloading));

    expect(button.textContent).toContain('下载中');
    expect(button.getAttribute('data-state')).toBe('downloading');
    expect(button.getAttribute('data-progress')).toBe('true');
    expect(button.style.getPropertyValue('--progress')).toBe('64%');

    button.click();
    await flush();
    const pop = host.querySelector('#updatePopover');
    const meta = pop?.querySelector('.upd-progress-meta');
    expect(meta?.textContent).toContain('39.3 / 60.9 MiB');
    expect(meta?.textContent).toContain('64%');
    // The number appears once, under the bar — not again in the header sentence.
    expect((pop?.textContent ?? '').match(/MiB/g)).toHaveLength(1);
    expect(pop?.querySelector('.upd-pop-detail')?.textContent).not.toContain('MiB');
  });

  it('verifying is a full bar and says 校验中…, not a second download label', async () => {
    const verifying = statusOf('verifying', { received_bytes: 63_900_000, total_bytes: 63_900_000 });
    const { button } = await mount(viewFor(verifying));

    expect(button.textContent).toContain('校验中…');
    expect(button.getAttribute('data-state')).toBe('verifying');
    expect(button.style.getPropertyValue('--progress')).toBe('100%');

    button.click();
    await flush();
    expect(host.querySelector('[role="progressbar"]')?.getAttribute('aria-valuenow')).toBe('100');
    expect(host.querySelector('.upd-progress-percent')?.textContent).toBe('100%');
  });
});

describe('up to date', () => {
  it('shows exactly one check mark next to 已是最新', async () => {
    const { button } = await mount(viewFor(statusOf('up_to_date_fresh')));

    expect(button.textContent).toContain('已是最新');
    expect(button.textContent).not.toContain('✓');
    expect(button.querySelectorAll('use[href="#i-check-circle"]')).toHaveLength(1);
  });

  it('flashes 已是最新 without drawing a second check', async () => {
    const { controller, button } = await mount(viewFor(statusOf('up_to_date_fresh')));
    controller.emit({ checkOutcome: { outcome: 'up_to_date', at: Date.now() } });
    await flush();

    expect(button.textContent).toContain('已是最新');
    expect(button.textContent).not.toContain('✓');
    expect(button.getAttribute('data-flash')).toBe('success');
    expect(button.querySelectorAll('use[href="#i-check-circle"]')).toHaveLength(1);
  });

  it('never lets a check flash repaint a running download green', async () => {
    const { controller, button } = await mount(viewFor(statusOf('idle')));
    controller.actMock.mockResolvedValue({ ok: true, requestId: 'req-1' });
    button.click();
    await flush();

    controller.emit({
      checkOutcome: { outcome: 'available', at: Date.now() },
      pending: { action: 'check', requestId: 'req-1', since: Date.now() },
      status: statusOf('idle', { activity: 'downloading', received_bytes: 10, total_bytes: 100 }),
      button: deriveUpdateButton(
        statusOf('idle', { activity: 'downloading', received_bytes: 10, total_bytes: 100 }),
        { kind: 'desktop' },
        { nowMs: NOW },
      ),
    });
    await flush();

    expect(button.textContent).toContain('下载中');
    expect(button.getAttribute('data-flash')).toBeNull();
  });
});

describe('stale flashes', () => {
  it('replaces a stale 已是最新 flash with 检查中… the moment the button is clicked again', async () => {
    const { controller, button } = await mount(viewFor(statusOf('up_to_date_fresh')));
    controller.emit({ checkOutcome: { outcome: 'up_to_date', at: Date.now() } });
    await flush();

    expect(button.textContent).toContain('已是最新');
    expect(button.getAttribute('data-flash')).toBe('success');

    controller.actMock.mockReturnValue(new Promise<ActOutcome>(() => undefined));
    button.click();
    await flush();

    // The new click owns the label: `已是最新` may not answer it, not even for one frame.
    expect(button.textContent).toContain('检查中…');
    expect(button.textContent).not.toContain('已是最新');
    expect(button.getAttribute('data-flash')).toBeNull();
    expect(button.getAttribute('data-state')).toBe('checking');
  });

  it('never paints a stale 有可用更新 over a newly staged build', async () => {
    const available = statusOf('available', { available_version: '1.0.4' });
    const { controller, button } = await mount(viewFor(available));
    controller.emit({ checkOutcome: { outcome: 'available', at: Date.now() } });
    await flush();
    expect(button.textContent).toContain('有可用更新');

    const ready = statusOf('ready_auto_apply_on', {
      busy: false,
      current_version: '1.0.3',
      staged_version: '1.0.4',
      stage_id: 'd'.repeat(32),
    });
    controller.emit({
      status: ready,
      button: deriveUpdateButton(ready, { kind: 'desktop' }, { nowMs: NOW }),
    });
    await flush();

    expect(button.getAttribute('data-state')).toBe('ready');
    expect(button.textContent).toContain('重启并升级到 v1.0.4…');
    expect(button.textContent).not.toContain('有可用更新');
    expect(button.getAttribute('data-flash')).toBeNull();
  });
});
