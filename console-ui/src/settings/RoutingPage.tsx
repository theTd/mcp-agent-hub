/**
 * Page 4 — `routing`.
 *
 * Two things the main agent actually reads: the free-form global instructions and the idle timeout,
 * plus the guide the Hub renders from every profile (`GET /api/profiles` →
 * `routing_guide_markdown`). The guide is not editable here — it is generated — so it is shown as a
 * code block with a copy button, and it refreshes after each save.
 */
import type { JSX } from 'preact';
import { useEffect, useMemo, useRef, useState } from 'preact/hooks';

import { Card, Field, Foot, FormError, Icon, copyText, errorText, useFlash } from './SettingsWorkbench';
import {
  parseTimeoutInput,
  type RoutingGuideState,
  type RoutingGuideUpdate,
  type SettingsPageProps,
} from './types';

export interface RoutingPageData {
  routing: RoutingGuideState;
}

export interface RoutingPageProps extends SettingsPageProps<RoutingPageData> {
  errorMessage: string | null;
}

const GUIDE_PREVIEW_LINES = 24;

export function RoutingPage({
  data, loading, error, onRetry, anchor, ports, bridge, errorMessage,
}: RoutingPageProps): JSX.Element {
  const dataRef = useRef(data);
  dataRef.current = data;

  const [instructions, setInstructions] = useState(data.routing.global_routing_instructions ?? '');
  const [timeoutText, setTimeoutText] = useState(String(data.routing.subagent_idle_timeout_minutes ?? 0));
  const [baseline, setBaseline] = useState(() => JSON.stringify({
    text: data.routing.global_routing_instructions ?? '',
    timeout: String(data.routing.subagent_idle_timeout_minutes ?? 0),
  }));
  const [timeoutError, setTimeoutError] = useState<string | null>(null);
  const [formError, setFormError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [saved, flashSaved] = useFlash();
  const [copied, flashCopied] = useFlash(1200);
  const [expanded, setExpanded] = useState(false);

  const saveRef = useRef<() => Promise<boolean>>(() => Promise.resolve(false));
  const revertRef = useRef<() => void>(() => undefined);
  const seededData = useRef(data);
  const seededDiscard = useRef(bridge.discardSignal);

  const seedFrom = (routing: RoutingGuideState): void => {
    setInstructions(routing.global_routing_instructions ?? '');
    setTimeoutText(String(routing.subagent_idle_timeout_minutes ?? 0));
    setBaseline(JSON.stringify({
      text: routing.global_routing_instructions ?? '',
      timeout: String(routing.subagent_idle_timeout_minutes ?? 0),
    }));
    setTimeoutError(null);
    setFormError(null);
    bridge.clearError();
  };

  const canonicalNow = JSON.stringify({ text: instructions, timeout: timeoutText.trim() });
  const dirty = canonicalNow !== baseline;
  const dirtyRef = useRef(dirty);
  dirtyRef.current = dirty;

  useEffect(() => {
    const discarded = bridge.discardSignal !== seededDiscard.current;
    if (seededData.current === data && !discarded) return;
    seededData.current = data;
    seededDiscard.current = bridge.discardSignal;
    // A refresh (5 s poll, rescan, another page's save) must not overwrite what is being typed.
    if (!discarded && dirtyRef.current) return;
    seedFrom(dataRef.current.routing);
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

  const save = async (): Promise<boolean> => {
    if (saving) return false;
    const parsed = parseTimeoutInput(timeoutText);
    if (parsed.error) {
      setTimeoutError(parsed.error);
      setFormError(parsed.error);
      bridge.fail(parsed.error);
      return false;
    }
    const payload: RoutingGuideUpdate = {
      global_routing_instructions: instructions,
      subagent_idle_timeout_minutes: parsed.value ?? 0,
    };
    setSaving(true);
    bridge.clearError();
    try {
      await ports.saveRoutingGuide(payload);
      setBaseline(JSON.stringify({ text: instructions, timeout: String(payload.subagent_idle_timeout_minutes) }));
      setTimeoutError(null);
      setFormError(null);
      flashSaved();
      bridge.announce('路由指南已保存');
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

  const revert = (): void => seedFrom(dataRef.current.routing);
  revertRef.current = revert;

  const guide = data.routing.routing_guide_markdown ?? '';
  const lines = useMemo(() => guide.split('\n'), [guide]);
  const preview = expanded ? guide : lines.slice(0, GUIDE_PREVIEW_LINES).join('\n');
  const truncated = lines.length > GUIDE_PREVIEW_LINES;
  // `.swb-guide` is what makes a long guide wrap and stop widening `.swb-card`; `.is-stale` marks a
  // guide that predates the unsaved edits above it, `.is-expanded` lifts the 360px scroll trap.
  const guideClasses = [
    'swb-guide',
    dirty ? 'is-stale' : '',
    expanded ? 'is-expanded' : '',
  ].filter(Boolean).join(' ');

  const copyGuide = async (): Promise<void> => {
    const ok = await copyText(guide);
    if (ok) {
      flashCopied();
      bridge.announce('路由指南已复制');
    } else {
      bridge.fail('复制失败：浏览器没有授予剪贴板权限');
    }
  };

  const instructionsLength = instructions.trim().length;

  return (
    <>
      <header class="swb-page-head">
        <h2 class="swb-page-title">路由指南</h2>
        <span class="swb-meta">主 Agent 派发前会读到这里的内容</span>
      </header>

      <div class="swb-scroll">
        {error && !guide && (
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
          title="全局指令"
          sub="写给主 Agent 的通用规则：怎么挑 Profile、什么时候并行、什么情况下先问人。"
        >
          <Field
            label="全局路由指令"
            code="global_routing_instructions"
            hint={`${instructionsLength} 字 · 会拼进下面生成的指南；留空则只有 Profile 清单。`}
          >
            <textarea
              class="swb-textarea"
              rows={7}
              value={instructions}
              placeholder="例如：涉及前端样式的任务交给 ui-eng；两个以上独立子任务才并行；改动超过 3 个文件先拆步。"
              onInput={(event) => {
                setInstructions((event.currentTarget as HTMLTextAreaElement).value);
                setFormError(null);
                bridge.clearError();
              }}
            />
          </Field>
        </Card>

        <Card title="子 Agent 空闲超时" sub="一个子 Agent 多久没有新输出就收掉，避免会话堆积。">
          <div class="swb-row">
            <Field
              label="空闲超时（分钟）"
              code="subagent_idle_timeout_minutes"
              error={timeoutError}
              hint="填 0 表示永不自动关闭。"
            >
              <input
                type="number"
                min="0"
                step="1"
                value={timeoutText}
                onInput={(event) => {
                  setTimeoutText((event.currentTarget as HTMLInputElement).value);
                  setTimeoutError(null);
                  setFormError(null);
                  bridge.clearError();
                }}
              />
            </Field>
            <span class="swb-spacer" />
            <span class="swb-meta">
              {timeoutText.trim() === '0' ? '当前：不自动关闭' : `当前保存值：${data.routing.subagent_idle_timeout_minutes ?? 0} 分钟`}
            </span>
          </div>
        </Card>

        <Card
          title="生成的指南"
          sub="由 Hub 按当前 Profile 与全局指令实时渲染，只读。"
          actions={(
            <>
              {truncated && (
                <button type="button" class="btn btn-sm btn-ghost" onClick={() => setExpanded((value) => !value)}>
                  {expanded ? '收起' : `展开全部 ${lines.length} 行`}
                </button>
              )}
              <button
                type="button"
                class={copied ? 'btn btn-sm is-copied' : 'btn btn-sm'}
                data-action="copy-guide"
                disabled={!guide}
                onClick={() => { void copyGuide(); }}
              >
                <Icon name={copied ? 'check' : 'copy'} />
                {copied ? '已复制' : '复制'}
              </button>
            </>
          )}
        >
          {guide ? (
            <div class={guideClasses}>
              <pre>{preview}</pre>
            </div>
          ) : (
            <div class="list-empty">还没有可展示的指南：先保存至少一个启用的 Profile。</div>
          )}
          {loading && <p class="field-help">正在重新生成…</p>}
          {anchor === 'guide' && <span id="guide" />}
        </Card>
      </div>

      {(errorMessage || formError) && <FormError message={errorMessage || formError} />}

      <Foot
        dirty={dirty}
        saving={saving}
        saved={saved}
        hint="保存后会重新渲染下面的指南"
        onSave={() => { void save(); }}
        onRevert={revert}
      />
    </>
  );
}
