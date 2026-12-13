/**
 * The presentational half of the feedback layer. Every node here is created by Preact from data —
 * `textContent` only, never `innerHTML` — and the timer bar's pause/resume is CSS plus one callback.
 */
import { h, type ComponentChildren, type JSX } from 'preact';
import { useState } from 'preact/hooks';

import type { BannerEntry, FeedbackTone, SnackbarEntry } from './feedback';

export interface BannerStackProps {
  entries: readonly BannerEntry[];
  onDismiss: (id: string) => void;
  onAction: (id: string) => void;
}

export interface SnackbarStackProps {
  entry: SnackbarEntry | null;
  onDismiss: () => void;
  onUndo: () => void;
  onPausedChange?: (paused: boolean) => void;
}

const TONE_ICON: Readonly<Record<FeedbackTone, string>> = {
  danger: '#i-x-circle',
  warning: '#i-alert-triangle',
  success: '#i-check-circle',
  run: '#i-info',
};

function Icon({ href, className = 'icon' }: { href: string; className?: string }): JSX.Element {
  return (
    <svg className={className} viewBox="0 0 24 24" aria-hidden="true" focusable="false">
      <use href={href} />
    </svg>
  );
}

function toneRole(tone: FeedbackTone): 'alert' | 'status' {
  return tone === 'danger' ? 'alert' : 'status';
}

export function BannerStack({ entries, onDismiss, onAction }: BannerStackProps): JSX.Element {
  return (
    <div class="banner-list" role="region" aria-label="通知">
      {entries.map((entry) => (
        <div
          key={entry.id}
          class="banner"
          data-tone={entry.tone}
          data-banner-id={entry.id}
          role={toneRole(entry.tone)}
        >
          <Icon href={TONE_ICON[entry.tone]} />
          <p class="banner-text">{entry.message}</p>
          {entry.action ? (
            <button
              type="button"
              class="banner-action"
              onClick={() => onAction(entry.id)}
            >
              {entry.action.label}
            </button>
          ) : null}
          {entry.dismissible ? (
            <button
              type="button"
              class="banner-close"
              aria-label="关闭通知"
              onClick={() => onDismiss(entry.id)}
            >
              <Icon href="#i-x" />
            </button>
          ) : null}
        </div>
      ))}
    </div>
  );
}

export function SnackbarStack({ entry, onDismiss, onUndo, onPausedChange }: SnackbarStackProps): JSX.Element {
  const [paused, setPaused] = useState(false);
  if (!entry) return <div class="snackbar" hidden />;
  const setPause = (next: boolean): void => {
    setPaused(next);
    onPausedChange?.(next);
  };
  return (
    <div
      class="snackbar"
      data-tone={entry.tone}
      data-snackbar-id={entry.id}
      data-paused={paused ? 'true' : undefined}
      role="status"
      aria-live="polite"
      onPointerEnter={() => setPause(true)}
      onPointerLeave={() => setPause(false)}
      onFocusIn={() => setPause(true)}
      onFocusOut={() => setPause(false)}
    >
      <span class="snackbar-text">{entry.message}</span>
      {entry.undo ? (
        <button type="button" class="snackbar-undo" onClick={onUndo}>
          {entry.undo.label}
        </button>
      ) : null}
      <button type="button" class="snackbar-close" aria-label="关闭提示" onClick={onDismiss}>
        <Icon href="#i-x" />
      </button>
      <span class="snackbar-timer" style={{ animationDuration: `${entry.durationMs}ms` }} />
    </div>
  );
}

export interface FeedbackLayerProps {
  banners?: readonly BannerEntry[];
  snackbar?: SnackbarEntry | null;
  onDismissBanner?: (id: string) => void;
  onBannerAction?: (id: string) => void;
  onDismissSnackbar?: () => void;
  onUndo?: () => void;
}

/** Both stacks in one tree, for a host that owns a single container (and for tests). */
export function FeedbackLayer(props: FeedbackLayerProps): JSX.Element {
  const children: ComponentChildren[] = [];
  if (props.banners?.length) {
    children.push(
      h(BannerStack, {
        entries: props.banners,
        onDismiss: props.onDismissBanner ?? (() => undefined),
        onAction: props.onBannerAction ?? (() => undefined),
      }),
    );
  }
  if (props.snackbar) {
    children.push(
      h(SnackbarStack, {
        entry: props.snackbar,
        onDismiss: props.onDismissSnackbar ?? (() => undefined),
        onUndo: props.onUndo ?? (() => undefined),
      }),
    );
  }
  return h('div', { class: 'feedback-layer' }, children);
}
