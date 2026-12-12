/**
 * Page 5 — `reviewer`.
 *
 * The approval reviewer: which engines may be reviewed, which endpoint decides, and which key signs
 * the request. Two things are deliberately *not* editable here and are carried through untouched on
 * every save: `gate_mode`, `require_parent_principle`, `max_low_risk_auto_per_session`. They are
 * shown as read-only facts so nobody wonders where they went.
 *
 * The key is write-only. The page never renders a saved secret; it renders its *state* (env wins,
 * DPAPI copy, unreadable after a machine change, bound to another endpoint) and offers 重新录入 or
 * 清除. A test runs only against what the Hub has saved, so a dirty draft disables it instead of
 * quietly testing yesterday's settings.
 */
import type { JSX } from 'preact';
import { useEffect, useRef, useState } from 'preact/hooks';

import { Card, Field, Foot, FormError, HelpTip, Icon, ReadonlyRows, Switch, errorText, useFlash } from './SettingsWorkbench';
import {
  REVIEWER_EFFORTS,
  REVIEWER_PROTOCOLS,
  canonicalReviewerDraft,
  formatValue,
  reviewerDraftFromPayload,
  reviewerKeyState,
  reviewerTestLabel,
  validateReviewerDraft,
  type ReviewerDraft,
  type ReviewerFieldErrors,
  type ReviewerPayload,
  type ReviewerProtocol,
  type ReviewerTestResult,
  type SettingsPageProps,
} from './types';

export interface ReviewerPageData {
  reviewer: ReviewerPayload;
}

export interface ReviewerPageProps extends SettingsPageProps<ReviewerPageData> {
  errorMessage: string | null;
}

const KEY_SOURCE_LABELS: Record<string, string> = {
  env: '环境变量',
  saved: '已保存密钥',
  none: '未配置',
};

export function ReviewerPage({
  data, loading, error, onRetry, anchor, ports, bridge, errorMessage,
}: ReviewerPageProps): JSX.Element {
  const dataRef = useRef(data);
  dataRef.current = data;

  const [draft, setDraft] = useState<ReviewerDraft>(() => reviewerDraftFromPayload(data.reviewer));
  const draftRef = useRef(draft);
  draftRef.current = draft;

  const [baseline, setBaseline] = useState(() => canonicalReviewerDraft(reviewerDraftFromPayload(data.reviewer)));
  // The secret status is *not* part of the draft: clearing the saved key must leave the person's
  // edited endpoint/limits alone, so it lives in its own state and is only ever replaced by a
  // status payload, never by a re-seed of the form.
  const [secret, setSecret] = useState(data.reviewer.secret_status);
  const [errors, setErrors] = useState<ReviewerFieldErrors>({});
  const [formError, setFormError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [saved, flashSaved] = useFlash();
  const [testing, setTesting] = useState(false);
  const [testResult, setTestResult] = useState<ReviewerTestResult | null>(null);
  const [armedClear, setArmedClear] = useState(false);
  const [clearing, setClearing] = useState(false);

  const saveRef = useRef<() => Promise<boolean>>(() => Promise.resolve(false));
  const revertRef = useRef<() => void>(() => undefined);
  const armTimer = useRef<number | null>(null);
  const testTimer = useRef<number | null>(null);
  const seededData = useRef(data);
  const seededDiscard = useRef(bridge.discardSignal);
  const seedForced = useRef(false);

  const dirty = canonicalReviewerDraft(draft) !== baseline;
  const dirtyRef = useRef(dirty);
  dirtyRef.current = dirty;

  const seed = (payload: ReviewerPayload): void => {
    const next = reviewerDraftFromPayload(payload);
    setDraft(next);
    setBaseline(canonicalReviewerDraft(next));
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
      setSecret(dataRef.current.reviewer.secret_status);
      return;
    }
    seed(dataRef.current.reviewer);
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

  const update = (patch: Partial<ReviewerDraft>): void => {
    setDraft((current) => ({ ...current, ...patch }));
    setFormError(null);
    // Typing after a save outranks the refresh that save asked for.
    seedForced.current = false;
    bridge.clearError();
  };

  const save = async (): Promise<boolean> => {
    if (saving) return false;
    const current = draftRef.current;
    const validation = validateReviewerDraft(
      current,
      secret,
      String(dataRef.current.reviewer.config?.backend?.base_url ?? ''),
    );
    setErrors(validation.errors);
    setFormError(validation.formError);
    if (!validation.payload) {
      bridge.fail(validation.formError ?? '请先修正表单里的错误');
      return false;
    }
    setSaving(true);
    bridge.clearError();
    try {
      const payload = await ports.saveReviewerConfig(validation.payload);
      const next = reviewerDraftFromPayload(payload);
      setDraft(next);
      setBaseline(canonicalReviewerDraft(next));
      setSecret(payload.secret_status);
      setErrors({});
      setFormError(null);
      flashSaved();
      bridge.announce('审批代理配置已保存');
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

  const revert = (): void => seed(dataRef.current.reviewer);
  revertRef.current = revert;

  const runTest = async (): Promise<void> => {
    if (testing) return;
    setTesting(true);
    setTestResult(null);
    if (testTimer.current !== null) clearTimeout(testTimer.current);
    try {
      const result = await ports.testReviewerConfig();
      setTestResult(result);
      bridge.announce(`审批代理测试：${reviewerTestLabel(result)}`);
    } catch (failure) {
      setTestResult({ ok: false, error_code: errorText(failure) });
      bridge.fail(`测试失败：${errorText(failure)}`);
    } finally {
      setTesting(false);
      testTimer.current = setTimeout(() => setTestResult(null), 6000) as unknown as number;
    }
  };

  const clearKey = async (): Promise<void> => {
    setArmedClear(false);
    if (armTimer.current !== null) clearTimeout(armTimer.current);
    setClearing(true);
    bridge.clearError();
    try {
      const payload = await ports.clearReviewerKey();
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

  const keyHint = secret.saved_key_endpoint_mismatch
    ? `这份密钥属于另一个端点${secret.saved_key_hint ? `（${secret.saved_key_hint}）` : ''}。改回原 base_url、录入新密钥，或把端点改到别处再保存。`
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
        <h2 class="swb-page-title">审批代理</h2>
        <span class="swb-meta">高风险操作先交给评审模型判断，再决定是否放行</span>
      </header>

      <div class="swb-scroll">
        {error && !data.reviewer.config && (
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
          title="总开关、默认策略与引擎许可"
          sub="关掉后所有高风险操作都回到人工审批；每个引擎再单独决定是否交给评审模型。"
        >
          <div class="swb-row">
            <Switch
              checked={draft.enabled}
              onChange={(next) => update({ enabled: next })}
              label="启用审批代理"
            />
            <span class="swb-spacer" />
            <Switch
              checked={draft.defaultEnabled}
              onChange={(next) => update({ defaultEnabled: next })}
              label="新引擎默认启用"
              title="新出现的引擎是否自动加入评审范围"
            />
          </div>

          <div class="swb-engine-grid">
            {data.reviewer.engines_meta.map((meta) => {
              const configured = draft.engines[meta.engine] === true;
              return (
                <div class="swb-row" key={meta.engine}>
                  <Switch
                    checked={configured && meta.supported}
                    disabled={!meta.supported || !draft.enabled}
                    onChange={(next) => update({ engines: { ...draft.engines, [meta.engine]: next } })}
                    label={meta.engine}
                    title={meta.supported
                      ? '这个引擎的高风险操作交给评审模型'
                      : (meta.reason || '这个引擎没有可评审的审批入口')}
                  />
                  {!meta.supported && <span class="swb-badge" title={meta.reason || ''}>不支持</span>}
                </div>
              );
            })}
          </div>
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
                {REVIEWER_EFFORTS.map((effort) => (
                  <option value={effort} key={effort || 'unset'}>{effort || '不发送'}</option>
                ))}
              </select>
            </Field>
            <Field
              label="密钥环境变量"
              code="api_key_env"
              error={errors.apiKeyEnv}
              hint="填变量名（如 REVIEW_API_KEY），不要填密钥本身。"
            >
              <input
                type="text"
                class="mono-input"
                value={draft.apiKeyEnv}
                placeholder="REVIEW_API_KEY"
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
                data-action="clear-reviewer-key"
                disabled={clearing}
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

        <Card title="限额与超时" sub="超时与并发是保护：模型慢或端点挂了，不能把队列拖死。">
          <div class="form-grid">
            <Field label="单次超时（秒）" code="review_timeout_sec" error={errors.reviewTimeoutSec}>
              <input
                type="number"
                min="0.01"
                max="300"
                step="0.5"
                value={draft.reviewTimeoutSec}
                onInput={(event) => update({ reviewTimeoutSec: (event.currentTarget as HTMLInputElement).value })}
              />
            </Field>
            <Field label="排队等待（秒）" code="queue_wait_sec" error={errors.queueWaitSec}>
              <input
                type="number"
                min="0.01"
                max="300"
                step="0.5"
                value={draft.queueWaitSec}
                onInput={(event) => update({ queueWaitSec: (event.currentTarget as HTMLInputElement).value })}
              />
            </Field>
            <Field label="全局并发" code="max_inflight_total" error={errors.maxInflightTotal}>
              <input
                type="number"
                min="1"
                max="32"
                step="1"
                value={draft.maxInflightTotal}
                onInput={(event) => update({ maxInflightTotal: (event.currentTarget as HTMLInputElement).value })}
              />
            </Field>
            <Field
              label="单会话自动放行上限"
              code="max_auto_approvals_per_session"
              error={errors.maxAutoApprovalsPerSession}
              hint="0 = 不自动放行，全部交给人。"
            >
              <input
                type="number"
                min="0"
                max="1000"
                step="1"
                value={draft.maxAutoApprovalsPerSession}
                onInput={(event) => update({ maxAutoApprovalsPerSession: (event.currentTarget as HTMLInputElement).value })}
              />
            </Field>
            <Field label="最低置信度" code="min_confidence" error={errors.minConfidence} hint="0–1，低于它的判断会被丢掉。">
              <input
                type="number"
                min="0"
                max="1"
                step="0.05"
                value={draft.minConfidence}
                onInput={(event) => update({ minConfidence: (event.currentTarget as HTMLInputElement).value })}
              />
            </Field>
          </div>
        </Card>

        {/* A strip, not a card: one secondary action about what is *saved*, below the three cards. */}
        <div class="swb-action-strip">
          <button
            type="button"
            class="btn btn-sm"
            data-action="test-reviewer"
            disabled={dirty || testing}
            title={dirty ? '先保存，再测试已保存的配置' : '用已保存的端点与密钥发一次最小请求'}
            onClick={() => { void runTest(); }}
          >
            {testing ? <span class="spinner spinner-12" aria-hidden="true" /> : <Icon name="plug" />}
            {testing ? '正在测试…' : '测试已保存配置'}
          </button>
          {testResult ? (
            <span class="rv-test-chip" data-tone={testResult.ok ? 'ok' : 'fail'}>
              <Icon name={testResult.ok ? 'check-circle' : 'x-circle'} className="icon-xs" />
              {reviewerTestLabel(testResult)}
            </span>
          ) : (
            <span class="swb-meta">
              {dirty ? '当前有未保存的修改：先保存，测试才会用新端点。' : '只测已保存的端点与密钥，不改动任何配置。'}
            </span>
          )}
        </div>

        <details class="swb-adv">
          <summary>高级：门控模式与其他已存字段</summary>
          <div class="swb-adv-body">
            <p class="swb-inline-note">
              这几项由 Hub 版本与迁移脚本维护，本页只原样带出、不改动：
              <HelpTip label="为什么这里不能改门控模式">
                门控模式决定放行链路（legacy / shadow / layered），改动会影响所有会话的审批语义，
                必须由升级流程切换，不能顺手改。
              </HelpTip>
            </p>
            <ReadonlyRows
              rows={[
                ['gate_mode', draft.gateMode],
                ['require_parent_principle', draft.requireParentPrinciple ? '是' : '否'],
                ['max_low_risk_auto_per_session', String(draft.maxLowRiskAutoPerSession)],
              ]}
            />
            <div class="swb-adv-group">
              <span class="swb-adv-title">端点状态（只读）</span>
              <ReadonlyRows
                rows={[
                  ['storage_supported', secret.storage_supported ? '是' : '否'],
                  ['has_saved_key', secret.has_saved_key ? '是' : '否'],
                  ['saved_key_unreadable', secret.saved_key_unreadable ? '是' : '否'],
                  ['saved_key_endpoint_mismatch', secret.saved_key_endpoint_mismatch ? '是' : '否'],
                  ['saved_key_hint', secret.saved_key_hint || '—'],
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
            {anchor === 'reviewer-limits' && <span id="reviewer-limits" />}
          </div>
        </details>
      </div>

      {(errorMessage || formError) && <FormError message={errorMessage || formError} />}

      <Foot
        dirty={dirty}
        saving={saving}
        saved={saved}
        hint={loading ? '正在刷新…' : dirty ? '保存后才能测试新端点' : '保存后立即用于新的审批'}
        onSave={() => { void save(); }}
        onRevert={revert}
      />
    </>
  );
}
