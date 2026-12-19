import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { useState } from 'preact/hooks';

import { RoutingCriticPage } from '../../src/settings/RoutingCriticPage';
import { routingCriticDraftFromPayload, validateRoutingCriticDraft, type SettingsSnapshot } from '../../src/settings/types';
import { baseSnapshot, harness, makeBridge, routingCriticPayload, routingCriticRecentPayload } from './fixtures';
import {
  action, all, bodyText, click, fieldControl, flush, makeHost, mount, setValue, switchInput, text, toggle, unmount,
  within,
} from './dom';

let host: HTMLDivElement;

beforeEach(() => {
  host = makeHost();
});

afterEach(() => {
  unmount(host);
  vi.restoreAllMocks();
});

function mountRoutingCritic(options: { snapshot?: Partial<SettingsSnapshot> } = {}) {
  const h = harness({ snapshot: options.snapshot });
  const snapshot = h.snapshot();
  const bridge = makeBridge();

  mount(host, (
    <RoutingCriticPage
      data={{ routingCritic: snapshot.routingCritic }}
      loading={false}
      error={null}
      onRetry={() => undefined}
      active
      anchor={null}
      ports={h.ports}
      bridge={bridge}
      errorMessage={null}
    />
  ));

  return { ...h, bridge };
}

/** The page as the workbench renders it: a refresh arrives as a new prop identity. */
function mountRoutingCriticLive() {
  const h = harness();
  const bridge = makeBridge();
  const api: { push: (patch: Partial<SettingsSnapshot>) => void } = { push: () => undefined };

  function Host(): preact.JSX.Element {
    const [snapshot, setSnapshot] = useState<SettingsSnapshot>(() => h.snapshot());
    api.push = (patch) => setSnapshot((prev) => baseSnapshot({ ...prev, ...patch }));
    return (
      <RoutingCriticPage
        data={{ routingCritic: snapshot.routingCritic }}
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
  return { ...h, bridge, push: (patch: Partial<SettingsSnapshot>) => api.push(patch) };
}

describe('RoutingCriticPage · seed', () => {
  it('warns about a disabled environment key even when a saved key exists', async () => {
    const routingCritic = routingCriticPayload();
    routingCritic.credential_available = false;
    routingCritic.secret_status = {
      ...routingCritic.secret_status, env_key_invalid: true, env_key_set: false, active_key_source: 'none',
    };
    mountRoutingCritic({ snapshot: { routingCritic } });
    await flush();
    expect(text(host, '.rv-key-pill')).toBe('环境变量含控制字符');
    expect(within(host, '.rv-key-pill').getAttribute('data-tone')).toBe('danger');
    expect(bodyText(host)).toContain('环境变量含控制字符，密钥已停用，请修复环境变量值。');
  });

  it('renders the saved configuration and the key state, never the key itself', async () => {
    mountRoutingCritic();
    await flush();

    expect(switchInput(host, '启用路由审查').checked).toBe(true);
    expect((fieldControl(host, 'Base URL') as HTMLInputElement).value).toBe('https://api.example.com/v1');
    expect((fieldControl(host, '模型') as HTMLInputElement).value).toBe('gpt-5.1');

    expect(text(host, '.rv-key-pill')).toBe('已保存（DPAPI）');
    expect(bodyText(host)).toContain('当前使用：已保存密钥');
    expect((fieldControl(host, '录入新密钥') as HTMLInputElement).value).toBe('');

  });

  it('disables the connection test as soon as the draft is dirty', async () => {
    mountRoutingCritic();
    await flush();
    expect(action(host, 'test-routing-critic').disabled).toBe(false);

    setValue(fieldControl(host, '模型'), 'gpt-5.2');
    await flush();

    expect(action(host, 'test-routing-critic').disabled).toBe(true);
    expect(action(host, 'test-routing-critic').title).toContain('先保存');
  });
});

describe('RoutingCriticPage · save', () => {
  it('sends the full payload and keeps the fields this page does not own', async () => {
    const h = mountRoutingCritic();
    await flush();

    setValue(fieldControl(host, '模型'), 'gpt-5.2');
    await flush();
    setValue(fieldControl(host, '录入新密钥'), 'sk-brand-new');
    await flush();

    click(action(host, 'save'));
    await flush();

    const payload = h.calls.saveRoutingCriticConfig.mock.calls[0][0] as Record<string, unknown>;
    expect(payload).toMatchObject({
      enabled: true,
      api_key: 'sk-brand-new', model: 'gpt-5.2', protocol: 'chat_completions',
      extra_headers: { 'X-Org': { env: 'ORG_ID' } }, max_concurrency: 2,
    });
    expect(h.bridge.announce).toHaveBeenCalledWith('路由审查配置已保存');
  });

  it('omits api_key when the field was left alone', async () => {
    const h = mountRoutingCritic();
    await flush();

    toggle(switchInput(host, '启用路由审查'), false);
    await flush();
    click(action(host, 'save'));
    await flush();

    const payload = h.calls.saveRoutingCriticConfig.mock.calls[0][0] as Record<string, unknown>;
    expect(payload).toMatchObject({ enabled: false });
    expect(payload).not.toHaveProperty('api_key');
  });

  it('blocks a save that would enable the critic without an endpoint', async () => {
    const h = mountRoutingCritic();
    await flush();

    setValue(fieldControl(host, 'Base URL'), '');
    await flush();
    click(action(host, 'save'));
    await flush();

    expect(h.calls.saveRoutingCriticConfig).not.toHaveBeenCalled();
    expect(bodyText(host)).toContain('启用路由审查或录入密钥时必须填写 http(s) 端点');
  });

  it('clears the saved key only after the second click', async () => {
    const h = mountRoutingCritic();
    await flush();

    click(action(host, 'clear-routing-critic-key'));
    await flush();
    expect(h.calls.clearRoutingCriticKey).not.toHaveBeenCalled();
    expect(bodyText(host)).toContain('确认清除?');

    click(action(host, 'clear-routing-critic-key'));
    await flush();

    expect(h.calls.clearRoutingCriticKey).toHaveBeenCalledTimes(1);
    expect(h.bridge.announce).toHaveBeenCalledWith('已清除保存的密钥，其余配置保留');
  });
});

describe('RoutingCriticPage · connection test', () => {
  it('shows the latency of a clean test in the head chip', async () => {
    const h = mountRoutingCritic();
    await flush();

    click(action(host, 'test-routing-critic'));
    await flush();

    expect(h.calls.testRoutingCriticConfig).toHaveBeenCalledTimes(1);
    expect(text(host, '.rv-test-chip')).toBe('连通 · 412 ms');
    expect(h.bridge.announce).toHaveBeenCalledWith('路由审查测试：连通 · 412 ms');
  });

  it('reports an endpoint that answers with an error code', async () => {
    const h = harness({ overrides: {
      testRoutingCriticConfig: vi.fn(async () => ({ ok: false, error_code: 'auth_failed' })) as never,
    } });
    const bridge = makeBridge();
    mount(host, (
      <RoutingCriticPage
        data={{ routingCritic: routingCriticPayload() }}
        loading={false}
        error={null}
        onRetry={() => undefined}
        active
        anchor={null}
        ports={h.ports}
        bridge={bridge}
        errorMessage={null}
      />
    ));
    await flush();

    click(action(host, 'test-routing-critic'));
    await flush();

    expect(within(host, '.rv-test-chip').getAttribute('data-tone')).toBe('fail');
    expect(text(host, '.rv-test-chip')).toBe('鉴权失败');
    expect(bridge.announce).toHaveBeenCalledWith('路由审查测试：鉴权失败');
  });
});

describe('RoutingCriticPage · draft safety', () => {
  it('keeps an edited draft when a refresh snapshot arrives', async () => {
    const h = mountRoutingCriticLive();
    await flush();

    setValue(fieldControl(host, '模型'), 'gpt-5.2');
    await flush();

    h.push({ routingCritic: baseSnapshot().routingCritic });
    await flush();

    expect((fieldControl(host, '模型') as HTMLInputElement).value).toBe('gpt-5.2');
    expect(action(host, 'test-routing-critic').disabled).toBe(true);
  });

  it('clears the saved key without touching the edited configuration', async () => {
    const h = mountRoutingCritic();
    await flush();

    setValue(fieldControl(host, '模型'), 'gpt-5.2');
    setValue(fieldControl(host, 'Base URL'), 'https://draft.example.com/v1');
    await flush();

    click(action(host, 'clear-routing-critic-key'));
    await flush();
    click(action(host, 'clear-routing-critic-key'));
    await flush();

    expect(h.calls.clearRoutingCriticKey).toHaveBeenCalledTimes(1);
    // Only the secret status changed: the endpoint draft and its dirty flag are untouched.
    expect((fieldControl(host, '模型') as HTMLInputElement).value).toBe('gpt-5.2');
    expect((fieldControl(host, 'Base URL') as HTMLInputElement).value).toBe('https://draft.example.com/v1');
    expect(h.bridge.setDirty).toHaveBeenLastCalledWith(true);
  });
});


describe('Routing critic limits and isolation', () => {
  it('shows four cards and blocks endpoint changes until the key is replaced', async () => {
    const h = mountRoutingCritic();
    await flush();
    expect(all(host, '.swb-card').map((card) => text(card, '.swb-card-title'))).toEqual([
      '总开关', '上游接口与密钥', '限额与超时', '近期审计统计与拦截记录',
    ]);
    setValue(fieldControl(host, 'Base URL'), 'https://other.example.com/v1');
    await flush();
    click(action(host, 'save'));
    await flush();
    expect(h.calls.saveRoutingCriticConfig).not.toHaveBeenCalled();
    setValue(fieldControl(host, '录入新密钥'), 'replacement');
    await flush();
    click(action(host, 'save'));
    await flush();
    expect(h.calls.saveRoutingCriticConfig).toHaveBeenCalledTimes(1);
    expect((fieldControl(host, '录入新密钥') as HTMLInputElement).value).toBe('');
  });

  it('enforces credential isolation, loopback HTTP and numeric bounds', () => {
    const draft = routingCriticDraftFromPayload(routingCriticPayload());
    expect(draft.maxOutputTokens).toBe('2048');
    for (const tokens of [128, 8192]) {
      expect(validateRoutingCriticDraft({
        ...draft, maxOutputTokens: String(tokens), reasoningEffort: 'none',
      }, null, '').payload).toMatchObject({ max_output_tokens: tokens, reasoning_effort: 'none' });
    }
    for (const patch of [
      { apiKeyEnv: 'hub_reviewer_api_key' }, { baseUrl: 'http://remote.example' },
      { timeoutSec: '0.4' }, { maxConcurrency: '1.2' }, { maxInputChars: '4095' },
      { maxOutputTokens: '127' }, { maxOutputTokens: '128.5' },
      { maxOutputTokens: '8193' }, { model: 'x'.repeat(161) },
    ]) {
      expect(validateRoutingCriticDraft({ ...draft, ...patch }, null, '').payload).toBeNull();
    }
    expect(validateRoutingCriticDraft({ ...draft, baseUrl: 'http://[::1]:8080', timeoutSec: '0.5' },
      null, '').payload).not.toBeNull();
  });
});

describe('RoutingCriticPage · pre-launch gate', () => {
  it('describes the synchronous gate and its 15 s / 6 defaults', async () => {
    mountRoutingCritic();
    await flush();
    expect(text(host, '.swb-page-head .swb-meta'))
      .toBe('启动前同步门禁（命中 WARNING/HIGH_RISK 时阻断启动，超时/异常自动放行）');
    const page = bodyText(host);
    expect(page).toContain('默认 15 秒');
    expect(page).toContain('默认 6');
    expect(page).not.toContain('异步');
  });

  it('accepts up to 16 concurrent reviews and rejects 17', () => {
    const draft = routingCriticDraftFromPayload(routingCriticPayload());
    expect(validateRoutingCriticDraft({ ...draft, maxConcurrency: '16' }, null, '').payload)
      .toMatchObject({ max_concurrency: 16 });
    expect(validateRoutingCriticDraft({ ...draft, maxConcurrency: '17' }, null, '').payload).toBeNull();
  });
});

describe('RoutingCriticPage · audit log', () => {
  it('loads the last week once and shows the KPI bar and refused launches', async () => {
    const h = mountRoutingCritic();
    await flush();
    expect(h.calls.readRoutingCriticRecent).toHaveBeenCalledTimes(1);
    expect(h.calls.readRoutingCriticRecent).toHaveBeenCalledWith({ limit: 30, window_hours: 168 });

    const card = within(host, '.rca-card');
    expect(text(card, '.swb-card-title')).toBe('近期审计统计与拦截记录');
    const kpis = all<HTMLElement>(card, '.rca-kpi').map((node) => [
      node.dataset.kpi, text(node, '.rca-kpi-label'), text(node, '.rca-kpi-value'),
    ]);
    expect(kpis).toEqual([
      ['total', '总审查数', '40'],
      ['coverage', '审查覆盖率', '95%'],
      ['timeout', '超时率', '2.5%'],
      ['intercepted', '拦截数', '3'],
      ['overridden', '强行覆盖放行数', '1'],
    ]);

    const rows = all<HTMLTableRowElement>(card, 'tbody tr');
    expect(rows.map((row) => row.dataset.reviewId)).toEqual(['prelaunch-aaaaaaaaaaaa', 'prelaunch-bbbbbbbbbbbb']);
    const [kept, blocked] = rows;
    const keptBadge = within(kept, '[data-verdict]');
    expect(keptBadge.textContent).toBe('HIGH_RISK');
    expect(keptBadge.classList.contains('is-danger')).toBe(true);
    expect(text(kept, '.rca-agent')).toBe('codex');
    expect(text(kept, '.rca-thinking')).toBe('high');
    expect(text(kept, '.rca-model')).toBe('gpt-5.1');
    expect(kept.textContent).toContain('任务需要图形实机验证');
    expect(kept.textContent).toContain('建议：改派 claude');
    expect(text(kept, '.rca-outcome')).toBe('已覆盖放行');
    expect(kept.textContent).toContain('理由：用户指定 codex');
    expect(kept.textContent).toContain('codex-1234abcd');

    const blockedBadge = within(blocked, '[data-verdict]');
    expect(blockedBadge.textContent).toBe('WARNING');
    expect(blockedBadge.classList.contains('is-warn')).toBe(true);
    expect(text(blocked, '.rca-agent')).toBe('kimi');
    expect(all(blocked, '.rca-thinking')).toHaveLength(0);
    expect(text(blocked, '.rca-model')).toBe('kimi-k3');
    expect(text(blocked, '.rca-outcome')).toBe('已拦截（未覆盖）');
  });

  it('shows the empty state and the 0-review ratios as dashes', async () => {
    const readRoutingCriticRecent = vi.fn(async () => ({
      summary: {
        window_hours: 168, total: 0, complete: 0, unreviewed: 0, coverage_rate: null, timeout_count: 0,
        timeout_rate: null, verdicts: {}, intercepted_count: 0, overridden_count: 0, unoverridden_count: 0,
      },
      items: [],
    }));
    const h = harness({ overrides: { readRoutingCriticRecent } });
    mount(host, (
      <RoutingCriticPage
        data={{ routingCritic: h.snapshot().routingCritic }} loading={false} error={null}
        onRetry={() => undefined} active anchor={null} ports={h.ports} bridge={makeBridge()} errorMessage={null}
      />
    ));
    await flush();
    const card = within(host, '.rca-card');
    expect(text(card, '[data-kpi="coverage"] .rca-kpi-value')).toBe('—');
    expect(text(card, '[data-kpi="timeout"] .rca-kpi-value')).toBe('—');
    expect(text(card, '[data-state="empty"]')).toBe('这段时间内没有被拦截的启动。');
    expect(all(card, 'table')).toHaveLength(0);
  });

  it('reports a failed load and recovers on 刷新', async () => {
    const readRoutingCriticRecent = vi.fn()
      .mockRejectedValueOnce(new Error('503 persistence unavailable'))
      .mockResolvedValueOnce(routingCriticRecentPayload());
    const h = harness({ overrides: { readRoutingCriticRecent } });
    mount(host, (
      <RoutingCriticPage
        data={{ routingCritic: h.snapshot().routingCritic }} loading={false} error={null}
        onRetry={() => undefined} active anchor={null} ports={h.ports} bridge={makeBridge()} errorMessage={null}
      />
    ));
    await flush();
    const card = within(host, '.rca-card');
    expect(text(card, '[data-state="error"]')).toContain('503 persistence unavailable');
    expect(all(card, '.rca-kpi')).toHaveLength(0);

    click(action(card, 'refresh-routing-audit'));
    await flush();
    expect(readRoutingCriticRecent).toHaveBeenCalledTimes(2);
    expect(all(card, '[data-state="error"]')).toHaveLength(0);
    expect(all(card, 'tbody tr')).toHaveLength(2);
  });

  it('waits for the page to become visible and keeps only the newest answer', async () => {
    let releaseFirst: (value: unknown) => void = () => undefined;
    const first = new Promise((resolve) => { releaseFirst = resolve; });
    const stale = routingCriticRecentPayload();
    stale.summary.total = 999;
    const readRoutingCriticRecent = vi.fn()
      .mockImplementationOnce(() => first.then(() => stale))
      .mockResolvedValueOnce(routingCriticRecentPayload());
    const h = harness({ overrides: { readRoutingCriticRecent } });
    const props = {
      data: { routingCritic: h.snapshot().routingCritic }, loading: false, error: null,
      onRetry: () => undefined, anchor: null, ports: h.ports, bridge: makeBridge(), errorMessage: null,
    };
    mount(host, <RoutingCriticPage {...props} active={false} />);
    await flush();
    expect(readRoutingCriticRecent).not.toHaveBeenCalled();

    mount(host, <RoutingCriticPage {...props} active />);
    await flush();
    expect(readRoutingCriticRecent).toHaveBeenCalledTimes(1);
    expect(action(host, 'refresh-routing-audit').disabled).toBe(true);
    expect(text(host, '[data-state="loading"]')).toBe('正在加载审计统计…');

    // Visibility flips never trigger a second automatic load.
    mount(host, <RoutingCriticPage {...props} active={false} />);
    mount(host, <RoutingCriticPage {...props} active />);
    await flush();
    expect(readRoutingCriticRecent).toHaveBeenCalledTimes(1);

    // Force a second, newer request while the first is still pending.
    action(host, 'refresh-routing-audit').disabled = false;
    click(action(host, 'refresh-routing-audit'));
    await flush();
    releaseFirst(undefined);
    await flush();
    expect(text(host, '[data-kpi="total"] .rca-kpi-value')).toBe('40');
  });
});
