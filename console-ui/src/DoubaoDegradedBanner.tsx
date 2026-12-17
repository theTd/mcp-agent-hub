/**
 * The Doubao shared-service degradation banner, under the top bar in `#bannerSlot`.
 *
 * Read-only by design: it explains that Doubao's one `doubao.exe --type=service` fell back from WS
 * push to polling, how many live Doubao sessions ride on it, and how a person recovers it. The only
 * actions are copying the targeted restart command and dismissing the banner — nothing here (and no
 * hub endpoint) ever stops the service.
 *
 * Dismissal is per incident: the key is the incident's `detected_at` (plus its source), kept in the
 * injected storage so a reload honours it. A later incident has a new key and shows again; a healthy
 * hub (`doubao_dispatch_degraded === null`, i.e. the service logged `stage == "ready"`) renders
 * nothing at all, so the slot keeps no leftover chrome.
 */
import type { JSX } from 'preact';
import { useEffect, useRef, useState } from 'preact/hooks';

import type { DoubaoDispatchDegraded } from './hub-types';
import { copyText } from './settings/SettingsWorkbench';

/** Where the dismissed incident key lives; one key, overwritten by the next dismissal. */
export const DOUBAO_DEGRADED_DISMISS_KEY = 'hub.doubaoDegraded.dismissedIncident';
/** How long "已复制" stays on the button before it reads "复制重启命令" again. */
export const COPY_FEEDBACK_MS = 2_000;
/** The elapsed duration is shown in minutes, so a slow tick is enough and never jitters the row. */
export const ELAPSED_TICK_MS = 15_000;

export interface DismissStorage {
  getItem(key: string): string | null;
  setItem(key: string, value: string): void;
}

export interface DoubaoDegradedBannerProps {
  degraded: DoubaoDispatchDegraded | null;
  /** Persists the dismissed incident; an in-memory dismissal is kept when it is absent or throws. */
  storage?: DismissStorage | null;
  /** Epoch milliseconds; injected by tests. */
  now?: () => number;
  /** Clipboard write; resolves `false` when neither the async API nor the selection fallback worked. */
  copy?: (text: string) => Promise<boolean>;
}

const STAGE_LABEL: Readonly<Record<string, string>> = {
  stopped: '已停止',
  failed: '失败',
  cleanup_failed: '清理失败',
  disabled: '已禁用',
  objective_fallback: '客观兜底检测',
};

/** One incident's identity: a new `detected_at` is a new incident even with the same stage. */
export function degradedIncidentKey(degraded: DoubaoDispatchDegraded): string {
  const stamp = degraded.detected_at ?? `${degraded.stage}|${degraded.reason}|${degraded.worker}`;
  return `${degraded.source}:${stamp}`;
}

/** `不到 1 分钟` / `12 分钟` / `2 小时 5 分` / `1 天 3 小时`: minute resolution on purpose. */
export function formatDegradedElapsed(detectedAtSec: number, nowMs: number): string {
  const seconds = Math.max(0, Math.floor(nowMs / 1000 - detectedAtSec));
  if (seconds < 60) return '不到 1 分钟';
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return `${minutes} 分钟`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return minutes % 60 ? `${hours} 小时 ${minutes % 60} 分` : `${hours} 小时`;
  const days = Math.floor(hours / 24);
  return hours % 24 ? `${days} 天 ${hours % 24} 小时` : `${days} 天`;
}

function pad(value: number): string {
  return String(value).padStart(2, '0');
}

/** `HH:MM:SS` today, `MM-DD HH:MM` on an earlier day (local time, 24 h). */
export function formatDetectedClock(detectedAtSec: number, nowMs: number): string {
  const at = new Date(detectedAtSec * 1000);
  const now = new Date(nowMs);
  const sameDay = at.getFullYear() === now.getFullYear()
    && at.getMonth() === now.getMonth()
    && at.getDate() === now.getDate();
  const clock = `${pad(at.getHours())}:${pad(at.getMinutes())}`;
  return sameDay
    ? `${clock}:${pad(at.getSeconds())}`
    : `${pad(at.getMonth() + 1)}-${pad(at.getDate())} ${clock}`;
}

function readDismissed(storage: DismissStorage | null | undefined): string | null {
  try {
    return storage?.getItem(DOUBAO_DEGRADED_DISMISS_KEY) ?? null;
  } catch {
    return null;
  }
}

function Icon({ href, className = 'icon' }: { href: string; className?: string }): JSX.Element {
  return (
    <svg class={className} viewBox="0 0 24 24" aria-hidden="true" focusable="false">
      <use href={href} />
    </svg>
  );
}

type CopyState = 'idle' | 'copied' | 'failed';

export function DoubaoDegradedBanner({
  degraded,
  storage,
  now = Date.now,
  copy = copyText,
}: DoubaoDegradedBannerProps): JSX.Element | null {
  const [dismissed, setDismissed] = useState<string | null>(() => readDismissed(storage));
  const [copyState, setCopyState] = useState<CopyState>('idle');
  const [, setTick] = useState(0);
  const mounted = useRef(true);
  useEffect(() => () => { mounted.current = false; }, []);

  const key = degraded ? degradedIncidentKey(degraded) : null;
  const visible = Boolean(degraded && key !== dismissed);

  // A new incident starts with a fresh button, never a stale "已复制" or fallback row.
  useEffect(() => { setCopyState('idle'); }, [key]);

  useEffect(() => {
    if (!visible) return undefined;
    const timer = setInterval(() => setTick((value) => value + 1), ELAPSED_TICK_MS);
    return () => clearInterval(timer);
  }, [visible]);

  useEffect(() => {
    if (copyState !== 'copied') return undefined;
    const timer = setTimeout(() => setCopyState('idle'), COPY_FEEDBACK_MS);
    return () => clearTimeout(timer);
  }, [copyState]);

  if (!degraded || !visible || !key) return null;

  const command = degraded.recovery_command;
  const objective = degraded.source === 'objective_fallback' || degraded.stage === 'objective_fallback';
  const headline = objective
    ? '豆包共享服务推送疑似已降级（轮询兜底中）'
    : '豆包共享服务推送已降级（轮询兜底中）';
  const count = degraded.affected_sessions;
  const affected = count > 0 ? `影响 ${count} 个运行中的豆包会话` : '当前没有运行中的豆包会话';
  const stageLabel = STAGE_LABEL[degraded.stage] ?? '';
  const nowMs = now();
  const detectedAt = degraded.detected_at;

  const dismiss = (): void => {
    setDismissed(key);
    try {
      storage?.setItem(DOUBAO_DEGRADED_DISMISS_KEY, key);
    } catch {
      /* a full or blocked storage still hides it for this page */
    }
  };

  const copyCommand = async (): Promise<void> => {
    let ok = false;
    try {
      ok = Boolean(command) && await copy(command);
    } catch {
      ok = false;
    }
    if (mounted.current) setCopyState(ok ? 'copied' : 'failed');
  };

  return (
    <section
      class="banner banner-doubao"
      data-tone="warning"
      data-incident={key}
      role="status"
      aria-live="polite"
      aria-label="豆包共享服务降级提示"
    >
      <Icon href="#i-alert-triangle" className="icon dd-icon" />
      <div class="dd-body">
        <p class="dd-head">
          <strong class="dd-title">{headline}</strong>
          <span class="dd-affected" data-zero={count > 0 ? undefined : 'true'}>{affected}</span>
        </p>
        <p class="dd-meta">
          {degraded.stage ? (
            <span class="dd-meta-item">
              阶段 {stageLabel ? <b>{stageLabel}</b> : null} <code>{degraded.stage}</code>
            </span>
          ) : null}
          {degraded.reason ? <span class="dd-meta-item dd-reason">原因 {degraded.reason}</span> : null}
          {degraded.worker ? <span class="dd-meta-item">worker <code>{degraded.worker}</code></span> : null}
          {detectedAt !== null ? (
            <span class="dd-meta-item dd-when">
              检测于 <time dateTime={degraded.detected_at_text || undefined}>
                {formatDetectedClock(detectedAt, nowMs)}
              </time>，已持续 {formatDegradedElapsed(detectedAt, nowMs)}
            </span>
          ) : null}
        </p>
        <p class="dd-guide">
          空闲时重启 <code>doubao.exe --type=service</code> 即可恢复，请勿在有活跃豆包任务时强杀。
        </p>
        {copyState === 'failed' && command ? (
          <p class="dd-fallback">
            <span>无法写入剪贴板，请手动选中复制：</span>
            <code class="dd-command" tabIndex={0}>{command}</code>
          </p>
        ) : null}
      </div>
      <div class="dd-actions">
        <button
          type="button"
          class="banner-action dd-copy"
          data-state={copyState}
          title={command || undefined}
          disabled={!command}
          onClick={() => { void copyCommand(); }}
        >
          <Icon href={copyState === 'copied' ? '#i-check' : '#i-copy'} className="icon dd-copy-icon" />
          <span class="dd-copy-label">
            <span data-on={copyState === 'idle' ? 'true' : undefined}>复制重启命令</span>
            <span data-on={copyState === 'copied' ? 'true' : undefined}>已复制</span>
            <span data-on={copyState === 'failed' ? 'true' : undefined}>复制失败，重试</span>
          </span>
        </button>
        <button
          type="button"
          class="banner-close dd-close"
          aria-label="关闭（本次降级不再提示）"
          title="关闭（本次降级不再提示）"
          onClick={dismiss}
        >
          <Icon href="#i-x" />
        </button>
      </div>
    </section>
  );
}
