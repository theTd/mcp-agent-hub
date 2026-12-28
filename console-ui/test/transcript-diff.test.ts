/**
 * The transcript's two new readings: a tool's change as a diff, and the file chips that take the
 * reader to the call that made it.
 *
 * These run against the production module (`static/js/transcript-view.js`), not a copy: the point of
 * the suite is that untrusted engine output never becomes markup, that a 2000-line diff cannot flood
 * the pane, and that opening history stops the poller from dragging the reader back to the tail.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import {
  buildDiffModel,
  createTranscriptUiState,
  createTranscriptView,
  diffSourceOf,
  diffFromEdit,
  parseCodexPatch,
  parseUnifiedDiff,
  // @ts-expect-error Production transcript view is a browser ES module.
} from '../../static/js/transcript-view.js';

const UNIFIED = [
  'diff --git a/src/a.ts b/src/a.ts',
  'index 1111111..2222222 100644',
  '--- a/src/a.ts',
  '+++ b/src/a.ts',
  '@@ -1,3 +1,4 @@',
  ' const a = 1;',
  '-const b = 2;',
  '+const b = 3;',
  '+const c = 4;',
  ' console.log(a);',
].join('\n');

const CODEX_PATCH = [
  '*** Begin Patch',
  '*** Update File: src/app.ts',
  '@@',
  ' const a = 1;',
  '-const b = 2;',
  '+const b = 3;',
  '*** End Patch',
].join('\n');

let host: HTMLDivElement;
let ui: ReturnType<typeof createTranscriptUiState>;

/** A host with a stable scroll model: jsdom has no layout, and this view is all about layout. */
function makeHost(): HTMLDivElement {
  const element = document.createElement('div');
  document.body.append(element);
  let top = 0;
  Object.defineProperty(element, 'scrollHeight', { configurable: true, get: () => 1000 });
  Object.defineProperty(element, 'clientHeight', { configurable: true, get: () => 300 });
  Object.defineProperty(element, 'scrollTop', {
    configurable: true,
    get: () => top,
    set: (value: number) => { top = Math.max(0, Math.min(700, value)); },
  });
  (element as unknown as { scrollTo: (options: { top: number }) => void }).scrollTo = ({ top: next }) => {
    top = Math.max(0, Math.min(700, next));
  };
  return element;
}

function mount() {
  const view = createTranscriptView(host, ui, {
    onLoadMore: () => undefined,
    onRetry: () => undefined,
  });
  return view;
}

function tool(id: string, tool: Record<string, unknown> = {}) {
  return {
    id,
    kind: 'tool',
    timestamp: 1_700_000_000,
    tool: {
      name: 'shell',
      title: 'run',
      status: 'success',
      input: 'ls',
      output: 'ok',
      started_at: 1_700_000_000,
      ended_at: 1_700_000_001,
      ...tool,
    },
  };
}

/** A wheel gesture as the browser reports it: `deltaY` is the vertical intent, `deltaX` sideways. */
function wheel(deltaX: number, deltaY: number): void {
  host.dispatchEvent(new WheelEvent('wheel', {
    bubbles: true, cancelable: true, deltaX, deltaY,
  }));
}

/** The reader's own scroll: a gesture first, then the scroll event the browser fires for it. */
function scrollToBottom(): void {
  wheel(0, 120);
  host.scrollTop = 700;
  host.dispatchEvent(new Event('scroll'));
}

/** A scroll nothing on screen asked for: the view wrote `scrollTop` itself. */
function programmaticScroll(top: number): void {
  host.scrollTop = top;
  host.dispatchEvent(new Event('scroll'));
}

beforeEach(() => {
  document.body.textContent = '';
  if (!(globalThis as { CSS?: { escape?: unknown } }).CSS?.escape) {
    (globalThis as unknown as { CSS: { escape(value: string): string } }).CSS = {
      escape: (value: string) => value.replace(/[^a-zA-Z0-9_-]/g, (char) => `\\${char}`),
    };
  }
  host = makeHost();
  ui = createTranscriptUiState();
});

afterEach(() => {
  document.body.textContent = '';
});

describe('diff parsing', () => {
  it('reads a complete unified diff with real line numbers', () => {
    const model = parseUnifiedDiff(UNIFIED);
    expect(model).toBeTruthy();
    expect(model!.numbers).toBe(true);
    const dels = model!.lines.filter((line: { kind: string }) => line.kind === 'del');
    const adds = model!.lines.filter((line: { kind: string }) => line.kind === 'add');
    expect(dels.map((line: { text: string }) => line.text)).toEqual(['const b = 2;']);
    // Old-side number for a removed line, new-side for the added ones.
    expect(dels[0].num).toBe(2);
    expect(adds.map((line: { num: number }) => line.num)).toEqual([2, 3]);
    expect(model!.lines[0].kind).toBe('meta');
    expect(model!.lines.some((line: { kind: string }) => line.kind === 'hunk')).toBe(true);
  });

  it('refuses a hunk without headers, and prose that merely mentions @@', () => {
    expect(parseUnifiedDiff('@@ -1 +1 @@\n-a\n+b')).toBeNull();
    expect(parseUnifiedDiff('the agent said @@ hello @@ and left')).toBeNull();
    expect(parseUnifiedDiff('')).toBeNull();
  });

  it('reads a Codex *** Begin Patch payload and marks its numbers as synthesised', () => {
    const model = parseCodexPatch(CODEX_PATCH);
    expect(model).toBeTruthy();
    expect(model!.numbers).toBe(false);
    expect(model!.lines[0]).toMatchObject({ kind: 'meta', text: '*** Update File: src/app.ts' });
    expect(model!.lines.filter((line: { kind: string }) => line.kind === 'add')
      .map((line: { text: string }) => line.text)).toEqual(['const b = 3;']);
    expect(parseCodexPatch('not a patch')).toBeNull();
  });

  it('turns an edit pair into one hunk instead of "everything changed"', () => {
    const before = 'a\nb\nc\nd\ne\nf\ng\n';
    const after = 'a\nb\nc\nD\ne\nf\ng\n';
    const model = diffFromEdit(before, after);
    expect(model).toBeTruthy();
    const dels = model!.lines.filter((line: { kind: string }) => line.kind === 'del');
    const adds = model!.lines.filter((line: { kind: string }) => line.kind === 'add');
    const ctx = model!.lines.filter((line: { kind: string }) => line.kind === 'ctx');
    expect(dels.map((line: { text: string }) => line.text)).toEqual(['d']);
    expect(adds.map((line: { text: string }) => line.text)).toEqual(['D']);
    // Three lines of context either side, no more.
    expect(ctx.length).toBe(6);
    expect(diffFromEdit('same', 'same')).toBeNull();
  });

  it('picks the declared diff, then a recognisable patch in the raw input', () => {
    const declared = buildDiffModel({ kind: 'unified', text: UNIFIED });
    expect(declared).toBeTruthy();
    expect(buildDiffModel({ kind: 'edit', before: 'x', after: 'x' })).toBeNull();
    expect(buildDiffModel(null)).toBeNull();

    const declaredSource = diffSourceOf({
      id: 't', kind: 'tool', tool: { input: 'apply_patch <<<', diff: { kind: 'unified', text: UNIFIED } },
    });
    expect(declaredSource?.replacedInput).toBe(true);

    const inputSource = diffSourceOf({ id: 't', kind: 'tool', tool: { input: CODEX_PATCH } });
    expect(inputSource?.model.lines.length).toBeGreaterThan(0);
    expect(inputSource?.replacedInput).toBe(true);

    // A plain shell command is not a diff, and must not be mistaken for one.
    expect(diffSourceOf({ id: 't', kind: 'tool', tool: { input: 'ls -la' } })).toBeNull();
  });
});

describe('diff rendering', () => {
  it('renders diff text as text, even when the change contains markup', async () => {
    const hostile = [
      'diff --git a/x.html b/x.html',
      '--- a/x.html',
      '+++ b/x.html',
      '@@ -1,2 +1,3 @@',
      ' <img src=x onerror="alert(1)">',
      '+<script>window.pwned = 1</script>',
      ' </div>',
    ].join('\n');
    ui.open.add('t1');
    const view = mount();
    view.update({ status: 'running', entries: [tool('t1', { diff: { kind: 'unified', text: hostile } })] });

    const figure = host.querySelector('.tx-diff');
    expect(figure).toBeTruthy();
    expect(figure!.getAttribute('data-numbers')).toBe('true');
    // No element ever came from the patch: not the img, not the script.
    expect(host.querySelector('.tx-diff img')).toBeNull();
    expect(host.querySelector('.tx-diff script')).toBeNull();
    const code = [...host.querySelectorAll('.tx-diff-code')].map((node) => node.textContent);
    expect(code).toContain('<img src=x onerror="alert(1)">');
    expect(code).toContain('<script>window.pwned = 1</script>');
    // The raw input stays reachable, collapsed.
    expect(host.querySelector('details.tx-diff-raw summary')?.textContent).toBe('原始输入');
  });

  it('clamps a long diff to 20 of N lines and expands to 2000 at most', () => {
    const lines = ['--- a/big.txt', '+++ b/big.txt', '@@ -1,0 +1,80 @@'];
    for (let i = 1; i <= 80; i += 1) lines.push(`+line ${i}`);
    ui.open.add('big');
    const view = mount();
    view.update({ status: 'running', entries: [tool('big', { diff: { kind: 'unified', text: lines.join('\n') } })] });

    let figure = host.querySelector<HTMLElement>('.tx-diff')!;
    expect(figure.dataset.clamped).toBe('true');
    expect(figure.querySelectorAll('.tx-diff-line')).toHaveLength(20);

    const more = figure.querySelector<HTMLButtonElement>('.tx-diff-more')!;
    expect(more.textContent).toBe('展开其余 63 行');
    expect(more.getAttribute('aria-expanded')).toBe('false');
    more.click();

    figure = host.querySelector<HTMLElement>('.tx-diff')!;
    expect(figure.dataset.clamped).toBe('false');
    expect(figure.querySelectorAll('.tx-diff-line')).toHaveLength(83);
    expect(figure.querySelector('.tx-diff-more')!.textContent).toBe('收起');

    figure.querySelector<HTMLButtonElement>('.tx-diff-more')!.click();
    figure = host.querySelector<HTMLElement>('.tx-diff')!;
    expect(figure.dataset.clamped).toBe('true');
    expect(figure.querySelectorAll('.tx-diff-line')).toHaveLength(20);
  });

  it('keeps every tool row keyed on the diff, so a late patch updates the body', () => {
    ui.open.add('t1');
    const view = mount();
    view.update({ status: 'running', entries: [tool('t1', { diff: null })] });
    expect(host.querySelector('.tx-diff')).toBeNull();
    expect(host.querySelector('.tx-io pre')?.textContent).toBe('ls');

    view.update({ status: 'success', entries: [tool('t1', { diff: { kind: 'unified', text: UNIFIED } })] });
    expect(host.querySelector('.tx-diff')).toBeTruthy();
  });

  it('re-renders a tool row when a diff changes in the middle at the same length', () => {
    ui.open.add('t1');
    const before = [
      'diff --git a/mid.ts b/mid.ts',
      '--- a/mid.ts',
      '+++ b/mid.ts',
      '@@ -1,2 +1,2 @@',
      '-const middle = "AAAA";',
      '+const middle = "BBBB";',
      ' const tail = "zzzzzzzzzzzzzzzzzzzzzzzzzzzz";',
    ].join('\n');
    // Same length, same first and last 24 characters: only the middle of the patch moved.
    const after = before.replace('BBBB', 'CCCC');
    expect(after.length).toBe(before.length);
    expect(after.slice(0, 24)).toBe(before.slice(0, 24));
    expect(after.slice(-24)).toBe(before.slice(-24));

    const view = mount();
    view.update({ status: 'success', entries: [tool('t1', { diff: { kind: 'unified', text: before } })] });
    expect(host.textContent).toContain('const middle = "BBBB";');

    view.update({ status: 'success', entries: [tool('t1', { diff: { kind: 'unified', text: after } })] });
    expect(host.textContent).toContain('const middle = "CCCC";');
    expect(host.textContent).not.toContain('const middle = "BBBB";');
  });
});

describe('tool groups', () => {
  it('shows tool count, duration and a partial-timing mark in the head', () => {
    const view = mount();
    view.update({
      status: 'running',
      entries: [
        tool('g1', { duration_ms: 1000 }),
        tool('g2', { duration_ms: 2000 }),
        // No duration and no start/end pair: the feed simply did not measure this one.
        tool('g3', { duration_ms: null, started_at: null, ended_at: null }),
      ],
    });
    const head = host.querySelector<HTMLElement>('.tx-group-head')!;
    expect(head.textContent).toContain('3 次工具调用');
    const meta = head.querySelector<HTMLElement>('.tx-row-meta')!;
    expect(meta.textContent).toContain('~');
    expect(meta.getAttribute('title')).toContain('含部分计时');
  });

  it('puts file chips beside the head, never inside it, and caps them with a +N tail', () => {
    const view = mount();
    view.update({
      status: 'running',
      entries: [
        tool('g1', { files_changed: [{ path: 'src/a.ts', additions: 2, deletions: 1 }] }),
        tool('g2', {
          files_changed: [
            'src/b.ts', 'src/c.ts', 'src/d.ts', 'src/e.ts', 'src/f.ts', 'src/g.ts', 'src/h.ts',
          ],
        }),
        tool('g3', { files_changed: ['src/a.ts'] }),
      ],
    });

    const rows = host.querySelector('.tx-group-files');
    expect(rows).toBeTruthy();
    // A button inside a button is invalid markup; the chip row must be a sibling of the head.
    expect(host.querySelector('.tx-group-head .tx-group-files')).toBeNull();
    expect(rows!.closest('button')).toBeNull();
    expect(rows!.getAttribute('role')).toBe('group');

    const chips = rows!.querySelectorAll('.tx-file-chip');
    expect(chips).toHaveLength(6);
    expect(rows!.querySelector('.tx-file-chip-more')!.textContent).toBe('+2');
    // `src/a.ts` was touched by g3 last: the chip points at the newest call that did.
    const first = [...chips].find((chip) => chip.getAttribute('title') === 'src/a.ts')!;
    expect(first.getAttribute('data-target')).toBe('g3');
    expect(first.querySelector('[data-sign="add"]')?.textContent).toBe('+2');
    expect(first.querySelector('[data-sign="del"]')?.textContent).toBe('−1');
  });

  it('expands a collapsed group, reveals an old row, scrolls to it and flashes it once', () => {
    vi.useFakeTimers();
    try {
      const entries = Array.from({ length: 20 }, (_, index) => tool(`e${index}`, index === 0
        ? { files_changed: ['src/old.ts'] }
        : {}));
      // `completed` keeps the group closed: it is not the live tail any more.
      const data = { status: 'completed', entries };
      const view = mount();
      view.update(data);
      expect(host.querySelector<HTMLElement>('.tx-group')!.dataset.open).toBe('0');

      const chip = [...host.querySelectorAll<HTMLElement>('.tx-file-chip')]
        .find((node) => node.dataset.target === 'e0')!;
      expect(chip).toBeTruthy();
      chip.click();

      const group = host.querySelector<HTMLElement>('.tx-group')!;
      expect(group.dataset.open).toBe('1');
      const row = [...host.querySelectorAll<HTMLElement>('[data-key]')]
        .find((node) => node.dataset.key === 'e0');
      expect(row).toBeTruthy();
      expect(row!.dataset.flash).toBe('');
      expect(document.activeElement).toBe(row!.querySelector('.tx-row-head'));
      expect(host.scrollTop).toBeGreaterThan(0);
      // Following stopped before the patch, and a poll must not undo that.
      expect(ui.followPaused).toBe(true);
      view.update(data);
      expect(ui.followPaused).toBe(true);
      expect(host.scrollTop).toBeGreaterThan(0);

      vi.advanceTimersByTime(1200);
      expect(row!.dataset.flash).toBeUndefined();
    } finally {
      vi.useRealTimers();
    }
  });
});

describe('follow-pause', () => {
  it('stops following when a historical group is opened, and only a bottom scroll resumes it', () => {
    const entries = [tool('a1'), tool('a2'), tool('a3'), tool('a4')];
    const data = { status: 'completed', entries };
    scrollToBottom();
    const view = mount();
    view.update(data);
    expect(ui.follow).toBe(true);

    host.querySelector<HTMLElement>('.tx-group-head')!.click();
    expect(ui.followPaused).toBe(true);
    expect(ui.follow).toBe(false);

    // A poll, even one with new entries, cannot drag the reader back down.
    const polled = { status: 'completed', entries: [...entries, tool('a5')] };
    view.update(polled);
    expect(ui.followPaused).toBe(true);
    expect(ui.follow).toBe(false);
    expect(ui.unseen).toBe(1);
    const jump = host.querySelector<HTMLElement>('.tx-jump')!;
    expect(jump.hidden).toBe(false);
    expect(jump.textContent).toContain('回到最新（1 条新）');

    // The reader's own scroll into the bottom band is the resume gesture, not a click elsewhere.
    scrollToBottom();
    expect(ui.followPaused).toBe(false);
    expect(ui.follow).toBe(true);
    expect(ui.unseen).toBe(0);
  });

  it('resumes from the jump pill', () => {
    const entries = [tool('b1'), tool('b2'), tool('b3'), tool('b4')];
    const view = mount();
    view.update({ status: 'completed', entries });
    host.querySelector<HTMLElement>('.tx-group-head')!.click();
    expect(ui.followPaused).toBe(true);
    host.querySelector<HTMLElement>('[data-tx="jump"]')!.click();
    expect(ui.followPaused).toBe(false);
    expect(ui.follow).toBe(true);
    expect(host.querySelector<HTMLElement>('.tx-jump')!.hidden).toBe(true);
  });

  it('keeps a chip jump that lands in the bottom band from un-pausing on its own scroll', () => {
    const rect = (top: number, height: number) => ({
      top, height, bottom: top + height, left: 0, right: 0, width: 0, x: 0, y: top,
      toJSON: () => ({}),
    }) as DOMRect;
    // jsdom has no layout: give the host a viewport and put the jumped-to row low in it, so centring
    // the row lands the jump inside the bottom 72px band.
    const spy = vi.spyOn(Element.prototype, 'getBoundingClientRect').mockImplementation(function (this: Element) {
      return (this as HTMLElement).dataset?.key ? rect(550, 40) : rect(0, 300);
    });
    try {
      const entries = Array.from({ length: 20 }, (_, index) => tool(`j${index}`, index === 0
        ? { files_changed: ['src/deep.ts'] }
        : {}));
      const view = mount();
      view.update({ status: 'completed', entries });
      host.querySelector<HTMLElement>('.tx-group-head')!.click();
      expect(ui.followPaused).toBe(true);

      host.scrollTop = 600;
      const chip = [...host.querySelectorAll<HTMLElement>('.tx-file-chip')]
        .find((node) => node.dataset.target === 'j0')!;
      expect(chip).toBeTruthy();
      chip.click();
      expect(host.scrollTop).toBe(700);

      // The browser fires the scroll for that write; it belongs to the jump, not to the reader.
      host.dispatchEvent(new Event('scroll'));
      expect(ui.followPaused).toBe(true);
      expect(ui.follow).toBe(false);

      // A real gesture into the band is still the resume, exactly as before.
      scrollToBottom();
      expect(ui.followPaused).toBe(false);
      expect(ui.follow).toBe(true);
    } finally {
      spy.mockRestore();
    }
  });

  /** A view paused the way the reader pauses it: by opening a historical group. */
  function pauseOnHistory(): void {
    const entries = Array.from({ length: 20 }, (_, index) => tool(`p${index}`));
    const view = mount();
    view.update({ status: 'completed', entries });
    host.querySelector<HTMLElement>('.tx-group-head')!.click();
    expect(ui.followPaused).toBe(true);
    expect(host.querySelector<HTMLElement>('.tx-jump')!.hidden).toBe(false);
  }

  it('does not arm follow for a horizontal wheel, so a later write at the bottom cannot resume', () => {
    pauseOnHistory();
    // A wide diff scrolled sideways: horizontal intent, no vertical intent at all.
    wheel(120, 0);
    programmaticScroll(700);
    expect(ui.followPaused).toBe(true);
    expect(ui.follow).toBe(false);
    expect(host.querySelector<HTMLElement>('.tx-jump')!.hidden).toBe(false);
  });

  it('lets a gesture`s arm expire, so a write after the window cannot resume follow', () => {
    vi.useFakeTimers();
    try {
      pauseOnHistory();
      // A vertical wheel that never reaches the bottom still arms — but only for its own moment.
      wheel(0, 120);
      vi.advanceTimersByTime(200);
      programmaticScroll(700);
      expect(ui.followPaused).toBe(true);
      expect(ui.follow).toBe(false);
      expect(host.querySelector<HTMLElement>('.tx-jump')!.hidden).toBe(false);
    } finally {
      vi.useRealTimers();
    }
  });

  it('disarms a wheel arm before repinning, so its trailing scroll cannot undo a pause', () => {
    const entries = [tool('r1'), tool('r2'), tool('r3'), tool('r4')];
    const data = { status: 'completed', entries };
    scrollToBottom();
    const view = mount();
    view.update(data);
    expect(ui.follow).toBe(true);

    // A vertical wheel arms follow for its own short moment...
    wheel(0, 120);
    // ...and a layout pass while following repins the pane to the tail (`scrollToBottom`).
    view.reveal();
    expect(host.scrollTop).toBe(700);

    // The reader pauses before the browser's queued `scroll` for that write settles. The pause is
    // applied directly: `pauseFollow()` disarms on its own, and this test is about the write's own
    // disarm — the invariant holds for whichever path pauses.
    ui.followPaused = true;
    ui.follow = false;
    host.dispatchEvent(new Event('scroll'));

    // The repin already spent the gesture, so the trailing event explains nothing and cannot resume.
    expect(ui.followPaused).toBe(true);
    expect(ui.follow).toBe(false);

    // A fresh gesture into the band is still the resume.
    scrollToBottom();
    expect(ui.followPaused).toBe(false);
    expect(ui.follow).toBe(true);
  });

  it('still resumes follow for a genuine vertical wheel that lands in the bottom band', () => {
    pauseOnHistory();
    wheel(0, 120);
    programmaticScroll(700);
    expect(ui.followPaused).toBe(false);
    expect(ui.follow).toBe(true);
    expect(host.querySelector<HTMLElement>('.tx-jump')!.hidden).toBe(true);
  });
});

describe('resolved interactions', () => {
  const interaction = (id: string, resolution: Record<string, unknown> | undefined, pending = false) => ({
    id,
    kind: 'interaction',
    timestamp: 1_700_000_000,
    pending,
    interaction: { kind: 'approval_request', summary: 'echo HUB_OK', title: '审批 echo HUB_OK' },
    resolution,
  });

  it('shows a denied approval with the deny glyph and danger state, not the green check', () => {
    const view = mount();
    view.update({
      status: 'completed',
      entries: [interaction('i1', { by: 'auto', text: '已拒绝：Do not run this command', timestamp: 1_700_000_010 })],
    });
    const row = host.querySelector('.tx-ask')!;
    expect(row.getAttribute('data-state')).toBe('denied');
    expect(row.querySelector('.tx-row-icon use')?.getAttribute('href')).toBe('#i-x');
    expect(row.querySelector('.tx-ask-state')?.textContent).toBe('已拒绝：Do not run this command');
    // The bare refusal (no reason recorded) is a denial too.
    view.update({ status: 'completed', entries: [interaction('i2', { by: 'auto', text: '已拒绝', timestamp: 1_700_000_011 })] });
    expect(host.querySelector('.tx-ask')!.getAttribute('data-state')).toBe('denied');
    expect(host.querySelector('.tx-row-icon use')?.getAttribute('href')).toBe('#i-x');
  });

  it('keeps the check for an automatic pass and the one-line answer for a parent reply', () => {
    const view = mount();
    view.update({
      status: 'completed',
      entries: [
        interaction('a1', { by: 'auto', text: '已按自动批准规则放行', timestamp: 1_700_000_010 }),
        interaction('a2', { by: 'parent', text: '第一次回答\n补充说明', timestamp: 1_700_000_011 }),
      ],
    });
    const rows = [...host.querySelectorAll('.tx-ask')];
    expect(rows.map((row) => row.getAttribute('data-state'))).toEqual(['auto', 'answered']);
    expect(rows[0].querySelector('.tx-row-icon use')?.getAttribute('href')).toBe('#i-check');
    expect(rows[0].querySelector('.tx-ask-state')?.textContent).toBe('已按自动批准规则放行');
    expect(rows[1].querySelector('.tx-row-icon use')?.getAttribute('href')).toBe('#i-check');
    expect(rows[1].querySelector('.tx-ask-state')?.textContent).toBe('第一次回答');
  });
});
