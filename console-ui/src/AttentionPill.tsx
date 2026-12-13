/**
 * The top bar's 待处理 pill.
 *
 * It is hidden at zero, names its reason in words (`待处理` + the count) and switches to the shield
 * when one of the items is an approval the reviewer escalated. The entrance only plays when the count
 * goes up, and only once: `data-enter` is cleared on `animationend`, so nothing on this control ever
 * loops.
 */
import type { JSX } from 'preact';
import { useEffect, useRef, useState } from 'preact/hooks';

export interface AttentionPillProps {
  count: number;
  /** At least one item is an escalated approval: the shield glyph and the escalated tone. */
  escalated?: boolean;
  /** Reveal the Fleet rail when a drawer or a collapsed shell is hiding it. */
  onReveal?: () => void;
  /** Open/focus the top attention item (the store's `jumpAttention()`). */
  onOpenTop?: () => void;
  /** Injected for tests; the page's own document otherwise. */
  doc?: Document | null;
}

export function AttentionPill({
  count,
  escalated = false,
  onReveal,
  onOpenTop,
  doc,
}: AttentionPillProps): JSX.Element {
  const [enter, setEnter] = useState(false);
  const previous = useRef(count);

  useEffect(() => {
    if (count > previous.current) setEnter(true);
    previous.current = count;
  }, [count]);

  const hint = count === 0
    ? '没有需要处理的会话'
    : `需要处理 ${count} 项${escalated ? '（含审批升级）' : ''}`;

  const activate = (): void => {
    onReveal?.();
    const target = doc ?? (typeof document === 'undefined' ? null : document);
    const zone = target?.querySelector('.na-zone');
    zone?.scrollIntoView?.({ block: 'nearest' });
    onOpenTop?.();
  };

  return (
    <button
      type="button"
      class="attn-pill"
      data-tone={escalated ? 'escalated' : 'warning'}
      data-enter={enter ? 'enter' : undefined}
      hidden={count === 0}
      aria-label={hint}
      title={hint}
      onClick={activate}
      onAnimationEnd={() => setEnter(false)}
    >
      <svg class="icon attn-pill-icon" viewBox="0 0 24 24" aria-hidden="true" focusable="false">
        <use href={escalated ? '#i-shield-alert' : '#i-alert-triangle'} />
      </svg>
      <span class="attn-pill-count">{count}</span>
      <span class="attn-pill-label">待处理</span>
    </button>
  );
}
