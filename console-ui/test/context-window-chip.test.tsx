/**
 * The context window gauge beside 插话: the ring, the share, the four tones, the threshold tick, the
 * details card — and the 26px alignment that keeps the send button on the row's centreline.
 *
 * The gauge is a port of `renderContextWindowHtml` (static/js/transcript-view.js) into JSX, so these
 * tests pin the parts that made the legacy instrument readable: what it refuses to draw, what it
 * writes into the card, and the classes the page's stylesheet already styles.
 */
import { readFileSync } from 'node:fs';
import path from 'node:path';
import process from 'node:process';

import { render } from 'preact';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { ContextWindowChip, contextWindowReading, formatTokenCount } from '../src/ContextWindowChip';
import { SteerComposer, resetSteerComposerState } from '../src/SteerComposer';
import type { ContextWindowInfo, HubSession } from '../src/hub-types';
import { element, harness, json, row as harnessRow } from './wave1-fixture';

const RING_LENGTH = 2 * Math.PI * 6;

function ctx(patch: Partial<ContextWindowInfo> = {}): ContextWindowInfo {
  return {
    used_tokens: 42_000,
    window_tokens: 100_000,
    compact_tokens: 80_000,
    window_estimated: false,
    awaiting_post_compact: false,
    compacted: false,
    model: '',
    ...patch,
  };
}

function row(patch: Partial<HubSession> = {}): HubSession {
  return {
    session_id: 's-a',
    title: 'Ship the gauge',
    task: null,
    engine: 'claude',
    agent_type: null,
    profile_id: null,
    model: null,
    effective_model: null,
    effective_model_label: null,
    effective_thinking_level: null,
    cwd: 'E:\\repo',
    status: 'running',
    end_reason: null,
    process_alive: true,
    turn_open: true,
    current_activity: null,
    step_count: 0,
    created_at: 1_700_000_000,
    updated_at: 1_700_000_030,
    last_output_at: 1_700_000_030,
    ended_at: null,
    pending_interaction: null,
    ...patch,
  };
}

let host: HTMLDivElement;

beforeEach(() => {
  resetSteerComposerState();
  document.body.textContent = '';
  host = document.createElement('div');
  document.body.appendChild(host);
});

afterEach(() => {
  render(null, host);
  vi.useRealTimers();
});

function mountChip(contextWindow: ContextWindowInfo | null | undefined): void {
  render(<ContextWindowChip contextWindow={contextWindow} />, host);
}

function wrap(): HTMLElement | null {
  return host.querySelector<HTMLElement>('.tx-ctx-wrap');
}

function trigger(): HTMLButtonElement | null {
  return host.querySelector<HTMLButtonElement>('button.tx-ctx-trigger');
}

function rows(): string[] {
  return Array.from(host.querySelectorAll('.tx-ctx-pop-rows dt')).map((node) => node.textContent ?? '');
}

/** A `<dd>`'s own value: its exact-count `<small>` is a separate node, checked where it matters. */
function values(): string[] {
  return Array.from(host.querySelectorAll('.tx-ctx-pop-rows dd'))
    .map((node) => node.firstChild?.textContent ?? '');
}

async function flush(rounds = 2): Promise<void> {
  for (let index = 0; index < rounds; index += 1) {
    await vi.advanceTimersByTimeAsync(20);
    for (let micro = 0; micro < 4; micro += 1) await Promise.resolve();
  }
}

describe('context window gauge visibility', () => {
  it('draws nothing without a reading, or without a window to draw it against', () => {
    for (const absent of [undefined, null]) {
      mountChip(absent);
      expect(host.querySelector('.tx-ctx')).toBeNull();
    }
    // PowerShell, the desktop GUI, a session that has not run a turn: no measured window.
    mountChip(ctx({ window_tokens: 0 }));
    expect(host.querySelector('.tx-ctx')).toBeNull();
    mountChip(ctx({ window_tokens: -1 }));
    expect(host.querySelector('.tx-ctx')).toBeNull();
    mountChip(ctx({ window_tokens: Number.NaN }));
    expect(host.querySelector('.tx-ctx')).toBeNull();
    // A payload that only counts tokens is not a gauge either: the ring has no scale.
    mountChip(ctx({ window_tokens: null }));
    expect(host.querySelector('.tx-ctx')).toBeNull();
    expect(contextWindowReading(ctx({ window_tokens: null }))).toBeNull();
  });
});

describe('context window ring', () => {
  it('is a 16px ring whose arc is the used share, drawn clockwise from 12 o\'clock', () => {
    mountChip(ctx());
    const ring = host.querySelector('.tx-ctx-ring');
    expect(ring?.getAttribute('viewBox')).toBe('0 0 16 16');
    expect(ring?.getAttribute('width')).toBe('16');
    expect(ring?.getAttribute('height')).toBe('16');
    expect(ring?.getAttribute('aria-hidden')).toBe('true');

    const track = host.querySelector('.tx-ctx-track');
    expect(track?.getAttribute('cx')).toBe('8');
    expect(track?.getAttribute('cy')).toBe('8');
    expect(track?.getAttribute('r')).toBe('6');
    expect(track?.getAttribute('transform')).toBe('rotate(-90 8 8)');
    // A measured window is a solid track: only an estimate is hatched.
    expect(track?.hasAttribute('stroke-dasharray')).toBe(false);

    const arc = host.querySelector('.tx-ctx-arc');
    const [dash, total] = (arc?.getAttribute('stroke-dasharray') ?? '').split(' ');
    expect(Number(dash)).toBeCloseTo(0.42 * RING_LENGTH, 1);
    expect(Number(total)).toBeCloseTo(RING_LENGTH, 1);
  });

  it('reads the share as a whole percent that never rounds a sliver away', () => {
    mountChip(ctx({ used_tokens: 0 }));
    expect(host.querySelector('.tx-ctx-pct')?.textContent).toBe('0%');
    // No usage, no arc at all.
    expect(host.querySelector('.tx-ctx-arc')).toBeNull();

    mountChip(ctx({ used_tokens: 300 }));
    expect(host.querySelector('.tx-ctx-pct')?.textContent).toBe('<1%');
    expect(host.querySelector('.tx-ctx-arc')).not.toBeNull();

    mountChip(ctx({ used_tokens: 100_000 }));
    expect(host.querySelector('.tx-ctx-pct')?.textContent).toBe('100%');
    // A full window is a full ring, never a dasharray longer than the circle.
    const arc = host.querySelector('.tx-ctx-arc');
    expect(Number((arc?.getAttribute('stroke-dasharray') ?? '').split(' ')[0]))
      .toBeCloseTo(RING_LENGTH, 1);
  });

  it('marks the auto-compaction threshold only strictly inside the window', () => {
    mountChip(ctx({ compact_tokens: 80_000 }));
    const mark = host.querySelector('.tx-ctx-mark');
    expect(mark).not.toBeNull();
    expect(mark?.querySelector('.tx-ctx-mark-halo')).not.toBeNull();
    expect(mark?.querySelector('.tx-ctx-mark-line')).not.toBeNull();
    // 80% of a 16px ring, measured clockwise from 12 o'clock: the upper-left quadrant.
    const line = mark?.querySelector('.tx-ctx-mark-line');
    expect(Number(line?.getAttribute('x1'))).toBeLessThan(8);
    expect(Number(line?.getAttribute('y1'))).toBeLessThan(8);

    // At 100% (AGY's estimated window is its measured compaction point) the tick says nothing.
    mountChip(ctx({ compact_tokens: 100_000, window_estimated: true }));
    expect(host.querySelector('.tx-ctx-mark')).toBeNull();
    // No reported threshold, no tick.
    mountChip(ctx({ compact_tokens: null }));
    expect(host.querySelector('.tx-ctx-mark')).toBeNull();
  });

  it('hatches the track only when the window is an estimate, and says 估算', () => {
    mountChip(ctx({ window_estimated: true, estimated_note: 'AGY 未公开物理窗口上限' }));
    expect(wrap()?.getAttribute('data-estimated')).toBe('true');
    const track = host.querySelector('.tx-ctx-track');
    expect(track?.getAttribute('stroke-dasharray')).toMatch(/^[\d.]+ [\d.]+$/);
    expect(track?.getAttribute('stroke-dashoffset')).toMatch(/^[\d.]+$/);
    // Segmented, not solid: the track is cut into 16 arcs.
    const [dash, gap] = (track?.getAttribute('stroke-dasharray') ?? '').split(' ').map(Number);
    expect(dash / (dash + gap)).toBeCloseTo(0.6, 2);
    expect(host.querySelector('.tx-ctx-pop-badge')?.textContent).toBe('估算');
    expect(host.querySelector('.tx-ctx-pop-title')?.textContent).toContain('上下文窗口');
  });
});

describe('context window tones', () => {
  const cases: Array<[string, ContextWindowInfo, string, string]> = [
    ['plenty of room', ctx(), 'normal', '余量充足'],
    ['high usage', ctx({ compact_tokens: null, used_tokens: 78_000 }), 'warn', '用量偏高'],
    ['approaching the compaction line', ctx({ used_tokens: 68_000 }), 'warn', '接近压缩线'],
    ['approaching the window limit', ctx({ compact_tokens: null, used_tokens: 92_000 }), 'danger', '接近窗口上限'],
    ['past the compaction line', ctx({ used_tokens: 81_000 }), 'danger', '已达压缩线'],
    ['just compacted', ctx({ awaiting_post_compact: true, compacted: true }), 'compact', '压缩后待校准'],
  ];

  for (const [name, reading, tone, state] of cases) {
    it(`shows ${tone} for ${name}`, () => {
      mountChip(reading);
      expect(wrap()?.getAttribute('data-tone')).toBe(tone);
      expect(host.querySelector('.tx-ctx-pop-state')?.textContent).toBe(state);
    });
  }

  it('does not call an estimated window "over" its own measured compaction point', () => {
    // AGY: the window IS the measured compaction point, so a tick there would say nothing and
    // reaching it is 即将自动压缩, never 已达压缩线.
    mountChip(ctx({
      window_estimated: true,
      window_tokens: 262_144,
      compact_tokens: 262_144,
      used_tokens: 250_000,
    }));
    expect(wrap()?.getAttribute('data-tone')).toBe('danger');
    expect(host.querySelector('.tx-ctx-pop-state')?.textContent).toBe('即将自动压缩');
    expect(host.querySelector('.tx-ctx-mark')).toBeNull();
  });
});

describe('context window details card', () => {
  it('lists the reading as a dl beside a meter and the threshold mark', () => {
    mountChip(ctx({ model: 'claude-sonnet-4.5' }));
    const pop = host.querySelector('.tx-ctx-pop');
    expect(pop?.getAttribute('role')).toBe('tooltip');
    expect(rows()).toEqual(['已用', '物理窗口', '自动压缩线', '距压缩线', '剩余可用', '模型']);
    expect(values()[0]).toBe('42k');
    // The exact count rides along in <small> once the rounded form loses precision.
    expect(pop?.querySelector('.tx-ctx-pop-rows dd small')?.textContent).toBe('42,000');
    expect(values()[3]).toBe('38k');
    expect(values()[5]).toBe('claude-sonnet-4.5');

    expect(pop?.querySelector('.tx-ctx-pop-head strong')?.textContent).toBe('42.0%');
    const fill = pop?.querySelector<HTMLElement>('.tx-ctx-meter-fill');
    expect(Number.parseFloat(fill?.style.width ?? '')).toBeCloseTo(42, 1);
    const mark = pop?.querySelector<HTMLElement>('.tx-ctx-meter-mark');
    expect(Number.parseFloat(mark?.style.left ?? '')).toBeCloseTo(80, 1);
    expect(trigger()?.getAttribute('aria-label')).toContain('上下文窗口已用 42.0%');
    expect(trigger()?.getAttribute('aria-label')).toContain('自动压缩线 80k');
    expect(trigger()?.getAttribute('aria-label')).toContain('余量充足');
  });

  it('says 已超 and tones the row when usage is past the compaction line', () => {
    mountChip(ctx({ used_tokens: 90_000 }));
    expect(rows()).toContain('距压缩线');
    const over = host.querySelector('.tx-ctx-pop-rows dd[data-tone="over"]');
    expect(over?.textContent).toBe('已超 10k');
  });

  it('waits for the next reading instead of deriving headroom from a pre-compaction one', () => {
    mountChip(ctx({ awaiting_post_compact: true, compacted: true }));
    expect(rows()).toEqual(['已用（压缩前）', '物理窗口', '自动压缩线']);
    const notes = Array.from(host.querySelectorAll('.tx-ctx-pop-note'));
    expect(notes.map((node) => node.textContent)).toEqual([
      '刚完成自动压缩：圆环暂为压缩前用量，下一轮回复后校准',
    ]);
    expect(notes[0]?.getAttribute('data-kind')).toBe('compact');
    expect(host.querySelector('.tx-ctx-pop-pct')?.textContent).toBe('42.0%');
  });

  it('notes a past compaction and an estimated window under the rows', () => {
    mountChip(ctx({ compacted: true, window_estimated: true, estimated_note: '按实测压缩线估算' }));
    const notes = Array.from(host.querySelectorAll('.tx-ctx-pop-note'));
    expect(notes.map((node) => node.getAttribute('data-kind'))).toEqual(['history', 'estimated']);
    expect(notes.map((node) => node.textContent)).toEqual(['本会话已发生过自动压缩', '按实测压缩线估算']);
    expect(host.querySelector('.tx-ctx-pop-pct')?.textContent).toBe('~42.0%');
    // An estimated window says so in the row labels too.
    expect(rows()[1]).toBe('估算上限');
    expect(rows()).toContain('估算剩余');
  });
});

describe('formatTokenCount', () => {
  it('rounds to the unit a reader can hold in their head', () => {
    expect(formatTokenCount(0)).toBe('0');
    expect(formatTokenCount(942)).toBe('942');
    expect(formatTokenCount(48_400)).toBe('48.4k');
    expect(formatTokenCount(256_000)).toBe('256k');
    expect(formatTokenCount(1_020_000)).toBe('1.02M');
    expect(formatTokenCount(-5)).toBe('0');
    expect(formatTokenCount(Number.NaN)).toBe('0');
  });
});

describe('the composer row', () => {
  it('puts the gauge immediately left of the send button when the session has a reading', async () => {
    vi.useFakeTimers();
    render(<SteerComposer session={row({ context_window: ctx() })} sessionId="s-a" />, host);
    await flush();

    const send = host.querySelector('button.sc-send');
    const gauge = host.querySelector('.tx-compose-row .tx-ctx');
    expect(send).not.toBeNull();
    expect(gauge).not.toBeNull();
    expect(send?.previousElementSibling).toBe(gauge);
    expect(gauge?.querySelector('.tx-ctx-wrap')).not.toBeNull();
    expect(gauge?.querySelector('.tx-ctx-pct')?.textContent).toBe('42%');
  });

  it('prefers the live reading from the poll over the row`s older one', async () => {
    vi.useFakeTimers();
    render(
      <SteerComposer
        session={row({ context_window: ctx({ used_tokens: 10_000 }) })}
        sessionId="s-a"
        contextWindow={ctx({ used_tokens: 90_000 })}
      />,
      host,
    );
    await flush();
    expect(host.querySelector('.tx-ctx-pct')?.textContent).toBe('90%');
    expect(host.querySelector('.tx-ctx-wrap')?.getAttribute('data-tone')).toBe('danger');
  });

  it('draws no gauge when nobody measured the window', async () => {
    vi.useFakeTimers();
    render(<SteerComposer session={row()} sessionId="s-a" />, host);
    await flush();
    expect(host.querySelector('.tx-ctx')).toBeNull();
    // With no gauge the send button still closes the row.
    expect(host.querySelector('.tx-compose-row')?.lastElementChild?.classList.contains('sc-send')).toBe(true);
  });

  it('keeps the gauge beside 补充 when the 补充上下文 box is expanded', async () => {
    vi.useFakeTimers();
    const asking = row({
      pending_interaction: { request_id: 'r', kind: 'question' } as HubSession['pending_interaction'],
      context_window: ctx(),
    });
    render(<SteerComposer session={asking} sessionId="s-a" />, host);
    await flush();
    // Collapsed: the reply card owns the floor, so the composer is a 32px bar and no gauge.
    expect(host.querySelector('.tx-ctx')).toBeNull();

    host.querySelector<HTMLElement>('.sc-pending-expand')
      ?.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true }));
    await flush();
    expect(host.querySelector('.tx-ctx')).not.toBeNull();
    expect(host.querySelector('button.sc-send')?.textContent).toBe('补充');
  });
});

/**
 * The playtest bug was arithmetic, so the arithmetic is pinned: one 26px band for the box, the send
 * button and the gauge, with the pill centred on the same line. Reading the sheet (rather than a
 * jsdom layout, which does not have one) is the only way to hold these numbers still.
 */
describe('26px row alignment', () => {
  const CSS = readFileSync(path.resolve(process.cwd(), 'src/steer-composer.css'), 'utf8');
  const TRANSCRIPT_CSS = readFileSync(
    path.resolve(process.cwd(), '../static/css/transcript-view.css'), 'utf8',
  );

  function block(source: string, selector: string): string {
    const start = source.indexOf(`\n${selector} {`);
    if (start < 0) throw new Error(`Missing rule ${selector}`);
    const end = source.indexOf('}', start);
    return source.slice(start, end);
  }

  it('gives the input, the send button and the gauge one height', () => {
    const input = block(CSS, '.tx-compose-input');
    expect(input).toContain('box-sizing: border-box');
    expect(input).toContain('min-height: 26px');
    expect(input).toContain('padding: 3px 0');
    expect(input).toContain('/ 20px var(--font-ui)');

    // 20px line + 3px + 3px padding = 26px for a single line.
    expect(20 + 3 + 3).toBe(26);

    expect(block(CSS, '.sc-send')).toContain('height: 26px');
    // The gauge keeps its own 26px in the shared sheet, which the page links.
    expect(block(TRANSCRIPT_CSS, '.tx-ctx-trigger')).toContain('height: 26px');
  });

  it('centres every control in the row`s 6px padding', () => {
    const rowBlock = block(CSS, '.tx-compose-row');
    expect(rowBlock).toContain('align-items: flex-end');
    expect(rowBlock).toContain('padding: 6px 6px 6px var(--sp-3)');

    const pill = block(CSS, '.sc-pill');
    expect(pill).toContain('align-self: flex-end');
    expect(pill).toContain('margin-bottom: 3px');
    // A 20px pill (16px line + 1px padding and 1px border on each side) held 3px off the bottom has
    // its centre 13px up — the centre of the 26px controls beside it, at every row height.
    const pillHeight = 16 + 1 * 2 + 1 * 2;
    expect(pillHeight / 2 + 3).toBe(26 / 2);
  });

  it('lets the row grow to the composer`s ceiling without pinning the controls to it', () => {
    expect(block(CSS, '.tx-compose-input')).toContain('max-height: 168px');
    expect(CSS).not.toContain('.tx-compose-input { height: 26px');
  });
});

/**
 * The pane has two sources for the reading — the row `/api/sessions` returns and the transcript poll
 * — and the composer must show the poll's, because that is the one a running turn moves.
 */
describe('the pane feeds the composer from the transcript poll', () => {
  let app: ReturnType<typeof harness> | undefined;

  afterEach(() => {
    app?.destroy();
    app = undefined;
    vi.unstubAllGlobals();
  });

  async function frames(rounds = 3): Promise<void> {
    for (let index = 0; index < rounds; index += 1) {
      await vi.advanceTimersByTimeAsync(20);
      for (let micro = 0; micro < 4; micro += 1) await Promise.resolve();
    }
  }

  it('draws the poll`s reading inside the pane, not the row`s', async () => {
    vi.useFakeTimers();
    vi.spyOn(document, 'hidden', 'get').mockReturnValue(false);
    // The row says 10%; the transcript the poller reads says 91%. The poll owns the gauge.
    app = harness([harnessRow('gauge', { context_window: { used_tokens: 10_000, window_tokens: 100_000 } })], ({
      url,
    }) => (url.pathname.endsWith('/transcript')
      ? json({
        session_id: 'gauge',
        entries: [],
        version: 'v1',
        context_window: {
          used_tokens: 91_000, window_tokens: 100_000, compact_tokens: 80_000, model: 'claude-sonnet-4.5',
        },
      })
      : undefined));
    await frames();
    app.openTab('gauge');
    await frames();

    const pane = element('[data-pane-slot="1"]');
    const gauge = pane.querySelector('.tx-compose-row .tx-ctx');
    expect(gauge).not.toBeNull();
    expect(gauge?.querySelector('.tx-ctx-pct')?.textContent).toBe('91%');
    expect(gauge?.querySelector('.tx-ctx-wrap')?.getAttribute('data-tone')).toBe('danger');
    // And it still sits where the playtest asked for it: immediately left of 插话 / 发送.
    expect(pane.querySelector('button.sc-send')?.previousElementSibling).toBe(gauge);
  });
});
