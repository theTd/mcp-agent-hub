/**
 * Page 5 — `reviewer`: the write-only key, the legacy fields carried through untouched, and the rule
 * that "测试连接" only ever tests what the Hub has actually saved.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { useState } from 'preact/hooks';

import { ReviewerPage } from '../../src/settings/ReviewerPage';
import type { SettingsSnapshot } from '../../src/settings/types';
import { baseSnapshot, harness, makeBridge, reviewerPayload } from './fixtures';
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

function mountReviewer(options: { snapshot?: Partial<SettingsSnapshot> } = {}) {
  const h = harness({ snapshot: options.snapshot });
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

describe('ReviewerPage · seed', () => {
  it('renders the saved configuration and the key state, never the key itself', async () => {
    mountReviewer();
    await flush();

    expect(switchInput(host, '启用审批代理').checked).toBe(true);
    expect(switchInput(host, '新引擎默认启用').checked).toBe(false);
    expect((fieldControl(host, 'Base URL') as HTMLInputElement).value).toBe('https://api.example.com/v1');
    expect((fieldControl(host, '模型') as HTMLInputElement).value).toBe('gpt-5.1');

    expect(text(host, '.rv-key-pill')).toBe('已保存（DPAPI）');
    expect(bodyText(host)).toContain('当前使用：已保存密钥');
    expect((fieldControl(host, '录入新密钥') as HTMLInputElement).value).toBe('');

    const pwsh = switchInput(host, 'pwsh');
    expect(pwsh.disabled).toBe(true);
    expect(within(host, '.swb-engine-grid').textContent).toContain('不支持');
  });

  it('disables the connection test as soon as the draft is dirty', async () => {
    mountReviewer();
    await flush();
    expect(action(host, 'test-reviewer').disabled).toBe(false);

    setValue(fieldControl(host, '模型'), 'gpt-5.2');
    await flush();

    expect(action(host, 'test-reviewer').disabled).toBe(true);
    expect(action(host, 'test-reviewer').title).toContain('先保存');
  });
});

describe('ReviewerPage · save', () => {
  it('sends the full payload and keeps the fields this page does not own', async () => {
    const h = mountReviewer();
    await flush();

    setValue(fieldControl(host, '模型'), 'gpt-5.2');
    await flush();
    setValue(fieldControl(host, '录入新密钥'), 'sk-brand-new');
    await flush();

    click(action(host, 'save'));
    await flush();

    const payload = h.calls.saveReviewerConfig.mock.calls[0][0] as Record<string, unknown>;
    expect(payload).toMatchObject({
      enabled: true,
      gate_mode: 'layered',
      require_parent_principle: true,
      max_low_risk_auto_per_session: 7,
      api_key: 'sk-brand-new',
      backend: { protocol: 'chat_completions', model: 'gpt-5.2', use_env_proxy: false },
    });
    expect(h.bridge.announce).toHaveBeenCalledWith('审批代理配置已保存');
  });

  it('omits api_key when the field was left alone', async () => {
    const h = mountReviewer();
    await flush();

    toggle(switchInput(host, '启用审批代理'), false);
    await flush();
    click(action(host, 'save'));
    await flush();

    const payload = h.calls.saveReviewerConfig.mock.calls[0][0] as Record<string, unknown>;
    expect(payload).toMatchObject({ enabled: false });
    expect(payload).not.toHaveProperty('api_key');
  });

  it('blocks a save that would enable the proxy without an endpoint', async () => {
    const h = mountReviewer();
    await flush();

    setValue(fieldControl(host, 'Base URL'), '');
    await flush();
    click(action(host, 'save'));
    await flush();

    expect(h.calls.saveReviewerConfig).not.toHaveBeenCalled();
    expect(bodyText(host)).toContain('启用审批代理时必须填写 http(s) 端点');
  });

  it('clears the saved key only after the second click', async () => {
    const h = mountReviewer();
    await flush();

    click(action(host, 'clear-reviewer-key'));
    await flush();
    expect(h.calls.clearReviewerKey).not.toHaveBeenCalled();
    expect(bodyText(host)).toContain('确认清除?');

    click(action(host, 'clear-reviewer-key'));
    await flush();

    expect(h.calls.clearReviewerKey).toHaveBeenCalledTimes(1);
    expect(h.bridge.announce).toHaveBeenCalledWith('已清除保存的密钥，其余配置保留');
  });
});

describe('ReviewerPage · connection test', () => {
  it('shows the latency of a clean test in the head chip', async () => {
    const h = mountReviewer();
    await flush();

    click(action(host, 'test-reviewer'));
    await flush();

    expect(h.calls.testReviewerConfig).toHaveBeenCalledTimes(1);
    expect(text(host, '.rv-test-chip')).toBe('连通 · 412 ms');
    expect(h.bridge.announce).toHaveBeenCalledWith('审批代理测试：连通 · 412 ms');
  });

  it('reports an endpoint that answers with an error code', async () => {
    const h = harness({ overrides: {
      testReviewerConfig: vi.fn(async () => ({ ok: false, error_code: 'auth_failed' })) as never,
    } });
    const bridge = makeBridge();
    mount(host, (
      <ReviewerPage
        data={{ reviewer: reviewerPayload() }}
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

    click(action(host, 'test-reviewer'));
    await flush();

    expect(within(host, '.rv-test-chip').getAttribute('data-tone')).toBe('fail');
    expect(text(host, '.rv-test-chip')).toBe('鉴权失败');
    expect(bridge.announce).toHaveBeenCalledWith('审批代理测试：鉴权失败');
  });
});

describe('ReviewerPage · draft safety', () => {
  it('keeps an edited draft when a refresh snapshot arrives', async () => {
    const h = mountReviewerLive();
    await flush();

    setValue(fieldControl(host, '模型'), 'gpt-5.2');
    await flush();

    h.push({ reviewer: baseSnapshot().reviewer });
    await flush();

    expect((fieldControl(host, '模型') as HTMLInputElement).value).toBe('gpt-5.2');
    expect(action(host, 'test-reviewer').disabled).toBe(true);
  });

  it('clears the saved key without touching the edited configuration', async () => {
    const h = mountReviewer();
    await flush();

    setValue(fieldControl(host, '模型'), 'gpt-5.2');
    setValue(fieldControl(host, 'Base URL'), 'https://draft.example.com/v1');
    await flush();

    click(action(host, 'clear-reviewer-key'));
    await flush();
    click(action(host, 'clear-reviewer-key'));
    await flush();

    expect(h.calls.clearReviewerKey).toHaveBeenCalledTimes(1);
    // Only the secret status changed: the endpoint draft and its dirty flag are untouched.
    expect((fieldControl(host, '模型') as HTMLInputElement).value).toBe('gpt-5.2');
    expect((fieldControl(host, 'Base URL') as HTMLInputElement).value).toBe('https://draft.example.com/v1');
    expect(h.bridge.setDirty).toHaveBeenLastCalledWith(true);
  });
});

describe('ReviewerPage · three cards and the endpoint mismatch', () => {
  it('renders exactly the three cards the brief pins', async () => {
    mountReviewer();
    await flush();

    expect(all(host, '.swb-card').map((card) => text(card, '.swb-card-title'))).toEqual([
      '总开关、默认策略与引擎许可',
      '上游接口与密钥',
      '限额与超时',
    ]);
    // The saved-config test lives in a strip, not a fourth card.
    expect(within(host, '.swb-action-strip').querySelector('[data-action="test-reviewer"]')).not.toBeNull();
  });

  it('blocks only while the draft still points at the mismatched saved endpoint', async () => {
    const h = harness();
    const bridge = makeBridge();
    const payload = reviewerPayload({
      secret_status: {
        storage_supported: true,
        has_saved_key: true,
        saved_key_unreadable: false,
        saved_key_endpoint_mismatch: true,
        saved_key_hint: 'sk-…9f2',
        env_key_set: false,
        active_key_source: 'none',
      },
    });
    mount(host, (
      <ReviewerPage
        data={{ reviewer: payload }}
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

    // Same URL as the saved config → the mismatch is live and the save is refused.
    setValue(fieldControl(host, '模型'), 'gpt-5.2');
    await flush();
    click(action(host, 'save'));
    await flush();
    expect(h.calls.saveReviewerConfig).not.toHaveBeenCalled();
    expect(bodyText(host)).toContain('已保存的密钥绑定的是当前的 base_url');

    // Moving the endpoint elsewhere is a different (valid) intent: the stale flag no longer blocks.
    setValue(fieldControl(host, 'Base URL'), 'https://moved.example.com/v1');
    await flush();
    click(action(host, 'save'));
    await flush();
    expect(h.calls.saveReviewerConfig).toHaveBeenCalledTimes(1);
  });

  it('lets a new key resolve the mismatch without touching the endpoint', async () => {
    const h = harness();
    const bridge = makeBridge();
    const payload = reviewerPayload({
      secret_status: {
        storage_supported: true,
        has_saved_key: true,
        saved_key_unreadable: false,
        saved_key_endpoint_mismatch: true,
        saved_key_hint: 'sk-…9f2',
        env_key_set: false,
        active_key_source: 'none',
      },
    });
    mount(host, (
      <ReviewerPage
        data={{ reviewer: payload }}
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

    setValue(fieldControl(host, '录入新密钥'), 'sk-brand-new');
    await flush();
    click(action(host, 'save'));
    await flush();

    expect(h.calls.saveReviewerConfig).toHaveBeenCalledTimes(1);
    expect((h.calls.saveReviewerConfig.mock.calls[0][0] as Record<string, unknown>).api_key).toBe('sk-brand-new');
  });
});
