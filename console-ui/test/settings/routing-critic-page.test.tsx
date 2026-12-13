import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { useState } from 'preact/hooks';

import { RoutingCriticPage } from '../../src/settings/RoutingCriticPage';
import { routingCriticDraftFromPayload, validateRoutingCriticDraft, type SettingsSnapshot } from '../../src/settings/types';
import { baseSnapshot, harness, makeBridge, routingCriticPayload } from './fixtures';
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
  it('shows three cards and blocks endpoint changes until the key is replaced', async () => {
    const h = mountRoutingCritic();
    await flush();
    expect(all(host, '.swb-card').map((card) => text(card, '.swb-card-title'))).toEqual([
      '总开关', '上游接口与密钥', '限额与超时',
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
