/**
 * RoutePolicy: collapsible route scopes, quota failover config/status and temporary global override.
 * Every mutation is its own action against the collection version; destructive actions need a second
 * click; rejections stay visible in the panel.
 */
import type { JSX } from 'preact';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { RoutePolicy } from '../src/settings/RoutePolicy';
import type { PresetAction, PresetState } from '../src/settings/types';
import {
  action, all, bodyText, click, flush, makeHost, mount, setValue, text, unmount, within,
} from './settings/dom';

let host: HTMLDivElement;

beforeEach(() => {
  host = makeHost();
});

afterEach(() => {
  unmount(host);
  vi.restoreAllMocks();
});

interface PolicyConfig {
  projects: Record<string, string>;
  sessions: Record<string, string>;
  fallbacks: Record<string, string>;
  fallback_minutes: number;
}

type PolicyState = PresetState & {
  policy?: PolicyConfig;
  temporary?: { id: string; until: number } | null;
  failovers?: Record<string, { id: string; until: number }>;
};

type SubmitFn = (action: PresetAction) => Promise<void>;

function baseState(patch: Partial<PolicyState> = {}): PolicyState {
  return {
    items: [
      { id: 'default', name: '默认路由', description: '', instructions: '', version: 1 },
      { id: 'careful', name: '谨慎路由', description: '', instructions: '', version: 1 },
      { id: 'quick', name: '快速路由', description: '', instructions: '', version: 1 },
    ],
    active: 'default',
    previous: null,
    version: 7,
    revision: 11,
    policy: { projects: {}, sessions: {}, fallbacks: {}, fallback_minutes: 15 },
    temporary: null,
    failovers: {},
    ...patch,
  };
}

function renderPolicy(
  state: PolicyState,
  options: { disabled?: boolean; submit?: (action: unknown) => Promise<void> } = {},
) {
  const submit = vi.fn(options.submit ?? (async (_action: unknown): Promise<void> => undefined));
  const disabled = options.disabled ?? false;
  const draw = (next: PolicyState, nextDisabled = disabled) => {
    const node: JSX.Element = (
      <RoutePolicy
        state={next}
        submit={submit as unknown as SubmitFn}
        disabled={nextDisabled}
      />
    );
    mount(host, node);
  };
  draw(state);
  return {
    submit,
    rerender: (next: PolicyState, nextDisabled = disabled) => draw(next, nextDisabled),
  };
}

async function expand(): Promise<void> {
  click(action(host, 'toggle-policy'));
  await flush();
}

function field(name: string): HTMLInputElement | HTMLSelectElement {
  const node = host.querySelector(`[data-action="${name}"]`);
  if (!node) throw new Error(`missing control: ${name}`);
  return node as HTMLInputElement | HTMLSelectElement;
}

describe('RoutePolicy · fold and explanation', () => {
  it('starts folded with a compact summary and explains the priority order when expanded', async () => {
    const now = Math.floor(Date.now() / 1000);
    const state = baseState({
      policy: {
        projects: { '/repo': 'default' },
        sessions: { 'sess-1': 'careful' },
        fallbacks: { default: 'careful' },
        fallback_minutes: 20,
      },
      temporary: { id: 'quick', until: now + 600 },
      failovers: { default: { id: 'careful', until: now + 300 } },
    });
    const { submit } = renderPolicy(state);

    const toggle = action(host, 'toggle-policy');
    expect(toggle.getAttribute('aria-expanded')).toBe('false');
    expect(bodyText(host)).toContain('临时覆盖：快速路由');
    expect(bodyText(host)).toContain('目录 1');
    expect(bodyText(host)).toContain('会话 1');
    expect(bodyText(host)).toContain('自动回退 1');
    expect(bodyText(host)).not.toContain('最长目录匹配');

    await expand();
    const body = bodyText(host);
    expect(toggle.getAttribute('aria-expanded')).toBe('true');
    expect(body).toContain('父会话绑定 > 最长目录匹配 > 临时全局覆盖 > 当前生效预设');
    expect(body).toContain('会话优先');
    expect(body).toContain('临时覆盖只替换全局预设');
    expect(body).toContain('quota');
    expect(body).toContain('不重发原请求');
    expect(submit).not.toHaveBeenCalled();

    click(toggle);
    await flush();
    expect(toggle.getAttribute('aria-expanded')).toBe('false');
  });
});

describe('RoutePolicy · temporary override', () => {
  it('shows expiry, requires a second click to restore early and cancels with id="" minutes=0', async () => {
    const now = Math.floor(Date.now() / 1000);
    const { submit } = renderPolicy(baseState({ temporary: { id: 'quick', until: now + 3600 } }));
    await expand();

    const body = bodyText(host);
    expect(body).toContain('当前临时覆盖：快速路由');
    expect(body).toMatch(/到期 \d{4}-\d{2}-\d{2} \d{2}:\d{2}/);
    expect(body).toContain('剩余');

    const restore = action(host, 'restore-temporary');
    expect(restore.textContent?.trim()).toBe('提前恢复');
    click(restore);
    await flush();
    expect(submit).not.toHaveBeenCalled();
    expect(action(host, 'restore-temporary').textContent?.trim()).toBe('确认提前恢复?');

    click(action(host, 'restore-temporary'));
    await flush();
    expect(submit).toHaveBeenCalledWith({ op: 'temporary', version: 7, id: '', minutes: 0 });
  });

  it('validates 1-10080 minutes and submits the chosen target preset', async () => {
    const { submit } = renderPolicy(baseState());
    await expand();

    const minutes = field('temp-minutes');
    setValue(field('temp-preset'), 'careful');
    setValue(minutes, '0');
    await flush();
    click(action(host, 'apply-temporary'));
    await flush();
    expect(submit).not.toHaveBeenCalled();
    expect(within(host, '.route-policy-error').textContent).toContain('1-10080');

    setValue(minutes, '10081');
    await flush();
    click(action(host, 'apply-temporary'));
    await flush();
    expect(submit).not.toHaveBeenCalled();

    setValue(minutes, '45');
    await flush();
    click(action(host, 'apply-temporary'));
    await flush();
    expect(submit).toHaveBeenCalledWith({ op: 'temporary', version: 7, id: 'careful', minutes: 45 });
  });

  it('marks an expired temporary override and offers cleanup', async () => {
    const now = Math.floor(Date.now() / 1000);
    renderPolicy(baseState({ temporary: { id: 'quick', until: now - 10 } }));
    await expand();

    const card = within(host, '[data-kind="temporary"]');
    expect(card.dataset.state).toBe('expired');
    expect(bodyText(card)).toContain('已到期');
    expect((card.querySelector('[data-action="restore-temporary"]') as HTMLButtonElement).textContent?.trim())
      .toBe('清除覆盖');
  });
});

describe('RoutePolicy · project bindings', () => {
  it('rejects relative paths and duplicates, submits adds immediately and deletes after confirmation', async () => {
    const initial = baseState();
    const { submit, rerender } = renderPolicy(initial);
    await expand();

    click(action(host, 'add-project'));
    await flush();
    expect(submit).not.toHaveBeenCalled();
    expect(within(host, '.route-policy-error').textContent).toContain('请填写目录路径');

    const dir = field('project-dir');
    setValue(dir, 'relative/repo');
    await flush();
    click(action(host, 'add-project'));
    await flush();
    expect(submit).not.toHaveBeenCalled();
    expect(within(host, '.route-policy-error').textContent).toContain('绝对路径');

    setValue(dir, '/home/me/repo');
    setValue(field('project-preset'), 'careful');
    await flush();
    click(action(host, 'add-project'));
    await flush();

    const expectedPolicy: PolicyConfig = {
      projects: { '/home/me/repo': 'careful' },
      sessions: {},
      fallbacks: {},
      fallback_minutes: 15,
    };
    expect(submit).toHaveBeenLastCalledWith({ op: 'policy', version: 7, policy: expectedPolicy });
    expect((field('project-dir')).value).toBe('');

    const withBinding = baseState({ policy: expectedPolicy, version: 8 });
    rerender(withBinding);
    await flush();

    const row = all<HTMLElement>(host, '[data-kind="project"]')
      .find((node) => node.dataset.key === '/home/me/repo');
    expect(row).toBeTruthy();
    expect(text(row!, '.route-policy-main')).toBe('/home/me/repo');
    expect(bodyText(row!)).toContain('谨慎路由');

    setValue(field('project-dir'), '/home/me/repo');
    await flush();
    click(action(host, 'add-project'));
    await flush();
    expect(submit).toHaveBeenCalledTimes(1);
    expect(within(host, '.route-policy-error').textContent).toContain('已有绑定');

    const del = row!.querySelector('[data-action="delete-project"]') as HTMLButtonElement;
    click(del);
    await flush();
    expect(submit).toHaveBeenCalledTimes(1);
    expect((row!.querySelector('[data-action="delete-project"]') as HTMLButtonElement).textContent?.trim())
      .toBe('确认删除?');

    click(row!.querySelector('[data-action="delete-project"]') as HTMLButtonElement);
    await flush();
    expect(submit).toHaveBeenLastCalledWith({
      op: 'policy',
      version: 8,
      policy: { projects: {}, sessions: {}, fallbacks: {}, fallback_minutes: 15 },
    });
  });

  it('accepts Windows absolute directories', async () => {
    const { submit } = renderPolicy(baseState());
    await expand();
    setValue(field('project-dir'), 'E:\\repo');
    await flush();
    click(action(host, 'add-project'));
    await flush();
    expect(submit).toHaveBeenCalledWith({
      op: 'policy',
      version: 7,
      policy: {
        projects: { 'E:\\repo': 'default' },
        sessions: {},
        fallbacks: {},
        fallback_minutes: 15,
      },
    });
  });
});

describe('RoutePolicy · session bindings', () => {
  it('notes session priority, validates input, submits adds immediately and deletes after confirmation', async () => {
    const { submit, rerender } = renderPolicy(baseState());
    await expand();
    expect(bodyText(host)).toContain('会话绑定优先');

    const input = field('session-id');
    setValue(input, '   ');
    await flush();
    click(action(host, 'add-session'));
    await flush();
    expect(submit).not.toHaveBeenCalled();
    expect(within(host, '.route-policy-error').textContent).toContain('父 Hub 会话 ID');

    setValue(field('session-preset'), 'quick');
    setValue(input, 'sess-42');
    await flush();
    click(action(host, 'add-session'));
    await flush();

    const expectedPolicy: PolicyConfig = {
      projects: {},
      sessions: { 'sess-42': 'quick' },
      fallbacks: {},
      fallback_minutes: 15,
    };
    expect(submit).toHaveBeenLastCalledWith({ op: 'policy', version: 7, policy: expectedPolicy });
    expect((field('session-id')).value).toBe('');

    const withSession = baseState({ policy: expectedPolicy, version: 8 });
    rerender(withSession);
    await flush();
    const row = all<HTMLElement>(host, '[data-kind="session"]')
      .find((node) => node.dataset.key === 'sess-42');
    expect(row).toBeTruthy();
    expect(bodyText(row!)).toContain('快速路由');

    setValue(field('session-id'), 'sess-42');
    await flush();
    click(action(host, 'add-session'));
    await flush();
    expect(submit).toHaveBeenCalledTimes(1);
    expect(within(host, '.route-policy-error').textContent).toContain('已有绑定');

    click(row!.querySelector('[data-action="delete-session"]') as HTMLButtonElement);
    await flush();
    expect(submit).toHaveBeenCalledTimes(1);
    click(row!.querySelector('[data-action="delete-session"]') as HTMLButtonElement);
    await flush();
    expect(submit).toHaveBeenLastCalledWith({
      op: 'policy',
      version: 8,
      policy: { projects: {}, sessions: {}, fallbacks: {}, fallback_minutes: 15 },
    });
  });
});

describe('RoutePolicy · quota failover and rules', () => {
  it('shows active and expired failovers, and restores by source after confirmation', async () => {
    const now = Math.floor(Date.now() / 1000);
    const state = baseState({
      policy: {
        projects: {},
        sessions: {},
        fallbacks: { default: 'careful' },
        fallback_minutes: 20,
      },
      failovers: {
        default: { id: 'careful', until: now + 1800 },
        quick: { id: 'default', until: now - 60 },
      },
    });
    const { submit } = renderPolicy(state);
    await expand();

    const rows = all<HTMLElement>(host, '[data-kind="failover"]');
    expect(rows).toHaveLength(2);
    const activeRow = rows.find((node) => node.dataset.source === 'default')!;
    expect(bodyText(activeRow)).toContain('默认路由');
    expect(bodyText(activeRow)).toContain('谨慎路由');
    expect(bodyText(activeRow)).toMatch(/到期 \d{4}-\d{2}-\d{2} \d{2}:\d{2}/);
    expect(bodyText(activeRow)).toContain('剩余');

    const expiredRow = rows.find((node) => node.dataset.source === 'quick')!;
    expect(bodyText(expiredRow)).toContain('已到期');
    const expiredButton = expiredRow.querySelector('[data-action="restore-failover"]') as HTMLButtonElement;
    expect(expiredButton.textContent?.trim()).toBe('清除记录');

    const restore = activeRow.querySelector('[data-action="restore-failover"]') as HTMLButtonElement;
    expect(restore.textContent?.trim()).toBe('提前恢复');
    click(restore);
    await flush();
    expect(submit).not.toHaveBeenCalled();
    expect(restore.textContent?.trim()).toBe('确认提前恢复?');

    click(restore);
    await flush();
    expect(submit).toHaveBeenCalledWith({ op: 'restore', version: 7, id: 'default' });
  });

  it('adds and deletes fallback rules immediately and validates fallback minutes', async () => {
    const initial = baseState({
      policy: {
        projects: {},
        sessions: {},
        fallbacks: { default: 'careful' },
        fallback_minutes: 20,
      },
    });
    const { submit, rerender } = renderPolicy(initial);
    await expand();

    const source = field('fallback-source');
    const target = field('fallback-target');

    setValue(source, 'default');
    setValue(target, 'careful');
    await flush();
    click(action(host, 'add-fallback'));
    await flush();
    expect(submit).not.toHaveBeenCalled();
    expect(within(host, '.route-policy-error').textContent).toContain('已有回退规则');

    setValue(source, 'quick');
    await flush();
    setValue(target, 'default');
    await flush();
    click(action(host, 'add-fallback'));
    await flush();

    const addedPolicy: PolicyConfig = {
      projects: {},
      sessions: {},
      fallbacks: { default: 'careful', quick: 'default' },
      fallback_minutes: 20,
    };
    expect(submit).toHaveBeenLastCalledWith({ op: 'policy', version: 7, policy: addedPolicy });

    rerender(baseState({ policy: addedPolicy, version: 8 }));
    await flush();
    const rows = all<HTMLElement>(host, '[data-kind="fallback"]');
    expect(rows.map((node) => node.dataset.key)).toEqual(['default', 'quick']);

    const row = rows.find((node) => node.dataset.key === 'default')!;
    click(row.querySelector('[data-action="delete-fallback"]') as HTMLButtonElement);
    await flush();
    expect(submit).toHaveBeenCalledTimes(1);
    click(row.querySelector('[data-action="delete-fallback"]') as HTMLButtonElement);
    await flush();
    expect(submit).toHaveBeenLastCalledWith({
      op: 'policy',
      version: 8,
      policy: { ...addedPolicy, fallbacks: { quick: 'default' } },
    });

    const minutes = field('fallback-minutes');
    setValue(minutes, '10081');
    await flush();
    click(action(host, 'save-fallback-minutes'));
    await flush();
    expect(submit).toHaveBeenCalledTimes(2);
    expect(within(host, '.route-policy-error').textContent).toContain('1-10080');

    setValue(minutes, '45');
    await flush();
    click(action(host, 'save-fallback-minutes'));
    await flush();
    expect(submit).toHaveBeenLastCalledWith({
      op: 'policy',
      version: 8,
      policy: { ...addedPolicy, fallback_minutes: 45 },
    });
  });
});

describe('RoutePolicy · errors and disabled state', () => {
  it('keeps a rejected submit visible and re-enables the form for retry', async () => {
    const { submit } = renderPolicy(baseState(), {
      submit: async () => {
        throw new Error('版本已过期，请刷新后重试');
      },
    });
    await expand();

    setValue(field('temp-minutes'), '30');
    await flush();
    click(action(host, 'apply-temporary'));
    await flush();

    expect(submit).toHaveBeenCalledTimes(1);
    expect(within(host, '.route-policy-error').textContent).toContain('版本已过期，请刷新后重试');
    expect((action(host, 'apply-temporary') as HTMLButtonElement).disabled).toBe(false);
    expect((field('temp-preset')).disabled).toBe(false);
  });

  it('disables every mutating control when disabled but still allows expanding to inspect', async () => {
    const now = Math.floor(Date.now() / 1000);
    const state = baseState({
      policy: {
        projects: { '/repo': 'default' },
        sessions: { 'sess-1': 'careful' },
        fallbacks: { default: 'careful' },
        fallback_minutes: 15,
      },
      temporary: { id: 'quick', until: now + 600 },
      failovers: { default: { id: 'careful', until: now + 600 } },
    });
    renderPolicy(state, { disabled: true });

    const toggle = action(host, 'toggle-policy') as HTMLButtonElement;
    expect(toggle.disabled).toBe(false);
    await expand();

    const buttonActions = [
      'apply-temporary', 'restore-temporary', 'restore-failover', 'add-fallback',
      'delete-fallback', 'save-fallback-minutes', 'add-project', 'delete-project',
      'add-session', 'delete-session',
    ];
    for (const name of buttonActions) {
      const nodes = all<HTMLButtonElement>(host, `[data-action="${name}"]`);
      expect(nodes.length, name).toBeGreaterThan(0);
      for (const node of nodes) expect(node.disabled, name).toBe(true);
    }
    const controls = [
      'temp-preset', 'temp-minutes', 'fallback-source', 'fallback-target', 'fallback-minutes',
      'project-dir', 'project-preset', 'session-id', 'session-preset',
    ];
    for (const name of controls) {
      const node = field(name);
      expect(node.disabled, name).toBe(true);
    }
  });
});
