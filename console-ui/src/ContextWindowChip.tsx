import { Fragment } from 'preact';
import type { ContextWindowInfo } from './hub-types';

/**
 * The context window gauge: a 16px ring plus the used share, in a 26px chip whose hover or focus
 * opens a details card. Its rules are the `.tx-ctx*` ones in `static/css/transcript-view.css`.
 *
 * The ring is the model's window, filled clockwise from 12 o'clock; a hairline tick crossing the 2px
 * band marks the auto-compaction threshold. Colour is the signal: neutral until the reading matters.
 */

const RING_CENTER = 8; // centre of the 16×16 viewBox
const RING_RADIUS = 6; // the 2px band spans r 5…7
const RING_LENGTH = 2 * Math.PI * RING_RADIUS;
const RING_MIN_ARC = 0.75; // any usage at all stays visible as a sliver
const RING_TRACK_SEGMENTS = 16; // an estimated window (AGY) draws its track in segments

export type ContextWindowTone = 'normal' | 'warn' | 'danger' | 'compact';

/** One `<dt>`/`<dd>` pair of the card's reading. */
export interface ContextWindowRow {
  label: string;
  value: string;
  /** The exact count beside the rounded one; empty when the value is already exact. */
  aside?: string;
  title?: string;
  /** Headroom below zero: the row reads as a warning, not a number. */
  over?: boolean;
}

/** One footnote under the rows; `kind` picks the dot and the colour. */
export interface ContextWindowNote {
  kind: 'compact' | 'history' | 'estimated';
  text: string;
}

/** Everything the chip draws, computed once so the component stays markup only. */
export interface ContextWindowReading {
  tone: ContextWindowTone;
  /** The state in the operator's words (余量充足 / 接近压缩线 / 已达压缩线 / …). */
  state: string;
  used: number;
  window: number;
  /** The auto-compaction threshold, `0` when the engine reports none. */
  compact: number;
  pct: number;
  ratio: number;
  /** The threshold's place on the ring; `null` when it is not strictly inside the window. */
  markRatio: number | null;
  estimated: boolean;
  awaiting: boolean;
  /** The meter's fill in percent, floored at 1 so "any usage" is visible. */
  meterFill: number;
  /** The chip label: `<1%`, `42%`, `100%`. */
  label: string;
  percentText: string;
  /** `~` for an estimated window, else `''`. */
  approx: string;
  rows: ContextWindowRow[];
  notes: ContextWindowNote[];
  aria: string;
}

/** Token counts as the card says them: `942`, `48k`, `1.02M`. */
export function formatTokenCount(value: number): string {
  if (!Number.isFinite(value) || value < 0) return '0';
  if (value < 1000) return String(Math.round(value));
  if (value < 1_000_000) {
    const k = value / 1000;
    const text = value >= 100_000 ? Math.round(k).toString() : k.toFixed(1).replace(/\.0$/, '');
    return `${text}k`;
  }
  const m = value / 1_000_000;
  return `${m.toFixed(2).replace(/\.?0+$/, '')}M`;
}

const fmtPct = (pct: number): string => `${pct.toFixed(1)}%`;
const exactTokens = (value: number): string => Math.round(value).toLocaleString('en-US');

/** The chip's share: a whole percent that never rounds a sliver to "empty" or 99.6% to "full". */
function chipPct(pct: number): string {
  if (pct <= 0) return '0%';
  if (pct < 1) return '<1%';
  if (pct >= 100) return '100%';
  return `${Math.min(99, Math.max(1, Math.round(pct)))}%`;
}

/** A point on the ring at `ratio` of a turn, measured from 12 o'clock. */
function ringPoint(ratio: number, radius: number): [number, number] {
  const theta = ratio * 2 * Math.PI - Math.PI / 2;
  return [
    RING_CENTER + radius * Math.cos(theta),
    RING_CENTER + radius * Math.sin(theta),
  ];
}

/** The reading in one line. The parts the engine gave no evidence for are said to be unknown. */
export function contextWindowText(info: ContextWindowInfo | null | undefined): string {
  if (!info) return '未知';
  const used = info.used_tokens === null ? '用量未知' : `已用 ${formatTokenCount(info.used_tokens)}`;
  if (!info.window_tokens) return `${used}，容量未知`;
  const share = info.used_tokens === null ? '' : `（${chipPct((info.used_tokens / info.window_tokens) * 100)}）`;
  return `${used}，容量 ${formatTokenCount(info.window_tokens)}${share}`;
}

/** Read one `context_window` payload into the ring. `null` unless both of its counts are known. */
export function contextWindowReading(
  contextWindow: ContextWindowInfo | null | undefined,
): ContextWindowReading | null {
  if (!contextWindow || typeof contextWindow !== 'object') return null;
  const windowTokens = Number(contextWindow.window_tokens);
  if (!Number.isFinite(windowTokens) || windowTokens <= 0 || contextWindow.used_tokens === null) return null;

  const used = Math.max(0, Number(contextWindow.used_tokens) || 0);
  const pct = (used / windowTokens) * 100;
  const ratio = Math.min(1, pct / 100);
  const compactRaw = Number(contextWindow.compact_tokens);
  const compact = Number.isFinite(compactRaw) && compactRaw > 0 ? compactRaw : 0;
  const estimated = Boolean(contextWindow.window_estimated);
  const awaiting = Boolean(contextWindow.awaiting_post_compact);
  // The threshold gets a tick only strictly inside the window: at 100% (AGY's estimated window is
  // its measured compaction point) it would only sit on 12 o'clock and say nothing.
  const markRatio = compact && compact < windowTokens ? compact / windowTokens : null;
  const nearCompact = compact > 0 && used >= compact * 0.85;
  const reachedCompact = compact > 0 && used >= compact && !estimated;

  let tone: ContextWindowTone = 'normal';
  if (awaiting) tone = 'compact';
  else if (reachedCompact || ratio >= 0.9) tone = 'danger';
  else if (nearCompact || ratio >= 0.75) tone = 'warn';

  let state = '余量充足';
  if (tone === 'compact') state = '压缩后待校准';
  else if (tone === 'danger') state = reachedCompact ? '已达压缩线' : nearCompact ? '即将自动压缩' : '接近窗口上限';
  else if (tone === 'warn') state = nearCompact ? '接近压缩线' : '用量偏高';

  const approx = estimated ? '~' : '';
  const rows: ContextWindowRow[] = [];
  rows.push({
    label: awaiting ? '已用（压缩前）' : '已用',
    value: formatTokenCount(used),
    aside: used >= 1000 ? exactTokens(used) : '',
  });
  rows.push({
    label: estimated ? '估算上限' : '物理窗口',
    value: approx + formatTokenCount(windowTokens),
    aside: windowTokens >= 1000 ? approx + exactTokens(windowTokens) : '',
  });
  if (markRatio !== null) {
    rows.push({
      label: '自动压缩线',
      value: formatTokenCount(compact),
      aside: `${(markRatio * 100).toFixed(1).replace(/\.0$/, '')}%`,
    });
  }
  // Headroom derived from a reading taken before the compaction would be wrong: wait for the next.
  if (!awaiting) {
    if (markRatio !== null) {
      const headroom = compact - used;
      rows.push({
        label: '距压缩线',
        value: headroom >= 0 ? formatTokenCount(headroom) : `已超 ${formatTokenCount(-headroom)}`,
        over: headroom < 0,
      });
    }
    rows.push({
      label: estimated ? '估算剩余' : '剩余可用',
      value: approx + formatTokenCount(Math.max(0, windowTokens - used)),
    });
  }
  const model = String(contextWindow.model || '').trim();
  if (model) rows.push({ label: '模型', value: model, title: model });

  const notes: ContextWindowNote[] = [];
  if (awaiting) {
    notes.push({ kind: 'compact', text: '刚完成自动压缩：圆环暂为压缩前用量，下一轮回复后校准' });
  } else if (contextWindow.compacted) {
    notes.push({ kind: 'history', text: '本会话已发生过自动压缩' });
  }
  if (contextWindow.estimated_note) {
    notes.push({ kind: 'estimated', text: String(contextWindow.estimated_note) });
  }

  const aria = [
    `上下文窗口${estimated ? '（估算）' : ''}已用 ${fmtPct(pct)}`,
    `${formatTokenCount(used)} / ${approx}${formatTokenCount(windowTokens)}`,
  ];
  if (markRatio !== null) aria.push(`自动压缩线 ${formatTokenCount(compact)}`);
  aria.push(state);

  return {
    tone,
    state,
    used,
    window: windowTokens,
    compact,
    pct,
    ratio,
    markRatio,
    estimated,
    awaiting,
    meterFill: used > 0 ? Math.max(1, ratio * 100) : 0,
    label: chipPct(pct),
    percentText: fmtPct(pct),
    approx,
    rows,
    notes,
    aria: aria.join('，'),
  };
}

/** The 16×16 ring: track (dashed when the window is an estimate), used arc, threshold tick. */
function ContextRing({ reading }: { reading: ContextWindowReading }) {
  const circle = (
    cls: string,
    extra?: { dasharray?: string; dashoffset?: string },
  ) => (
    <circle
      class={cls}
      cx={RING_CENTER}
      cy={RING_CENTER}
      r={RING_RADIUS}
      transform={`rotate(-90 ${RING_CENTER} ${RING_CENTER})`}
      stroke-dasharray={extra?.dasharray}
      stroke-dashoffset={extra?.dashoffset}
    />
  );
  let trackDash: string | undefined;
  let trackOffset: string | undefined;
  if (reading.estimated) {
    const segment = RING_LENGTH / RING_TRACK_SEGMENTS;
    const dash = segment * 0.6;
    const gap = segment - dash;
    trackDash = `${dash.toFixed(3)} ${gap.toFixed(3)}`;
    // A gap, not a dash, sits at 12 o'clock so the segments read symmetric.
    trackOffset = (dash + gap / 2).toFixed(3);
  }
  const arcLength = reading.ratio > 0 ? Math.max(RING_MIN_ARC, reading.ratio * RING_LENGTH) : 0;
  const mark = reading.markRatio;
  return (
    <svg class="tx-ctx-ring" viewBox="0 0 16 16" width="16" height="16" aria-hidden="true" focusable="false">
      {circle('tx-ctx-track', { dasharray: trackDash, dashoffset: trackOffset })}
      {arcLength > 0
        ? circle('tx-ctx-arc', {
          dasharray: `${arcLength.toFixed(2)} ${RING_LENGTH.toFixed(2)}`,
        })
        : null}
      {mark !== null ? (
        <g class="tx-ctx-mark">
          {/* A knock-out in the chip's own colour, then a hairline: the tick reads on the track and
              on the arc alike and overhangs the 2px band by half a pixel at most. */}
          <MarkLine ratio={mark} inner={RING_RADIUS - 1.9} outer={RING_RADIUS + 1.9} cls="tx-ctx-mark-halo" />
          <MarkLine ratio={mark} inner={RING_RADIUS - 1.5} outer={RING_RADIUS + 1.5} cls="tx-ctx-mark-line" />
        </g>
      ) : null}
    </svg>
  );
}

function MarkLine({ ratio, inner, outer, cls }: {
  ratio: number; inner: number; outer: number; cls: string;
}) {
  const [x1, y1] = ringPoint(ratio, inner);
  const [x2, y2] = ringPoint(ratio, outer);
  return (
    <line class={cls} x1={x1.toFixed(2)} y1={y1.toFixed(2)} x2={x2.toFixed(2)} y2={y2.toFixed(2)} />
  );
}

export interface ContextWindowChipProps {
  /** The reading to draw; `null`/absent renders nothing at all. */
  contextWindow?: ContextWindowInfo | null;
}

export function ContextWindowChip({ contextWindow }: ContextWindowChipProps) {
  const reading = contextWindowReading(contextWindow);
  if (!reading) {
    if (!contextWindow || contextWindow.used_tokens === null) return null;
    const text = `上下文${contextWindowText(contextWindow)}`;
    return <div class="tx-ctx"><span class="tx-ctx-wrap" data-partial role="img" aria-label={text} title={text}>
      <span class="tx-ctx-pct">已用 {formatTokenCount(contextWindow.used_tokens)}</span></span></div>;
  }
  return (
    <div class="tx-ctx">
      <div
        class="tx-ctx-wrap"
        data-tone={reading.tone}
        data-estimated={reading.estimated ? 'true' : undefined}
      >
        <button type="button" class="tx-ctx-trigger" aria-label={reading.aria}>
          <ContextRing reading={reading} />
          <span class="tx-ctx-pct">{reading.label}</span>
        </button>
        <div class="tx-ctx-pop" role="tooltip">
          <header class="tx-ctx-pop-head">
            <div class="tx-ctx-pop-heading">
              <p class="tx-ctx-pop-title">
                上下文窗口
                {reading.estimated ? <span class="tx-ctx-pop-badge">估算</span> : null}
              </p>
              <p class="tx-ctx-pop-state">{reading.state}</p>
            </div>
            <strong class="tx-ctx-pop-pct">{reading.approx}{reading.percentText}</strong>
          </header>
          <div class="tx-ctx-meter">
            <span class="tx-ctx-meter-fill" style={`width:${reading.meterFill.toFixed(2)}%`} />
            {reading.markRatio !== null ? (
              <span class="tx-ctx-meter-mark" style={`left:${(reading.markRatio * 100).toFixed(2)}%`} />
            ) : null}
          </div>
          <dl class="tx-ctx-pop-rows">
            {reading.rows.map((row) => (
              <Fragment key={row.label}>
                <dt>{row.label}</dt>
                <dd data-tone={row.over ? 'over' : undefined} title={row.title}>
                  {row.value}
                  {row.aside ? <small>{row.aside}</small> : null}
                </dd>
              </Fragment>
            ))}
          </dl>
          {reading.notes.length ? (
            <div class="tx-ctx-pop-notes">
              {reading.notes.map((note) => (
                <p class="tx-ctx-pop-note" data-kind={note.kind} key={note.kind + note.text}>
                  {note.text}
                </p>
              ))}
            </div>
          ) : null}
        </div>
      </div>
    </div>
  );
}
