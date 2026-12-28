import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { RoutingCriticPage } from '../../src/settings/RoutingCriticPage';
import type { RoutingCriticPayload, SettingsPorts } from '../../src/settings/types';
import { harness, makeBridge, routingCriticPayload } from './fixtures';
import { action, bodyText, click, flush, makeHost, mount, text, toggle, unmount, switchInput } from './dom';

let host: HTMLDivElement;
beforeEach(() => { host = makeHost(); });
afterEach(() => { unmount(host); });

function show(config: RoutingCriticPayload | null, overrides: Partial<SettingsPorts> = {}) {
  const h = harness({ overrides });
  const bridge = makeBridge();
  mount(host, <RoutingCriticPage config={config} loading={false} error={null} onRetry={() => undefined}
    ports={h.ports} bridge={bridge} />);
  return { ...h, bridge };
}

describe('RoutingCriticPage', () => {
  it('shows what is configured and offers no field to change it', async () => {
    show(routingCriticPayload());
    await flush();
    for (const value of ['Chat Completions', 'gpt-5.1', '已从受信来源读取', '8 秒', '24000 字符', '2048 Token']) {
      expect(bodyText(host)).toContain(value);
    }
    expect(host.querySelectorAll('input:not([type="checkbox"]), textarea, select')).toHaveLength(0);
  });

  it('switches with only `enabled`, and keeps the confirmed state when the Hub refuses', async () => {
    const saveRoutingCriticConfig = vi.fn(async ({ enabled }: { enabled: boolean }) => routingCriticPayload({ enabled }));
    show(routingCriticPayload(), { saveRoutingCriticConfig });
    await flush();
    toggle(switchInput(host, '审查子智能体的派发'), false);
    await flush();
    expect(saveRoutingCriticConfig).toHaveBeenCalledWith({ enabled: false });
    expect(text(host, '.swb-page-head .swb-meta')).toBe('已停用');

    saveRoutingCriticConfig.mockRejectedValueOnce(new Error('没有可用的密钥'));
    toggle(switchInput(host, '审查子智能体的派发'), true);
    await flush();
    expect(text(host, '[role="alert"]')).toBe('没有可用的密钥');
    expect(text(host, '.swb-page-head .swb-meta')).toBe('已停用');
  });

  it('probes only on request and says why a probe failed', async () => {
    const testRoutingCriticConfig = vi.fn(async () => ({ ok: false, reason_code: 'auth_error' }));
    show(routingCriticPayload(), { testRoutingCriticConfig });
    await flush();
    expect(testRoutingCriticConfig).not.toHaveBeenCalled();
    click(action(host, 'probe'));
    await flush();
    expect(text(host, '[data-probe]')).toBe('没有通过：密钥无效或没有权限');
  });

  it.each([
    [null, '当前 Hub 接口还不支持路由审查'],
    [{ configured: false, enabled: false }, '还没有配置路由审查'],
  ])('has no switch and no probe while there is nothing to run', async (config, note) => {
    show(config);
    await flush();
    expect(bodyText(host)).toContain(note);
    expect(host.querySelectorAll('button, input')).toHaveLength(0);
  });
});
