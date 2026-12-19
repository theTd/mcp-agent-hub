/**
 * Settings workbench shell: the rail, the deep link, the load states, the dirty guard and the two
 * keyboard contracts (Esc closes what is clean, asks what is not; Ctrl+S reaches the page).
 */
import { render } from 'preact';
import { useState } from 'preact/hooks';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { compactTokens } from '../../src/settings/AccountsPage';
import { SettingsWorkbench } from '../../src/settings/SettingsWorkbench';
import {
  SETTINGS_PAGES,
  SETTINGS_PAGE_STORAGE_KEY,
  type AccountRequest, type AccountState, type AccountUsageSummary,
  type SettingsPageId,
  type SettingsPorts,
} from '../../src/settings/types';
import { baseSnapshot, engineInfo, harness, updateSnapshot } from './fixtures';
import { switchInput, text, toggle } from './dom';

async function flush(): Promise<void> {
  for (let index = 0; index < 6; index += 1) await Promise.resolve();
  // Preact flushes `useEffect` after paint, which jsdom schedules on a ~100 ms fallback timer here.
  await new Promise((resolve) => setTimeout(resolve, 200));
}

let host: HTMLDivElement;

beforeEach(() => {
  document.body.textContent = '';
  host = document.createElement('div');
  document.body.appendChild(host);
  localStorage.clear();
});

afterEach(() => {
  render(null, host);
  vi.restoreAllMocks();
});

/** A host that really closes: a workbench left mounted after close would keep stale state around. */
function mount(options: {
  page?: SettingsPageId;
  anchor?: string;
  open?: boolean;
  overrides?: Partial<SettingsPorts>;
} = {}): ReturnType<typeof harness> & { onClose: ReturnType<typeof vi.fn>; onDirtyChange: ReturnType<typeof vi.fn> } {
  const h = harness({ overrides: options.overrides });
  const onClose = vi.fn();
  const onDirtyChange = vi.fn();

  function Host(): preact.JSX.Element {
    const [open, setOpen] = useState(options.open ?? true);
    return (
      <SettingsWorkbench
        open={open}
        page={options.page ?? null}
        anchor={options.anchor ?? null}
        ports={h.ports}
        onClose={() => {
          onClose();
          setOpen(false);
        }}
        onDirtyChange={onDirtyChange}
      />
    );
  }

  render(<Host />, host);
  return { ...h, onClose, onDirtyChange };
}

function type(input: HTMLInputElement | HTMLTextAreaElement, value: string): void {
  input.value = value;
  input.dispatchEvent(new Event('input', { bubbles: true }));
}

function press(key: string, init: KeyboardEventInit = {}): void {
  document.dispatchEvent(new KeyboardEvent('keydown', { key, bubbles: true, ...init }));
}

describe('登录账号', () => {
  it('offers only the engine’s signed-in accounts and keeps the confirmed binding on failure', async () => {
    let reject = false;
    const accounts = vi.fn(async (op?: AccountRequest): Promise<AccountState> => {
      if (reject) throw new Error('账号不可用');
      return {
        accounts: [
          { id: 'one', name: '工作', engine: 'agy', status: 'ready' },
          { id: 'two', name: '个人', engine: 'codex', status: 'ready' },
          { id: 'three', name: '新账号', engine: 'agy', status: 'new' },
        ],
        bindings: { agy: op?.account ? { helium: op.account } : {}, codex: {} },
      };
    });
    const load = async () => baseSnapshot({ engines: { agy: engineInfo({
      name: 'Antigravity', installed: true,
      models: [{ id: 'helium', enabled: true }],
    }) } });
    mount({ page: 'engines', overrides: { accounts, load } });
    await flush();
    const field = host.querySelector<HTMLSelectElement>('select[aria-label="helium 的登录账号"]')!;
    expect([...field.options].map(o => o.textContent)).toEqual(
      ['系统默认', '轮询（先配置账号池）', '权重随机（先配置账号池）', '用量均衡（先配置账号池）', '工作', '管理账号…']);
    field.value = 'one';
    field.dispatchEvent(new Event('change', { bubbles: true }));
    await flush();
    expect(accounts).toHaveBeenCalledWith({ action: 'bind', engine: 'agy', model: 'helium', account: 'one' });
    expect(field.value).toBe('one');
    reject = true;
    field.value = '';
    field.dispatchEvent(new Event('change', { bubbles: true }));
    await flush();
    expect(field.value).toBe('one');
    expect(host.querySelector('#swb-panel-engines [role=alert]')?.textContent).toContain('账号不可用');
    field.value = 'manage';
    field.dispatchEvent(new Event('change', { bubbles: true }));
    await flush();
    expect(host.querySelector<HTMLElement>('#swb-panel-accounts')?.hidden).toBe(false);
    expect(host.querySelector('#swb-panel-accounts')?.textContent).toContain('新账号');
  });
});

/** A Hub stand-in that keeps pools, policies, weights and bindings the way the backend does. */
function poolHub(seed: Partial<AccountState> = {}) {
  const state: Required<AccountState> = {
    accounts: [
      { id: 'one', name: '工作', engine: 'agy', status: 'ready' },
      { id: 'two', name: '备用', engine: 'agy', status: 'disabled' },
      { id: 'three', name: '新账号', engine: 'agy', status: 'new' },
    ],
    bindings: { agy: {}, codex: {} },
    pools: { agy: [], codex: [] },
    policies: { agy: {}, codex: {} },
    weights: { agy: {}, codex: {} },
    usage: { agy: {}, codex: {} },
    ...seed,
  };
  const port = vi.fn(async (op?: AccountRequest): Promise<AccountState> => {
    if (op?.action === 'clear_cooldown') {
      const row = state.usage[op.engine][op.member!];
      if (row) {
        state.usage = { ...state.usage, [op.engine]: {
          ...state.usage[op.engine], [op.member!]: { ...row, cooldown_until: null, cooldown_reason: null } } };
      }
    } else if (op?.action === 'pool') {
      if (!op.members?.length && Object.keys(state.policies[op.engine]).length) {
        throw new Error('请先取消使用账号池策略的模型，再清空账号池。');
      }
      state.pools = { ...state.pools, [op.engine]: [...op.members!] };
      state.weights = { ...state.weights, [op.engine]: Object.fromEntries(
        Object.entries(state.weights[op.engine]).filter(([m]) => op.members!.includes(m))) };
    } else if (op?.action === 'weight') {
      state.weights = { ...state.weights, [op.engine]: { ...state.weights[op.engine], [op.member!]: op.weight! } };
    } else if (op?.action === 'policy') {
      const policies = { ...state.policies[op.engine] };
      const bindings = { ...state.bindings[op.engine] };
      if (op.policy) { policies[op.model!] = op.policy; delete bindings[op.model!]; } else delete policies[op.model!];
      state.policies = { ...state.policies, [op.engine]: policies };
      state.bindings = { ...state.bindings, [op.engine]: bindings };
    } else if (op?.action === 'bind') {
      const policies = { ...state.policies[op.engine] };
      const bindings = { ...state.bindings[op.engine] };
      if (op.account) bindings[op.model!] = op.account; else delete bindings[op.model!];
      delete policies[op.model!];
      state.policies = { ...state.policies, [op.engine]: policies };
      state.bindings = { ...state.bindings, [op.engine]: bindings };
    }
    return structuredClone(state);
  });
  return { state, port };
}

const heliumEngines = async () => baseSnapshot({ engines: { agy: engineInfo({
  name: 'Antigravity', installed: true,
  models: [{ id: 'helium', enabled: true }],
}) } });

function agyCard(): HTMLElement {
  return host.querySelector<HTMLElement>('#swb-panel-accounts section[aria-label="Antigravity"]')!;
}

function poolBox(name: string): HTMLInputElement {
  return agyCard().querySelector<HTMLInputElement>(`input[aria-label="${name} 加入账号池"]`)!;
}

function poolOrder(): string[] {
  return [...agyCard().querySelectorAll('.swb-account-pool-item .swb-account-pool-name')].map(n => n.textContent ?? '');
}

async function choose(field: HTMLSelectElement, value: string): Promise<void> {
  field.value = value;
  field.dispatchEvent(new Event('change', { bubbles: true }));
  await flush();
}

describe('登录账号 · 账号池', () => {
  it('reads an older Hub without pools as empty and keeps the system default opt-in', async () => {
    const accounts = vi.fn(async (): Promise<AccountState> => ({
      accounts: [{ id: 'one', name: '工作', engine: 'agy', status: 'ready' }],
      bindings: { agy: {}, codex: {} },
    }));
    mount({ page: 'accounts', overrides: { accounts } });
    await flush();
    expect(poolBox('系统默认').checked).toBe(false);
    expect(poolBox('工作').checked).toBe(false);
    expect(agyCard().querySelector('.swb-account-pool')).toBeNull();
    expect(agyCard().querySelector('.swb-meta')?.textContent).not.toContain('账号池');
  });

  it('adds the opt-in system default and ready accounts, never a login that is not ready', async () => {
    const { port } = poolHub();
    mount({ page: 'accounts', overrides: { accounts: port } });
    await flush();
    expect(poolBox('新账号').disabled).toBe(true);
    expect(poolBox('备用').disabled).toBe(true);
    poolBox('系统默认').click();
    await flush();
    expect(port).toHaveBeenLastCalledWith({ engine: 'agy', action: 'pool', members: ['default'] });
    poolBox('工作').click();
    await flush();
    expect(port).toHaveBeenLastCalledWith({ engine: 'agy', action: 'pool', members: ['default', 'one'] });
    expect(poolBox('系统默认').checked).toBe(true);
    expect(poolBox('工作').checked).toBe(true);
    expect(agyCard().querySelector('.swb-meta')?.textContent).toContain('账号池 2 个');
    expect(poolOrder()).toEqual(['系统默认', '工作']);
    expect(agyCard().querySelector('.swb-account-pool [role=status]')).toBeNull();
  });

  it('reorders the pool and keeps a paused member visible and removable', async () => {
    const { port } = poolHub({ pools: { agy: ['default', 'one', 'two'], codex: [] } });
    mount({ page: 'accounts', overrides: { accounts: port } });
    await flush();
    expect(poolOrder()).toEqual(['系统默认', '工作', '备用']);
    const items = [...agyCard().querySelectorAll<HTMLElement>('.swb-account-pool-item')];
    expect(items.map(item => item.querySelector('.swb-account-pool-index')?.textContent)).toEqual(['1', '2', '3']);
    expect(items[2].querySelector('.swb-badge')?.textContent).toBe('已停用');
    expect(agyCard().querySelector<HTMLButtonElement>('button[aria-label="上移 系统默认"]')!.disabled).toBe(true);
    expect(agyCard().querySelector<HTMLButtonElement>('button[aria-label="下移 备用"]')!.disabled).toBe(true);
    agyCard().querySelector<HTMLButtonElement>('button[aria-label="下移 系统默认"]')!.click();
    await flush();
    expect(port).toHaveBeenLastCalledWith({ engine: 'agy', action: 'pool', members: ['one', 'default', 'two'] });
    expect(poolOrder()).toEqual(['工作', '系统默认', '备用']);
    agyCard().querySelector<HTMLButtonElement>('button[aria-label="上移 备用"]')!.click();
    await flush();
    expect(poolOrder()).toEqual(['工作', '备用', '系统默认']);
    // A paused member is still in the pool, so its box stays usable for taking it out.
    expect(poolBox('备用').checked).toBe(true);
    expect(poolBox('备用').disabled).toBe(false);
    poolBox('备用').click();
    await flush();
    expect(port).toHaveBeenLastCalledWith({ engine: 'agy', action: 'pool', members: ['one', 'default'] });
  });

  it('lists rotating models as chips, refuses to empty the pool under them, then clears cleanly', async () => {
    const { port } = poolHub({
      pools: { agy: ['one'], codex: [] },
      policies: { agy: { helium: 'round_robin' }, codex: {} },
    });
    mount({ page: 'accounts', overrides: { accounts: port } });
    await flush();
    poolBox('工作').click();
    await flush();
    expect(host.querySelector('#swb-panel-accounts [role=alert]')?.textContent).toContain('请先取消使用账号池策略的模型');
    expect(poolBox('工作').checked).toBe(true);
    const chip = agyCard().querySelector<HTMLButtonElement>('button[aria-label="取消 helium 的轮询"]')!;
    expect(chip.textContent).toBe('helium · 轮询 ×');
    chip.click();
    await flush();
    expect(port).toHaveBeenLastCalledWith({ action: 'policy', engine: 'agy', model: 'helium', policy: '' });
    expect(agyCard().querySelector('button[aria-label="取消 helium 的轮询"]')).toBeNull();
    expect(host.querySelector('#swb-panel-accounts [role=alert]')).toBeNull();
    poolBox('工作').click();
    await flush();
    expect(port).toHaveBeenLastCalledWith({ engine: 'agy', action: 'pool', members: [] });
    expect(agyCard().querySelector('.swb-account-pool')).toBeNull();
  });

  it('warns when no pool member can take a new session', async () => {
    const { port } = poolHub({
      pools: { agy: ['two'], codex: [] },
      policies: { agy: { helium: 'round_robin' }, codex: {} },
    });
    mount({ page: 'accounts', overrides: { accounts: port } });
    await flush();
    expect(agyCard().querySelector('.swb-account-pool [role=status]')?.textContent).toContain('没有可用账号');
  });

  it('switches a model between system default, the pool and a fixed account', async () => {
    const { port } = poolHub({ pools: { agy: ['default', 'one', 'two'], codex: [] } });
    mount({ page: 'engines', overrides: { accounts: port, load: heliumEngines } });
    await flush();
    const field = host.querySelector<HTMLSelectElement>('select[aria-label="helium 的登录账号"]')!;
    expect([...field.options].map(o => o.textContent)).toEqual(
      ['系统默认', '轮询（账号池 · 2 可用）', '权重随机（账号池 · 2 可用）', '用量均衡（账号池 · 2 可用）', '工作',
        '管理账号…']);
    expect(field.value).toBe('');
    await choose(field, 'policy:round_robin');
    expect(port).toHaveBeenLastCalledWith({ engine: 'agy', model: 'helium', action: 'policy', policy: 'round_robin' });
    expect(field.value).toBe('policy:round_robin');
    await choose(field, 'one');
    expect(port).toHaveBeenLastCalledWith({ engine: 'agy', model: 'helium', action: 'bind', account: 'one' });
    expect(field.value).toBe('one');
    await choose(field, 'policy:round_robin');
    expect(field.value).toBe('policy:round_robin');
    await choose(field, '');
    expect(port).toHaveBeenLastCalledWith({ engine: 'agy', model: 'helium', action: 'bind', account: '' });
    expect(field.value).toBe('');
  });

  it('rolls the select back and shows the error when a policy or bind change is refused', async () => {
    const { port } = poolHub({ pools: { agy: ['one'], codex: [] } });
    let refuse = false;
    const accounts = vi.fn(async (op?: AccountRequest): Promise<AccountState> => {
      if (op && refuse) throw new Error('账号池已变化，请刷新后重试。');
      return port(op);
    });
    mount({ page: 'engines', overrides: { accounts, load: heliumEngines } });
    await flush();
    const field = host.querySelector<HTMLSelectElement>('select[aria-label="helium 的登录账号"]')!;
    const banner = () => host.querySelector('#swb-panel-engines [role=alert]')?.textContent ?? '';
    refuse = true;
    for (const choice of ['policy:round_robin', 'one']) {
      await choose(field, choice);
      expect(field.value).toBe('');
      expect(banner()).toContain('账号池已变化');
    }
    expect(accounts).toHaveBeenCalledWith({ engine: 'agy', model: 'helium', action: 'policy', policy: 'round_robin' });
    expect(accounts).toHaveBeenCalledWith({ engine: 'agy', model: 'helium', action: 'bind', account: 'one' });
    refuse = false;
    await choose(field, 'policy:round_robin');
    expect(field.value).toBe('policy:round_robin');
    expect(banner()).toBe('');
    refuse = true;
    await choose(field, '');
    expect(field.value).toBe('policy:round_robin');
    expect(banner()).toContain('账号池已变化');
  });

  it('shows a fixed binding over a policy for the same model, as new sessions resolve it', async () => {
    const { port } = poolHub({
      bindings: { agy: { helium: 'one' }, codex: {} },
      pools: { agy: ['one'], codex: [] },
      policies: { agy: { helium: 'round_robin' }, codex: {} },
    });
    mount({ page: 'engines', overrides: { accounts: port, load: heliumEngines } });
    await flush();
    expect(host.querySelector<HTMLSelectElement>('select[aria-label="helium 的登录账号"]')!.value).toBe('one');
  });

  it('disables the pool option until a member is usable, but keeps a rotating model readable', async () => {
    for (const [seed, label, disabled, value] of [
      [{}, '轮询（先配置账号池）', true, ''],
      [{ pools: { agy: ['two'], codex: [] } }, '轮询（先配置账号池）', true, ''],
      [{ pools: { agy: ['two'], codex: [] }, policies: { agy: { helium: 'round_robin' }, codex: {} } },
        '轮询（账号池无可用账号）', false, 'policy:round_robin'],
    ] as const) {
      const { port } = poolHub(seed as Partial<AccountState>);
      mount({ page: 'engines', overrides: { accounts: port, load: heliumEngines } });
      await flush();
      const field = host.querySelector<HTMLSelectElement>('select[aria-label="helium 的登录账号"]')!;
      const option = field.querySelector<HTMLOptionElement>('option[value="policy:round_robin"]')!;
      expect(option.textContent).toBe(label);
      expect(option.disabled).toBe(disabled);
      expect(field.value).toBe(value);
      render(null, host);
    }
  });
});

function weightBox(name: string): HTMLInputElement {
  return agyCard().querySelector<HTMLInputElement>(`input[aria-label="${name} 的权重"]`)!;
}

async function commitWeight(input: HTMLInputElement, value: string, how: 'blur' | 'enter' = 'blur'): Promise<void> {
  type(input, value);
  if (how === 'enter') input.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }));
  else input.dispatchEvent(new Event('blur'));
  await flush();
}

describe('登录账号 · 权重随机', () => {
  it('edits a member weight inline, on blur or Enter, and keeps it across reorders', async () => {
    const { port } = poolHub({ pools: { agy: ['default', 'one'], codex: [] } });
    mount({ page: 'accounts', overrides: { accounts: port } });
    await flush();
    const items = [...agyCard().querySelectorAll<HTMLElement>('.swb-account-pool-item')];
    // Each row: index, name, weight, then the ↑/↓ pair, in that order.
    expect(items.map(item => [...item.children].map(c => c.className))).toEqual(items.map(() => [
      'swb-account-pool-index', 'swb-account-pool-name', 'swb-account-pool-weight', 'swb-card-actions']));
    const box = weightBox('工作');
    expect([box.type, box.min, box.max, box.step, box.value]).toEqual(['number', '0', '100', '1', '1']);
    expect(weightBox('系统默认').value).toBe('1');
    await commitWeight(box, '3');
    expect(port).toHaveBeenLastCalledWith({ engine: 'agy', action: 'weight', member: 'one', weight: 3 });
    expect(weightBox('工作').value).toBe('3');
    await commitWeight(weightBox('系统默认'), '0', 'enter');
    expect(port).toHaveBeenLastCalledWith({ engine: 'agy', action: 'weight', member: 'default', weight: 0 });
    expect(weightBox('系统默认').value).toBe('0');
    // An unchanged value, a fraction, an out-of-range or an empty entry sends nothing and snaps back.
    const calls = port.mock.calls.length;
    for (const value of ['3', '1.5', '101', '-1', '']) {
      await commitWeight(weightBox('工作'), value);
      expect(weightBox('工作').value).toBe('3');
    }
    // Escape drops an edit without leaving the page.
    type(weightBox('工作'), '50');
    weightBox('工作').dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
    await flush();
    expect(weightBox('工作').value).toBe('3');
    expect(host.querySelector<HTMLElement>('#swb-panel-accounts')?.hidden).toBe(false);
    expect(port.mock.calls.length).toBe(calls);
    agyCard().querySelector<HTMLButtonElement>('button[aria-label="下移 系统默认"]')!.click();
    await flush();
    expect(poolOrder()).toEqual(['工作', '系统默认']);
    expect([weightBox('工作').value, weightBox('系统默认').value]).toEqual(['3', '0']);
  });

  it('rolls a refused weight back, shows the error, and locks the field while saving', async () => {
    const { port } = poolHub({ pools: { agy: ['one'], codex: [] } });
    let gate: (() => void) | undefined;
    let refuse = false;
    const accounts = vi.fn(async (op?: AccountRequest): Promise<AccountState> => {
      if (op?.action === 'weight') {
        await new Promise<void>(resolve => { gate = resolve; });
        if (refuse) throw new Error('该账号不在账号池中。');
      }
      return port(op);
    });
    mount({ page: 'accounts', overrides: { accounts } });
    await flush();
    type(weightBox('工作'), '7');
    weightBox('工作').dispatchEvent(new Event('blur'));
    await flush();
    expect(weightBox('工作').disabled).toBe(true);
    gate!();
    await flush();
    expect(weightBox('工作').disabled).toBe(false);
    expect(weightBox('工作').value).toBe('7');
    refuse = true;
    type(weightBox('工作'), '9');
    weightBox('工作').dispatchEvent(new Event('blur'));
    await flush();
    gate!();
    await flush();
    expect(weightBox('工作').value).toBe('7');
    expect(host.querySelector('#swb-panel-accounts [role=alert]')?.textContent).toContain('该账号不在账号池中');
  });

  it('labels model chips by policy and warns when no usable member has a positive weight', async () => {
    const { port } = poolHub({
      pools: { agy: ['one', 'two'], codex: [] },
      policies: { agy: { helium: 'weighted_random', neon: 'round_robin' }, codex: {} },
      weights: { agy: { one: 0, two: 5 }, codex: {} },
    });
    mount({ page: 'accounts', overrides: { accounts: port } });
    await flush();
    const chips = [...agyCard().querySelectorAll<HTMLButtonElement>('.swb-account-pool .swb-account-bindings .btn')];
    expect(chips.map(c => c.textContent)).toEqual(['helium · 权重随机 ×', 'neon · 轮询 ×']);
    expect(chips.map(c => c.getAttribute('aria-label'))).toEqual(['取消 helium 的权重随机', '取消 neon 的轮询']);
    // 'one' is usable at weight 0, 'two' has weight but is disabled: nothing a draw could pick.
    const warning = agyCard().querySelector('.swb-account-pool [role=status]');
    expect(warning?.classList.contains('is-warn')).toBe(true);
    expect(warning?.textContent).toContain('没有权重大于 0 的可用账号');
    await commitWeight(weightBox('工作'), '2');
    expect(agyCard().querySelector('.swb-account-pool [role=status]')).toBeNull();
    // Without a weighted model, a zero weight is not a problem worth a banner.
    chips[0].click();
    await flush();
    await commitWeight(weightBox('工作'), '0');
    expect(agyCard().querySelector('.swb-account-pool [role=status]')).toBeNull();
  });

  it('offers weighted random beside round-robin with its own availability count', async () => {
    for (const [seed, label, disabled, value] of [
      [{}, '权重随机（先配置账号池）', true, ''],
      [{ pools: { agy: ['one'], codex: [] }, weights: { agy: { one: 0 }, codex: {} } },
        '权重随机（无可用正权重）', true, ''],
      [{ pools: { agy: ['two'], codex: [] } }, '权重随机（无可用正权重）', true, ''],
      [{ pools: { agy: ['one'], codex: [] }, weights: { agy: { one: 0 }, codex: {} },
        policies: { agy: { helium: 'weighted_random' }, codex: {} } }, '权重随机（无可用正权重）', false,
      'policy:weighted_random'],
      [{ pools: { agy: ['default', 'one', 'two'], codex: [] }, weights: { agy: { default: 0, one: 4 }, codex: {} } },
        '权重随机（账号池 · 1 可用）', false, ''],
    ] as const) {
      const { port } = poolHub(seed as Partial<AccountState>);
      mount({ page: 'engines', overrides: { accounts: port, load: heliumEngines } });
      await flush();
      const field = host.querySelector<HTMLSelectElement>('select[aria-label="helium 的登录账号"]')!;
      const option = field.querySelector<HTMLOptionElement>('option[value="policy:weighted_random"]')!;
      expect(option.textContent).toBe(label);
      expect(option.disabled).toBe(disabled);
      expect(field.value).toBe(value);
      render(null, host);
    }
    // A zero weight leaves round-robin's count alone.
    const { port } = poolHub({ pools: { agy: ['one'], codex: [] }, weights: { agy: { one: 0 }, codex: {} } });
    mount({ page: 'engines', overrides: { accounts: port, load: heliumEngines } });
    await flush();
    const field = host.querySelector<HTMLSelectElement>('select[aria-label="helium 的登录账号"]')!;
    expect(field.querySelector('option[value="policy:round_robin"]')?.textContent).toBe('轮询（账号池 · 1 可用）');
  });

  it('switches a model to weighted random and rolls back when the Hub refuses', async () => {
    const { port } = poolHub({ pools: { agy: ['one'], codex: [] } });
    let refuse = false;
    const accounts = vi.fn(async (op?: AccountRequest): Promise<AccountState> => {
      if (op && refuse) throw new Error('请先在账号池中加入至少一个权重大于 0 的可用账号。');
      return port(op);
    });
    mount({ page: 'engines', overrides: { accounts, load: heliumEngines } });
    await flush();
    const field = host.querySelector<HTMLSelectElement>('select[aria-label="helium 的登录账号"]')!;
    const banner = () => host.querySelector('#swb-panel-engines [role=alert]')?.textContent ?? '';
    refuse = true;
    await choose(field, 'policy:weighted_random');
    expect(accounts).toHaveBeenLastCalledWith({ engine: 'agy', model: 'helium', action: 'policy', policy: 'weighted_random' });
    expect(field.value).toBe('');
    expect(banner()).toContain('权重大于 0');
    refuse = false;
    await choose(field, 'policy:weighted_random');
    expect(field.value).toBe('policy:weighted_random');
    expect(banner()).toBe('');
    await choose(field, 'policy:round_robin');
    expect(accounts).toHaveBeenLastCalledWith({ engine: 'agy', model: 'helium', action: 'policy', policy: 'round_robin' });
    expect(field.value).toBe('policy:round_robin');
  });

  it('reads an older Hub without weights as weight 1 for every pool member', async () => {
    const accounts = vi.fn(async (): Promise<AccountState> => ({
      accounts: [{ id: 'one', name: '工作', engine: 'agy', status: 'ready' }],
      bindings: { agy: {}, codex: {} },
      pools: { agy: ['default', 'one'], codex: [] },
      policies: { agy: {}, codex: {} },
    }));
    mount({ page: 'accounts', overrides: { accounts } });
    await flush();
    expect([weightBox('系统默认').value, weightBox('工作').value]).toEqual(['1', '1']);
  });

  it('shows "01" as the confirmed weight 1 and sends nothing', async () => {
    const { port } = poolHub({ pools: { agy: ['one'], codex: [] } });
    mount({ page: 'accounts', overrides: { accounts: port } });
    await flush();
    const calls = port.mock.calls.length;
    for (const [value, how] of [['01', 'blur'], ['001', 'enter']] as const) {
      await commitWeight(weightBox('工作'), value, how);
      expect(weightBox('工作').value).toBe('1');
    }
    expect(port.mock.calls.length).toBe(calls);
    await commitWeight(weightBox('工作'), '02');
    expect(port).toHaveBeenLastCalledWith({ engine: 'agy', action: 'weight', member: 'one', weight: 2 });
    expect(weightBox('工作').value).toBe('2');
  });
});

/** One member's usage row as the Hub sends it; every reading missing unless the test sets it. */
function usageRow(fields: Partial<AccountUsageSummary> = {}): AccountUsageSummary {
  return {
    window_tokens: 0, window_sessions: 0, avg_session_tokens: 0, inflight: 0, observed_at: null,
    primary_used_pct: null, primary_resets_at: null, secondary_used_pct: null, secondary_resets_at: null,
    rate_limit_observed_at: null, fresh: false, stale_reason: 'no_data', cooldown_until: null, cooldown_reason: null,
    ...fields,
  };
}

/** Local HH:MM of an epoch-second time, as the page prints it. */
function hhmm(epochSec: number): string {
  const at = new Date(epochSec * 1000);
  return String(at.getHours()).padStart(2, '0') + ':' + String(at.getMinutes()).padStart(2, '0');
}

function codexCard(): HTMLElement {
  return host.querySelector<HTMLElement>('#swb-panel-accounts section[aria-label="Codex"]')!;
}

describe('登录账号 · 用量均衡与冷却', () => {
  const codexAccounts: AccountState['accounts'] = [
    { id: 'cx1', name: '主力', engine: 'codex', status: 'ready' },
    { id: 'cx2', name: '备用', engine: 'codex', status: 'ready' },
  ];

  it('offers usage balancing beside the other pool policies and switches to it', async () => {
    const { port } = poolHub({ pools: { agy: ['default', 'one'], codex: [] } });
    mount({ page: 'engines', overrides: { accounts: port, load: heliumEngines } });
    await flush();
    const field = host.querySelector<HTMLSelectElement>('select[aria-label="helium 的登录账号"]')!;
    const option = field.querySelector<HTMLOptionElement>('option[value="policy:usage_balanced"]')!;
    expect([option.textContent, option.disabled]).toEqual(['用量均衡（账号池 · 2 可用）', false]);
    await choose(field, 'policy:usage_balanced');
    expect(port).toHaveBeenLastCalledWith({ engine: 'agy', model: 'helium', action: 'policy', policy: 'usage_balanced' });
    expect(field.value).toBe('policy:usage_balanced');
    render(null, host);
    for (const [seed, label, disabled, value] of [
      [{}, '用量均衡（先配置账号池）', true, ''],
      [{ pools: { agy: ['two'], codex: [] }, policies: { agy: { helium: 'usage_balanced' }, codex: {} } },
        '用量均衡（账号池无可用账号）', false, 'policy:usage_balanced'],
      [{ pools: { agy: ['one'], codex: [] },
        usage: { agy: { one: usageRow({ cooldown_until: Date.now() / 1000 + 600 }) }, codex: {} } },
        '用量均衡（账号池冷却中）', false, ''],
    ] as const) {
      const { port: seeded } = poolHub(seed as Partial<AccountState>);
      mount({ page: 'engines', overrides: { accounts: seeded, load: heliumEngines } });
      await flush();
      const select = host.querySelector<HTMLSelectElement>('select[aria-label="helium 的登录账号"]')!;
      const balanced = select.querySelector<HTMLOptionElement>('option[value="policy:usage_balanced"]')!;
      expect([balanced.textContent, balanced.disabled, select.value]).toEqual([label, disabled, value]);
      render(null, host);
    }
  });

  it('counts only members that are not cooling, for every pool policy', async () => {
    const soon = Date.now() / 1000 + 600;
    const { port } = poolHub({
      pools: { agy: ['default', 'one'], codex: [] },
      usage: { agy: { one: usageRow({ cooldown_until: soon }) }, codex: {} },
    });
    mount({ page: 'engines', overrides: { accounts: port, load: heliumEngines } });
    await flush();
    const field = host.querySelector<HTMLSelectElement>('select[aria-label="helium 的登录账号"]')!;
    expect([...field.options].slice(1, 4).map(o => o.textContent)).toEqual(
      ['轮询（账号池 · 1 可用）', '权重随机（账号池 · 1 可用）', '用量均衡（账号池 · 1 可用）']);
    render(null, host);
    const { port: cooled } = poolHub({
      pools: { agy: ['default', 'one'], codex: [] },
      usage: { agy: { default: usageRow({ cooldown_until: soon }), one: usageRow({ cooldown_until: soon }) }, codex: {} },
    });
    mount({ page: 'engines', overrides: { accounts: cooled, load: heliumEngines } });
    await flush();
    const options = [...host.querySelector<HTMLSelectElement>('select[aria-label="helium 的登录账号"]')!.options];
    expect(options.slice(1, 4).map(o => [o.textContent, o.disabled])).toEqual([
      ['轮询（账号池冷却中）', false], ['权重随机（账号池冷却中）', false], ['用量均衡（账号池冷却中）', false]]);
  });

  it('shows read-only telemetry, in-flight sessions and the policy chip on pool rows', async () => {
    const now = Date.now() / 1000;
    const { port } = poolHub({
      accounts: codexAccounts,
      pools: { agy: ['default'], codex: ['cx1', 'cx2', 'default'] },
      policies: { agy: { helium: 'usage_balanced' }, codex: {} },
      usage: {
        agy: { default: usageRow({ window_tokens: 42_000, window_sessions: 3, observed_at: now, fresh: true,
          stale_reason: null, inflight: 2 }) },
        codex: {
          cx1: usageRow({ primary_used_pct: 18.4, primary_resets_at: now + 3600, secondary_used_pct: 6,
            secondary_resets_at: now + 5 * 86400, fresh: true, stale_reason: null, window_tokens: 1200 }),
          cx2: usageRow({ primary_used_pct: 40, secondary_used_pct: null, stale_reason: 'expired' }),
          default: usageRow(),
        },
      },
    });
    mount({ page: 'accounts', overrides: { accounts: port } });
    await flush();
    const pills = (card: HTMLElement) => [...card.querySelectorAll<HTMLElement>('.swb-account-pool-item')]
      .map(item => [...item.querySelectorAll<HTMLElement>('.swb-account-usage')].map(p => p.textContent));
    expect(pills(codexCard())).toEqual([['5h 18% · 7d 6%'], ['5h 40% · 7d —'], []]);
    expect(pills(agyCard())).toEqual([['5h 42k tokens', '在途 2']]);
    const [fresh, stale] = [...codexCard().querySelectorAll<HTMLElement>('.swb-account-usage')];
    expect(fresh.title).toContain('5 小时窗口 ' + hhmm(now + 3600) + ' 重置');
    expect(fresh.classList.contains('is-stale')).toBe(false);
    expect(stale.classList.contains('is-stale')).toBe(true);
    expect(stale.title).toContain('用量均衡将按轮询分配');
    const chip = agyCard().querySelector<HTMLButtonElement>('.swb-account-pool .swb-account-bindings .btn')!;
    expect([chip.textContent, chip.getAttribute('aria-label')]).toEqual(['helium · 用量均衡 ×', '取消 helium 的用量均衡']);
    // Telemetry never reports a path or an email, only the numbers above.
    expect(codexCard().textContent).not.toMatch(/@|\\|\//);
  });

  it('formats token counts compactly', () => {
    expect([0, 850, 1200, 42_000, 999_949, 999_950, 1_500_000].map(compactTokens))
      .toEqual(['0', '850', '1.2k', '42k', '999.9k', '1M', '1.5M']);
  });

  it('marks a cooling member, warns when the whole pool cools, and clears a cooldown', async () => {
    const until = Date.now() / 1000 + 1800;
    const { port } = poolHub({
      accounts: codexAccounts,
      pools: { agy: [], codex: ['cx1', 'cx2'] },
      policies: { agy: {}, codex: { 'gpt-5': 'usage_balanced' } },
      usage: { agy: {}, codex: {
        cx1: usageRow({ cooldown_until: until, cooldown_reason: 'quota_exhausted' }),
        cx2: usageRow({ cooldown_until: until + 600, cooldown_reason: 'rate_limit_100' }),
      } },
    });
    let gate: (() => void) | undefined;
    let refuse = false;
    const accounts = vi.fn(async (op?: AccountRequest): Promise<AccountState> => {
      if (op?.action === 'clear_cooldown') {
        await new Promise<void>(resolve => { gate = resolve; });
        if (refuse) throw new Error('账号用量记录不可用。');
      }
      return port(op);
    });
    mount({ page: 'accounts', overrides: { accounts } });
    await flush();
    const badges = () => [...codexCard().querySelectorAll<HTMLElement>('.swb-account-cooldown')].map(b => b.textContent);
    expect(badges()).toEqual(['冷却至 ' + hhmm(until), '冷却至 ' + hhmm(until + 600)]);
    const warning = codexCard().querySelector<HTMLElement>('.swb-account-pool [role=status]')!;
    expect(warning.classList.contains('is-warn')).toBe(true);
    expect(warning.textContent).toContain('均因额度用尽处于冷却中，最早 ' + hhmm(until) + ' 恢复');
    const clear = () => codexCard().querySelector<HTMLButtonElement>('button[aria-label="解除 主力 的冷却"]')!;
    expect(clear().textContent).toBe('解除冷却');
    // A refused clear keeps the badge and shows the Hub's error.
    refuse = true;
    clear().click();
    await flush();
    expect(clear().disabled).toBe(true);
    gate!();
    await flush();
    expect(accounts).toHaveBeenLastCalledWith({ engine: 'codex', action: 'clear_cooldown', member: 'cx1' });
    expect(badges()).toHaveLength(2);
    expect(host.querySelector('#swb-panel-accounts [role=alert]')?.textContent).toContain('账号用量记录不可用');
    refuse = false;
    clear().click();
    await flush();
    gate!();
    await flush();
    expect(badges()).toEqual(['冷却至 ' + hhmm(until + 600)]);
    expect(codexCard().querySelector('button[aria-label="解除 主力 的冷却"]')).toBeNull();
    expect(codexCard().querySelector('.swb-account-pool [role=status]')).toBeNull();
    expect(host.querySelector('#swb-panel-accounts [role=alert]')).toBeNull();
  });

  it('warns that positive-weight members are cooling when only a zero-weight member is usable', async () => {
    const until = Date.now() / 1000 + 1200;
    const { port } = poolHub({
      accounts: codexAccounts,
      pools: { agy: [], codex: ['cx1', 'cx2'] },
      policies: { agy: {}, codex: { 'gpt-5': 'weighted_random' } },
      weights: { agy: {}, codex: { cx1: 0, cx2: 3 } },
      usage: { agy: {}, codex: {
        cx2: usageRow({ cooldown_until: until, cooldown_reason: 'quota_exhausted' }),
      } },
    });
    mount({ page: 'accounts', overrides: { accounts: port } });
    await flush();
    const warning = codexCard().querySelector<HTMLElement>('.swb-account-pool [role=status]')!;
    expect(warning.classList.contains('is-warn')).toBe(true);
    expect(warning.textContent).toContain('账号池中权重大于 0 的可用账号均因额度用尽处于冷却中，最早 '
      + hhmm(until) + ' 恢复，使用权重随机的模型暂时无法新建会话。可稍后重试，或点「解除冷却」。');
    expect(warning.textContent).not.toContain('没有权重大于 0 的可用账号');
  });
});

describe('SettingsWorkbench · rail and deep links', () => {
  it('renders all settings pages as a vertical tablist and shows only the active panel', async () => {
    const h = mount();
    await flush();

    const tabs = [...host.querySelectorAll<HTMLElement>('.swb-nav [role="tab"]')];
    expect(tabs).toHaveLength(9);
    expect(tabs.map((tab) => tab.textContent?.trim())).toEqual(SETTINGS_PAGES.map((meta) => meta.label));
    expect(tabs[0].getAttribute('aria-selected')).toBe('true');
    expect(tabs[0].getAttribute('tabindex')).toBe('0');
    expect(tabs.slice(1).every((tab) => tab.getAttribute('tabindex') === '-1')).toBe(true);

    expect(host.querySelector<HTMLElement>('#swb-panel-profiles')?.hidden).toBe(false);
    for (const meta of SETTINGS_PAGES.slice(1)) {
      expect(host.querySelector<HTMLElement>(`#swb-panel-${meta.id}`)?.hidden).toBe(true);
    }
    expect(h.calls.load).toHaveBeenCalledTimes(1);
    expect(host.textContent).toContain('Profile');
  });

  it('remembers the page in localStorage and updates the breadcrumb', async () => {
    mount();
    await flush();

    host.querySelector<HTMLButtonElement>('#swb-tab-engines')?.click();
    await flush();

    expect(localStorage.getItem(SETTINGS_PAGE_STORAGE_KEY)).toBe('engines');
    expect(host.querySelector('.swb-crumb-page')?.textContent).toBe('引擎与模型');
    expect(host.querySelector<HTMLElement>('#swb-panel-engines')?.hidden).toBe(false);
  });

  it('lets the page prop win over the remembered page', async () => {
    localStorage.setItem(SETTINGS_PAGE_STORAGE_KEY, 'mcp');
    mount({ page: 'routing' });
    await flush();

    expect(host.querySelector('.swb-crumb-page')?.textContent).toBe('路由总则');
    expect(host.querySelector<HTMLElement>('#swb-panel-routing')?.hidden).toBe(false);
  });

  it('jumps to the page that owns an anchor id', async () => {
    mount({ anchor: 'engine-card-omp' });
    await flush();

    expect(host.querySelector<HTMLElement>('#swb-panel-engines')?.hidden).toBe(false);
    expect(host.querySelector('.swb-crumb-page')?.textContent).toBe('引擎与模型');
    expect(host.querySelector('#engine-card-omp')).not.toBeNull();
  });

  it('scrolls a direct Engines deep link once', async () => {
    const scroll = vi.fn();
    const property = Object.getOwnPropertyDescriptor(HTMLElement.prototype, 'scrollIntoView');
    Object.defineProperty(HTMLElement.prototype, 'scrollIntoView', { configurable: true, value: scroll });
    try {
      mount({ page: 'engines', anchor: 'engine-omp' });
      await flush();
      expect(scroll).toHaveBeenCalledTimes(1);
      expect(scroll.mock.contexts[0]).toBe(host.querySelector('#engine-card-omp'));
      expect(host.querySelector('#engine-models-omp')?.hasAttribute('hidden')).toBe(false);
    } finally {
      if (property) Object.defineProperty(HTMLElement.prototype, 'scrollIntoView', property);
      else Reflect.deleteProperty(HTMLElement.prototype, 'scrollIntoView');
    }
  });

  it('moves the selection with ↑/↓ and Home/End without leaving the rail', async () => {
    mount();
    await flush();
    const first = host.querySelector<HTMLButtonElement>('#swb-tab-profiles');
    first?.focus();

    first?.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowDown', bubbles: true }));
    await flush();
    expect(host.querySelector('.swb-crumb-page')?.textContent).toBe('引擎与模型');

    host.querySelector<HTMLButtonElement>('#swb-tab-engines')
      ?.dispatchEvent(new KeyboardEvent('keydown', { key: 'End', bubbles: true }));
    await flush();
    expect(host.querySelector('.swb-crumb-page')?.textContent).toBe('MCP 接入');
    expect(document.activeElement?.id).toBe('swb-tab-mcp');
  });
});

describe('SettingsWorkbench · loading states', () => {
  it('shows a still skeleton while the first load is in flight', async () => {
    mount({ overrides: { load: () => new Promise(() => undefined) } });
    await flush();

    const skeleton = host.querySelector<HTMLElement>('.swb-skeleton');
    expect(skeleton).not.toBeNull();
    expect(skeleton?.getAttribute('aria-busy')).toBe('true');
    // No animation is allowed to cover the wait: the block is static.
    expect(skeleton?.querySelector('.spinner')).toBeNull();
  });

  it('reports a failed load and retries in place', async () => {
    const h = harness();
    const load = vi.fn()
      .mockRejectedValueOnce(new Error('hub 没有响应'))
      .mockResolvedValue(h.snapshot());
    const onClose = vi.fn();
    render(<SettingsWorkbench open ports={{ ...h.ports, load }} onClose={onClose} />, host);
    await flush();

    expect(host.querySelector('.swb-load-error')?.textContent).toContain('hub 没有响应');
    host.querySelector<HTMLButtonElement>('[data-action="retry-load"]')?.click();
    await flush();

    expect(load).toHaveBeenCalledTimes(2);
    expect(host.querySelector('.swb-load-error')).toBeNull();
    expect(host.querySelector('#swb-panel-profiles')).not.toBeNull();
  });
});

describe('SettingsWorkbench · dirty contract', () => {
  it('flags the edited page in the head and opens the guard on close', async () => {
    const h = mount();
    await flush();

    const nameInput = host.querySelector<HTMLInputElement>('#swb-panel-profiles input[type="text"]');
    expect(nameInput).not.toBeNull();
    type(nameInput as HTMLInputElement, '代码审查员 2');
    await flush();

    expect(host.querySelector('.dirty-flag')?.textContent).toContain('有未保存的修改（Profile）');
    expect(h.onDirtyChange).toHaveBeenLastCalledWith(['profiles']);
    expect(host.querySelector('#swb-tab-profiles .swb-nav-dot')).not.toBeNull();

    host.querySelector<HTMLButtonElement>('[data-action="close-settings"]')?.click();
    await flush();

    const guard = host.querySelector('.swb-guard');
    expect(guard).not.toBeNull();
    expect(guard?.textContent).toContain('有未保存的修改：Profile');
    expect(guard?.textContent).toContain('放弃并关闭');
    expect(h.onClose).not.toHaveBeenCalled();
    // The head morphs: the breadcrumb and the close button are gone while the question is up.
    expect(host.querySelector('[data-action="close-settings"]')).toBeNull();
  });

  it('keeps editing on 继续编辑 and drops the draft on 放弃并关闭', async () => {
    const h = mount();
    await flush();
    type(host.querySelector<HTMLInputElement>('#swb-panel-profiles input[type="text"]') as HTMLInputElement, 'x');
    await flush();

    host.querySelector<HTMLButtonElement>('[data-action="close-settings"]')?.click();
    await flush();
    [...host.querySelectorAll<HTMLButtonElement>('.swb-guard button')]
      .find((button) => button.textContent?.includes('继续编辑'))
      ?.click();
    await flush();

    expect(host.querySelector('.swb-guard')).toBeNull();
    expect(h.onClose).not.toHaveBeenCalled();
    expect((host.querySelector('#swb-panel-profiles input[type="text"]') as HTMLInputElement).value).toBe('x');

    host.querySelector<HTMLButtonElement>('[data-action="close-settings"]')?.click();
    await flush();
    host.querySelector<HTMLButtonElement>('[data-action="discard-close"]')?.click();
    await flush();

    expect(h.onClose).toHaveBeenCalledTimes(1);
    expect(h.onDirtyChange).toHaveBeenLastCalledWith([]);
  });

  it('closes a clean workbench on Esc but only asks on a dirty one', async () => {
    const clean = mount();
    await flush();
    press('Escape');
    await flush();
    expect(clean.onClose).toHaveBeenCalledTimes(1);

    render(null, host);
    const dirty = mount();
    await flush();
    type(host.querySelector<HTMLInputElement>('#swb-panel-profiles input[type="text"]') as HTMLInputElement, 'y');
    await flush();

    press('Escape');
    await flush();
    expect(dirty.onClose).not.toHaveBeenCalled();
    expect(host.querySelector('.swb-guard')).not.toBeNull();

    // A second Esc is 继续编辑, not a second question.
    press('Escape');
    await flush();
    expect(host.querySelector('.swb-guard')).toBeNull();
    expect(dirty.onClose).not.toHaveBeenCalled();
  });

  it('routes Ctrl+S to the active page and flashes the saved state', async () => {
    const h = mount();
    await flush();
    type(host.querySelector<HTMLInputElement>('#swb-panel-profiles input[type="text"]') as HTMLInputElement, 'Ctrl S');
    await flush();

    press('s', { ctrlKey: true });
    await flush();

    expect(h.calls.saveProfile).toHaveBeenCalledTimes(1);
    const payload = h.calls.saveProfile.mock.calls[0][0] as { id: string; name: string };
    expect(payload.id).toBe('code-reviewer');
    expect(payload.name).toBe('Ctrl S');
    expect(host.querySelector('.swb-live')?.textContent).toContain('已保存');
  });

  it('returns focus to whatever opened the workbench', async () => {
    const opener = document.createElement('button');
    opener.textContent = '设置';
    document.body.appendChild(opener);
    opener.focus();

    const h = mount();
    await flush();
    press('Escape');
    await flush();

    expect(h.onClose).toHaveBeenCalled();
    expect(document.activeElement).toBe(opener);
  });
});

/** A `GET /status` answer whose desktop app already answered with this request's receipt. */
function receiptSnapshot(requestId = 'req-abcdef123456') {
  const base = updateSnapshot();
  const app = base.status?.desktop_app;
  if (!app) return base;
  return {
    ...base,
    status: {
      ...base.status,
      desktop_app: {
        ...app,
        receipts: [
          { request_id: requestId, action: 'save_update_preferences' as const, phase: 'completed' as const, at: '2026-12-13T03:00:00Z' },
          ...app.receipts,
        ],
      },
    },
  };
}

describe('SettingsWorkbench · MCP opens without settings', () => {
  it('goes straight to MCP with zero settings or update fetches', async () => {
    const h = mount({ page: 'mcp' });
    await flush();

    expect(h.calls.load).not.toHaveBeenCalled();
    expect(h.calls.readUpdate).not.toHaveBeenCalled();
    expect(host.querySelector<HTMLElement>('#swb-panel-mcp')?.hidden).toBe(false);
    expect(text(host, '.swb-endpoint code')).toBe('http://127.0.0.1:8799/mcp');
    expect(host.querySelector('.swb-skeleton')).toBeNull();
  });

  it('is never gated behind a failed settings load, and pulls settings in on demand', async () => {
    const h = harness();
    const load = vi.fn(async (): Promise<never> => {
      throw new Error('hub 没有响应');
    });
    render(
      <SettingsWorkbench open page="mcp" ports={{ ...h.ports, load }} onClose={() => undefined} />,
      host,
    );
    await flush();

    expect(load).not.toHaveBeenCalled();
    expect(host.querySelector('.swb-load-error')).toBeNull();
    expect(text(host, '.swb-endpoint code')).toBe('http://127.0.0.1:8799/mcp');

    host.querySelector<HTMLButtonElement>('#swb-tab-routing')?.click();
    await flush();

    expect(load).toHaveBeenCalledTimes(1);
    // The failure shows up on the page that needs data, and MCP is still there.
    expect(host.querySelector('.swb-load-error')?.textContent).toContain('hub 没有响应');
  });
});

describe('SettingsWorkbench · Ctrl+S eligibility', () => {
  it('does not ask a clean page to save', async () => {
    const h = mount();
    await flush();

    press('s', { ctrlKey: true });
    await flush();

    expect(h.calls.saveProfile).not.toHaveBeenCalled();
    expect(host.querySelector('.swb-live')?.textContent).toContain('没有需要保存的修改');
  });

  it('does not re-enter a save that is already in flight', async () => {
    let release: () => void = () => undefined;
    const saveGlobalConcurrency = vi.fn(() => new Promise<void>((resolve) => {
      release = resolve;
    }));
    mount({ page: 'concurrency', overrides: { saveGlobalConcurrency: saveGlobalConcurrency as never } });
    await flush();

    const cap = host.querySelector<HTMLInputElement>('#swb-panel-concurrency input[type="number"]');
    cap!.value = '6';
    cap!.dispatchEvent(new Event('input', { bubbles: true }));
    await flush();

    host.querySelector<HTMLButtonElement>('#swb-panel-concurrency [data-action="save"]')?.click();
    await flush();
    press('s', { ctrlKey: true });
    await flush();

    expect(saveGlobalConcurrency).toHaveBeenCalledTimes(1);
    expect(host.querySelector<HTMLButtonElement>('#swb-panel-concurrency [data-action="save"]')?.disabled).toBe(true);

    release();
    await flush();
  });

  it('saves update preferences and puts them under the close guard', async () => {
    const h = mount({ page: 'update', overrides: { readUpdate: vi.fn(async () => receiptSnapshot()) } });
    await flush();

    toggle(switchInput(host, '自动下载更新'), true);
    await flush();
    expect(host.querySelector('.dirty-flag')?.textContent).toContain('更新与应用');

    press('s', { ctrlKey: true });
    await flush();

    expect(h.calls.saveUpdatePreferences).toHaveBeenCalledTimes(1);
    expect(host.querySelector('.dirty-flag')).toBeNull();

    toggle(switchInput(host, '自动下载更新'), true);
    await flush();
    host.querySelector<HTMLButtonElement>('[data-action="close-settings"]')?.click();
    await flush();

    const guard = host.querySelector('.swb-guard');
    expect(guard).not.toBeNull();
    expect(guard?.textContent).toContain('更新与应用');
  });
});

describe('SettingsWorkbench · snapshots never steal a draft or an anchor', () => {
  it('keeps a dirty draft on another page through a rescan', async () => {
    const h = harness();
    const rescanEngines = vi.fn(async () => ({ ...h.snapshot() }));
    render(
      <SettingsWorkbench
        open
        page="profiles"
        ports={{ ...h.ports, rescanEngines }}
        onClose={() => undefined}
      />,
      host,
    );
    await flush();

    const name = host.querySelector<HTMLInputElement>('#swb-panel-profiles input[type="text"]');
    type(name as HTMLInputElement, '改了一半');
    await flush();

    host.querySelector<HTMLButtonElement>('#swb-tab-engines')?.click();
    await flush();
    host.querySelector<HTMLButtonElement>('#swb-panel-engines [data-action="rescan"]')?.click();
    await flush();

    host.querySelector<HTMLButtonElement>('#swb-tab-profiles')?.click();
    await flush();

    expect((host.querySelector('#swb-panel-profiles input[type="text"]') as HTMLInputElement).value).toBe('改了一半');
  });

  it('consumes a deep-link anchor once instead of re-navigating on every refresh', async () => {
    const h = harness();
    const load = vi.fn(async () => ({ ...h.snapshot() }));
    render(
      <SettingsWorkbench
        open
        anchor="engine-card-omp"
        ports={{ ...h.ports, load }}
        onClose={() => undefined}
      />,
      host,
    );
    await flush();
    expect(host.querySelector('.swb-crumb-page')?.textContent).toBe('引擎与模型');

    host.querySelector<HTMLButtonElement>('#swb-tab-concurrency')?.click();
    await flush();
    const refresh = [...host.querySelectorAll<HTMLButtonElement>('#swb-panel-concurrency button')]
      .find((node) => node.textContent?.trim() === '刷新');
    refresh?.click();
    await flush();

    expect(load.mock.calls.length).toBeGreaterThan(1);
    // The anchor was consumed: a fresh snapshot does not drag the reader back to 引擎与模型.
    expect(host.querySelector('.swb-crumb-page')?.textContent).toBe('并发');
  });
});
