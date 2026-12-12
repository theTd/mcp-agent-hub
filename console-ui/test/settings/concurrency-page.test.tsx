/**
 * Page 3 — `concurrency`: one draft over two scopes, the queue telemetry beside the numbers, and the
 * rule that only engines whose draft actually changed get a per-engine write.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { useState } from 'preact/hooks';

import { ConcurrencyPage } from '../../src/settings/ConcurrencyPage';
import type { SettingsPorts, SettingsSnapshot } from '../../src/settings/types';
import { baseSnapshot, concurrencyDoc, engineInfo, harness, makeBridge } from './fixtures';
import {
  action, bodyText, button, click, fieldControl, flush, makeHost, mount, setValue, text, unmount, within,
} from './dom';

let host: HTMLDivElement;

beforeEach(() => {
  host = makeHost();
});

afterEach(() => {
  unmount(host);
  vi.restoreAllMocks();
});

function mountConcurrency(options: {
  snapshot?: Partial<SettingsSnapshot>;
  overrides?: Partial<SettingsPorts>;
} = {}) {
  const h = harness({ snapshot: options.snapshot, overrides: options.overrides });
  const snapshot = h.snapshot();
  const bridge = makeBridge();

  mount(host, (
    <ConcurrencyPage
      data={{
        concurrency: snapshot.concurrency,
        engines: snapshot.engines,
        engineIds: ['claude', 'omp'],
      }}
      loading={false}
      error={null}
      onRetry={() => undefined}
      active={false}
      anchor={null}
      ports={h.ports}
      bridge={bridge}
      errorMessage={null}
    />
  ));

  return { ...h, bridge };
}

/** A page that really receives a second snapshot, the way a poll or another page's save does. */
function mountConcurrencyLive() {
  const h = harness();
  const bridge = makeBridge();
  const api: { push: (patch: Partial<SettingsSnapshot>) => void } = { push: () => undefined };

  function Host(): preact.JSX.Element {
    const [snapshot, setSnapshot] = useState<SettingsSnapshot>(() => h.snapshot());
    api.push = (patch) => setSnapshot((prev) => baseSnapshot({ ...prev, ...patch }));
    return (
      <ConcurrencyPage
        data={{
          concurrency: snapshot.concurrency,
          engines: snapshot.engines,
          engineIds: ['claude', 'omp'],
        }}
        loading={false}
        error={null}
        onRetry={() => undefined}
        active={false}
        anchor={null}
        ports={h.ports}
        bridge={bridge}
        errorMessage={null}
      />
    );
  }

  mount(host, <Host />);
  return { ...h, bridge, push: (patch: Partial<SettingsSnapshot>) => api.push(patch) };
}

describe('ConcurrencyPage · telemetry', () => {
  it('renders the global ceiling, both engine scopes and the queue', async () => {
    mountConcurrency();
    await flush();

    expect((fieldControl(host, '默认同时运行上限') as HTMLInputElement).value).toBe('4');
    expect((fieldControl(host, '排队上限') as HTMLInputElement).value).toBe('200');

    expect((fieldControl(within(host, '#engine-claude'), '本引擎上限') as HTMLInputElement).value).toBe('2');
    expect((fieldControl(within(host, '#engine-omp'), '本引擎上限') as HTMLInputElement).value).toBe('');
    expect(text(within(host, '#engine-claude'), '.swb-engine-head')).toContain('1 / 2 运行中');

    expect(bodyText(host)).toContain('运行中 2 · 排队 1/200');
    expect(text(host, '.swb-queue-title')).toBe('重构 settings 模块');
    expect(text(host, '.swb-queue-position')).toBe('#1');
    expect(text(host, '.swb-queue-row')).toContain('OMP 执行器');
  });

  it('says the queue is empty instead of rendering an empty list', async () => {
    mountConcurrency({
      snapshot: {
        concurrency: {
          ...harness().snapshot().concurrency,
          queued: [],
          queue_depth: 0,
        },
      },
    });
    await flush();

    expect(bodyText(host)).toContain('队列是空的');
  });

  it('refreshes on demand and pauses the timer while the draft is dirty', async () => {
    const h = mountConcurrency();
    await flush();

    click(button(host, '刷新'));
    await flush();
    expect(h.bridge.refresh).toHaveBeenCalled();

    setValue(fieldControl(host, '默认同时运行上限'), '6');
    await flush();
    expect(text(host, '.swb-page-head')).toContain('编辑中，暂停自动刷新');
  });
});

describe('ConcurrencyPage · save', () => {
  it('writes the global ceiling and leaves untouched engines alone', async () => {
    const h = mountConcurrency();
    await flush();

    setValue(fieldControl(host, '默认同时运行上限'), '6');
    await flush();
    expect(action(host, 'save').disabled).toBe(false);

    click(action(host, 'save'));
    await flush();

    expect(h.calls.saveGlobalConcurrency).toHaveBeenCalledWith({ default: 6, max_queue: 200 });
    const global = [...host.querySelectorAll('.swb-card')].find((card) => text(card, '.swb-card-title') === '全局');
    expect(global?.querySelector('.swb-row-saved')?.textContent).toContain('已保存');
    expect(h.calls.saveEngineConcurrency).not.toHaveBeenCalled();
    expect(h.bridge.announce).toHaveBeenCalledWith('并发设置已保存：全局 6，排队上限 200');
    expect(h.bridge.refresh).toHaveBeenCalled();
  });

  it('sends only the engine whose limit changed, and no global write', async () => {
    const h = mountConcurrency();
    await flush();

    setValue(fieldControl(within(host, '#engine-omp'), '本引擎上限'), '3');
    await flush();
    click(action(host, 'save'));
    await flush();

    // An engine-only edit is an engine-only write: the global ceiling is already what it shows.
    expect(h.calls.saveGlobalConcurrency).not.toHaveBeenCalled();
    expect(h.calls.saveEngineConcurrency).toHaveBeenCalledTimes(1);
    expect(h.calls.saveEngineConcurrency).toHaveBeenCalledWith('omp', { max_concurrency: 3, model_group_limits: {} });
  });

  it('refuses an out-of-range ceiling before it touches the network', async () => {
    const h = mountConcurrency();
    await flush();

    setValue(fieldControl(host, '默认同时运行上限'), '0');
    await flush();
    click(action(host, 'save'));
    await flush();

    expect(h.calls.saveGlobalConcurrency).not.toHaveBeenCalled();
    expect(bodyText(host)).toContain('上限必须在 1–64 之间');
    expect(h.bridge.fail).toHaveBeenCalledWith('请先修正标红的上限');
  });

  it('restores the seeded draft from 还原', async () => {
    mountConcurrency();
    await flush();

    setValue(fieldControl(host, '默认同时运行上限'), '9');
    await flush();
    click(button(host, '还原'));
    await flush();

    expect((fieldControl(host, '默认同时运行上限') as HTMLInputElement).value).toBe('4');
    expect(action(host, 'save').disabled).toBe(true);
  });
});

describe('ConcurrencyPage · dirty draft vs. snapshots', () => {
  it('re-renders live usage without wiping a dirty cap input', async () => {
    const h = mountConcurrencyLive();
    await flush();

    setValue(fieldControl(host, '默认同时运行上限'), '6');
    await flush();

    h.push({
      concurrency: concurrencyDoc({
        usage: {
          claude: { limit: 2, active: 2, queued: 1, groups: { claude: { limit: 1, active: 1 } } },
          omp: { limit: 4, active: 0 },
        },
        queue_depth: 2,
      }),
    });
    await flush();

    expect((fieldControl(host, '默认同时运行上限') as HTMLInputElement).value).toBe('6');
    expect(bodyText(host)).toContain('运行中 2 · 排队 2/200');
    expect(text(host, '.swb-page-head')).toContain('编辑中，暂停自动刷新');
  });

  it('follows a snapshot again once the draft is clean', async () => {
    const h = mountConcurrencyLive();
    await flush();

    h.push({
      concurrency: concurrencyDoc({
        config: { default: 7, engines: { claude: 2 }, model_groups: { claude: { claude: 1 } }, max_queue: 200 },
      }),
    });
    await flush();

    expect((fieldControl(host, '默认同时运行上限') as HTMLInputElement).value).toBe('7');
  });
});

describe('ConcurrencyPage · incremental commits', () => {
  it('keeps committed sections confirmed and the rest dirty when a later engine fails', async () => {
    const saveEngineConcurrency = vi.fn(async (engine: string) => {
      if (engine === 'omp') throw new Error('socket closed');
    });
    mountConcurrency({ overrides: { saveEngineConcurrency: saveEngineConcurrency as never } });
    await flush();

    setValue(fieldControl(within(host, '#engine-claude'), '本引擎上限'), '5');
    setValue(fieldControl(within(host, '#engine-omp'), '本引擎上限'), '3');
    await flush();
    click(action(host, 'save'));
    await flush();

    expect(saveEngineConcurrency.mock.calls.map((call) => call[0])).toEqual(['claude', 'omp']);
    // The first engine landed: its row says so and its value is part of the confirmed baseline.
    expect(text(within(host, '#engine-claude'), '.swb-row-saved')).toContain('已保存');
    // The second did not: the Save button stops pretending the page is clean.
    expect(text(host, '[data-action="save"]')).toBe('1 项未保存');
    expect(bodyText(host)).toContain('socket closed');

    click(button(host, '还原'));
    await flush();

    // 还原 goes back to committed values: claude keeps the value that actually reached the Hub.
    expect((fieldControl(within(host, '#engine-claude'), '本引擎上限') as HTMLInputElement).value).toBe('5');
    expect((fieldControl(within(host, '#engine-omp'), '本引擎上限') as HTMLInputElement).value).toBe('');
    expect(action(host, 'save').disabled).toBe(true);
  });

  it('never renders or submits the synthetic ungrouped bucket as a group cap', async () => {
    const h = mountConcurrency({
      snapshot: {
        engines: {
          ...harness().snapshot().engines,
          omp: engineInfo({ name: 'OMP', binary: 'omp.exe', models: [{ id: 'bare-model', enabled: true }] }),
        },
        concurrency: concurrencyDoc({
          config: {
            default: 4,
            engines: { claude: 2 },
            model_groups: { omp: { '': 2 } },
            max_queue: 200,
            queue_timeout_sec: 900,
          },
        }),
      },
    });
    await flush();

    // Neither the catalog's switchless bucket nor a stored "" key becomes an editable row.
    expect(within(host, '#engine-omp').querySelectorAll('.swb-group-row')).toHaveLength(0);

    setValue(fieldControl(within(host, '#engine-omp'), '本引擎上限'), '3');
    await flush();
    click(action(host, 'save'));
    await flush();

    expect(h.calls.saveEngineConcurrency).toHaveBeenCalledWith('omp', { max_concurrency: 3, model_group_limits: {} });
  });
});
