/** Page 5 — `reviewer`: who reviews, for which engines and within what limits. */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { useState } from 'preact/hooks';

import { ReviewerPage } from '../../src/settings/ReviewerPage';
import type { SettingsPorts, SettingsSnapshot } from '../../src/settings/types';
import { baseSnapshot, harness, makeBridge, reviewerConfig, reviewerPayload } from './fixtures';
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

function mountReviewer(options: { snapshot?: Partial<SettingsSnapshot>; overrides?: Partial<SettingsPorts> } = {}) {
  const h = harness({ snapshot: options.snapshot, overrides: options.overrides });
  const snapshot = h.snapshot();
  const bridge = makeBridge();

  mount(host, (
    <ReviewerPage
      data={{ reviewer: snapshot.reviewer }}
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
function mountReviewerLive() {
  const h = harness();
  const bridge = makeBridge();
  const api: { push: (patch: Partial<SettingsSnapshot>) => void } = { push: () => undefined };

  function Host(): preact.JSX.Element {
    const [snapshot, setSnapshot] = useState<SettingsSnapshot>(() => h.snapshot());
    api.push = (patch) => setSnapshot((prev) => baseSnapshot({ ...prev, ...patch }));
    return (
      <ReviewerPage
        data={{ reviewer: snapshot.reviewer }}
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

describe('ReviewerPage', () => {
  it('shows the saved configuration', async () => {
    mountReviewer();
    await flush();
    expect(all(host, '.swb-card').map((card) => text(card, '.swb-card-title'))).toEqual([
      '总开关与引擎许可', '评审模型', '外部 API 审批后端', '限额与超时']);
    expect(switchInput(host, '启用审批代理').checked).toBe(true);
    const agent = fieldControl(host, '评审用的 Profile') as HTMLSelectElement;
    expect(agent.value).toBe('review');
    expect([...agent.options].map((option) => option.textContent)).toEqual([
      '不指定，交给人处理', '审批评审 · gpt-5.1', 'omp-runner']);
    expect(switchInput(host, 'pwsh').disabled).toBe(true);
    expect(within(host, '.swb-engine-grid').textContent).toContain('不支持');
  });

  it('sends what the page owns and nothing else', async () => {
    const h = mountReviewer();
    await flush();
    setValue(fieldControl(host, '评审用的 Profile'), 'omp-runner');
    toggle(switchInput(host, 'omp'), true);
    await flush();
    click(action(host, 'save'));
    await flush();
    expect(h.calls.saveReviewerConfig.mock.calls[0][0]).toEqual({
      enabled: true, agent: 'omp-runner', engines: { claude: true, omp: true }, review_timeout_sec: 45, queue_wait_sec: 20,
      max_inflight_total: 4, max_auto_approvals_per_session: 30, min_confidence: 0.8,
    });
    expect(h.bridge.announce).toHaveBeenCalledWith('审批代理配置已保存');
  });

  it('does not enable a review that nobody would make', async () => {
    const h = mountReviewer();
    await flush();
    setValue(fieldControl(host, '评审用的 Profile'), '');
    await flush();
    click(action(host, 'save'));
    await flush();
    expect(h.calls.saveReviewerConfig).not.toHaveBeenCalled();
    expect(bodyText(host)).toContain('启用审批代理时必须选择评审用的 Profile');
  });

  it('keeps an edited draft when a refresh snapshot arrives', async () => {
    const h = mountReviewerLive();
    await flush();
    setValue(fieldControl(host, '最低置信度'), '0.9');
    await flush();
    h.push({ reviewer: baseSnapshot().reviewer });
    await flush();
    expect((fieldControl(host, '最低置信度') as HTMLInputElement).value).toBe('0.9');
  });
});

describe('ReviewerPage · external API backend summary and probe (Q6)', () => {
  const backend = {
    configured: true, enabled: true, protocol: 'chat_completions', base_url: 'https://api.example.com/v1',
    model: 'gpt-5.1', reasoning_effort: 'high', timeout_sec: 30, max_concurrency: 4, api_key_configured: true,
  };

  it('shows the masked backend summary read-only: never a key field or secret value', async () => {
    mountReviewer({
      snapshot: { reviewer: reviewerPayload({ backend }) },
      overrides: { testReviewerConfig: vi.fn(async () => ({
        ok: true, latency_ms: 10, mode: 'external_api', protocol: 'chat_completions', model: 'gpt-5.1',
        error_code: null, detail: null,
      })) },
    });
    await flush();
    const card = all(host, '.swb-card').find((node) => text(node, '.swb-card-title') === '外部 API 审批后端')!;
    for (const value of ['Chat Completions', 'https://api.example.com/v1', 'gpt-5.1', 'high', '30 秒', '4',
      '已配置（不回显）', '已启用', '只读显示']) {
      expect(card.textContent).toContain(value);
    }
    expect(card.querySelectorAll('input, textarea, select')).toHaveLength(0);
    expect(bodyText(host)).not.toContain('sk-');
    expect(action(host, 'test-reviewer')).toBeTruthy();
  });

  it('explains when no external backend is configured', async () => {
    const h = mountReviewer();
    await flush();
    expect(bodyText(host)).toContain('未配置外部 API 审批后端');
    expect(host.querySelector('[data-action="test-reviewer"]')).toBeNull();
    expect(h.ports.testReviewerConfig).toBeUndefined();
  });

  it('shows 测试配置 for a local reviewer Agent without an external backend when probing is supported', async () => {
    const testReviewerConfig = vi.fn(async () => ({
      ok: true, latency_ms: 45.2, mode: 'local_agent', protocol: null, model: 'gpt-5.1', error_code: null, detail: null,
    }));
    const h = mountReviewer({ overrides: { testReviewerConfig } });
    await flush();
    expect(bodyText(host)).toContain('未配置外部 API 审批后端');
    const probe = action(host, 'test-reviewer');
    expect(probe.textContent?.trim()).toBe('测试配置');
    click(probe);
    await flush();
    expect(testReviewerConfig).toHaveBeenCalledTimes(1);
    expect(text(host, '[role="status"]')).toBe('测试通过 · 45 ms · gpt-5.1');
    expect(h.calls.saveReviewerConfig).not.toHaveBeenCalled();
  });

  it('shows 测试配置 for a configured external backend even without a local Agent', async () => {
    mountReviewer({
      snapshot: { reviewer: reviewerPayload({ config: reviewerConfig({ agent: '' }), backend }) },
      overrides: { testReviewerConfig: vi.fn() },
    });
    await flush();
    expect(action(host, 'test-reviewer').textContent?.trim()).toBe('测试配置');
  });

  it('hides 测试配置 when neither a backend nor a local reviewer Agent is configured', async () => {
    const testReviewerConfig = vi.fn();
    mountReviewer({
      snapshot: { reviewer: reviewerPayload({ config: reviewerConfig({ agent: '' }) }) },
      overrides: { testReviewerConfig },
    });
    await flush();
    expect(host.querySelector('[data-action="test-reviewer"]')).toBeNull();
    expect(testReviewerConfig).not.toHaveBeenCalled();
  });

  it('runs the live probe on demand and reports latency, failures and transport errors', async () => {
    const testReviewerConfig = vi.fn()
      .mockResolvedValueOnce({
        ok: true, latency_ms: 1234.4, mode: 'external_api', protocol: 'chat_completions', model: 'gpt-5.1',
        error_code: null, detail: null,
      })
      .mockResolvedValueOnce({
        ok: false, latency_ms: 90, mode: 'external_api', protocol: 'chat_completions', model: 'gpt-5.1',
        error_code: 'http_401', detail: 'API Key 无效',
      })
      .mockRejectedValueOnce(new Error('当前 Hub 还不支持测试审批配置'));
    const h = mountReviewer({
      snapshot: { reviewer: reviewerPayload({ backend }) },
      overrides: { testReviewerConfig },
    });
    await flush();
    expect(testReviewerConfig).not.toHaveBeenCalled();

    click(action(host, 'test-reviewer'));
    await flush();
    expect(testReviewerConfig).toHaveBeenCalledTimes(1);
    expect(text(host, '[role="status"]')).toBe('测试通过 · 1234 ms · gpt-5.1');

    click(action(host, 'test-reviewer'));
    await flush();
    expect(text(host, '[role="status"]')).toBe('测试失败：API Key 无效');

    click(action(host, 'test-reviewer'));
    await flush();
    expect(text(host, '[role="alert"]')).toBe('当前 Hub 还不支持测试审批配置');

    // A rejected probe does not dirty the reviewer form or reach save.
    expect(h.calls.saveReviewerConfig).not.toHaveBeenCalled();
    expect(h.bridge.setDirty).not.toHaveBeenCalledWith(true);
  });
});
