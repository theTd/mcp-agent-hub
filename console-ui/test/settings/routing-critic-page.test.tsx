import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { RoutingCriticPage } from '../../src/settings/RoutingCriticPage';
import type { RoutingCriticPayload, SettingsPorts } from '../../src/settings/types';
import { harness, makeBridge, routingCriticPayload } from './fixtures';
import { action, all, bodyText, click, flush, makeHost, mount, text, toggle, unmount, switchInput } from './dom';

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

describe('RoutingCriticPage · audit log (Q5)', () => {
  const recent = () => ({
    v: 1, window_hours: 168, limit: 50, total: 3,
    summary: {
      total: 3, pass: 1, warning: 1, high_risk: 1, overridden: 1, error: 0,
      block_rate: 2 / 3, override_rate: 1 / 3,
    },
    items: [
      {
        review_id: 'rv1', session_id: 's1', turn_id: 't1', created_at: 1_760_000_000, verdict: 'PASS',
        agent_type: 'codex', model: 'gpt-5.1', thinking_level: 'high', overridden: false, override_reason: null,
        summary: '路由合理', reasons: [], latency_ms: 120, error_code: null,
      },
      {
        review_id: 'rv2', session_id: 's2', turn_id: 't2', created_at: 1_759_999_000, verdict: 'HIGH_RISK',
        agent_type: 'codex', model: 'gpt-5.1', thinking_level: null, overridden: true, override_reason: '人工确认可行',
        summary: '绕过审查', reasons: ['跳过了审查步骤', '没有说明理由'], latency_ms: 88, error_code: null,
      },
      {
        review_id: 'rv3', session_id: 's3', turn_id: 't3', created_at: 1_759_998_000, verdict: 'WARNING',
        agent_type: 'claude', model: 'claude/sonnet', thinking_level: 'low', overridden: false, override_reason: null,
        summary: '建议补测试', reasons: [], latency_ms: 130, error_code: null,
      },
    ],
  });

  it('loads the last week of verdicts when visible and renders KPIs and every record', async () => {
    const loadRoutingCriticRecent = vi.fn(async () => recent());
    show(routingCriticPayload(), { loadRoutingCriticRecent });
    await flush();
    expect(loadRoutingCriticRecent).toHaveBeenCalledTimes(1);
    expect(loadRoutingCriticRecent).toHaveBeenCalledWith({ limit: 50, windowHours: 168 });

    const kpi = (key: string) => text(host, `[data-kpi="${key}"] .rca-kpi-value`);
    expect(kpi('total')).toBe('3');
    expect(kpi('pass')).toBe('1');
    expect(kpi('warning')).toBe('1');
    expect(kpi('high_risk')).toBe('1');
    expect(kpi('error')).toBe('0');
    expect(kpi('overridden')).toBe('1');
    expect(kpi('block_rate')).toBe('66.7%');
    expect(kpi('override_rate')).toBe('33.3%');

    const rows = all(host, 'tbody tr');
    expect(rows.map((row) => row.getAttribute('data-review-id'))).toEqual(['rv1', 'rv2', 'rv3']);
    expect(text(rows[0], '.rca-agent')).toBe('codex');
    expect(text(rows[0], '.rca-thinking')).toBe('high');
    expect(text(rows[0], '.rca-model')).toBe('gpt-5.1');
    expect(text(rows[0], '.rca-time')).toMatch(/^\d{2}-\d{2} \d{2}:\d{2}$/);
    expect(text(rows[0], '.rca-reason')).toBe('路由合理');
    expect(text(rows[0], '.rca-cell-note')).toBe('耗时 120 ms');
    expect(text(rows[0], '.rca-outcome')).toBe('已放行');

    expect(text(rows[1], '.rca-outcome')).toContain('已覆盖放行');
    expect(rows[1].textContent).toContain('理由：人工确认可行');
    expect(all(rows[1], 'ul.rca-cell-note li').map((li) => li.textContent)).toEqual(['跳过了审查步骤', '没有说明理由']);

    expect(text(rows[2], '[data-verdict="WARNING"]')).toBe('WARNING');
    expect(text(rows[2], '.rca-outcome')).toBe('已拦截（未覆盖）');
  });

  it('refreshes on demand and survives a failed load', async () => {
    const loadRoutingCriticRecent = vi.fn()
      .mockResolvedValueOnce(recent())
      .mockRejectedValueOnce(new Error('Hub 暂时不可用'))
      .mockResolvedValueOnce({ ...recent(), items: [], total: 0, summary: { ...recent().summary, total: 0 } });
    show(routingCriticPayload(), { loadRoutingCriticRecent });
    await flush();
    click(action(host, 'refresh-routing-audit'));
    await flush();
    expect(text(host, '[data-state="error"]')).toBe('审计统计加载失败：Hub 暂时不可用');
    click(action(host, 'refresh-routing-audit'));
    await flush();
    expect(host.querySelector('[data-state="error"]')).toBeNull();
    expect(text(host, '[data-state="empty"]')).toBe('这段时间内没有审查记录。');
    expect(loadRoutingCriticRecent).toHaveBeenCalledTimes(3);
  });

  it('waits until the page is visible before loading, and stays read-only', async () => {
    const loadRoutingCriticRecent = vi.fn(async () => recent());
    const h = harness({ overrides: { loadRoutingCriticRecent } });
    const bridge = makeBridge();
    mount(host, <RoutingCriticPage config={routingCriticPayload()} loading={false} error={null}
      onRetry={() => undefined} ports={h.ports} bridge={bridge} active={false} />);
    await flush();
    expect(loadRoutingCriticRecent).not.toHaveBeenCalled();
    expect(action(host, 'refresh-routing-audit')).toBeTruthy();
    expect(host.querySelectorAll('input:not([type="checkbox"]), textarea, select')).toHaveLength(0);
  });
});
