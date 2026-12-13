/**
 * Page 2 — `engines`: immediate switches, serialized optimism, rollback on failure, and the two
 * places the page refuses to guess (a default model that other profiles rely on, an uninstalled
 * binary).
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { useState } from 'preact/hooks';

import { EnginesPage } from '../../src/settings/EnginesPage';
import type { EngineInfo, EngineModel, SettingsPorts, SettingsSnapshot } from '../../src/settings/types';
import { baseSnapshot, engineInfo, harness, makeBridge, profileRecipe } from './fixtures';
import {
  action, all, bodyText, button, click, flush, makeHost, mount, press, setValue, text, toggle, unmount, within,
  switchInput,
} from './dom';

let host: HTMLDivElement;

beforeEach(() => {
  host = makeHost();
});

afterEach(() => {
  unmount(host);
  vi.restoreAllMocks();
});

function mountEngines(options: {
  snapshot?: Partial<SettingsSnapshot>;
  overrides?: Partial<SettingsPorts>;
} = {}) {
  const h = harness({ snapshot: options.snapshot, overrides: options.overrides });
  const snapshot = h.snapshot();
  const bridge = makeBridge();
  const rescan = vi.fn(async () => h.snapshot());

  mount(host, (
    <EnginesPage
      data={{
        engines: snapshot.engines,
        engineIds: Object.keys(snapshot.engines),
        profiles: snapshot.profiles,
      }}
      loading={false}
      error={null}
      onRetry={() => undefined}
      active
      anchor={null}
      ports={h.ports}
      bridge={bridge}
      rescan={rescan}
    />
  ));

  return { ...h, bridge, rescan };
}

/** The page as the workbench renders it: a new snapshot arrives as a new prop identity. */
function mountEnginesLive(options: { snapshot?: Partial<SettingsSnapshot> } = {}) {
  const h = harness({ snapshot: options.snapshot });
  const bridge = makeBridge();
  const api: { push: (patch: Partial<SettingsSnapshot>) => void } = { push: () => undefined };

  function Host(): preact.JSX.Element {
    const [snapshot, setSnapshot] = useState<SettingsSnapshot>(() => h.snapshot());
    api.push = (patch) => setSnapshot((prev) => baseSnapshot({ ...prev, ...patch }));
    return (
      <EnginesPage
        data={{
          engines: snapshot.engines,
          engineIds: Object.keys(snapshot.engines),
          profiles: snapshot.profiles,
        }}
        loading={false}
        error={null}
        onRetry={() => undefined}
        active
        anchor={null}
        ports={h.ports}
        bridge={bridge}
        rescan={async () => h.snapshot()}
      />
    );
  }

  mount(host, <Host />);
  return { ...h, bridge, push: (patch: Partial<SettingsSnapshot>) => api.push(patch) };
}

describe('EnginesPage · catalog', () => {
  it('lists installed engines with their model counts and parks the missing ones', async () => {
    mountEngines();
    await flush();

    expect(bodyText(host)).toContain('2 个引擎已安装');

    const claude = within(host, '#engine-card-claude');
    expect(claude.className).toContain('swb-engine');
    expect(text(claude, '.swb-engine-name')).toBe('Claude Code');
    expect(text(claude, '.swb-engine-meta')).toContain('1/2 个模型');

    // pwsh is `installed: false`, so it lives in the collapsed card, not in the main list.
    const missing = all(host, '.swb-card').find((node) => text(node, '.swb-card-title') === '未检测到');
    expect(missing).toBeTruthy();
    expect(text(missing as Element, '#engine-card-pwsh')).toContain('未安装');
  });

  it('toggles an engine optimistically and announces the new state', async () => {
    const h = mountEngines();
    await flush();

    toggle(switchInput(within(host, '#engine-card-omp'), '启用'), false);
    await flush();

    expect(h.calls.setEngineEnabled).toHaveBeenCalledWith('omp', false);
    expect(h.bridge.announce).toHaveBeenCalledWith('OMP 已停用');
    expect(switchInput(within(host, '#engine-card-omp'), '已停用').checked).toBe(false);
  });

  it('rolls the switch back and states the failure in the engine row', async () => {
    const setEngineEnabled = vi.fn(async () => {
      throw new Error('socket closed');
    });
    mountEngines({ overrides: { setEngineEnabled: setEngineEnabled as never } });
    await flush();

    toggle(switchInput(within(host, '#engine-card-claude'), '启用'), false);
    await flush();

    expect(text(host, '#engine-card-claude .swb-engine-error')).toContain('停用失败');
    expect(switchInput(within(host, '#engine-card-claude'), '启用').checked).toBe(true);
  });
});

describe('EnginesPage · collapse', () => {
  it('collapses only the model body and keeps the engine row mounted', async () => {
    mountEngines();
    await flush();

    const card = (): HTMLElement => within(host, '#engine-card-claude');
    const chevron = (): HTMLButtonElement => within(
      card(),
      '.swb-engine-head button[aria-controls="engine-models-claude"]',
    ) as HTMLButtonElement;
    const body = (): HTMLElement => within(card(), '#engine-models-claude');

    expect(chevron().getAttribute('aria-expanded')).toBe('true');
    expect(body().hasAttribute('hidden')).toBe(false);

    click(chevron());
    await flush();

    // The live bug: the whole row vanished to a 2px border sliver. Only the models may hide — the
    // frame, its head and the chevron that expands it back all stay in the document.
    expect(host.querySelector('#engine-card-claude')).not.toBeNull();
    expect(card().classList.contains('swb-engine')).toBe(true);
    expect(within(card(), '.swb-engine-head')).toBeTruthy();
    expect(text(card(), '.swb-engine-name')).toBe('Claude Code');
    expect(within(card(), '.swb-engine-head .switch, .swb-engine-head label.switch')).toBeTruthy();
    expect(chevron().getAttribute('aria-expanded')).toBe('false');
    expect(body().hasAttribute('hidden')).toBe(true);
    expect(chevron().disabled).toBe(false);

    click(chevron());
    await flush();

    expect(chevron().getAttribute('aria-expanded')).toBe('true');
    expect(body().hasAttribute('hidden')).toBe(false);
    expect(within(card(), '#engine-models-claude')).toBeTruthy();
  });

  it('collapses one engine without touching its siblings', async () => {
    mountEngines();
    await flush();

    const claudeChevron = () => within(
      within(host, '#engine-card-claude'),
      '.swb-engine-head button[aria-controls="engine-models-claude"]',
    );
    const ompBody = () => within(host, '#engine-models-omp');

    click(claudeChevron());
    await flush();

    expect(within(host, '#engine-models-claude').hasAttribute('hidden')).toBe(true);
    expect(ompBody().hasAttribute('hidden')).toBe(false);
    expect(host.querySelector('#engine-card-omp')).not.toBeNull();
  });
});

describe('EnginesPage · models', () => {
  it('asks before disabling a model that a profile uses as its default', async () => {
    const h = mountEngines({
      snapshot: {
        profiles: {
          'code-reviewer': profileRecipe(),
          'haiku-runner': profileRecipe({
            id: 'haiku-runner',
            name: 'Haiku 执行器',
            engine: 'claude',
            default_model: 'claude/haiku-4',
          }),
        },
      },
    });
    await flush();

    toggle(switchInput(within(host, '#engine-card-claude'), 'claude/haiku-4'), false);
    await flush();

    const confirm = within(host, '#engine-card-claude [role="alertdialog"]');
    expect(confirm.getAttribute('aria-label')).toBe('停用模型会影响默认模型');
    expect(confirm.textContent).toContain('claude/sonnet-4.6');
    expect(h.calls.setModelEnabled).not.toHaveBeenCalled();

    click(action(host, 'confirm-disable-model'));
    await flush();

    expect(h.calls.setModelEnabled).toHaveBeenCalledWith('claude', 'claude/haiku-4', false);
  });

  it('batch-toggles every currently enabled model of an engine', async () => {
    const h = mountEngines();
    await flush();

    const claude = within(host, '#engine-card-claude');
    click(button(claude, '全部停用'));
    await flush();

    // Haiku is already off: only Sonnet is sent, otherwise the request would re-disable it needlessly.
    expect(h.calls.setModelsEnabled).toHaveBeenCalledWith('claude', ['claude/sonnet-4.6'], false);
  });

  it('edits a model note in place and saves it on Enter', async () => {
    const h = mountEngines();
    await flush();

    const claude = within(host, '#engine-card-claude');
    click(all<HTMLElement>(claude, 'button').find((node) => node.textContent?.trim() === '备注') as HTMLElement);
    await flush();

    const input = within(host, 'input[aria-label="claude/sonnet-4.6 的备注"]') as HTMLInputElement;
    setValue(input, '首选，长上下文');
    await flush();
    press(input, 'Enter');
    await flush();

    expect(h.calls.setModelNote).toHaveBeenCalledWith('claude', 'claude/sonnet-4.6', '首选，长上下文', undefined);
    expect(host.querySelector('input[aria-label="claude/sonnet-4.6 的备注"]')).toBeNull();
    expect(bodyText(within(host, '#engine-card-claude'))).toContain('首选，长上下文');
  });
});

describe('EnginesPage · rescan', () => {
  it('collapses a failed discovery into the header button', async () => {
    const rescan = vi.fn(async () => {
      throw new Error('spawn failed');
    });
    const h = harness();
    const snapshot = h.snapshot();
    const bridge = makeBridge();
    mount(host, (
      <EnginesPage
        data={{ engines: snapshot.engines, engineIds: Object.keys(snapshot.engines), profiles: snapshot.profiles }}
        loading={false}
        error={null}
        onRetry={() => undefined}
        active
        anchor={null}
        ports={h.ports}
        bridge={bridge}
        rescan={rescan}
      />
    ));
    await flush();

    click(action(host, 'rescan'));
    await flush();

    expect(rescan).toHaveBeenCalledTimes(1);
    expect(bridge.fail).toHaveBeenCalledWith('扫描失败，请检查引擎是否安装');
    expect(text(host, 'header [data-action="rescan"]')).toContain('扫描失败');
  });
});

function modelBlock(engine: string, model: string): HTMLElement {
  const input = switchInput(within(host, `#engine-card-${engine}`), model);
  return input.closest('.swb-model-block') as HTMLElement;
}

function groupHead(engine: string, group: string): HTMLElement {
  const card = within(host, `#engine-card-${engine}`);
  const block = all<HTMLElement>(card, '.swb-group').find((node) => text(node, '.swb-group-name') === group);
  if (!block) throw new Error(`group not found: ${group}`);
  return within(block, '.swb-group-head');
}

// ---- aggregator fixtures: real group shapes, one row per model -----------------------------

/**
 * One model per `group/NN` id, with the first `enabled` members switched on. `spec` keeps the
 * default-fold test honest: it spells out exactly which groups are small, stale, large or empty.
 */
function groupedModels(
  spec: Record<string, readonly [total: number, enabled: number]>,
): EngineModel[] {
  return Object.entries(spec).flatMap(([group, [total, enabled]]) => Array.from(
    { length: total },
    (_, index): EngineModel => ({
      id: `${group}/${group}-${index + 1}`,
      label: `${group} 模型 ${index + 1}`,
      enabled: index < enabled,
      group,
      note: index === 0 ? '主推模型' : null,
    }),
  ));
}

/** A 120-model-shaped aggregator: small active groups, one stale group, one big folded dump. */
function aggregatorEngines(extra: Record<string, EngineInfo> = {}): Record<string, EngineInfo> {
  return {
    ...baseSnapshot().engines,
    omp: engineInfo({
      name: 'OMP',
      binary: 'omp.exe',
      models: groupedModels({
        aliyun: [1, 1],
        clay: [6, 6],
        mid: [30, 8],
        big: [35, 5],
        stale: [5, 2],
        off: [4, 0],
      }),
      disabled_model_groups: ['stale', 'off'],
    }),
    ...extra,
  };
}

/** The `.swb-group` card whose `data-group` is `name` ("" is the switchless trailing bucket). */
function groupCard(engine: string, name: string): HTMLElement {
  const hit = all<HTMLElement>(within(host, `#engine-card-${engine}`), '.swb-group')
    .find((node) => (node.dataset.group ?? null) === name);
  if (!hit) throw new Error(`group not found: ${engine}/${name || 'switchless'}`);
  return hit;
}

function groupBody(engine: string, name: string): HTMLElement {
  return within(host, `#engine-group-${engine}-${name || 'ungrouped'}`);
}

function groupToggle(engine: string, name: string): HTMLButtonElement {
  return within(groupCard(engine, name), '.swb-group-toggle') as HTMLButtonElement;
}

describe('EnginesPage · group fold', () => {
  it('applies the legacy default-fold rule to every group shape', async () => {
    mountEngines({ snapshot: { engines: aggregatorEngines() } });
    await flush();

    const collapsed = (name: string): string => groupCard('omp', name).dataset.collapsed ?? '';

    // Small active groups open themselves — the whole point of the fold: 6/6 must not be hidden.
    expect(collapsed('aliyun')).toBe('false');
    expect(collapsed('clay')).toBe('false');
    // 8/30 sits exactly on the boundary: still "small and active".
    expect(collapsed('mid')).toBe('false');
    // A >30-model dump and an empty group start folded.
    expect(collapsed('big')).toBe('true');
    expect(collapsed('off')).toBe('true');
    expect(groupBody('omp', 'big').hasAttribute('hidden')).toBe(true);
    expect(groupBody('omp', 'big').children.length).toBe(35);
    expect(groupBody('omp', 'clay').hasAttribute('hidden')).toBe(false);
    expect(groupBody('omp', 'clay').children.length).toBe(6);

    // Legacy status pills: a disabled group that still has cherry-picks warns about new models.
    expect(text(groupCard('omp', 'stale'), '.swb-group-stale')).toBe('新模型默认停用');
    expect(within(groupCard('omp', 'stale'), '.swb-group-stale').getAttribute('title'))
      .toContain('新发现的模型默认停用');
    expect(text(groupCard('omp', 'off'), '.swb-badge')).toBe('整组停用');
    expect(text(groupCard('omp', 'clay'), '.swb-group-count')).toBe('6/6');
  });

  it('folds a single-group engine only when it is long', async () => {
    const engines = baseSnapshot().engines;
    mountEngines({
      snapshot: {
        engines: {
          ...engines,
          kimi: engineInfo({ name: 'Kimi', models: groupedModels({ 'kimi-code': [12, 3] }) }),
          agy: engineInfo({ name: 'AGY', models: groupedModels({ gemini: [25, 5] }) }),
        },
      },
    });
    await flush();

    // One named group: the `<= 20` half of the rule leaves a short catalog open…
    expect(groupCard('kimi', 'kimi-code').dataset.collapsed).toBe('false');
    // …and folds the 25-model one.
    expect(groupCard('agy', 'gemini').dataset.collapsed).toBe('true');
  });

  it('collapses only its own body, keeping the head, the switch and the sibling groups intact', async () => {
    const h = mountEngines({ snapshot: { engines: aggregatorEngines() } });
    await flush();

    const foldToggle = (): HTMLButtonElement => groupToggle('omp', 'clay');
    const groupSwitch = (): HTMLInputElement => within(
      groupCard('omp', 'clay'),
      '.swb-group-head label.switch input',
    ) as HTMLInputElement;

    expect(foldToggle().getAttribute('aria-expanded')).toBe('true');
    expect(foldToggle().getAttribute('aria-controls')).toBe('engine-group-omp-clay');
    expect(groupSwitch().checked).toBe(true);

    click(foldToggle());
    await flush();

    expect(groupBody('omp', 'clay').hasAttribute('hidden')).toBe(true);
    expect(groupCard('omp', 'clay').dataset.collapsed).toBe('true');
    expect(foldToggle().getAttribute('aria-expanded')).toBe('false');
    // Head + tri-state switch stay mounted and operable; the fold never writes the group flag.
    expect(within(groupCard('omp', 'clay'), '.swb-group-head')).toBeTruthy();
    expect(groupSwitch().isConnected).toBe(true);
    expect(groupSwitch().checked).toBe(true);
    expect(groupSwitch().disabled).toBe(false);
    expect(h.calls.setModelGroupEnabled).not.toHaveBeenCalled();
    // Siblings keep their own fold state.
    expect(groupBody('omp', 'aliyun').hasAttribute('hidden')).toBe(false);
    expect(groupCard('omp', 'big').dataset.collapsed).toBe('true');

    // The switch still works while folded, and flipping it never unfolds the group.
    toggle(groupSwitch(), false);
    await flush();
    expect(h.calls.setModelGroupEnabled).toHaveBeenCalledWith('omp', 'clay', false);
    expect(groupCard('omp', 'clay').dataset.collapsed).toBe('true');

    click(foldToggle());
    await flush();
    expect(groupBody('omp', 'clay').hasAttribute('hidden')).toBe(false);
    expect(foldToggle().getAttribute('aria-expanded')).toBe('true');
  });

  it('expands and collapses every group of one engine from the action bar', async () => {
    mountEngines({ snapshot: { engines: aggregatorEngines() } });
    await flush();

    const card = within(host, '#engine-card-omp');
    const expandAll = within(card, '[data-action="expand-all-groups"]') as HTMLButtonElement;
    const collapseAll = within(card, '[data-action="collapse-all-groups"]') as HTMLButtonElement;
    const names = ['aliyun', 'clay', 'mid', 'big', 'stale', 'off'];

    expect(expandAll.disabled).toBe(false);
    expect(collapseAll.disabled).toBe(false);

    click(collapseAll);
    await flush();
    for (const name of names) {
      expect(groupCard('omp', name).dataset.collapsed, name).toBe('true');
      expect(groupBody('omp', name).hasAttribute('hidden'), name).toBe(true);
    }
    expect(collapseAll.disabled).toBe(true);
    expect(expandAll.disabled).toBe(false);

    click(expandAll);
    await flush();
    for (const name of names) {
      expect(groupCard('omp', name).dataset.collapsed, name).toBe('false');
      expect(groupBody('omp', name).hasAttribute('hidden'), name).toBe(false);
    }
    expect(expandAll.disabled).toBe(true);
    expect(collapseAll.disabled).toBe(false);

    // Only this engine moved: Claude's group is still open, and it has no bulk group bar.
    expect(groupCard('claude', 'claude').dataset.collapsed).toBe('false');
    expect(within(host, '#engine-card-claude').querySelector('[data-action="expand-all-groups"]')).toBeNull();
  });

  it('keeps a manual fold across a data refresh', async () => {
    const h = mountEnginesLive({ snapshot: { engines: aggregatorEngines() } });
    await flush();

    // A default-folded group opened by hand stays open, and a default-open group folded by hand
    // stays folded, even after a fresh snapshot replaces the catalog.
    click(groupToggle('omp', 'big'));
    await flush();
    click(groupToggle('omp', 'clay'));
    await flush();
    expect(groupCard('omp', 'big').dataset.collapsed).toBe('false');
    expect(groupCard('omp', 'clay').dataset.collapsed).toBe('true');

    h.push({ routing: { global_routing_instructions: '刷新后折叠状态不变。', subagent_idle_timeout_minutes: 30, routing_guide_markdown: '# 指南' } });
    await flush();

    expect(groupCard('omp', 'big').dataset.collapsed).toBe('false');
    expect(groupBody('omp', 'big').hasAttribute('hidden')).toBe(false);
    expect(groupCard('omp', 'clay').dataset.collapsed).toBe('true');
    expect(groupBody('omp', 'clay').hasAttribute('hidden')).toBe(true);
    // Untouched groups keep their default fold.
    expect(groupCard('omp', 'off').dataset.collapsed).toBe('true');
  });
});

describe('EnginesPage · engine search', () => {
  it('filters models per engine, unfolding matches temporarily and restoring folds on clear', async () => {
    mountEngines({ snapshot: { engines: aggregatorEngines() } });
    await flush();

    const card = within(host, '#engine-card-omp');
    const search = (): HTMLInputElement => within(card, '.swb-engine-search input') as HTMLInputElement;
    expect(search().placeholder).toBe('筛选分组、模型或备注');
    expect(groupCard('omp', 'big').dataset.collapsed).toBe('true');

    setValue(search(), 'big-33');
    await flush();

    // One matching row, and the group it lives in is unfolded only for the lifetime of the query.
    expect(all(card, '.swb-group').length).toBe(1);
    expect(groupCard('omp', 'big').dataset.collapsed).toBe('false');
    expect(groupBody('omp', 'big').hasAttribute('hidden')).toBe(false);
    expect(all(groupCard('omp', 'big'), '.swb-model-block').length).toBe(1);
    // The surviving row keeps its own confirmed state (big-33 is outside the fixture's 5 enabled).
    expect(switchInput(groupCard('omp', 'big'), 'big/big-33').checked).toBe(false);
    // Another engine is not affected by this engine's query.
    expect(all(within(host, '#engine-card-claude'), '.swb-model-block').length).toBe(2);

    setValue(search(), '');
    await flush();

    // Clearing restores the default fold instead of latching the temporary expansion.
    expect(groupCard('omp', 'big').dataset.collapsed).toBe('true');
    expect(groupBody('omp', 'big').hasAttribute('hidden')).toBe(true);
    expect(all(card, '.swb-group').length).toBe(6);

    // A group-name hit keeps the whole group; the match is case-insensitive.
    setValue(search(), 'CLAY');
    await flush();
    expect(all(groupCard('omp', 'clay'), '.swb-model-block').length).toBe(6);
    expect(all(card, '.swb-group').length).toBe(1);

    // Notes are searchable too.
    setValue(search(), '主推');
    await flush();
    expect(all(card, '.swb-group').length).toBe(6);
    expect(all(card, '.swb-model-block').length).toBe(6);

    // A group folded by hand is unfolded by the query and folded again when the query goes away.
    setValue(search(), '');
    await flush();
    click(groupToggle('omp', 'clay'));
    await flush();
    expect(groupCard('omp', 'clay').dataset.collapsed).toBe('true');
    setValue(search(), 'clay');
    await flush();
    expect(groupCard('omp', 'clay').dataset.collapsed).toBe('false');
    setValue(search(), '');
    await flush();
    expect(groupCard('omp', 'clay').dataset.collapsed).toBe('true');

    setValue(search(), '没有这个模型');
    await flush();
    expect(text(card, '.list-empty')).toBe('没有匹配的分组或模型');
    expect(all(card, '.swb-group').length).toBe(0);
  });

  it('clears its own query on Escape without letting the key reach the workbench', async () => {
    mountEngines({ snapshot: { engines: aggregatorEngines() } });
    await flush();

    const card = within(host, '#engine-card-omp');
    const search = within(card, '.swb-engine-search input') as HTMLInputElement;
    expect(search.hasAttribute('data-esc-local')).toBe(true);

    setValue(search, 'clay');
    await flush();
    expect(all(card, '.swb-group').length).toBe(1);

    const outer = vi.fn();
    document.addEventListener('keydown', outer);
    const escape = new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true });
    search.dispatchEvent(escape);
    document.removeEventListener('keydown', outer);
    await flush();

    expect(escape.defaultPrevented).toBe(true);
    expect(outer).not.toHaveBeenCalled();
    expect(search.value).toBe('');
    expect(all(card, '.swb-group').length).toBe(6);

    // An empty field leaves Escape alone: there is nothing local to clear.
    const idle = new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true });
    search.dispatchEvent(idle);
    await flush();
    expect(idle.defaultPrevented).toBe(false);
  });

  it('filters a long flat engine without inventing group chrome', async () => {
    const engines = baseSnapshot().engines;
    mountEngines({
      snapshot: {
        engines: {
          ...engines,
          codex: engineInfo({
            name: 'Codex',
            binary: 'codex.cmd',
            models: Array.from({ length: 12 }, (_, index) => ({
              id: `gpt-flat-${index + 1}`,
              label: `GPT Flat ${index + 1}`,
              enabled: true,
              note: index === 0 ? '长上下文' : null,
            })),
          }),
        },
      },
    });
    await flush();

    const card = within(host, '#engine-card-codex');
    expect(all(card, '.swb-group').length).toBe(0);
    expect(all(card, '.swb-group-toggle').length).toBe(0);
    expect(all(card, '.swb-model-block').length).toBe(12);

    const search = within(card, '.swb-engine-search input') as HTMLInputElement;
    setValue(search, 'gpt-flat-7');
    await flush();
    expect(all(card, '.swb-model-block').length).toBe(1);
    expect(all(card, '.swb-group-toggle').length).toBe(0);

    setValue(search, '长上下文');
    await flush();
    expect(all(card, '.swb-model-block').length).toBe(1);

    setValue(search, 'nope');
    await flush();
    expect(text(card, '.list-empty')).toBe('没有匹配的分组或模型');
  });
});

describe('EnginesPage · flat engines', () => {
  it('renders model rows directly when no named group exists', async () => {
    mountEngines({
      snapshot: {
        engines: {
          ...baseSnapshot().engines,
          codex: engineInfo({
            name: 'Codex',
            binary: 'codex.cmd',
            models: [
              { id: 'gpt-5', label: 'GPT-5', enabled: true },
              { id: 'gpt-5-mini', label: 'GPT-5 mini', enabled: false },
            ],
          }),
        },
      },
    });
    await flush();

    const card = within(host, '#engine-card-codex');
    expect(all(card, '.swb-group').length).toBe(0);
    expect(all(card, '.swb-group-toggle').length).toBe(0);
    expect(all(card, '.swb-model-block').length).toBe(2);
    expect(switchInput(card, 'gpt-5-mini').checked).toBe(false);
    // A 2-model catalog needs neither a fold bar nor a filter box.
    expect(card.querySelector('[data-action="expand-all-groups"]')).toBeNull();
    expect(card.querySelector('[data-action="collapse-all-groups"]')).toBeNull();
    expect(card.querySelector('.swb-engine-search')).toBeNull();
  });
});

describe('EnginesPage · note writes', () => {
  it('does not re-enable a disabled model when only its note is saved', async () => {
    const h = mountEngines();
    await flush();

    const block = modelBlock('claude', 'claude/haiku-4');
    expect(switchInput(block, 'claude/haiku-4').checked).toBe(false);
    click(button(block, '备注'));
    await flush();

    const input = within(host, 'input[aria-label="claude/haiku-4 的备注"]') as HTMLInputElement;
    setValue(input, '备用');
    await flush();
    press(input, 'Enter');
    await flush();

    // Note-only: no `enabled` argument, so the Hub keeps the model switched off.
    expect(h.calls.setModelNote).toHaveBeenCalledWith('claude', 'claude/haiku-4', '备用', undefined);
    expect(h.calls.setModelEnabled).not.toHaveBeenCalled();
    expect(switchInput(within(host, '#engine-card-claude'), 'claude/haiku-4').checked).toBe(false);
  });

  it('rolls back both the note text and the switch when the note write fails', async () => {
    const engines = baseSnapshot().engines;
    mountEngines({
      snapshot: {
        engines: {
          ...engines,
          claude: engineInfo({
            ...engines.claude,
            models: (engines.claude.models ?? []).map((model) => (
              model.id === 'claude/sonnet-4.6' ? { ...model, note: '旧备注' } : model
            )),
          }),
        },
      },
      overrides: {
        setModelNote: vi.fn(async () => {
          throw new Error('disk full');
        }) as never,
      },
    });
    await flush();

    click(button(modelBlock('claude', 'claude/sonnet-4.6'), '备注'));
    await flush();
    const input = within(host, 'input[aria-label="claude/sonnet-4.6 的备注"]') as HTMLInputElement;
    expect(input.value).toBe('旧备注');
    setValue(input, '新备注');
    await flush();
    press(input, 'Enter');
    await flush();

    expect(text(host, '#engine-card-claude .swb-engine-error')).toContain('保存备注失败');
    expect(within(host, '#engine-card-claude').textContent).toContain('disk full');
    // Both halves of the optimistic write are undone: the switch never moved, the text is confirmed.
    expect(switchInput(within(host, '#engine-card-claude'), 'claude/sonnet-4.6').checked).toBe(true);
    expect((within(host, 'input[aria-label="claude/sonnet-4.6 的备注"]') as HTMLInputElement).value).toBe('旧备注');
  });

  it('keeps an unsaved note while a fresh snapshot arrives', async () => {
    const h = mountEnginesLive();
    await flush();

    click(button(modelBlock('claude', 'claude/sonnet-4.6'), '备注'));
    await flush();
    const input = within(host, 'input[aria-label="claude/sonnet-4.6 的备注"]') as HTMLInputElement;
    setValue(input, '还没保存的备注');
    await flush();

    h.push({ profiles: { 'code-reviewer': profileRecipe({ name: '代码审查员 v2' }) } });
    await flush();

    const stillThere = within(host, 'input[aria-label="claude/sonnet-4.6 的备注"]') as HTMLInputElement;
    expect(stillThere.value).toBe('还没保存的备注');
  });
});

describe('EnginesPage · intent races and group rollback', () => {
  it('a stale failure does not overwrite a newer queued intent', async () => {
    const setModelEnabled = vi.fn()
      .mockRejectedValueOnce(new Error('socket closed'))
      .mockResolvedValue(undefined);
    mountEngines({ overrides: { setModelEnabled: setModelEnabled as never } });
    await flush();

    const claude = within(host, '#engine-card-claude');
    const model = switchInput(claude, 'claude/sonnet-4.6');
    toggle(model, false);
    // Two intents land before the first write has a chance to fail.
    toggle(model, true);
    await flush();

    expect(setModelEnabled).toHaveBeenCalledTimes(2);
    expect(setModelEnabled.mock.calls[1][2]).toBe(true);
    // The newer intent holds the row: the earlier failure rolled nothing back.
    expect(switchInput(within(host, '#engine-card-claude'), 'claude/sonnet-4.6').checked).toBe(true);
    expect(host.querySelector('#engine-card-claude .swb-engine-error')).toBeNull();
  });

  it('keeps the latest group flag visible when an older group write fails', async () => {
    let rejectFirst!: (error: Error) => void;
    let finishSecond!: () => void;
    const setModelGroupEnabled = vi.fn()
      .mockImplementationOnce(() => new Promise<void>((_, reject) => { rejectFirst = reject; }))
      .mockImplementationOnce(() => new Promise<void>((resolve) => { finishSecond = resolve; }));
    mountEngines({ overrides: { setModelGroupEnabled } });
    await flush();

    const input = () => within(groupHead('omp', 'glm'), 'input') as HTMLInputElement;
    toggle(input(), true);
    await flush();
    toggle(input(), false);
    await flush();
    expect(groupHead('omp', 'glm').textContent).toContain('整组停用');

    rejectFirst(new Error('write failed'));
    await flush();
    expect(setModelGroupEnabled.mock.calls).toEqual([['omp', 'glm', true], ['omp', 'glm', false]]);
    expect(groupHead('omp', 'glm').textContent).toContain('整组停用');
    finishSecond();
    await flush();
    expect(input().checked).toBe(false);
  });

  it('restores the exact mixed states of a failed group toggle', async () => {
    const setModelGroupEnabled = vi.fn(async () => {
      throw new Error('write failed');
    });
    mountEngines({ overrides: { setModelGroupEnabled: setModelGroupEnabled as never } });
    await flush();

    // Sonnet is on, Haiku is off: the group switch is indeterminate, so enabling it flips both.
    toggle(within(groupHead('claude', 'claude'), 'input') as HTMLInputElement, true);
    await flush();

    expect(text(host, '#engine-card-claude .swb-engine-error')).toContain('启用失败');
    const claude = within(host, '#engine-card-claude');
    expect(switchInput(claude, 'claude/sonnet-4.6').checked).toBe(true);
    expect(switchInput(claude, 'claude/haiku-4').checked).toBe(false);
  });
});

describe('EnginesPage · bulk actions', () => {
  it('disables a bulk button whose target list is empty, naming the reason', async () => {
    const engines = baseSnapshot().engines;
    mountEngines({
      snapshot: {
        engines: {
          ...engines,
          claude: engineInfo({
            ...engines.claude,
            models: (engines.claude.models ?? []).map((model) => ({ ...model, enabled: false })),
          }),
        },
      },
    });
    await flush();

    const claude = within(host, '#engine-card-claude');
    const enableAll = within(claude, '[data-action="enable-all-models"]') as HTMLButtonElement;
    const disableAll = within(claude, '[data-action="disable-all-models"]') as HTMLButtonElement;
    expect(enableAll.disabled).toBe(false);
    expect(disableAll.disabled).toBe(true);
    expect(disableAll.title).toBe('已全部停用');

    const omp = within(host, '#engine-card-omp');
    const ompEnable = within(omp, '[data-action="enable-all-models"]') as HTMLButtonElement;
    expect(ompEnable.disabled).toBe(true);
    expect(ompEnable.title).toBe('已全部启用');
  });

  it('asks before a bulk disable and says 无可用回退 when nothing survives', async () => {
    const engines = baseSnapshot().engines;
    const h = mountEngines({
      snapshot: {
        profiles: {
          'code-reviewer': profileRecipe(),
          'haiku-runner': profileRecipe({
            id: 'haiku-runner',
            name: 'Haiku 执行器',
            engine: 'claude',
            default_model: 'claude/haiku-4',
          }),
        },
        engines: {
          ...engines,
          claude: engineInfo({
            ...engines.claude,
            models: [
              { id: 'claude/sonnet-4.6', enabled: true, group: 'claude' },
              { id: 'claude/haiku-4', enabled: true, group: 'claude' },
              { id: 'claude/opus-4', enabled: true, group: 'opus' },
            ],
          }),
        },
      },
    });
    await flush();

    click(within(within(host, '#engine-card-claude'), '[data-action="disable-all-models"]') as HTMLButtonElement);
    await flush();

    const confirm = within(host, '#engine-card-claude [role="alertdialog"]');
    expect(confirm.textContent).toContain('claude/haiku-4');
    expect(confirm.textContent).toContain('无可用回退');
    expect(h.calls.setModelsEnabled).not.toHaveBeenCalled();

    click(action(host, 'confirm-disable-model'));
    await flush();

    expect(h.calls.setModelsEnabled).toHaveBeenCalledWith(
      'claude',
      ['claude/sonnet-4.6', 'claude/haiku-4', 'claude/opus-4'],
      false,
    );
  });

  it('offers a fallback outside the group it is disabling', async () => {
    const engines = baseSnapshot().engines;
    const h = mountEngines({
      snapshot: {
        profiles: {
          'code-reviewer': profileRecipe(),
          'haiku-runner': profileRecipe({
            id: 'haiku-runner',
            name: 'Haiku 执行器',
            engine: 'claude',
            default_model: 'claude/haiku-4',
          }),
        },
        engines: {
          ...engines,
          claude: engineInfo({
            ...engines.claude,
            models: [
              { id: 'claude/sonnet-4.6', enabled: true, group: 'claude' },
              { id: 'claude/haiku-4', enabled: true, group: 'claude' },
              { id: 'claude/opus-4', enabled: true, group: 'opus' },
            ],
          }),
        },
      },
    });
    await flush();

    toggle(within(groupHead('claude', 'claude'), 'input') as HTMLInputElement, false);
    await flush();

    const confirm = within(host, '#engine-card-claude [role="alertdialog"]');
    expect(confirm.textContent).toContain('claude/opus-4');
    expect(h.calls.setModelGroupEnabled).not.toHaveBeenCalled();

    click(action(host, 'confirm-disable-model'));
    await flush();

    expect(h.calls.setModelGroupEnabled).toHaveBeenCalledWith('claude', 'claude', false);
  });
});
