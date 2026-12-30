/**
 * Page `routing-critic`: what the trusted file set up for the routing review, its switch and a probe.
 * The address, key and prompt never reach the browser and cannot change here.
 */
import type { JSX } from 'preact';
import { useEffect, useState } from 'preact/hooks';

import { Card, Icon, ReadonlyRows, Switch, errorText } from './SettingsWorkbench';
import { RoutingCriticAuditLog } from './RoutingCriticAuditLog';
import type { RoutingCriticPayload, SettingsPageBridge, SettingsPorts } from './types';
import { routingCriticReason } from '../review-labels';

const PROTOCOLS: Record<string, string> = { chat_completions: 'Chat Completions', responses: 'Responses' };

export function RoutingCriticPage({ config, loading, error, onRetry, ports, bridge, active = true }: {
  /** `null`: this Hub has no routing review. `undefined`: not read yet. */
  config?: RoutingCriticPayload | null;
  loading: boolean;
  error: string | null;
  onRetry(): void;
  ports: SettingsPorts;
  bridge: SettingsPageBridge;
  active?: boolean;
}): JSX.Element {
  const [shown, setShown] = useState(config);
  const [busy, setBusy] = useState<'switch' | 'probe' | null>(null);
  const [failure, setFailure] = useState('');
  const [probe, setProbe] = useState('');
  useEffect(() => { setShown(config); }, [config]);

  const run = async (kind: 'switch' | 'probe', work: () => Promise<void>): Promise<void> => {
    if (busy) return;
    setBusy(kind);
    setFailure('');
    try {
      await work();
    } catch (problem) {
      setFailure(errorText(problem));
    } finally {
      setBusy(null);
    }
  };
  const toggle = (enabled: boolean) => run('switch', async () => {
    const next = await ports.saveRoutingCriticConfig({ enabled });
    setShown(next);
    bridge.announce(next?.enabled ? '路由审查已启用' : '路由审查已停用');
  });
  const test = () => run('probe', async () => {
    setProbe('');
    const result = await ports.testRoutingCriticConfig();
    setProbe(result.ok ? '连通，模型按要求作答' : `没有通过：${routingCriticReason(result.reason_code)}`);
  });

  const configured = shown?.configured === true;
  return (
    <>
      <header class="swb-page-head">
        <h2 class="swb-page-title">路由审查</h2>
        {configured && <span class="swb-meta">{shown.enabled ? '已启用' : '已停用'}</span>}
      </header>
      <div class="swb-scroll">
        {error && (
          <div class="swb-load-error" role="alert">
            <Icon name="alert" />
            <span class="swb-load-error-text">{error}</span>
            <button type="button" class="btn btn-sm" onClick={onRetry}>重试</button>
          </div>
        )}
        {shown === undefined && !error && <p class="swb-inline-note" role="status">{loading ? '正在读取…' : '还没有读取到配置'}</p>}
        {shown === null && <p class="swb-inline-note">当前 Hub 接口还不支持路由审查。</p>}
        {shown && !configured && <p class="swb-inline-note">
          还没有配置路由审查。请在受信配置文件里写好协议、地址、模型和密钥来源，再重启 Hub。
        </p>}
        {shown && configured && <>
          <Card title="派发前审查">
            <div class="swb-row">
              <Switch checked={shown.enabled} disabled={busy !== null} onChange={(checked) => { void toggle(checked); }}
                label="审查子智能体的派发" />
              <span class="swb-spacer" />
              <button type="button" class="btn btn-sm" data-action="probe" disabled={busy !== null} onClick={() => { void test(); }}>
                {busy === 'probe' ? '正在测试…' : '测试连接'}
              </button>
            </div>
            <p class="field-help">
              启用后，主 Agent 派发会话前由下面的模型核对所选 Profile 是否合适。超时或出错时照常放行，并记为未审查。
              你自己新建的会话不审查。测试会向这个模型发送一次很短的请求。
            </p>
            {probe && <p class="swb-inline-note" role="status" data-probe>{probe}</p>}
            {failure && <p class="swb-inline-note is-danger" role="alert">{failure}</p>}
          </Card>
          <Card title="当前配置">
            <ReadonlyRows rows={[
              ['协议', PROTOCOLS[shown.protocol ?? ''] ?? shown.protocol ?? '—'],
              ['模型', shown.model || '—'],
              ['思考等级', shown.reasoning_effort || '按模型默认'],
              ['密钥', shown.has_key ? '已从受信来源读取' : '未设置'],
              ['单次超时', `${shown.timeout_sec ?? '—'} 秒`],
              ['最大并发', String(shown.max_concurrency ?? '—')],
              ['最大输入', `${shown.max_input_chars ?? '—'} 字符`],
              ['最大输出', `${shown.max_output_tokens ?? '—'} Token`],
            ]} />
            <p class="field-help">这些内容写在受信配置文件里，这里不能改。</p>
          </Card>
        </>}
        {shown && configured && <RoutingCriticAuditLog ports={ports} active={active} />}
      </div>
    </>
  );
}
