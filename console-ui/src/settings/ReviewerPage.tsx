/**
 * Page 5 — `reviewer`.
 *
 * The approval reviewer: which profile's model decides, which engines it may review, and its limits.
 * `gate_mode`, `require_parent_principle` and `max_low_risk_auto_per_session` are deliberately *not*
 * editable here: they are shown as read-only facts so nobody wonders where they went.
 */
import type { JSX } from 'preact';
import { useEffect, useRef, useState } from 'preact/hooks';

import { Card, Field, Foot, FormError, HelpTip, Icon, ReadonlyRows, Switch, errorText, useFlash } from './SettingsWorkbench';
import {
  canonicalReviewerDraft,
  reviewerDraftFromPayload,
  validateReviewerDraft,
  type ReviewerBackend,
  type ReviewerDraft,
  type ReviewerFieldErrors,
  type ReviewerPayload,
  type ReviewerProbeResult,
  type SettingsPageProps,
} from './types';

export interface ReviewerPageData {
  reviewer: ReviewerPayload;
}

export interface ReviewerPageProps extends SettingsPageProps<ReviewerPageData> {
  errorMessage: string | null;
}

const PROTOCOL_NAMES: Readonly<Record<string, string>> = {
  chat_completions: 'Chat Completions',
  responses: 'Responses',
};

/** Runs the live probe: it validates the external backend or the local reviewer Agent, whichever serves. */
function ProbeControls({ probe, onTest, testAvailable }: {
  probe: { state: 'idle' | 'testing' | 'done'; result?: ReviewerProbeResult; error?: string };
  onTest: () => void;
  testAvailable: boolean;
}): JSX.Element | null {
  if (!testAvailable) return null;
  const result = probe.result;
  return (
    <div class="swb-row">
      <button type="button" class="btn btn-sm" data-action="test-reviewer"
        disabled={probe.state === 'testing'} onClick={onTest}>
        {probe.state === 'testing' && <span class="spinner spinner-12" aria-hidden="true" />}
        {probe.state === 'testing' ? '正在测试…' : '测试配置'}
      </button>
      {probe.state === 'done' && probe.error && (
        <span class="swb-inline-note is-danger" role="alert">{probe.error}</span>
      )}
      {probe.state === 'done' && result && (
        <span class={result.ok ? 'swb-inline-note' : 'swb-inline-note is-danger'} role="status">
          {result.ok
            ? `测试通过${result.latency_ms != null ? ` · ${Math.round(result.latency_ms)} ms` : ''}${result.model ? ` · ${result.model}` : ''}`
            : `测试失败：${result.detail || result.error_code || '没有响应'}`}
        </span>
      )}
    </div>
  );
}

/** The external HTTP review backend, when one is configured. Its secrets never come back here. */
function ExternalBackendCard({ backend, probe, onTest, testAvailable }: {
  backend: ReviewerBackend | null;
  probe: { state: 'idle' | 'testing' | 'done'; result?: ReviewerProbeResult; error?: string };
  onTest: () => void;
  testAvailable: boolean;
}) {
  if (!backend) {
    return (
      <Card title="外部 API 审批后端" sub="外部 HTTP 评审后端写在受信配置文件里；当前没有配置，只使用上方的评审 Profile。">
        <p class="swb-inline-note">未配置外部 API 审批后端。</p>
        <ProbeControls probe={probe} onTest={onTest} testAvailable={testAvailable} />
      </Card>
    );
  }
  const rows: ReadonlyArray<[string, string]> = [
    ['协议', backend.protocol ? (PROTOCOL_NAMES[backend.protocol] ?? backend.protocol) : '—'],
    ['接口地址', backend.base_url || '已配置（隐藏）'],
    ['模型', backend.model || '—'],
    ['推理强度', backend.reasoning_effort || '默认'],
    ['单次超时', backend.timeout_sec != null ? `${backend.timeout_sec} 秒` : '—'],
    ['最大并发', backend.max_concurrency != null ? String(backend.max_concurrency) : '—'],
    ['API Key', backend.api_key_configured ? '已配置（不回显）' : '未配置'],
  ];
  return (
    <Card title="外部 API 审批后端" sub="地址、模型和 API Key 写在受信配置文件里，这里只读显示。">
      <div class="swb-row">
        <span class={'swb-badge' + (backend.enabled ? ' is-accent' : '')}>{backend.enabled ? '已启用' : '已停用'}</span>
        <span class="swb-card-sub">密钥只保存在受信配置文件里，页面不显示也不接受修改。</span>
      </div>
      <ReadonlyRows rows={[...rows]} />
      <ProbeControls probe={probe} onTest={onTest} testAvailable={testAvailable} />
    </Card>
  );
}

export function ReviewerPage({
  data, loading, error, onRetry, anchor, ports, bridge, errorMessage,
}: ReviewerPageProps): JSX.Element {
  const dataRef = useRef(data);
  dataRef.current = data;

  const [draft, setDraft] = useState<ReviewerDraft>(() => reviewerDraftFromPayload(data.reviewer));
  const draftRef = useRef(draft);
  draftRef.current = draft;

  const [baseline, setBaseline] = useState(() => canonicalReviewerDraft(reviewerDraftFromPayload(data.reviewer)));
  const [errors, setErrors] = useState<ReviewerFieldErrors>({});
  const [formError, setFormError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [saved, flashSaved] = useFlash();
  const [probe, setProbe] = useState<{ state: 'idle' | 'testing' | 'done'; result?: ReviewerProbeResult; error?: string }>(
    { state: 'idle' },
  );

  const saveRef = useRef<() => Promise<boolean>>(() => Promise.resolve(false));
  const revertRef = useRef<() => void>(() => undefined);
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
    // page follows the new snapshot.
    if (!discarded && !forced && dirtyRef.current) return;
    seed(dataRef.current.reviewer);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [data, bridge.discardSignal]);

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
    const validation = validateReviewerDraft(current);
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

  const runProbe = async (): Promise<void> => {
    if (probe.state === 'testing') return;
    if (!ports.testReviewerConfig) {
      setProbe({ state: 'done', error: '当前 Hub 不支持测试配置' });
      return;
    }
    setProbe({ state: 'testing' });
    try {
      setProbe({ state: 'done', result: await ports.testReviewerConfig() });
    } catch (failure) {
      setProbe({ state: 'done', error: errorText(failure) });
    }
  };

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
          title="总开关与引擎许可"
          sub="关掉后所有高风险操作都回到人工审批；每个引擎再单独决定是否交给评审模型。"
        >
          <div class="swb-row">
            <Switch
              checked={draft.enabled}
              onChange={(next) => update({ enabled: next })}
              label="启用审批代理"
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

        <Card title="评审模型" sub="评审会用这个 Profile 新开一个会话，读完请求后给出结论。请选工具尽量少的 Profile。">
          <div class="form-grid">
            <Field label="评审用的 Profile" code="agent" error={errors.agent}>
              <select value={draft.agent} onChange={(event) => update({ agent: event.currentTarget.value })}>
                <option value="">不指定，交给人处理</option>
                {data.reviewer.agents.map((agent) => (
                  <option value={agent.id} key={agent.id}>{agent.name}{agent.model && ` · ${agent.model}`}</option>
                ))}
              </select>
            </Field>
          </div>
        </Card>

        <ExternalBackendCard
          backend={data.reviewer.backend ?? null}
          probe={probe}
          onTest={() => { void runProbe(); }}
          testAvailable={Boolean(ports.testReviewerConfig)
            && (data.reviewer.backend?.configured === true || Boolean(data.reviewer.config?.agent))}
        />

        <Card title="限额与超时" sub="超时与并发是保护：模型慢或没有回应时，不能把队列拖死。">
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

        <details class="swb-adv">
          <summary>高级：门控模式与其他已存字段</summary>
          <div class="swb-adv-body">
            <p class="swb-inline-note">
              这几项写在受信配置文件里，本页只显示、不改动：
              <HelpTip label="为什么这里不能改门控模式">
                门控模式决定放行链路（legacy / shadow / layered），改动会影响所有会话的审批语义，
                所以只能在配置文件里改。
              </HelpTip>
            </p>
            <ReadonlyRows
              rows={[
                ['gate_mode', draft.gateMode],
                ['require_parent_principle', draft.requireParentPrinciple ? '是' : '否'],
                ['max_low_risk_auto_per_session', String(draft.maxLowRiskAutoPerSession)],
              ]}
            />
            {anchor === 'reviewer-limits' && <span id="reviewer-limits" />}
          </div>
        </details>
      </div>

      {(errorMessage || formError) && <FormError message={errorMessage || formError} />}

      <Foot
        dirty={dirty}
        saving={saving}
        saved={saved}
        hint={loading ? '正在刷新…' : '保存后立即用于新的审批'}
        onSave={() => { void save(); }}
        onRevert={revert}
      />
    </>
  );
}
