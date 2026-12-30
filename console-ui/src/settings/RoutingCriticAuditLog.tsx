import type { JSX } from 'preact';
import { useEffect, useRef, useState } from 'preact/hooks';

import { Card, Icon, errorText } from './SettingsWorkbench';
import {
  formatAuditTime,
  formatRatio,
  type RoutingCriticRecent,
  type RoutingCriticRecentItem,
  type SettingsPorts,
} from './types';

/** What the console asks for: the newest 50 verdicts of the last 7 days. */
export const ROUTING_AUDIT_QUERY = { limit: 50, windowHours: 168 } as const;

const VERDICT_TONES: Record<string, 'warn' | 'danger' | 'accent'> = {
  WARNING: 'warn', HIGH_RISK: 'danger', PASS: 'accent',
};

export interface RoutingCriticAuditLogProps {
  ports: Pick<SettingsPorts, 'loadRoutingCriticRecent'>;
  /** The page is visible: the first time it is, the log loads itself. */
  active: boolean;
}

/** Agent and thinking level on one line, the model on its own: a model id never splits mid-name. */
function Route({ item }: { item: RoutingCriticRecentItem }): JSX.Element {
  return (
    <div class="rca-route">
      <div class="rca-route-head">
        <span class="rca-agent">{item.agent_type || '—'}</span>
        {item.thinking_level && (
          <span class="swb-badge rca-thinking" title="思考档">{item.thinking_level}</span>
        )}
      </div>
      <span class="rca-model swb-mono">{item.model || '—'}</span>
    </div>
  );
}

function Outcome({ item }: { item: RoutingCriticRecentItem }): JSX.Element {
  if (!item.overridden) {
    return <span class="rca-outcome" data-tone="blocked">
      {item.verdict === 'PASS' ? '已放行' : item.verdict === 'ERROR' ? '审查未完成（交给人）' : '已拦截（未覆盖）'}
    </span>;
  }
  return (
    <div class="rca-outcome-stack">
      <span class="rca-outcome" data-tone="kept">已覆盖放行</span>
      {item.override_reason && <span class="rca-cell-note">理由：{item.override_reason}</span>}
    </div>
  );
}

export function RoutingCriticAuditLog({ ports, active }: RoutingCriticAuditLogProps): JSX.Element {
  const [payload, setPayload] = useState<RoutingCriticRecent | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const loadedOnce = useRef(false);
  const generation = useRef(0);
  const mounted = useRef(true);

  useEffect(() => () => {
    mounted.current = false;
  }, []);

  const load = async (): Promise<void> => {
    // A newer refresh outranks an older one still in flight: only its answer is shown.
    const ticket = ++generation.current;
    setLoading(true);
    setError(null);
    try {
      if (!ports.loadRoutingCriticRecent) throw new Error('当前 Hub 不支持路由复查审计');
      const next = await ports.loadRoutingCriticRecent({ ...ROUTING_AUDIT_QUERY });
      if (!mounted.current || ticket !== generation.current) return;
      setPayload(next);
    } catch (failure) {
      if (!mounted.current || ticket !== generation.current) return;
      setError(errorText(failure));
    } finally {
      if (mounted.current && ticket === generation.current) setLoading(false);
    }
  };

  useEffect(() => {
    if (!active || loadedOnce.current) return;
    loadedOnce.current = true;
    void load();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [active]);

  const summary = payload?.summary;
  const items = payload?.items ?? [];
  const kpis: Array<[string, string, string]> = summary ? [
    ['total', '总审查数', String(summary.total)],
    ['pass', '通过（PASS）', String(summary.pass)],
    ['warning', '警告（WARNING）', String(summary.warning)],
    ['high_risk', '高风险（HIGH_RISK）', String(summary.high_risk)],
    ['error', '审查失败（ERROR）', String(summary.error)],
    ['overridden', '覆盖放行数', String(summary.overridden)],
    ['block_rate', '拦截率', formatRatio(summary.block_rate)],
    ['override_rate', '覆盖率', formatRatio(summary.override_rate)],
  ] : [];

  return (
    <Card
      title="近期审计统计与判定记录"
      sub={`最近 ${Math.round((payload?.window_hours ?? ROUTING_AUDIT_QUERY.windowHours) / 24)} 天的启动前审查；最多 ${payload?.limit ?? ROUTING_AUDIT_QUERY.limit} 条。`}
      className="rca-card"
      actions={(
        <button
          type="button"
          class="btn btn-sm"
          data-action="refresh-routing-audit"
          disabled={loading}
          onClick={() => { void load(); }}
        >
          {loading ? <span class="spinner spinner-12" aria-hidden="true" /> : <Icon name="refresh" />}
          刷新
        </button>
      )}
    >
      {error && (
        <p class="swb-inline-note is-danger" role="alert" data-state="error">
          审计统计加载失败：{error}
        </p>
      )}

      {!payload && !error && (
        <p class="swb-meta" data-state="loading" aria-live="polite">正在加载审计统计…</p>
      )}

      {summary && (
        <dl class="rca-kpis" aria-label="审计统计">
          {kpis.map(([key, label, value]) => (
            <div class="rca-kpi" data-kpi={key} key={key}>
              <dt class="rca-kpi-label">{label}</dt>
              <dd class="rca-kpi-value">{value}</dd>
            </div>
          ))}
        </dl>
      )}

      {payload && items.length === 0 && (
        <p class="swb-meta" data-state="empty">这段时间内没有审查记录。</p>
      )}

      {items.length > 0 && (
        <div class="rca-table-wrap">
          <table class="rca-table">
            <thead>
              <tr>
                <th scope="col" class="rca-col-time">时间</th>
                <th scope="col" class="rca-col-verdict">判定</th>
                <th scope="col">代理 / 模型 / 思考档</th>
                <th scope="col">原因</th>
                <th scope="col">处理结果</th>
              </tr>
            </thead>
            <tbody>
              {items.map((item) => (
                <tr key={item.review_id} data-review-id={item.review_id}>
                  <td class="rca-time">{formatAuditTime(item.created_at)}</td>
                  <td>
                    <span class={`swb-badge is-${VERDICT_TONES[item.verdict] ?? 'accent'}`} data-verdict={item.verdict}>
                      {item.verdict || '—'}
                    </span>
                  </td>
                  <td><Route item={item} /></td>
                  <td>
                    <div class="rca-reason">{item.summary || '—'}</div>
                    {item.reasons.length > 1 && (
                      <ul class="rca-cell-note">
                        {item.reasons.map((reason, index) => <li key={index}>{reason}</li>)}
                      </ul>
                    )}
                    {item.error_code && <div class="rca-cell-note">错误码：<span class="swb-mono">{item.error_code}</span></div>}
                    {item.latency_ms != null && <div class="rca-cell-note">耗时 {Math.round(item.latency_ms)} ms</div>}
                  </td>
                  <td><Outcome item={item} /></td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </Card>
  );
}
