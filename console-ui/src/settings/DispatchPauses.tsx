import type { JSX } from 'preact';

import { scopeKey, useDispatch, type DispatchScope } from '../dispatch-pauses';
import { Card, FormError } from './SettingsWorkbench';
import { engineName, type EngineInfo, type SettingsPageBridge, type SettingsPorts } from './types';

/** 暂停派发. Every switch takes effect at once; it is no part of the page's draft. */
export function DispatchPauses({ ports, bridge, active, engines, engineIds }: {
  ports: SettingsPorts; bridge: SettingsPageBridge; active: boolean;
  engines: Record<string, EngineInfo>; engineIds: readonly string[];
}): JSX.Element {
  const { state, error, busy, find, set } = useDispatch(ports, active);
  const scopes: (DispatchScope & { label: string })[] = [
    { scope_kind: 'scope', scope_id: 'all', label: '全部派发' },
    ...engineIds.map((engine) => ({
      scope_kind: 'scope' as const, scope_id: `engine:${engine}`, label: engineName(engine, engines),
    })),
  ];
  const listed = new Set(scopes.map(scopeKey));
  // Pauses set elsewhere, such as for one task. They can be lifted here.
  const others = (state?.pauses ?? []).filter((pause) => pause.paused && !listed.has(scopeKey(pause)));

  return (
    <Card title="暂停派发" sub="暂停后不再启动会话和新一轮，排队的派发继续等待；已经在进行的一轮不受影响。点击后立即生效。">
      {state === null && <p class="swb-inline-note">当前 Hub 没有提供暂停派发。</p>}
      {state === undefined && !error && <p class="swb-meta" role="status">正在读取…</p>}
      {state && <ul class="swb-pauses">
        {[...scopes, ...others].map((scope) => {
          const paused = find(scope)?.paused === true;
          return (
            <li key={scopeKey(scope)} data-scope={scope.scope_id} data-paused={paused}>
              <span class="swb-pause-name">{scope.label}</span>
              <span class="swb-meta">{paused ? '已暂停' : '正常派发'}</span>
              <button type="button" class="btn btn-sm" disabled={Boolean(busy)}
                aria-label={`${paused ? '恢复' : '暂停'} ${scope.label}`}
                onClick={() => void set(scope, !paused).then((done) => {
                  if (done) bridge.announce(`${scope.label}：${paused ? '已恢复派发' : '已暂停派发'}`);
                })}>{busy === scopeKey(scope) ? '处理中…' : paused ? '恢复' : '暂停'}</button>
            </li>
          );
        })}
      </ul>}
      <FormError message={error || null} />
    </Card>
  );
}
