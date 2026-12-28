/**
 * Page 6 — `update`: an honest sentence without a desktop shell instead of a disabled button wall, the desktop
 * bridge's own actions, write-through preferences and the theme segmented control.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { useState } from 'preact/hooks';

import { UpdateAppPage } from '../../src/settings/UpdateAppPage';
import type {
  DesktopAppReceipt,
  SettingsPorts,
  UpdatePreferences,
  UpdateSnapshot,
} from '../../src/settings/types';
import { harness, makeBridge, updateSnapshot } from './fixtures';
import {
  action, bodyText, button, click, flush, makeHost, mount, switchInput, text, toggle, unmount, within,
} from './dom';

let host: HTMLDivElement;

beforeEach(() => {
  host = makeHost();
});

afterEach(() => {
  unmount(host);
  vi.restoreAllMocks();
});

/** The installed edition: the shell is there, its updates are not. */
function installedSnapshot(): UpdateSnapshot {
  const base = updateSnapshot();
  return {
    ...base,
    status: { ...base.status, supported: false, desktop_app: { ...base.status!.desktop_app!, mode: 'installed' } },
  };
}

type Phase = 'started' | 'completed' | 'cancelled' | 'rejected' | 'failed';

/** The shell's answer to an update action or to an app request. */
function answered(id: string, phase: Phase, error_code: string | null = null, app = false): UpdateSnapshot {
  const base = updateSnapshot();
  const entry = { request_id: id, phase, error_code, at: '2026-12-13T03:00:00Z' };
  const desktop = base.status!.desktop_app!;
  return {
    ...base,
    status: {
      ...base.status,
      ...(app ? { desktop_app: { ...desktop, receipts: [{ ...entry, action: 'open_logs' } as DesktopAppReceipt] } }
        : { console_results: [{ ...entry, action: 'choose_local' }] }),
    },
  };
}

/** The request id the fixtures' save endpoint answers with. */
const ACK_ID = 'req-abcdef123456';

const SAVED_OFF: UpdatePreferences = { auto_update: true, auto_download: false, auto_apply_on_restart: false };

/**
 * `GET /status` with the desktop app's own receipt list. A save is only finished once the receipt
 * carrying the same `request_id` is here — never because the POST answered 202.
 */
function prefsSnapshot(options: {
  receipt?: { request_id: string; phase: DesktopAppReceipt['phase']; error_code?: string };
  saved?: UpdatePreferences;
  activity?: string;
  checkedAt?: string;
} = {}): UpdateSnapshot {
  const base = updateSnapshot();
  const app = base.status?.desktop_app;
  if (!app) return base;
  return {
    ...base,
    status: {
      ...base.status,
      activity: options.activity ?? base.status?.activity ?? null,
      checked_at: options.checkedAt ?? base.status?.checked_at ?? null,
      desktop_app: {
        ...app,
        receipts: options.receipt
          ? [{ action: 'save_update_preferences', at: '2026-12-13T03:00:00Z', ...options.receipt }, ...app.receipts]
          : app.receipts,
        update_preferences: options.saved
          ? { ...app.update_preferences, saved: options.saved }
          : app.update_preferences,
      },
    },
  };
}

/** The default snapshot already carries the matching completed receipt, like a fast desktop app. */
function completedSnapshot(saved: UpdatePreferences = SAVED_OFF): UpdateSnapshot {
  return prefsSnapshot({ receipt: { request_id: ACK_ID, phase: 'completed' }, saved });
}

function mountUpdate(options: {
  update?: UpdateSnapshot;
  preference?: 'dark' | 'light' | 'system';
  overrides?: Partial<SettingsPorts>;
} = {}) {
  const h = harness({ overrides: options.overrides });
  const bridge = makeBridge();
  const update = options.update ?? completedSnapshot();
  const onRefreshUpdate = vi.fn(async () => update);

  mount(host, (
    <UpdateAppPage
      data={{
        update,
        theme: { preference: options.preference ?? 'dark', resolved: options.preference === 'light' ? 'light' : 'dark' },
      }}
      loading={false}
      error={null}
      onRetry={() => undefined}
      active
      anchor={null}
      ports={h.ports}
      bridge={bridge}
      onRefreshUpdate={onRefreshUpdate}
    />
  ));

  return { ...h, bridge, onRefreshUpdate };
}

/** A page that really receives the shell's polled snapshots. */
function mountUpdateLive(options: { update?: UpdateSnapshot } = {}) {
  const h = harness();
  const bridge = makeBridge();
  const api: { push: (next: UpdateSnapshot) => void } = { push: () => undefined };

  function Host(): preact.JSX.Element {
    const [update, setUpdate] = useState<UpdateSnapshot>(() => options.update ?? completedSnapshot());
    api.push = setUpdate;
    return (
      <UpdateAppPage
        data={{ update, theme: { preference: 'dark', resolved: 'dark' } }}
        loading={false}
        error={null}
        onRetry={() => undefined}
        active
        anchor={null}
        ports={h.ports}
        bridge={bridge}
        onRefreshUpdate={async () => update}
      />
    );
  }

  mount(host, <Host />);
  return { ...h, bridge, push: (next: UpdateSnapshot) => api.push(next) };
}

describe('UpdateAppPage · without updates', () => {
  const offered = () => [...host.querySelectorAll('[data-action]')].map((node) => (node as HTMLElement).dataset.action)
    .filter((name) => name !== 'refresh-update');

  it('keeps only the theme in a browser', async () => {
    mountUpdate({ update: { status: null, descriptor: null, answered: true } });
    await flush();
    expect(bodyText(host)).toContain('当前页面不在桌面应用里');
    expect(offered()).toEqual([]);
    expect(within(host, '.segmented').textContent).toContain('跟随系统');
  });

  it('does not call silence a browser', async () => {
    mountUpdate({ update: { status: null, descriptor: null, answered: false } });
    await flush();
    expect(bodyText(host)).toContain('还没有读到更新状态');
  });

  it('opens the logs of the installed edition and offers no updates or preferences', async () => {
    mountUpdate({ update: installedSnapshot() });
    await flush();
    expect(bodyText(host)).toContain('安装版不支持应用内更新');
    expect(offered()).toEqual(['open-logs']);
  });
});

describe('UpdateAppPage · actions', () => {
  it('runs the descriptor’s primary action and refreshes afterwards', async () => {
    const h = mountUpdate();
    await flush();

    expect(bodyText(host)).toContain('当前 1.0.3');
    expect(bodyText(host)).toContain('有新版本可用');

    click(action(host, 'update-download'));
    await flush();

    expect(h.calls.runUpdateAction).toHaveBeenCalledWith('download', expect.objectContaining({ action: 'download' }));
    expect(h.onRefreshUpdate).toHaveBeenCalledTimes(1);
  });

  it.each([
    ['completed', null, '已打开日志目录'],
    ['failed', 'open_logs_failed', '无法打开日志目录'],
    ['started', null, '等待桌面应用处理'],
  ] as const)('says what became of the log directory: %s', async (phase, code, message) => {
    const h = mountUpdate({ update: answered('req-3', phase, code, true) });
    await flush();

    click(action(host, 'open-logs'));
    await flush();

    expect(h.calls.openLogDir).toHaveBeenCalledTimes(1);
    expect(bodyText(host)).toContain(message);
  });

  it.each([
    ['started', null, '请在系统窗口中选择文件并确认升级'],
    ['cancelled', null, '已取消，没有任何改动'],
    ['rejected', 'update_busy', '正在处理另一个更新操作'],
  ] as const)('follows a local file to its receipt: %s', async (phase, code, message) => {
    const h = mountUpdate({ update: answered('req-2', phase, code) });
    await flush();

    click(action(host, 'update-choose-local'));
    click(action(host, 'update-choose-local'));
    await flush();

    expect(h.calls.runUpdateAction.mock.calls).toEqual([['choose_local', null]]);
    expect(bodyText(host)).toContain(message);
    expect(action(host, 'update-choose-local').disabled).toBe(phase === 'started');
  });

  it('shows a refusal of the request itself', async () => {
    mountUpdate({ overrides: { runUpdateAction: vi.fn(async () => ({ ok: false, message: '操作过于频繁，请稍后再试' })) as never } });
    await flush();
    click(action(host, 'update-check'));
    await flush();
    expect(text(host, '[role="alert"]')).toBe('操作过于频繁，请稍后再试');
  });
});

describe('UpdateAppPage · preferences', () => {
  it('enables 保存偏好 only when a switch differs from the saved value', async () => {
    const h = mountUpdate();
    await flush();

    expect(action(host, 'save-update-preferences').disabled).toBe(true);

    toggle(switchInput(host, '自动下载更新'), true);
    await flush();
    expect(action(host, 'save-update-preferences').disabled).toBe(false);

    click(action(host, 'save-update-preferences'));
    await flush();

    expect(h.calls.saveUpdatePreferences).toHaveBeenCalledWith({
      auto_update: true,
      auto_download: true,
      auto_apply_on_restart: false,
    });
    expect(bodyText(host)).toContain('已保存更新偏好');
    expect(h.bridge.announce).toHaveBeenCalledWith('更新偏好已保存');
  });

  it('explains that saved and effective preferences disagree', async () => {
    mountUpdate();
    await flush();

    expect(bodyText(host)).toContain('重启桌面应用后才会全部生效');
    expect(bodyText(host)).toContain('当前生效：自动检查更新、自动下载更新');
  });

  it('lists what the desktop app did with the last requests', async () => {
    mountUpdate();
    await flush();

    const receipts = within(host, '.swb-receipts');
    expect(receipts.textContent).toContain('保存偏好');
    expect(receipts.textContent).toContain('已完成');
    expect(receipts.textContent).toContain('req-0000…');
  });
});

describe('UpdateAppPage · appearance', () => {
  it('applies a theme immediately and marks the current one pressed', async () => {
    const h = mountUpdate();
    await flush();

    const group = within(host, '.segmented');
    const light = Array.from(group.querySelectorAll('button')).find((node) => node.textContent === '浅色') as HTMLButtonElement;
    expect(light.getAttribute('aria-pressed')).toBe('false');

    click(light);
    await flush();

    expect(h.calls.setThemePreference).toHaveBeenCalledWith('light');
    expect(bodyText(host)).toContain('当前渲染：深色');
  });

  it('soils nothing: switching the theme is not a dirty edit', async () => {
    const h = mountUpdate({ preference: 'dark' });
    await flush();

    click(Array.from(within(host, '.segmented').querySelectorAll('button'))
      .find((node) => node.textContent === '跟随系统') as HTMLButtonElement);
    await flush();

    expect(h.calls.setThemePreference).toHaveBeenCalledWith('system');
    expect(h.bridge.setDirty).not.toHaveBeenCalledWith(true);
  });
});

describe('UpdateAppPage · receipts decide the save', () => {
  it('does not treat a receipt for another request as this save', async () => {
    const saveUpdatePreferences = vi.fn(async () => ({ request_id: 'req-pending-1' }));
    mountUpdate({
      update: prefsSnapshot({ receipt: { request_id: 'req-other-999999', phase: 'completed' } }),
      overrides: { saveUpdatePreferences: saveUpdatePreferences as never },
    });
    await flush();

    toggle(switchInput(host, '自动下载更新'), true);
    await flush();
    click(action(host, 'save-update-preferences'));
    await flush();

    expect(saveUpdatePreferences).toHaveBeenCalledTimes(1);
    // 202 alone is not saved: the button still waits for its own receipt.
    expect(text(host, '[data-action="save-update-preferences"]')).toContain('正在保存');
    expect(bodyText(host)).not.toContain('已保存更新偏好');
    expect(switchInput(host, '自动下载更新').checked).toBe(true);
  });

  it.each([
    ['rejected', 'preference_store_failed'],
    ['failed', 'write_denied'],
  ] as const)('shows a %s receipt with its error code and keeps the draft', async (phase, code) => {
    mountUpdate({
      update: prefsSnapshot({ receipt: { request_id: ACK_ID, phase, error_code: code }, saved: SAVED_OFF }),
    });
    await flush();

    toggle(switchInput(host, '自动下载更新'), true);
    await flush();
    click(action(host, 'save-update-preferences'));
    await flush();

    expect(bodyText(host)).toContain(code);
    // The draft is retained so one click retries exactly what was asked for.
    expect(switchInput(host, '自动下载更新').checked).toBe(true);
    expect(action(host, 'save-update-preferences').disabled).toBe(false);
  });

  it('takes part in the dirty contract without waiting for the next poll', async () => {
    const h = mountUpdate();
    await flush();

    expect(h.bridge.setDirty).toHaveBeenLastCalledWith(false);
    toggle(switchInput(host, '自动下载更新'), true);
    await flush();

    expect(h.bridge.setDirty).toHaveBeenLastCalledWith(true);
  });

  it('never lets a polled activity change overwrite unsaved toggles', async () => {
    const h = mountUpdateLive();
    await flush();

    toggle(switchInput(host, '自动下载更新'), true);
    await flush();

    h.push(prefsSnapshot({ activity: 'checking', checkedAt: '2026-12-13T03:30:00Z' }));
    await flush();

    expect(switchInput(host, '自动下载更新').checked).toBe(true);
    expect(action(host, 'save-update-preferences').disabled).toBe(false);
  });
});

describe('UpdateAppPage · offer and skip parity', () => {
  function offerSnapshot(): UpdateSnapshot {
    const base = updateSnapshot();
    return {
      ...base,
      descriptor: {
        ...base.descriptor!,
        skippedVersions: ['0.9.0', '1.0.0'],
        secondaryAvailable: {
          version: '1.0.5',
          download: { label: '下载 1.0.5', enabled: true, action: 'download', version: '1.0.5' },
          skip: { label: '跳过 1.0.5', enabled: true, action: 'skip_version', version: '1.0.5' },
        },
      },
    };
  }

  it('renders the secondary skip action beside its download action', async () => {
    const h = mountUpdate({ update: offerSnapshot() });
    await flush();

    expect(button(host, '下载 1.0.5')).toBeTruthy();
    click(button(host, '跳过 1.0.5'));
    await flush();

    expect(h.calls.runUpdateAction).toHaveBeenCalledWith('skip_version', expect.objectContaining({ version: '1.0.5' }));
  });

  it('lists the skipped versions themselves and offers 全部恢复', async () => {
    const h = mountUpdate({ update: offerSnapshot() });
    await flush();

    expect(within(host, '.swb-skipped').textContent).toBe('0.9.0');
    expect(bodyText(host)).toContain('1.0.0');
    click(action(host, 'restore-skipped'));
    await flush();

    expect(h.calls.runUpdateAction).toHaveBeenCalledWith('clear_skipped_versions', null);
  });

  it('paints the theme control with the tokenized segmented border', async () => {
    mountUpdate();
    await flush();

    expect(within(host, '.segmented').className.split(/\s+/)).toContain('swb-seg');
  });
});
