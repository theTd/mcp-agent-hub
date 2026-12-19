import type { JSX } from 'preact';
import { useEffect, useRef, useState } from 'preact/hooks';

import { RoutingCriticAuditLog } from './RoutingCriticAuditLog';
import { Card, Field, Foot, FormError, Icon, ReadonlyRows, Switch, errorText, useFlash } from './SettingsWorkbench';
import {
  ROUTING_CRITIC_EFFORTS,
  REVIEWER_PROTOCOLS,
  ROUTING_CRITIC_LIMITS,
  canonicalRoutingCriticDraft,
  formatValue,
  routingCriticDraftFromPayload,
  reviewerKeyState,
  routingCriticTestLabel,
  validateRoutingCriticDraft,
  type RoutingCriticDraft,
  type RoutingCriticFieldErrors,
  type RoutingCriticPayload,
  type ReviewerProtocol,
  type RoutingCriticTestResult,
  type SettingsPageProps,
} from './types';

export interface RoutingCriticPageData {
  routingCritic: RoutingCriticPayload;
}

export interface RoutingCriticPageProps extends SettingsPageProps<RoutingCriticPageData> {
  errorMessage: string | null;
}

const LIMIT_HINTS: Partial<Record<keyof RoutingCriticDraft, string>> = {
  timeoutSec: '默认 15 秒；超时的启动直接放行并记为未审查。',
  maxConcurrency: '默认 6；占满时新的审查在超时预算内等待空位。',
  maxOutputTokens: '推理模型的思考过程也会消耗输出 Token，请为最终回答预留额度。',
};

const KEY_SOURCE_LABELS: Record<string, string> = {
  env: '环境变量',
  saved: '已保存密钥',
  none: '未配置',
};

export function RoutingCriticPage({
  data, loading, error, onRetry, active, anchor, ports, bridge, errorMessage,
}: RoutingCriticPageProps): JSX.Element {
  const dataRef = useRef(data);
  dataRef.current = data;

  const [draft, setDraft] = useState<RoutingCriticDraft>(() => routingCriticDraftFromPayload(data.routingCritic));
  const draftRef = useRef(draft);
  draftRef.current = draft;

  const [baseline, setBaseline] = useState(() => canonicalRoutingCriticDraft(routingCriticDraftFromPayload(data.routingCritic)));
  // The secret status is *not* part of the draft: clearing the saved key must leave the person's
  // edited endpoint/limits alone, so it lives in its own state and is only ever replaced by a
  // status payload, never by a re-seed of the form.
  const [secret, setSecret] = useState(data.routingCritic.secret_status);
  const [errors, setErrors] = useState<RoutingCriticFieldErrors>({});
  const [formError, setFormError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [saved, flashSaved] = useFlash();
  const [testing, setTesting] = useState(false);
  const [testResult, setTestResult] = useState<RoutingCriticTestResult | null>(null);
  const [armedClear, setArmedClear] = useState(false);
  const [clearing, setClearing] = useState(false);

  const saveRef = useRef<() => Promise<boolean>>(() => Promise.resolve(false));
  const revertRef = useRef<() => void>(() => undefined);
  const armTimer = useRef<number | null>(null);
  const testTimer = useRef<number | null>(null);
  const seededData = useRef(data);
  const seededDiscard = useRef(bridge.discardSignal);
  const seedForced = useRef(false);

  const dirty = canonicalRoutingCriticDraft(draft) !== baseline;
  const dirtyRef = useRef(dirty);
  dirtyRef.current = dirty;

  const seed = (payload: RoutingCriticPayload): void => {
    const next = routingCriticDraftFromPayload(payload);
    setDraft(next);
    setBaseline(canonicalRoutingCriticDraft(next));
    setSecret(payload.secret_status);
    setErrors({});
    setFormError(null);
    bridge.clearError();
  };

  useEffect(() => {
    const discarded = bridge.discardSignal !== seededDiscard.current;
    if (seededData.current === data && !discarded) return;
    seededData.current = data;
    seededDiscard.current = bridge.discardSignal;
    const forced = seedForced.current;
    seedForced.current = false;
    // A status refresh must not restart an edit. Only a discard, this page's own save, or a clean
    // page follows the new snapshot; the secret status still updates so the pill stays honest.
    if (!discarded && !forced && dirtyRef.current) {
      setSecret(dataRef.current.routingCritic.secret_status);
      return;
    }
    seed(dataRef.current.routingCritic);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [data, bridge.discardSignal]);

  const keyState = reviewerKeyState(secret);

  useEffect(() => {
    bridge.setDirty(dirty);
  }, [bridge, dirty]);

  useEffect(() => {
    bridge.registerSave(() => saveRef.current());
    bridge.registerRevert(() => revertRef.current());
    return () => {
      bridge.registerSave(null);
      bridge.registerRevert(null);
    };
  }, [bridge]);

  useEffect(() => () => {
    if (armTimer.current !== null) clearTimeout(armTimer.current);
    if (testTimer.current !== null) clearTimeout(testTimer.current);
  }, []);

  const update = (patch: Partial<RoutingCriticDraft>): void => {
    setDraft((current) => ({ ...current, ...patch }));
    setFormError(null);
    // Typing after a save outranks the refresh that save asked for.
    seedForced.current = false;
    bridge.clearError();
  };

  const save = async (): Promise<boolean> => {
    if (saving || clearing) return false;
    const current = draftRef.current;
    const validation = validateRoutingCriticDraft(
      current,
      secret,
      String(dataRef.current.routingCritic.routing_critic.base_url ?? ''),
    );
    setErrors(validation.errors);
    setFormError(validation.formError);
    if (!validation.payload) {
      bridge.fail(validation.formError ?? '请先修正表单里的错误');
      return false;
    }
    setTestResult(null);
    setSaving(true);
    bridge.clearError();
    try {
      const payload = await ports.saveRoutingCriticConfig(validation.payload);
      const next = routingCriticDraftFromPayload(payload);
      setDraft(next);
      setBaseline(canonicalRoutingCriticDraft(next));
      setSecret(payload.secret_status);
      setErrors({});
      setFormError(null);
      flashSaved();
      bridge.announce('路由审查配置已保存');
      seedForced.current = true;
      await bridge.refresh();
      return true;
    } catch (failure) {
      const message = errorText(failure);
      setFormError(message);
      bridge.fail(message);
      return false;
    } finally {
      setSaving(false);
    }
  };
  saveRef.current = save;

  const revert = (): void => seed(dataRef.current.routingCritic);
  revertRef.current = revert;

  const runTest = async (): Promise<void> => {
    if (testing) return;
    setTesting(true);
    setTestResult(null);
    if (testTimer.current !== null) clearTimeout(testTimer.current);
    try {
      const result = await ports.testRoutingCriticConfig();
      setTestResult(result);
      bridge.announce(`路由审查测试：${routingCriticTestLabel(result)}`);
    } catch {
      setTestResult({ ok: false, error_code: 'connection_failed' });
      bridge.fail('测试失败，无法连接 Hub');
    } finally {
      setTesting(false);
      testTimer.current = setTimeout(() => setTestResult(null), 6000) as unknown as number;
    }
  };

  const clearKey = async (): Promise<void> => {
    setArmedClear(false);
    if (armTimer.current !== null) clearTimeout(armTimer.current);
    setTestResult(null);
    setClearing(true);
    bridge.clearError();
    try {
      const payload = await ports.clearRoutingCriticKey();
      // The key is the only thing that changed: replace the secret status and leave every edited
      // endpoint/limit field (and the dirty flag) exactly where the person left it.
      setSecret(payload.secret_status);
      setErrors((prev) => ({ ...prev, baseUrl: undefined }));
      bridge.announce('已清除保存的密钥，其余配置保留');
      await bridge.refresh();
    } catch (failure) {
      const message = errorText(failure);
      setFormError(message);
      bridge.fail(message);
    } finally {
      setClearing(false);
    }
  };

  const armClear = (): void => {
    if (armTimer.current !== null) clearTimeout(armTimer.current);
    setArmedClear(true);
    armTimer.current = setTimeout(() => setArmedClear(false), 4000) as unknown as number;
  };

  const keyHint = secret.env_key_invalid
    ? keyState.title
    : secret.saved_key_endpoint_mismatch
      ? `这份密钥属于另一个端点${secret.saved_key_hint ? `（${secret.saved_key_hint}）` : ''}。请重新录入或清除已保存的密钥。`
      : secret.saved_key_unreadable
        ? '换账户或换机后 Windows DPAPI 无法解密这份密钥，请重新录入。'
        : secret.has_saved_key
          ? `密钥已用 Windows DPAPI 保存在当前账户下${secret.saved_key_hint ? `（${secret.saved_key_hint}）` : ''}，不会写进配置文件。`
          : secret.env_key_set
            ? `正在读取环境变量 ${draft.apiKeyEnv || '（未命名）'}；进程环境变量总是优先于已保存密钥。`
            : '还没有可用的密钥。录入会加密保存，或设置 api_key_env 指向的环境变量。';

  return (
    <>
      <header class="swb-page-head">
        <h2 class="swb-page-title">路由审查</h2>
        <span class="swb-meta">启动前同步门禁（命中 WARNING/HIGH_RISK 时阻断启动，超时/异常自动放行）</span>
      </header>

      <div class="swb-scroll">
        {error && !data.routingCritic.routing_critic && (
          <div class="swb-load-error" role="alert">
            <Icon name="alert" />
            <span class="swb-load-error-text">{error}</span>
            <button type="button" class="btn btn-sm" onClick={onRetry}>
              <Icon name="refresh" />
              重试
            </button>
          </div>
        )}

        <Card
          title="总开关"
          sub="启用后，代理发起的带任务的子代理启动会先经过审查：WARNING/HIGH_RISK 阻断启动，需改派或凭审查令牌附理由强行放行；超时或异常自动放行并记为未审查。控制台手动启动不受影响。路由审查与审批代理使用独立的密钥。"
        >
          <Switch checked={draft.enabled} onChange={(enabled) => update({ enabled })} label="启用路由审查" />
        </Card>

        <Card
          title="上游接口与密钥"
          sub="任何 OpenAI 兼容端点都可以：协议、地址、模型与密钥。密钥只进不出，页面只显示它的状态。"
        >
          <div class="form-grid">
            <Field label="协议" code="protocol">
              <select
                value={draft.protocol}
                onChange={(event) => update({ protocol: (event.currentTarget as HTMLSelectElement).value as ReviewerProtocol })}
              >
                {REVIEWER_PROTOCOLS.map((protocol) => (
                  <option value={protocol.value} key={protocol.value}>{protocol.label}</option>
                ))}
              </select>
            </Field>
            <Field
              label="Base URL"
              code="base_url"
              error={errors.baseUrl}
              hint="完整到 /v1；保存后会记住它，密钥与地址绑定。"
            >
              <input
                type="url"
                class="mono-input"
                value={draft.baseUrl}
                placeholder="https://api.example.com/v1"
                spellcheck={false}
                onInput={(event) => update({ baseUrl: (event.currentTarget as HTMLInputElement).value })}
              />
            </Field>
            <Field label="模型" code="model" error={errors.model}>
              <input
                type="text"
                class="mono-input"
                value={draft.model}
                placeholder="例如 gpt-5.1"
                spellcheck={false}
                onInput={(event) => update({ model: (event.currentTarget as HTMLInputElement).value })}
              />
            </Field>
            <Field
              label="推理强度"
              code="reasoning_effort"
              hint="留空 = 不发送该参数。"
            >
              <select
                value={draft.reasoningEffort}
                onChange={(event) => update({ reasoningEffort: (event.currentTarget as HTMLSelectElement).value })}
              >
                {ROUTING_CRITIC_EFFORTS.map((effort) => (
                  <option value={effort} key={effort || 'unset'}>{effort || '不发送'}</option>
                ))}
              </select>
            </Field>
            <Field
              label="密钥环境变量"
              code="api_key_env"
              error={errors.apiKeyEnv}
              hint="填变量名（如 HUB_ROUTING_CRITIC_API_KEY），不要填密钥本身。"
            >
              <input
                type="text"
                class="mono-input"
                value={draft.apiKeyEnv}
                placeholder="HUB_ROUTING_CRITIC_API_KEY"
                spellcheck={false}
                onInput={(event) => update({ apiKeyEnv: (event.currentTarget as HTMLInputElement).value })}
              />
            </Field>
            <Field label="使用系统代理" code="use_env_proxy">
              <div class="swb-row">
                <Switch
                  checked={draft.useEnvProxy}
                  onChange={(next) => update({ useEnvProxy: next })}
                  label={draft.useEnvProxy ? '跟随 HTTPS_PROXY' : '直连'}
                />
              </div>
            </Field>
          </div>

          <div class="swb-card-sep" role="presentation" />

          <div class="swb-row">
            <span class="rv-key-pill" data-tone={keyState.tone} title={keyState.title}>
              {keyState.label}
            </span>
            <span class="swb-meta">当前使用：{KEY_SOURCE_LABELS[secret.active_key_source] ?? secret.active_key_source}</span>
            {!secret.storage_supported && <span class="swb-badge">本平台无法加密保存</span>}
            <span class="swb-spacer" />
            {secret.has_saved_key && (
              <button
                type="button"
                class={armedClear ? 'btn btn-sm btn-danger' : 'btn btn-sm btn-danger-text'}
                data-action="clear-routing-critic-key"
                disabled={clearing || saving || testing}
                onBlur={() => setArmedClear(false)}
                onClick={() => {
                  if (armedClear) void clearKey();
                  else armClear();
                }}
              >
                {clearing ? '正在清除…' : armedClear ? '确认清除?' : '清除已保存密钥'}
              </button>
            )}
          </div>
          <p class="swb-inline-note">{keyHint}</p>
          <Field
            label="录入新密钥"
            code="api_key"
            error={errors.apiKey}
            optional
            hint="留空表示不改动已保存的密钥；保存后输入框会清空。"
          >
            <input
              type="password"
              autocomplete="new-password"
              class="mono-input"
              value={draft.apiKey}
              placeholder={secret.has_saved_key ? '已保存，留空则保持不变' : '粘贴新密钥'}
              onInput={(event) => update({ apiKey: (event.currentTarget as HTMLInputElement).value })}
            />
          </Field>
        </Card>

        <Card title="限额与超时" sub="门禁在启动路径上同步等待：超时即放行，并发占满时在超时预算内排队。">
          <div class="form-grid">
            {ROUTING_CRITIC_LIMITS.map(([field, label, code, min, max]) => (
              <Field key={field} label={label} code={code} error={errors[field]}
                hint={LIMIT_HINTS[field]}>
                <input type="number" min={min} max={max} step={field === 'timeoutSec' ? 'any' : 1}
                  value={draft[field]} onInput={(event) => update({ [field]: event.currentTarget.value })} />
              </Field>
            ))}
          </div>
        </Card>

        <div class="swb-action-strip">
          <button
            type="button"
            class="btn btn-sm"
            data-action="test-routing-critic"
            disabled={dirty || testing || saving || clearing}
            title={dirty ? '先保存，再测试已保存的配置' : '用已保存的端点与密钥发一次最小请求'}
            onClick={() => { void runTest(); }}
          >
            {testing ? <span class="spinner spinner-12" aria-hidden="true" /> : <Icon name="plug" />}
            {testing ? '正在测试…' : '测试已保存配置'}
          </button>
          {testResult ? (
            <span class="rv-test-chip" data-tone={testResult.ok ? 'ok' : 'fail'}>
              <Icon name={testResult.ok ? 'check-circle' : 'x-circle'} className="icon-xs" />
              {routingCriticTestLabel(testResult)}
            </span>
          ) : (
            <span class="swb-meta">
              {dirty ? '当前有未保存的修改：先保存，测试才会用新端点。' : '只测已保存的端点与密钥，不改动任何配置。'}
            </span>
          )}
        </div>

        <RoutingCriticAuditLog ports={ports} active={active} />

        <details class="swb-adv">
          <summary>高级：配置状态与附加请求头</summary>
          <div class="swb-adv-body">
            <ReadonlyRows rows={[
              ['configured', data.routingCritic.configured ? '是' : '否'],
              ['credential_available', data.routingCritic.credential_available ? '是' : '否'],
            ]} />
            <div class="swb-adv-group">
              <span class="swb-adv-title">端点状态（只读）</span>
              <ReadonlyRows
                rows={[
                  ['storage_supported', secret.storage_supported ? '是' : '否'],
                  ['has_saved_key', secret.has_saved_key ? '是' : '否'],
                  ['saved_key_unreadable', secret.saved_key_unreadable ? '是' : '否'],
                  ['saved_key_endpoint_mismatch', secret.saved_key_endpoint_mismatch ? '是' : '否'],
                  ['saved_key_hint', secret.saved_key_hint || '—'],
                  ['env_key_invalid', secret.env_key_invalid ? '是' : '否'],
                  ['env_key_set', secret.env_key_set ? '是' : '否'],
                  ['active_key_source', secret.active_key_source],
                ]}
              />
            </div>
            {Object.keys(draft.extraHeaders).length > 0 && (
              <div class="swb-adv-group">
                <span class="swb-adv-title">附加请求头（原样带出）</span>
                <ReadonlyRows
                  rows={Object.entries(draft.extraHeaders).map(([key, value]) => [key, formatValue(value)])}
                />
              </div>
            )}
            {anchor === 'routing-critic-limits' && <span id="routing-critic-limits" />}
          </div>
        </details>
      </div>

      {(errorMessage || formError) && <FormError message={errorMessage || formError} />}

      <Foot
        dirty={dirty}
        saving={saving}
        saved={saved}
        hint={loading ? '正在刷新…' : dirty ? '保存后才能测试新端点' : '保存后用于新的路由审查'}
        onSave={() => { void save(); }}
        onRevert={revert}
      />
    </>
  );
}
