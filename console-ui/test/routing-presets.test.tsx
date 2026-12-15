/**
 * Routing presets: master/detail editing, optimistic concurrency fields, immediate delete/order
 * actions, dirty-draft protection and the bounded line diff. The legacy no-presets path stays
 * covered by routing-page.test.tsx.
 */
import type { JSX } from 'preact';
import { useState } from 'preact/hooks';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { PRESET_DIFF_MAX_ROWS, PresetDiff, diffPresetText } from '../src/settings/PresetDiff';
import { RoutingPage } from '../src/settings/RoutingPage';
import type { PresetState, RoutingGuideState, RoutingPreset, SettingsSnapshot } from '../src/settings/types';
import { all, action, bodyText, button, click, fieldControl, flush, makeHost, mount, setValue, text, unmount, within } from './settings/dom';
import { harness, makeBridge } from './settings/fixtures';

let host: HTMLDivElement;

beforeEach(() => {
  host = makeHost();
});

afterEach(() => {
  unmount(host);
  vi.restoreAllMocks();
});

function presetState(patch: Partial<PresetState> = {}): PresetState {
  return {
    items: [
      {
        id: 'default',
        name: '默认路由',
        description: '日常任务',
        instructions: '先问再做。\n超过三个文件先拆步。',
        version: 3,
      },
      {
        id: 'careful',
        name: '谨慎路由',
        description: '高风险任务',
        instructions: '先调研。\n超过三个文件先拆步。',
        version: 2,
      },
      {
        id: 'quick',
        name: '快速路由',
        description: '小改动',
        instructions: '直接执行。',
        version: 1,
      },
    ],
    active: 'default',
    previous: null,
    version: 7,
    revision: 11,
    ...patch,
  };
}

function routingSnapshot(presets = presetState(), patch: Partial<RoutingGuideState> = {}): RoutingGuideState {
  return {
    global_routing_instructions: presets.items.find((item) => item.id === presets.active)?.instructions ?? '',
    subagent_idle_timeout_minutes: 30,
    routing_guide_markdown: '# 路由指南\n- code-reviewer：审查 PR',
    presets,
    ...patch,
  };
}

function mountPresets(options: { presets?: PresetState; routing?: Partial<RoutingGuideState> } = {}) {
  const routing = routingSnapshot(options.presets ?? presetState(), options.routing);
  const h = harness({ snapshot: { routing } });
  const bridge = makeBridge();
  let latest: SettingsSnapshot = h.snapshot();
  const api: { push: (next: RoutingGuideState) => void } = { push: () => undefined };

  function Host(): JSX.Element {
    const [snapshot, setSnapshot] = useState<SettingsSnapshot>(() => latest);
    api.push = (next) => {
      latest = { ...latest, routing: next };
      setSnapshot(latest);
    };
    return (
      <RoutingPage
        data={{ routing: snapshot.routing }}
        loading={false}
        error={null}
        onRetry={() => undefined}
        active
        anchor={null}
        ports={h.ports}
        bridge={bridge}
        errorMessage={null}
      />
    );
  }

  mount(host, <Host />);
  return {
    ...h,
    bridge,
    push: (next: RoutingGuideState) => api.push(next),
    latest: () => latest,
  };
}

function row(id: string): HTMLElement {
  return within(host, `.rp-row[data-preset-id="${id}"]`);
}

function rowSelect(id: string): HTMLButtonElement {
  return within(row(id), '.rp-row-select') as HTMLButtonElement;
}

function rowOrder(): string[] {
  return all<HTMLElement>(host, '.rp-row').map((node) => node.dataset.presetId ?? '');
}

describe('RoutingPage · presets list and selection', () => {
  it('marks the active preset with 当前 and selecting another row only edits it', async () => {
    const h = mountPresets();
    await flush();

    expect(rowOrder()).toEqual(['default', 'careful', 'quick']);
    expect(text(row('default'), '.swb-badge.is-accent')).toBe('当前');
    expect(row('careful').querySelector('.swb-badge.is-accent')).toBeNull();
    expect((fieldControl(host, '名称') as HTMLInputElement).value).toBe('默认路由');
    expect(bodyText(host)).toContain('当前生效：默认路由');

    click(rowSelect('careful'));
    await flush();

    expect(h.calls.saveRoutingGuide).not.toHaveBeenCalled();
    expect(row('default').getAttribute('aria-selected')).toBe('false');
    expect(row('careful').getAttribute('aria-selected')).toBe('true');
    expect((fieldControl(host, '名称') as HTMLInputElement).value).toBe('谨慎路由');
    expect((fieldControl(host, '描述') as HTMLInputElement).value).toBe('高风险任务');
    expect((fieldControl(host, '规则') as HTMLTextAreaElement).value).toBe('先调研。\n超过三个文件先拆步。');
    // The active badge stays on the old preset: selecting is not activating.
    expect(text(row('default'), '.swb-badge.is-accent')).toBe('当前');
    expect(row('careful').querySelector('.swb-badge.is-accent')).toBeNull();
  });

  it('keeps the generated guide labelled with the active preset while editing another draft', async () => {
    const h = mountPresets();
    await flush();

    click(rowSelect('quick'));
    await flush();
    setValue(fieldControl(host, '规则'), '草稿改动');
    await flush();

    expect(bodyText(host)).toContain('当前生效：默认路由');
    expect(bodyText(host)).toContain('按当前生效预设「默认路由」实时渲染');
    expect(within(host, '.swb-guide').classList.contains('is-stale')).toBe(true);
    expect(h.calls.saveRoutingGuide).not.toHaveBeenCalled();
  });
});

describe('RoutingPage · preset saves', () => {
  it('saves name, description, rules and timeout with the edit-start versions', async () => {
    const h = mountPresets();
    await flush();

    setValue(fieldControl(host, '名称'), '默认新名');
    setValue(fieldControl(host, '描述'), '新描述');
    setValue(fieldControl(host, '规则'), '新规则\n第二行');
    setValue(fieldControl(host, '空闲超时（分钟）'), '45');
    await flush();

    click(action(host, 'save'));
    await flush();

    expect(h.calls.saveRoutingGuide).toHaveBeenCalledWith({
      global_routing_instructions: '新规则\n第二行',
      subagent_idle_timeout_minutes: 45,
      preset_action: {
        op: 'save',
        id: 'default',
        name: '默认新名',
        description: '新描述',
        expected: 3,
        activate: false,
        revision: 11,
        expected_timeout: 30,
      },
    });
    expect(h.bridge.refresh).toHaveBeenCalled();
    expect(h.bridge.announce).toHaveBeenCalledWith('预设「默认新名」已保存');
  });

  it('offers 启用 for a clean non-active preset and 保存并启用 once it is dirty', async () => {
    const h = mountPresets();
    await flush();

    click(rowSelect('careful'));
    await flush();

    expect(action(host, 'activate-preset').textContent).toBe('启用');
    click(action(host, 'activate-preset'));
    await flush();
    expect(h.calls.saveRoutingGuide).toHaveBeenCalledWith({
      global_routing_instructions: '先调研。\n超过三个文件先拆步。',
      subagent_idle_timeout_minutes: 30,
      preset_action: {
        op: 'save',
        id: 'careful',
        name: '谨慎路由',
        description: '高风险任务',
        expected: 2,
        activate: true,
        revision: 11,
        expected_timeout: 30,
      },
    });

    setValue(fieldControl(host, '名称'), '谨慎路由 2');
    await flush();
    expect(action(host, 'activate-preset').textContent).toBe('保存并启用');
  });

  it('creates a new preset with id "" and selects the saved item after refresh', async () => {
    const h = mountPresets();
    await flush();
    const created: RoutingPreset = {
      id: 'experiment',
      name: '实验路由',
      description: '实验用',
      instructions: '只做实验。',
      version: 1,
    };
    h.bridge.refresh.mockImplementation(async () => {
      h.push(routingSnapshot(presetState({
        items: [...presetState().items, created],
        revision: 12,
      }), { global_routing_instructions: '只做实验。' }));
    });

    click(action(host, 'new-preset'));
    await flush();
    expect((fieldControl(host, '名称') as HTMLInputElement).value).toBe('');

    setValue(fieldControl(host, '名称'), '实验路由');
    setValue(fieldControl(host, '描述'), '实验用');
    setValue(fieldControl(host, '规则'), '只做实验。');
    await flush();
    click(action(host, 'save'));
    await flush();

    expect(h.calls.saveRoutingGuide).toHaveBeenCalledWith({
      global_routing_instructions: '只做实验。',
      subagent_idle_timeout_minutes: 30,
      preset_action: {
        op: 'save',
        id: '',
        name: '实验路由',
        description: '实验用',
        expected: 0,
        activate: false,
        revision: 11,
        expected_timeout: 30,
      },
    });
    expect(row('experiment').getAttribute('aria-selected')).toBe('true');
    expect((fieldControl(host, '名称') as HTMLInputElement).value).toBe('实验路由');
    expect(action(host, 'save').disabled).toBe(true);
  });

  it('duplicates the current draft into a new unsaved preset', async () => {
    const h = mountPresets();
    await flush();

    click(action(host, 'duplicate-preset'));
    await flush();

    expect((fieldControl(host, '名称') as HTMLInputElement).value).toBe('默认路由 副本');
    expect((fieldControl(host, '规则') as HTMLTextAreaElement).value).toBe('先问再做。\n超过三个文件先拆步。');
    expect(all<HTMLElement>(host, '.rp-row[aria-selected="true"]')).toHaveLength(0);

    click(action(host, 'save'));
    await flush();

    expect(h.calls.saveRoutingGuide).toHaveBeenCalledWith({
      global_routing_instructions: '先问再做。\n超过三个文件先拆步。',
      subagent_idle_timeout_minutes: 30,
      preset_action: {
        op: 'save',
        id: '',
        name: '默认路由 副本',
        description: '日常任务',
        expected: 0,
        activate: false,
        revision: 11,
        expected_timeout: 30,
      },
    });
  });

  it('rejects an empty name and a fractional timeout before calling the port', async () => {
    const h = mountPresets();
    await flush();

    click(action(host, 'new-preset'));
    await flush();
    click(action(host, 'save'));
    await flush();

    expect(h.calls.saveRoutingGuide).not.toHaveBeenCalled();
    expect(bodyText(host)).toContain('请填写预设名称');
    expect(h.bridge.fail).toHaveBeenCalledWith('请填写预设名称');

    setValue(fieldControl(host, '名称'), '临时');
    setValue(fieldControl(host, '空闲超时（分钟）'), '1.5');
    await flush();
    click(action(host, 'save'));
    await flush();

    expect(h.calls.saveRoutingGuide).not.toHaveBeenCalled();
    expect(bodyText(host)).toContain('请填写不小于 0 的整数');
  });
});

describe('RoutingPage · delete and ordering', () => {
  it('requires a second click to delete a non-active preset and sends the collection version', async () => {
    const h = mountPresets();
    await flush();

    click(rowSelect('quick'));
    await flush();
    const deleteButton = action(host, 'delete-preset');
    expect(deleteButton.disabled).toBe(false);

    click(deleteButton);
    await flush();
    expect(deleteButton.textContent).toBe('确认删除?');
    expect(h.calls.saveRoutingGuide).not.toHaveBeenCalled();

    click(deleteButton);
    await flush();

    expect(h.calls.saveRoutingGuide).toHaveBeenCalledWith({
      preset_action: { op: 'delete', id: 'quick', version: 7 },
    });
    expect(h.bridge.announce).toHaveBeenCalledWith('已删除预设「快速路由」');
    // Falls back to the active preset even when refresh has not pushed new items yet.
    expect(row('default').getAttribute('aria-selected')).toBe('true');
    expect((fieldControl(host, '名称') as HTMLInputElement).value).toBe('默认路由');
  });

  it('never allows deleting the active preset', async () => {
    const h = mountPresets();
    await flush();

    const deleteButton = action(host, 'delete-preset');
    expect(deleteButton.disabled).toBe(true);
    expect(deleteButton.title).toBe('当前生效的预设不能删除');
    click(deleteButton);
    await flush();

    expect(h.calls.saveRoutingGuide).not.toHaveBeenCalled();
  });

  it('moves a preset with the up/down buttons and refreshes into the new order', async () => {
    const h = mountPresets();
    await flush();
    const reordered = presetState({
      items: [
        presetState().items[1],
        presetState().items[0],
        presetState().items[2],
      ],
      revision: 12,
    });
    h.bridge.refresh.mockImplementation(async () => {
      h.push(routingSnapshot(reordered));
    });

    const down = within(row('default'), '[data-action="preset-move-down"]');
    click(down);
    await flush();

    expect(h.calls.saveRoutingGuide).toHaveBeenCalledWith({
      preset_action: { op: 'order', ids: ['careful', 'default', 'quick'], version: 7 },
    });
    expect(rowOrder()).toEqual(['careful', 'default', 'quick']);
    expect(row('default').getAttribute('aria-selected')).toBe('true');
  });

  it('reorders by dragging a row onto another row', async () => {
    const h = mountPresets();
    await flush();

    row('quick').dispatchEvent(new Event('dragstart', { bubbles: true, cancelable: true }));
    row('default').dispatchEvent(new Event('dragover', { bubbles: true, cancelable: true }));
    row('default').dispatchEvent(new Event('drop', { bubbles: true, cancelable: true }));
    await flush();

    expect(h.calls.saveRoutingGuide).toHaveBeenCalledWith({
      preset_action: { op: 'order', ids: ['quick', 'default', 'careful'], version: 7 },
    });
  });
});

describe('RoutingPage · dirty draft protection', () => {
  it('keeps a dirty draft across polling refreshes while the list and active badge update', async () => {
    const h = mountPresets();
    await flush();

    setValue(fieldControl(host, '名称'), '草稿名称');
    setValue(fieldControl(host, '规则'), '草稿规则');
    await flush();

    const next = presetState({ active: 'careful', version: 8, revision: 12 });
    h.push(routingSnapshot(next, { global_routing_instructions: '服务端新规则' }));
    await flush();

    expect((fieldControl(host, '名称') as HTMLInputElement).value).toBe('草稿名称');
    expect((fieldControl(host, '规则') as HTMLTextAreaElement).value).toBe('草稿规则');
    expect(text(row('careful'), '.swb-badge.is-accent')).toBe('当前');
    expect(bodyText(host)).toContain('当前生效：谨慎路由');
    expect(bodyText(host)).toContain('按当前生效预设「谨慎路由」实时渲染');
    expect(action(host, 'save').disabled).toBe(false);
  });

  it('asks before discarding a dirty draft, shows a line diff, and cancels or switches', async () => {
    const h = mountPresets();
    await flush();

    setValue(fieldControl(host, '规则'), '草稿独有。\n共享行');
    await flush();

    click(rowSelect('careful'));
    await flush();

    expect(h.calls.saveRoutingGuide).not.toHaveBeenCalled();
    expect(row('default').getAttribute('aria-selected')).toBe('true');
    expect(host.querySelector('.rp-switch-confirm')).not.toBeNull();
    const deleted = all<HTMLElement>(host, '.rp-diff-row[data-kind="del"]').map((node) => node.textContent ?? '');
    const added = all<HTMLElement>(host, '.rp-diff-row[data-kind="add"]').map((node) => node.textContent ?? '');
    expect(deleted.join('\n')).toContain('草稿独有。');
    expect(added.join('\n')).toContain('先调研。');

    click(action(host, 'cancel-switch'));
    await flush();
    expect(host.querySelector('.rp-switch-confirm')).toBeNull();
    expect(row('default').getAttribute('aria-selected')).toBe('true');
    expect((fieldControl(host, '规则') as HTMLTextAreaElement).value).toBe('草稿独有。\n共享行');

    click(rowSelect('careful'));
    await flush();
    click(action(host, 'confirm-switch'));
    await flush();

    expect(h.calls.saveRoutingGuide).not.toHaveBeenCalled();
    expect(host.querySelector('.rp-switch-confirm')).toBeNull();
    expect(row('careful').getAttribute('aria-selected')).toBe('true');
    expect((fieldControl(host, '名称') as HTMLInputElement).value).toBe('谨慎路由');
    expect((fieldControl(host, '规则') as HTMLTextAreaElement).value).toBe('先调研。\n超过三个文件先拆步。');
    expect(action(host, 'save').disabled).toBe(true);
  });

  it('reverts unsaved preset edits back to the saved snapshot', async () => {
    mountPresets();
    await flush();

    setValue(fieldControl(host, '名称'), '改坏了');
    await flush();
    expect(action(host, 'save').disabled).toBe(false);

    click(button(host, '还原'));
    await flush();

    expect((fieldControl(host, '名称') as HTMLInputElement).value).toBe('默认路由');
    expect(action(host, 'save').disabled).toBe(true);
  });
});

describe('PresetDiff · bounded line diff', () => {
  it('renders line-level deletions and additions', async () => {
    mount(host, (
      <PresetDiff current={'第一行\n旧规则\n第三行'} target={'第一行\n新规则\n第三行'} />
    ));
    await flush();

    const rows = all<HTMLElement>(host, '.rp-diff-row');
    expect(rows.map((node) => node.dataset.kind)).toEqual(['same', 'del', 'add', 'same']);
    expect(rows[1].textContent).toContain('旧规则');
    expect(rows[2].textContent).toContain('新规则');
    expect(text(host, '.rp-diff-stat')).toContain('+1');
    expect(text(host, '.rp-diff-stat')).toContain('−1');
  });

  it('reports identical text and caps huge diffs', async () => {
    mount(host, <PresetDiff current={'相同\n内容'} target={'相同\n内容'} />);
    await flush();
    expect(host.querySelectorAll('.rp-diff-row')).toHaveLength(0);
    expect(bodyText(host)).toContain('没有行级差异');

    const before = Array.from({ length: 400 }, (_unused, index) => `旧-${index + 1}`).join('\n');
    const after = Array.from({ length: 400 }, (_unused, index) => `新-${index + 1}`).join('\n');
    const stats = diffPresetText(before, after);
    expect(stats.rows.length).toBe(PRESET_DIFF_MAX_ROWS);
    expect(stats.totalRows).toBeGreaterThan(PRESET_DIFF_MAX_ROWS);
    expect(stats.truncatedRows).toBe(true);

    unmount(host);
    mount(host, <PresetDiff current={before} target={after} />);
    await flush();
    expect(host.querySelectorAll('.rp-diff-row').length).toBe(PRESET_DIFF_MAX_ROWS);
    expect(text(host, '.rp-diff-note')).toContain(`只显示前 ${PRESET_DIFF_MAX_ROWS} 行`);
  });
});

it('compares saved rules without changing the editor or activating the baseline', async () => {
  mountPresets();
  await flush();
  const select = within(host, '[data-action="compare-preset"]') as HTMLSelectElement;
  select.value = 'careful';
  select.dispatchEvent(new Event('change', { bubbles: true }));
  await flush();
  expect(within(host, '.rp-diff').textContent).toContain('先调研。');
  expect((fieldControl(host, '规则') as HTMLTextAreaElement).value).toContain('先问再做。');
});

it('distinguishes the permanent preset from a temporary override while editing', async () => {
  mountPresets({ presets: presetState({
    effective: { id: 'quick', name: '快速路由', source: 'temporary', revision: 12 },
  }) });
  await flush();
  expect(text(row('quick'), '.swb-badge.is-accent')).toBe('当前');
  expect(text(host, '.rp-detail-name .swb-badge')).toBe('永久预设');
  expect(action(host, 'activate-preset').disabled).toBe(false);
  click(rowSelect('quick'));
  await flush();
  expect(text(host, '.rp-detail-name .swb-badge')).toBe('当前生效');
});
