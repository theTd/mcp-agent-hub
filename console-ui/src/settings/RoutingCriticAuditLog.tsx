import type { JSX } from 'preact';
import { useEffect, useRef, useState } from 'preact/hooks';

import { Card, Icon, errorText } from './SettingsWorkbench';
import {
  formatAuditTime,
  formatRatio,
  type RoutingCriticRecentItem,
  type RoutingCriticRecentPayload,
  type SettingsPorts,
} from './types';

/** What the console asks for: the newest 30 refusals of the last 7 days. */
export const ROUTING_AUDIT_QUERY = { limit: 30, window_hours: 168 } as const;

const VERDICT_TONES: Record<string, 'warn' | 'danger'> = { WARNING: 'warn', HIGH_RISK: 'danger' };

export interface RoutingCriticAuditLogProps {
  ports: Pick<SettingsPorts, 'readRoutingCriticRecent'>;
  /** The page is visible: the first time it is, the log loads itself. */
  active: boolean;
}

/** Agent and thinking level on one line, the model on its own: a model id never splits mid-name. */
function Route({ item }: { item: RoutingCriticRecentItem }): JSX.Element {
  return (
    <div class="rca-route">
      <div class="rca-route-head">
        <span class="rca-agent">{item.agent_type || item.engine || '—'}</span>
        {item.effective_thinking_level && (
          <span class="swb-badge rca-thinking" title="思考档">{item.effective_thinking_level}</span>
        )}
      </div>
      <span class="rca-model swb-mono">{item.effective_model || '—'}</span>
    </div>
  );
}

function Outcome({ item }: { item: RoutingCriticRecentItem }): JSX.Element {
  if (!item.overridden) {
    return <span class="rca-outcome" data-tone="blocked">已拦截（未覆盖）</span>;
  }
  return (
    <div class="rca-outcome-stack">
      <span class="rca-outcome" data-tone="kept">已覆盖放行</span>
      {item.disposition_reason && <span class="rca-cell-note">理由：{item.disposition_reason}</span>}
      {item.launched_session_id && <span class="rca-cell-note swb-mono">{item.launched_session_id}</span>}
    </div>
  );
}

export function RoutingCriticAuditLog({ ports, active }: RoutingCriticAuditLogProps): JSX.Element {
  const [payload, setPayload] = useState<RoutingCriticRecentPayload | null>(null);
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
      const next = await ports.readRoutingCriticRecent({ ...ROUTING_AUDIT_QUERY });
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
    ['coverage', '审查覆盖率', formatRatio(summary.coverage_rate)],
    ['timeout', '超时率', formatRatio(summary.timeout_rate)],
    ['intercepted', '拦截数', String(summary.intercepted_count)],
    ['overridden', '强行覆盖放行数', String(summary.overridden_count)],
  ] : [];

  return (
    <Card
      title="近期审计统计与拦截记录"
      sub={`最近 ${ROUTING_AUDIT_QUERY.window_hours / 24} 天的启动前审查；列表只含被拦截（WARNING / HIGH_RISK）的启动，最多 ${ROUTING_AUDIT_QUERY.limit} 条。`}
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
        <p class="swb-meta" data-state="empty">这段时间内没有被拦截的启动。</p>
      )}

      {items.length > 0 && (
        <div class="rca-table-wrap">
          <table class="rca-table">
            <thead>
              <tr>
                <th scope="col" class="rca-col-time">时间</th>
                <th scope="col" class="rca-col-verdict">判定</th>
                <th scope="col">代理 / 模型 / 思考档</th>
                <th scope="col">原因与建议</th>
                <th scope="col">处理结果</th>
              </tr>
            </thead>
            <tbody>
              {items.map((item) => (
                <tr key={item.review_id} data-review-id={item.review_id}>
                  <td class="rca-time">{formatAuditTime(item.created_at)}</td>
                  <td>
                    <span class={`swb-badge is-${VERDICT_TONES[item.verdict] ?? 'accent'}`} data-verdict={item.verdict}>
                      {item.verdict}
                    </span>
                  </td>
                  <td><Route item={item} /></td>
                  <td>
                    <div class="rca-reason">{item.reason || '—'}</div>
                    {item.recommendation && <div class="rca-cell-note">建议：{item.recommendation}</div>}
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
