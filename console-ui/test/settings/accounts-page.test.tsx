/** Accounts page: pool/routing controls plus managed account login, re-auth and deletion (Q7). */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { AccountsPage, useAccounts } from '../../src/settings/AccountsPage';
import type { AccountState, DesktopAppInfo, DesktopAppReceipt, SettingsPorts, UpdateSnapshot } from '../../src/settings/types';
import { harness, updateSnapshot } from './fixtures';
import { action, all, bodyText, click, flush, makeHost, mount, text, unmount } from './dom';

let host: HTMLDivElement;

beforeEach(() => {
  host = makeHost();
});

afterEach(() => {
  unmount(host);
  vi.restoreAllMocks();
});

function accountState(patch: Partial<AccountState> = {}): AccountState {
  return {
    manageable: true,
    accounts: [
      { id: 'codex-main', engine: 'codex', name: '工作账号', status: 'ready', managed: true },
      { id: 'codex-new', engine: 'codex', name: '新账号', status: 'new', managed: true },
      { id: 'agy-main', engine: 'agy', name: 'Antigravity 主号', status: 'ready', managed: true },
    ],
    bindings: { agy: {}, codex: { 'gpt-5.1': 'codex-main' } },
    pools: { agy: [], codex: ['codex-main'] },
    policies: { agy: {}, codex: {} },
    weights: { agy: {}, codex: { 'codex-main': 1 } },
    usage: { agy: {}, codex: {} },
    ...patch,
  };
}

function desktopInfo(patch: Partial<DesktopAppInfo> = {}): DesktopAppInfo {
  return {
    ...updateSnapshot().status!.desktop_app!,
    can_login_accounts: true,
    receipts: [],
    ...patch,
  };
}

function snapshotWithDesktop(desktop: DesktopAppInfo | null): UpdateSnapshot {
  const base = updateSnapshot();
  return { ...base, status: { ...base.status!, desktop_app: desktop } };
}

function mountAccounts(options: {
  state?: AccountState;
  desktop?: DesktopAppInfo | null;
  overrides?: Partial<SettingsPorts>;
} = {}) {
  const accountsPort = vi.fn(async (_op?: unknown): Promise<AccountState> => options.state ?? accountState());
  const readUpdate = vi.fn(async (): Promise<UpdateSnapshot> => snapshotWithDesktop(
    options.desktop === undefined ? desktopInfo() : options.desktop,
  ));
  let listener: ((update: UpdateSnapshot) => void) | null = null;
  const watchUpdate = vi.fn((fn: (update: UpdateSnapshot) => void) => {
    listener = fn;
    return () => { listener = null; };
  });
  const h = harness({ overrides: { accounts: accountsPort, readUpdate, watchUpdate, ...options.overrides } });

  function Page(): preact.JSX.Element {
    const accounts = useAccounts(accountsPort as SettingsPorts['accounts'], true);
    return <AccountsPage accounts={accounts} models={() => undefined} ports={h.ports} />;
  }

  mount(host, <Page />);
  return {
    ...h,
    accountsPort,
    readUpdate,
    watchUpdate,
    pushDesktop(desktop: DesktopAppInfo | null) {
      listener?.(snapshotWithDesktop(desktop));
    },
  };
}

function section(engine: 'Codex' | 'Antigravity'): HTMLElement {
  const hit = all<HTMLElement>(host, 'section.swb-accounts').find((node) => node.getAttribute('aria-label') === engine);
  if (!hit) throw new Error(`missing accounts section: ${engine}`);
  return hit;
}

function entry(engine: 'Codex' | 'Antigravity', name: string): HTMLElement {
  const hit = all<HTMLElement>(section(engine), '.swb-account-entry')
    .find((node) => node.querySelector('.swb-account-name')?.textContent === name);
  if (!hit) throw new Error(`missing account entry: ${name}`);
  return hit;
}

describe('AccountsPage · delete managed account (Q7)', () => {
  it('requires a second click, sends delete and keeps bound or pooled accounts locked', async () => {
    const view = mountAccounts();
    await flush();

    // codex-main is bound to gpt-5.1 and pooled: the delete button is disabled with a clear reason.
    const boundDelete = entry('Codex', '工作账号').querySelector<HTMLButtonElement>('[data-action="delete-account"]')!;
    expect(boundDelete.disabled).toBe(true);
    expect(boundDelete.title).toBe('请先解除下方的模型绑定');
    expect(boundDelete.textContent).toBe('删除账号');

    // codex-new is unbound and out of the pool: first click arms, second click deletes.
    const entryNode = entry('Codex', '新账号');
    const del = entryNode.querySelector<HTMLButtonElement>('[data-action="delete-account"]')!;
    expect(del.disabled).toBe(false);
    click(del);
    await flush();
    expect(del.textContent).toBe('确认删除?');
    expect(view.accountsPort).not.toHaveBeenCalledWith(expect.objectContaining({ action: 'delete' }));
    click(del);
    await flush();
    expect(view.accountsPort).toHaveBeenCalledWith({ engine: 'codex', account: 'codex-new', action: 'delete' });
  });

  it('locks out deletion when the Hub cannot manage accounts', async () => {
    mountAccounts({ state: accountState({ manageable: false }) });
    await flush();
    const del = entry('Codex', '新账号').querySelector<HTMLButtonElement>('[data-action="delete-account"]')!;
    expect(del.disabled).toBe(true);
    expect(del.title).toBe('当前 Hub 还不支持在这里添加账号和解除冷却');
  });
});

describe('AccountsPage · login and re-auth (Q7)', () => {
  it('opens the desktop login window for a managed account and tracks the receipt until it completes', async () => {
    const loginAccount = vi.fn(async (_id: string) => ({ requestId: 'req-login-000000001' }));
    const view = mountAccounts({ overrides: { loginAccount } });
    await flush();

    const fresh = entry('Codex', '新账号');
    const loginButton = fresh.querySelector<HTMLButtonElement>('[data-action="account-login"]')!;
    expect(loginButton.textContent).toBe('登录');
    expect(loginButton.title).toBe('在桌面应用里打开登录窗口');
    click(loginButton);
    await flush();
    expect(loginAccount).toHaveBeenCalledWith('codex-new');
    expect(text(entry('Codex', '新账号'), '.swb-account-login')).toBe('已打开登录窗口，请在弹出的窗口里完成登录…');
    // Button is disabled while the login is in flight.
    expect(entry('Codex', '新账号').querySelector<HTMLButtonElement>('[data-action="account-login"]')!.disabled).toBe(true);

    const callsBeforeReceipt = view.accountsPort.mock.calls.length;
    // An unrelated receipt does not settle this account's login.
    view.pushDesktop(desktopInfo({
      receipts: [{ request_id: 'req-other-0000000001', action: 'open_logs', phase: 'completed', at: '2026-12-30T01:00:00Z' }],
    }));
    await flush();
    expect(view.accountsPort.mock.calls.length).toBe(callsBeforeReceipt);
    expect(text(entry('Codex', '新账号'), '.swb-account-login')).toBe('已打开登录窗口，请在弹出的窗口里完成登录…');

    view.pushDesktop(desktopInfo({
      receipts: [{
        request_id: 'req-login-000000001', action: 'account_login', phase: 'completed', at: '2026-12-30T01:01:00Z',
      }],
    }));
    await flush();
    expect(view.accountsPort.mock.calls.length).toBeGreaterThan(callsBeforeReceipt);
    expect(text(entry('Codex', '新账号'), '.swb-account-login')).toBe('登录完成，账号状态已刷新');
  });

  it('polls for the login receipt itself when passive desktop checks are inactive (supported: false)', async () => {
    vi.useFakeTimers();
    try {
      let receipts: DesktopAppReceipt[] = [];
      const readUpdate = vi.fn(async (): Promise<UpdateSnapshot> => {
        const base = updateSnapshot();
        return {
          ...base,
          status: { ...base.status!, supported: false, desktop_app: desktopInfo({ receipts }) },
        };
      });
      // The installed build schedules no passive status poll: this listener is registered but never called.
      const watchUpdate = vi.fn((_listener: (update: UpdateSnapshot) => void) => () => undefined);
      const loginAccount = vi.fn(async (_id: string) => ({ requestId: 'req-login-poll-0001' }));
      const view = mountAccounts({ overrides: { readUpdate, watchUpdate, loginAccount } });
      await vi.advanceTimersByTimeAsync(300);
      expect(readUpdate).toHaveBeenCalledTimes(1);
      expect(watchUpdate).toHaveBeenCalledTimes(1);

      click(entry('Codex', '新账号').querySelector<HTMLButtonElement>('[data-action="account-login"]')!);
      await vi.advanceTimersByTimeAsync(300);
      expect(loginAccount).toHaveBeenCalledWith('codex-new');
      expect(text(entry('Codex', '新账号'), '.swb-account-login')).toBe('已打开登录窗口，请在弹出的窗口里完成登录…');
      // Nothing passive arrived and no poll is due before one second.
      expect(readUpdate).toHaveBeenCalledTimes(1);

      receipts = [{
        request_id: 'req-login-poll-0001', action: 'account_login', phase: 'completed', at: '2026-12-30T01:01:00Z',
      }];
      const accountsBefore = view.accountsPort.mock.calls.length;
      await vi.advanceTimersByTimeAsync(1000);
      await vi.advanceTimersByTimeAsync(300);
      expect(readUpdate.mock.calls.length).toBeGreaterThan(1);
      expect(view.accountsPort.mock.calls.length).toBeGreaterThan(accountsBefore);
      expect(text(entry('Codex', '新账号'), '.swb-account-login')).toBe('登录完成，账号状态已刷新');

      // Once the terminal receipt is seen, the polling loop stops for good.
      const pollsAfterSettle = readUpdate.mock.calls.length;
      await vi.advanceTimersByTimeAsync(4000);
      expect(readUpdate.mock.calls.length).toBe(pollsAfterSettle);
    } finally {
      vi.useRealTimers();
    }
  });

  it('shows a ready account as 重新授权 and reports a failed receipt with its reason', async () => {
    const loginAccount = vi.fn(async (_id: string) => ({ requestId: 'req-login-000000002' }));
    const view = mountAccounts({ overrides: { loginAccount } });
    await flush();

    const ready = entry('Codex', '工作账号');
    const button = ready.querySelector<HTMLButtonElement>('[data-action="account-login"]')!;
    expect(button.textContent).toBe('重新授权');
    expect(button.title).toBe('重新打开登录窗口，授权这个账号');
    click(button);
    await flush();
    expect(loginAccount).toHaveBeenCalledWith('codex-main');

    view.pushDesktop(desktopInfo({
      receipts: [{
        request_id: 'req-login-000000002', action: 'account_login', phase: 'failed', at: '2026-12-30T01:02:00Z',
        error_code: 'account_login_failed',
      }],
    }));
    await flush();
    const message = text(entry('Codex', '工作账号'), '.swb-account-login');
    expect(message).toBe('登录没有完成，请重试');
    expect(entry('Codex', '工作账号').querySelector('.swb-account-login')!.className).toContain('is-danger');
  });

  it('reports a desktop request that could not be started', async () => {
    const loginAccount = vi.fn(async () => { throw new Error('桌面应用正在处理另一个请求，请稍后再试'); });
    mountAccounts({ overrides: { loginAccount } });
    await flush();
    click(entry('Codex', '新账号').querySelector<HTMLButtonElement>('[data-action="account-login"]')!);
    await flush();
    expect(text(entry('Codex', '新账号'), '.swb-account-login')).toBe('桌面应用正在处理另一个请求，请稍后再试');
  });

  it('keeps the CLI fallback hint on headless Hubs without ever calling the desktop bridge', async () => {
    const loginAccount = vi.fn(async (_id: string) => ({ requestId: 'req-never' }));
    mountAccounts({ desktop: desktopInfo({ can_login_accounts: false }), overrides: { loginAccount } });
    await flush();

    // Managed new accounts show the fallback command right away.
    const fresh = entry('Codex', '新账号');
    expect(bodyText(fresh)).toContain('hub account login --profile');
    expect(bodyText(fresh)).toContain('--account codex-new');

    // A ready account hides it until asked; clicking 登录/重新授权 toggles the hint instead of calling desktop.
    const ready = entry('Codex', '工作账号');
    expect(bodyText(ready)).not.toContain('hub account login --profile');
    const button = ready.querySelector<HTMLButtonElement>('[data-action="account-login"]')!;
    expect(button.title).toBe('查看登录命令');
    click(button);
    await flush();
    expect(loginAccount).not.toHaveBeenCalled();
    expect(bodyText(entry('Codex', '工作账号'))).toContain('hub account login --profile');
    expect(bodyText(entry('Codex', '工作账号'))).toContain('--account codex-main');
    click(entry('Codex', '工作账号').querySelector<HTMLButtonElement>('[data-action="account-login"]')!);
    await flush();
    expect(bodyText(entry('Codex', '工作账号'))).not.toContain('hub account login --profile');
  });

  it('tolerates a desktop status without a receipts list and hides login for unmanaged accounts', async () => {
    const state = accountState({
      accounts: [
        { id: 'codex-main', engine: 'codex', name: '工作账号', status: 'ready', managed: true },
        { id: 'codex-ext', engine: 'codex', name: '外部账号', status: 'ready', managed: false },
      ],
      bindings: { agy: {}, codex: {} },
      pools: { agy: [], codex: [] },
      weights: { agy: {}, codex: {} },
    });
    const legacy = { ...desktopInfo(), receipts: undefined } as unknown as DesktopAppInfo;
    mountAccounts({ state, desktop: legacy });
    await flush();
    expect(entry('Codex', '外部账号').querySelector('[data-action="account-login"]')).toBeNull();
    expect(entry('Codex', '外部账号').querySelector('[data-action="delete-account"]')).toBeNull();
    expect(entry('Codex', '工作账号').querySelector('[data-action="account-login"]')).toBeTruthy();
    expect(action(host, 'delete-account')).toBeTruthy();
  });
});
