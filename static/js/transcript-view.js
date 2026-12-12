// Structured transcript of one session: the console's default reading view.
//
// The Hub sends an engine-neutral entry list (transcript_feed.py). This view renders it as a
// conversation: the task, the agent's messages, runs of tool calls and reasoning folded into
// activity groups, questions and approvals with their answers, and the final reply.
//
// Live panes poll for updates, so rendering is keyed: an entry's node is created once and only
// replaced when its content changes. Expanded rows, a reply being typed, a text selection and the
// reading position therefore survive every poll. UI state lives in a plain object owned by the
// caller (one per session), so it also survives a pane being re-mounted.
//
// Composing is NOT here: the message box, its four send modes and the delivery strip belong to the
// Preact `SteerComposer` (console-ui/src/SteerComposer.tsx). This view renders records, answers
// questions, and draws diffs — tool changes are built as DOM nodes (textContent only), because a
// diff is engine output and routinely contains markup.
import { escapeHtml, icon, formatClock, formatWhen, copyText } from './ui-kit.js';
import { renderMarkdown } from './markdown-lite.js';

const GROUP_MIN = 3; // consecutive tool/reasoning entries fold into one activity group from here
const GROUP_TAIL = 8; // an open group first shows only its newest rows
const CLAMP_CHARS = 1600; // longer agent messages start clamped
const CLAMP_LINES = 26;
// The task and the messages sent to the agent are often read whole: they clamp later and show
// more while clamped (transcript-view.css).
const PROMPT_CLAMP_CHARS = 2800;
const PROMPT_CLAMP_LINES = 40;
const PROMPT_KINDS = new Set(['task', 'parent']);
const FOLLOW_SLACK = 72; // px from the bottom that still counts as reading the newest entry
const LIVE_STATUSES = new Set(['starting', 'running']);
const FILE_CHIP_LIMIT = 6; // chips beyond this collapse into a "+N" tail
const FLASH_MS = 1200; // a jumped-to row keeps its highlight this long, then fades back
// Diffs: a long one opens as its first 20 lines; expanding shows up to 2000 and says so past that.
const DIFF_CLAMP_TOTAL = 30;
const DIFF_CLAMP_LINES = 20;
const DIFF_MAX_LINES = 2000;
const LCS_CELL_LIMIT = 250_000; // above this an edit renders as one replaced block, not a line diff
// Context window gauge (renderContextWindowHtml): a 16px ring in a 26px chip beside 发送. The full
// circle is the model's window, filled clockwise from 12 o'clock; a hairline tick crossing the
// band marks the auto-compaction threshold.
const CTX_RING_C = 8; // centre of the 16×16 viewBox
const CTX_RING_R = 6; // the 2px band spans r 5…7
const CTX_RING_LEN = 2 * Math.PI * CTX_RING_R;
const CTX_RING_MIN_ARC = 0.75; // any usage at all stays visible as a sliver
const CTX_TRACK_SEGMENTS = 16; // an estimated window (AGY) draws its track in segments

export function formatTokenCount(n) {
  const num = Number(n);
  if (!Number.isFinite(num) || num < 0) return '0';
  if (num < 1000) return String(Math.round(num));
  if (num < 1_000_000) {
    const k = num / 1000;
    const text = num >= 100_000 ? Math.round(k).toString() : k.toFixed(1).replace(/\.0$/, '');
    return `${text}k`;
  }
  const m = num / 1_000_000;
  return `${m.toFixed(2).replace(/\.?0+$/, '')}M`;
}

const fmtPct = (pct) => `${pct.toFixed(1)}%`;
const exactTokens = (n) => Math.round(n).toLocaleString('en-US');

// The chip's share: a whole percent that never rounds a sliver to "empty" or 99.6% to "full".
function chipPct(pct) {
  if (pct <= 0) return '0%';
  if (pct < 1) return '<1%';
  if (pct >= 100) return '100%';
  return `${Math.min(99, Math.max(1, Math.round(pct)))}%`;
}

function ringPoint(ratio, radius) {
  const theta = ratio * 2 * Math.PI - Math.PI / 2;
  return [CTX_RING_C + radius * Math.cos(theta), CTX_RING_C + radius * Math.sin(theta)];
}

function contextRingSvg(ratio, markRatio, estimated) {
  const c = CTX_RING_C;
  const circle = (cls, extra = '') => `<circle class="${cls}" cx="${c}" cy="${c}" r="${CTX_RING_R}" transform="rotate(-90 ${c} ${c})"${extra}/>`;
  let trackExtra = '';
  if (estimated) {
    const seg = CTX_RING_LEN / CTX_TRACK_SEGMENTS;
    const dash = seg * 0.6;
    const gap = seg - dash;
    // A gap, not a dash, sits at 12 o'clock so the segments read symmetric.
    trackExtra = ` stroke-dasharray="${dash.toFixed(3)} ${gap.toFixed(3)}" stroke-dashoffset="${(dash + gap / 2).toFixed(3)}"`;
  }
  const arcLen = ratio > 0 ? Math.max(CTX_RING_MIN_ARC, ratio * CTX_RING_LEN) : 0;
  const arc = arcLen > 0
    ? circle('tx-ctx-arc', ` stroke-dasharray="${arcLen.toFixed(2)} ${CTX_RING_LEN.toFixed(2)}"`)
    : '';
  let mark = '';
  if (markRatio != null) {
    // A knock-out in the chip's own colour, then a hairline: the tick reads on the track and on
    // the arc alike and overhangs the 2px band by half a pixel at most.
    const line = (cls, inner, outer) => {
      const [x1, y1] = ringPoint(markRatio, inner);
      const [x2, y2] = ringPoint(markRatio, outer);
      return `<line class="${cls}" x1="${x1.toFixed(2)}" y1="${y1.toFixed(2)}" x2="${x2.toFixed(2)}" y2="${y2.toFixed(2)}"/>`;
    };
    mark = `<g class="tx-ctx-mark">${line('tx-ctx-mark-halo', CTX_RING_R - 1.9, CTX_RING_R + 1.9)}${line('tx-ctx-mark-line', CTX_RING_R - 1.5, CTX_RING_R + 1.5)}</g>`;
  }
  return `<svg class="tx-ctx-ring" viewBox="0 0 16 16" width="16" height="16" aria-hidden="true" focusable="false">${circle('tx-ctx-track', trackExtra)}${arc}${mark}</svg>`;
}

/**
 * The context window gauge for the reply / message box: a 26px chip (ring + used share) whose
 * hover or focus opens a details card. `ctx` is the feed's `context_window`; no window (PowerShell,
 * desktop GUI, or nothing measured yet) renders nothing.
 */
export function renderContextWindowHtml(ctx) {
  if (!ctx || typeof ctx !== 'object') return '';
  const win = Number(ctx.window_tokens);
  if (!Number.isFinite(win) || win <= 0) return '';

  const used = Math.max(0, Number(ctx.used_tokens) || 0);
  const pct = (used / win) * 100;
  const ratio = Math.min(1, pct / 100);
  const compactRaw = Number(ctx.compact_tokens);
  const compact = Number.isFinite(compactRaw) && compactRaw > 0 ? compactRaw : 0;
  const estimated = Boolean(ctx.window_estimated);
  const awaiting = Boolean(ctx.awaiting_post_compact);
  // The threshold gets a tick only strictly inside the window: at 100% (AGY's estimated window is
  // its measured compaction point) it would only sit on 12 o'clock and say nothing.
  const markRatio = compact && compact < win ? compact / win : null;
  const nearCompact = compact > 0 && used >= compact * 0.85;
  const reachedCompact = compact > 0 && used >= compact && !estimated;

  let tone = 'normal';
  if (awaiting) tone = 'compact';
  else if (reachedCompact || ratio >= 0.9) tone = 'danger';
  else if (nearCompact || ratio >= 0.75) tone = 'warn';

  let state = '余量充足';
  if (tone === 'compact') state = '压缩后待校准';
  else if (tone === 'danger') state = reachedCompact ? '已达压缩线' : nearCompact ? '即将自动压缩' : '接近窗口上限';
  else if (tone === 'warn') state = nearCompact ? '接近压缩线' : '用量偏高';

  const approx = estimated ? '~' : '';
  const rows = [];
  const row = (label, value, aside = '', attrs = '') => {
    rows.push(`<dt>${label}</dt><dd${attrs}>${escapeHtml(value)}${aside ? `<small>${escapeHtml(aside)}</small>` : ''}</dd>`);
  };
  row(awaiting ? '已用（压缩前）' : '已用', formatTokenCount(used), used >= 1000 ? exactTokens(used) : '');
  row(estimated ? '估算上限' : '物理窗口', approx + formatTokenCount(win), win >= 1000 ? approx + exactTokens(win) : '');
  if (markRatio != null) row('自动压缩线', formatTokenCount(compact), `${(markRatio * 100).toFixed(1).replace(/\.0$/, '')}%`);
  // Headroom derived from a reading taken before the compaction would be wrong: wait for the next.
  if (!awaiting) {
    if (markRatio != null) {
      const headroom = compact - used;
      row('距压缩线', headroom >= 0 ? formatTokenCount(headroom) : `已超 ${formatTokenCount(-headroom)}`, '',
        headroom < 0 ? ' data-tone="over"' : '');
    }
    row(estimated ? '估算剩余' : '剩余可用', approx + formatTokenCount(Math.max(0, win - used)));
  }
  const model = String(ctx.model || '').trim();
  if (model) row('模型', model, '', ` title="${escapeHtml(model)}"`);

  const notes = [];
  if (awaiting) notes.push(['compact', '刚完成自动压缩：圆环暂为压缩前用量，下一轮回复后校准']);
  else if (ctx.compacted) notes.push(['history', '本会话已发生过自动压缩']);
  if (ctx.estimated_note) notes.push(['estimated', String(ctx.estimated_note)]);

  const aria = [`上下文窗口${estimated ? '（估算）' : ''}已用 ${fmtPct(pct)}`, `${formatTokenCount(used)} / ${approx}${formatTokenCount(win)}`];
  if (markRatio != null) aria.push(`自动压缩线 ${formatTokenCount(compact)}`);
  aria.push(state);
  const meterFill = used > 0 ? Math.max(1, ratio * 100) : 0;

  return `<div class="tx-ctx-wrap" data-tone="${tone}"${estimated ? ' data-estimated="true"' : ''}>`
    + `<button type="button" class="tx-ctx-trigger" aria-label="${escapeHtml(aria.join('，'))}">`
    + `${contextRingSvg(ratio, markRatio, estimated)}<span class="tx-ctx-pct">${escapeHtml(chipPct(pct))}</span></button>`
    + '<div class="tx-ctx-pop" role="tooltip">'
    + '<header class="tx-ctx-pop-head"><div class="tx-ctx-pop-heading">'
    + `<p class="tx-ctx-pop-title">上下文窗口${estimated ? '<span class="tx-ctx-pop-badge">估算</span>' : ''}</p>`
    + `<p class="tx-ctx-pop-state">${state}</p></div>`
    + `<strong class="tx-ctx-pop-pct">${approx}${fmtPct(pct)}</strong></header>`
    + `<div class="tx-ctx-meter"><span class="tx-ctx-meter-fill" style="width:${meterFill.toFixed(2)}%"></span>`
    + `${markRatio != null ? `<span class="tx-ctx-meter-mark" style="left:${(markRatio * 100).toFixed(2)}%"></span>` : ''}</div>`
    + `<dl class="tx-ctx-pop-rows">${rows.join('')}</dl>`
    + (notes.length
      ? `<div class="tx-ctx-pop-notes">${notes.map(([kind, text]) => `<p class="tx-ctx-pop-note" data-kind="${kind}">${escapeHtml(text)}</p>`).join('')}</div>`
      : '')
    + '</div></div>';
}

// Bring `node` in line with `next` (same tag) while keeping every element whose place in the tree
// did not change, so focus, :hover and running transitions survive a new reading.
function morphElement(node, next) {
  for (const { name } of [...node.attributes]) if (!next.hasAttribute(name)) node.removeAttribute(name);
  for (const { name, value } of [...next.attributes]) if (node.getAttribute(name) !== value) node.setAttribute(name, value);
  const have = [...node.childNodes];
  const want = [...next.childNodes];
  if (have.length !== want.length || have.some((child, index) => child.nodeName !== want[index].nodeName)) {
    node.replaceChildren(...want);
    return;
  }
  have.forEach((child, index) => {
    if (child.nodeType === Node.ELEMENT_NODE) morphElement(child, want[index]);
    else if (child.nodeValue !== want[index].nodeValue) child.nodeValue = want[index].nodeValue;
  });
}

const ROLE_LABELS = {
  task: '任务',
  parent: '主 Agent',
  assistant: 'Agent',
  final: '最终回复',
};
// Who sent a message to the agent (transcript_feed.py): a parent agent, this console, or the
// user typing straight into the TUI.
const ORIGIN_LABELS = { parent: '主 Agent', console: '你', user: '你 · TUI' };
const TOOL_STATUS_LABELS = { running: '运行中', ok: '完成', error: '失败', unknown: '无结果记录' };

/** Fresh per-session UI state; keep it with the session, not with the DOM. */
export function createTranscriptUiState() {
  return {
    open: new Set(), // tool / thinking / interaction rows the user expanded
    expanded: new Set(), // clamped messages the user expanded
    groups: new Map(), // group key -> open (only after the user toggled it)
    groupAll: new Set(), // groups showing all rows instead of the newest GROUP_TAIL
    diffExpanded: new Set(), // tool entries whose long diff the user unfolded
    follow: true,
    // Sticky: once the reader opens history, polling must never drag the view back down. Only a
    // real scroll to the bottom band or the .tx-jump button clears it (see onScroll / jump).
    followPaused: false,
    scrollTop: null,
    unseen: 0,
    draft: { requestId: '', text: '' },
  };
}

function fmtTime(ts) {
  return ts ? `<time title="${escapeHtml(formatWhen(ts))}">${escapeHtml(formatClock(ts))}</time>` : '';
}

function fmtDuration(seconds) {
  if (!(seconds >= 0)) return '';
  if (seconds < 1) return `${Math.max(1, Math.round(seconds * 1000))}ms`;
  if (seconds < 10) return `${seconds.toFixed(1)}s`;
  if (seconds < 60) return `${Math.round(seconds)}s`;
  const m = Math.floor(seconds / 60);
  const s = Math.round(seconds % 60);
  return m < 60 ? `${m}m${String(s).padStart(2, '0')}s` : `${Math.floor(m / 60)}h${String(m % 60).padStart(2, '0')}m`;
}

function firstLine(text, max = 200) {
  for (const line of String(text ?? '').split(/\r?\n/)) {
    const t = line.trim();
    if (t) return t.length > max ? `${t.slice(0, max - 1)}…` : t;
  }
  return '';
}

function shortSig(text) {
  const t = String(text ?? '');
  return `${t.length}:${t.slice(0, 24)}:${t.slice(-24)}`;
}

/**
 * A deterministic hash of the whole string (FNV-1a, 32 bit). Head/tail sampling cannot see an edit
 * in the middle: two patches with the same length and the same first and last characters would keep
 * the row's stale body on screen, which is exactly the bug a tool row may not have.
 */
function fullSig(text) {
  const value = String(text ?? '');
  let hash = 0x811c9dc5;
  for (let index = 0; index < value.length; index += 1) {
    hash ^= value.charCodeAt(index);
    hash = Math.imul(hash, 0x01000193);
  }
  return `${value.length}:${(hash >>> 0).toString(16)}`;
}

/** The declared diff, in whichever shape the feed sent it, hashed over its entire bounded content. */
function diffSig(t, entry) {
  const diff = t.diff ?? entry.diff ?? null;
  if (diff && typeof diff === 'object') {
    if (diff.kind === 'unified') return fullSig(`u:${String(diff.text ?? '')}`);
    if (diff.kind === 'edit') {
      return fullSig(`e:${String(diff.before ?? '')}\u0000${String(diff.after ?? '')}`);
    }
  }
  // No declared diff: the raw input is what the figure falls back to when it carries a patch.
  return fullSig(`r:${String(t.input ?? '')}`);
}

function copyButton(id, field, title = '复制') {
  return `<button type="button" class="tx-icon-btn" data-tx="copy" data-id="${escapeHtml(id)}" data-field="${field}" title="${title}" aria-label="${title}">${icon('copy')}</button>`;
}

function isClampable(text, kind) {
  const t = String(text ?? '');
  const prompt = PROMPT_KINDS.has(kind);
  return t.length > (prompt ? PROMPT_CLAMP_CHARS : CLAMP_CHARS)
    || t.split('\n').length > (prompt ? PROMPT_CLAMP_LINES : CLAMP_LINES);
}

// ------------------------------------------------------------------ diff engine
// Every function here returns plain data. Nothing in this section builds HTML: the renderer is the
// only place that touches the DOM, and it only ever uses textContent (a diff is engine output, i.e.
// untrusted text that frequently contains `<`, `</script>` and quotes).

/** Lines of a payload, normalised to \n and without the single trailing newline every file has. */
function splitDiffLines(text) {
  const lines = String(text ?? '').replace(/\r\n?/g, '\n').split('\n');
  if (lines.length && lines[lines.length - 1] === '') lines.pop();
  return lines;
}

const DIFF_META_PREFIXES = [
  'diff --git', 'index ', 'new file mode', 'deleted file mode', 'old mode', 'new mode',
  'similarity index', 'rename from', 'rename to', 'Binary files',
];

/** A `@@ -a,b +c,d @@` hunk header; the counts are optional in the format. */
const HUNK_RE = /^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(.*)$/;

function diffLine(kind, text, num) {
  const sign = kind === 'add' ? '+' : kind === 'del' ? '−' : kind === 'ctx' ? ' ' : '';
  return { kind, text, num: Number.isFinite(num) ? num : null, sign };
}

/**
 * A complete unified diff: real file headers plus at least one hunk. Anything less (a pasted
 * `@@ -1 +1 @@` with no headers, a truncated body) is not recognised and the caller keeps the plain
 * tool I/O instead of inventing a diff out of prose.
 */
export function parseUnifiedDiff(text) {
  const lines = splitDiffLines(text);
  const out = [];
  let sawHeader = false;
  let sawHunk = false;
  let inHunk = false;
  let oldNo = 0;
  let newNo = 0;
  for (const raw of lines) {
    const hunk = HUNK_RE.exec(raw);
    if (hunk) {
      sawHunk = true;
      inHunk = true;
      oldNo = Number(hunk[1]);
      newNo = Number(hunk[3]);
      out.push(diffLine('hunk', raw, null));
      continue;
    }
    if (raw.startsWith('--- ') || raw.startsWith('+++ ') || DIFF_META_PREFIXES.some((p) => raw.startsWith(p))) {
      sawHeader = true;
      inHunk = false;
      out.push(diffLine('meta', raw, null));
      continue;
    }
    if (raw.startsWith('\\')) {
      out.push(diffLine('meta', raw, null));
      continue;
    }
    if (raw.startsWith('+')) {
      out.push(diffLine('add', raw.slice(1), newNo));
      newNo += 1;
      continue;
    }
    if (raw.startsWith('-')) {
      out.push(diffLine('del', raw.slice(1), oldNo));
      oldNo += 1;
      continue;
    }
    if (raw.startsWith(' ')) {
      out.push(diffLine('ctx', raw.slice(1), newNo));
      oldNo += 1;
      newNo += 1;
      continue;
    }
    if (raw === '') {
      // An empty line inside a hunk is a context line whose leading space was stripped in transit.
      if (inHunk) {
        out.push(diffLine('ctx', '', newNo));
        oldNo += 1;
        newNo += 1;
      }
      continue;
    }
    if (!inHunk) continue;
    out.push(diffLine('ctx', raw, newNo));
    oldNo += 1;
    newNo += 1;
  }
  if (!sawHeader || !sawHunk) return null;
  if (!out.some((line) => line.kind === 'add' || line.kind === 'del')) return null;
  return { lines: out, numbers: true };
}

const CODEX_FILE_RE = /^\*\*\* (?:Update|Add|Delete) File: (.+)$/;

/** A Codex `*** Begin Patch` payload; line numbers are synthesised, so the gutter stays hidden. */
export function parseCodexPatch(text) {
  const lines = splitDiffLines(text);
  if (!lines.some((line) => line.trim() === '*** Begin Patch')) return null;
  const out = [];
  let inPatch = false;
  let sawChange = false;
  let oldNo = 1;
  let newNo = 1;
  for (const raw of lines) {
    const trimmed = raw.trim();
    if (trimmed === '*** Begin Patch') {
      inPatch = true;
      continue;
    }
    if (trimmed === '*** End Patch') break;
    if (!inPatch) continue;
    const file = CODEX_FILE_RE.exec(trimmed);
    if (file || trimmed.startsWith('*** Move to:')) {
      out.push(diffLine('meta', trimmed, null));
      oldNo = 1;
      newNo = 1;
      continue;
    }
    if (trimmed.startsWith('@@')) {
      out.push(diffLine('hunk', raw, null));
      continue;
    }
    if (raw.startsWith('+')) {
      out.push(diffLine('add', raw.slice(1), newNo));
      newNo += 1;
      sawChange = true;
      continue;
    }
    if (raw.startsWith('-')) {
      out.push(diffLine('del', raw.slice(1), oldNo));
      oldNo += 1;
      sawChange = true;
      continue;
    }
    if (raw.startsWith(' ') || raw === '') {
      out.push(diffLine('ctx', raw.slice(1), newNo));
      oldNo += 1;
      newNo += 1;
    }
  }
  if (!sawChange) return null;
  return { lines: out, numbers: false };
}

/**
 * `{ kind: 'edit', before, after }`: the changed middle of the two texts, with the common head and
 * tail as context. An LCS on the middle gives a readable hunk instead of "everything changed"; past
 * a size limit the whole middle is reported as one replacement, which is still honest.
 */
export function diffFromEdit(before, after) {
  const a = splitDiffLines(before);
  const b = splitDiffLines(after);
  let head = 0;
  while (head < a.length && head < b.length && a[head] === b[head]) head += 1;
  let tail = 0;
  while (tail < a.length - head && tail < b.length - head
    && a[a.length - 1 - tail] === b[b.length - 1 - tail]) tail += 1;
  const midA = a.slice(head, a.length - tail);
  const midB = b.slice(head, b.length - tail);
  const out = [];
  const context = Math.min(3, head);
  for (let i = head - context; i < head; i += 1) out.push(diffLine('ctx', a[i], i + 1));
  const emit = (kind, text, num) => out.push(diffLine(kind, text, num));
  if (midA.length * midB.length > LCS_CELL_LIMIT) {
    midA.forEach((line, index) => emit('del', line, head + index + 1));
    midB.forEach((line, index) => emit('add', line, head + index + 1));
  } else {
    const ops = lcsOps(midA, midB);
    let oldNo = head + 1;
    let newNo = head + 1;
    for (const [op, text] of ops) {
      if (op === 'ctx') {
        emit('ctx', text, newNo);
        oldNo += 1;
        newNo += 1;
      } else if (op === 'del') {
        emit('del', text, oldNo);
        oldNo += 1;
      } else {
        emit('add', text, newNo);
        newNo += 1;
      }
    }
  }
  const fromTail = Math.max(0, a.length - tail);
  for (let i = 0; i < Math.min(3, tail); i += 1) {
    out.push(diffLine('ctx', a[fromTail + i], fromTail + i + 1));
  }
  // Two identical texts are not a change: the caller falls back to the plain tool I/O.
  if (!out.some((line) => line.kind === 'add' || line.kind === 'del')) return null;
  return { lines: out, numbers: false };
}

/** Longest-common-subsequence walk over two line arrays, as [op, text] in output order. */
function lcsOps(a, b) {
  const rows = a.length;
  const cols = b.length;
  const table = Array.from({ length: rows + 1 }, () => new Uint32Array(cols + 1));
  for (let i = rows - 1; i >= 0; i -= 1) {
    for (let j = cols - 1; j >= 0; j -= 1) {
      table[i][j] = a[i] === b[j]
        ? table[i + 1][j + 1] + 1
        : Math.max(table[i + 1][j], table[i][j + 1]);
    }
  }
  const ops = [];
  let i = 0;
  let j = 0;
  while (i < rows && j < cols) {
    if (a[i] === b[j]) {
      ops.push(['ctx', a[i]]);
      i += 1;
      j += 1;
    } else if (table[i + 1][j] >= table[i][j + 1]) {
      ops.push(['del', a[i]]);
      i += 1;
    } else {
      ops.push(['add', b[j]]);
      j += 1;
    }
  }
  while (i < rows) { ops.push(['del', a[i]]); i += 1; }
  while (j < cols) { ops.push(['add', b[j]]); j += 1; }
  return ops;
}

/**
 * A tool's change, if it has one: the declared `tool.diff` first, then a recognisable complete
 * unified diff or Codex patch in the raw input (Codex sends apply_patch as the input text).
 */
export function buildDiffModel(payload) {
  if (!payload || typeof payload !== 'object') return null;
  if (payload.kind === 'edit') {
    if (typeof payload.before !== 'string' || typeof payload.after !== 'string') return null;
    return diffFromEdit(payload.before, payload.after);
  }
  if (payload.kind !== 'unified' || typeof payload.text !== 'string') return null;
  return parseUnifiedDiff(payload.text) || parseCodexPatch(payload.text);
}

/** `{ model, replacedInput }` for an entry, or `null` when there is nothing to draw. */
export function diffSourceOf(entry) {
  const tool = entry?.tool || {};
  const declared = tool.diff ?? entry?.diff ?? null;
  const declaredModel = declared ? buildDiffModel(declared) : null;
  if (declaredModel && declaredModel.lines.length) {
    return { model: declaredModel, replacedInput: Boolean(tool.input) };
  }
  const input = typeof tool.input === 'string' ? tool.input : '';
  if (!input) return null;
  const model = parseCodexPatch(input) || parseUnifiedDiff(input);
  if (!model || !model.lines.length) return null;
  return { model, replacedInput: true };
}

/** One changed file of a tool call: a bare path or the feed's `{path,status,additions,…}` row. */
function filesOf(entry) {
  const raw = entry?.tool?.files_changed ?? entry?.files_changed ?? [];
  const out = [];
  for (const item of Array.isArray(raw) ? raw : []) {
    if (typeof item === 'string') {
      if (item.trim()) out.push({ path: item.trim(), status: 'ok', add: null, del: null });
      continue;
    }
    if (!item || typeof item !== 'object') continue;
    const path = String(item.path ?? item.file ?? item.name ?? '').trim();
    if (!path) continue;
    const add = Number(item.additions ?? item.added ?? item.add);
    const del = Number(item.deletions ?? item.removed ?? item.del);
    out.push({
      path,
      status: item.status === 'error' ? 'error' : 'ok',
      add: Number.isFinite(add) ? add : null,
      del: Number.isFinite(del) ? del : null,
    });
  }
  return out;
}


// ------------------------------------------------------------------ blocks
function buildBlocks(entries) {
  const blocks = [];
  let run = [];
  const flush = () => {
    if (run.length >= GROUP_MIN) blocks.push({ type: 'group', key: `g:${run[0].id}`, entries: run });
    else for (const entry of run) blocks.push({ type: 'entry', key: entry.id, entry });
    run = [];
  };
  for (const entry of entries) {
    if (entry.kind === 'tool' || entry.kind === 'thinking') run.push(entry);
    else {
      flush();
      blocks.push({ type: 'entry', key: entry.id, entry });
    }
  }
  flush();
  return blocks;
}

function entrySig(entry, ui) {
  switch (entry.kind) {
    case 'tool': {
      const t = entry.tool || {};
      // `diff`, `files_changed`, `duration_ms` and `exit_code` arrive after the first frame of a tool
      // call; without them in the signature the row would keep its stale body until the next turn.
      // The diff, its raw-input fallback and the file list are hashed end to end: sampling their
      // ends would hide an edit in the middle of a patch of unchanged length.
      const files = filesOf(entry)
        .map((file) => `${file.status}:${file.add ?? ''}:${file.del ?? ''}:${file.path}`)
        .join('\n');
      return `${t.status}|${t.ended_at || ''}|${shortSig(t.output)}|${shortSig(t.title)}`
        + `|${fullSig(t.input)}|${diffSig(t, entry)}|${fullSig(files)}`
        + `|${t.duration_ms ?? ''}|${t.exit_code ?? ''}`
        + `|${ui.open.has(entry.id)}|${ui.diffExpanded.has(entry.id)}`;
    }
    case 'interaction':
      return `${entry.pending}|${entry.resolution?.text || ''}|${ui.open.has(entry.id)}|${shortSig(entry.interaction?.prompt)}`;
    default:
      return `${entry.kind}|${shortSig(entry.text)}|${entry.previous_turn ? 1 : 0}|${ui.expanded.has(entry.id)}|${ui.open.has(entry.id)}`;
  }
}

// ------------------------------------------------------------------ entry HTML
function messageHtml(entry, ui) {
  const kind = entry.kind;
  const label = kind === 'final' && entry.previous_turn ? '上一轮回复'
    : kind === 'assistant' && entry.channel === 'report' ? '汇报给主 Agent'
      : kind === 'parent' ? ORIGIN_LABELS[entry.origin] || ROLE_LABELS.parent : ROLE_LABELS[kind] || 'Agent';
  const clampable = kind !== 'final' && isClampable(entry.text, kind);
  const clamped = clampable && !ui.expanded.has(entry.id);
  const body = kind === 'parent'
    ? `<div class="tx-plain">${escapeHtml(entry.text)}</div>`
    : `<div class="tx-md">${renderMarkdown(entry.text)}</div>`;
  return `<article class="tx-msg" data-kind="${kind}"${kind === 'parent' ? ` data-origin="${escapeHtml(entry.origin || 'parent')}"` : ''}>
    <header class="tx-msg-head">
      ${kind === 'final' ? icon('check-circle', 'icon-xs') : ''}
      <span class="tx-role">${escapeHtml(label)}</span>
      ${fmtTime(entry.timestamp)}
      <span class="tx-msg-tools">${copyButton(entry.id, 'text')}</span>
    </header>
    <div class="tx-msg-body${clamped ? ' is-clamped' : ''}">${body}</div>
    ${clampable ? `<button type="button" class="tx-link" data-tx="clamp" data-id="${escapeHtml(entry.id)}">${clamped ? '展开全文' : '收起'}</button>` : ''}
  </article>`;
}

function toolStatusIcon(status) {
  if (status === 'running') return '<span class="tx-spin" aria-hidden="true"></span>';
  if (status === 'ok') return icon('check', 'icon-xs');
  if (status === 'error') return icon('x', 'icon-xs');
  return '<span class="tx-dot" aria-hidden="true"></span>';
}

function toolBodyHtml(entry, source) {
  const t = entry.tool || {};
  const parts = [];
  // A rendered diff stands in for the raw input; the disclosure that holds the original is built in
  // attachToolDiff, so this string never has to re-embed untrusted patch text.
  if (t.input && !source) {
    parts.push(`<section class="tx-io"><header>输入${copyButton(entry.id, 'input', '复制输入')}</header><pre>${escapeHtml(t.input)}</pre></section>`);
  }
  if (t.status === 'running') parts.push('<p class="tx-io-note"><span class="tx-spin"></span>等待结果…</p>');
  else if (t.output) {
    parts.push(`<section class="tx-io" data-out="${t.status === 'error' ? 'error' : 'ok'}"><header>输出${copyButton(entry.id, 'output', '复制输出')}</header><pre>${escapeHtml(t.output)}</pre></section>`);
  } else if (t.status === 'unknown') parts.push('<p class="tx-io-note">没有记录到这次调用的结果。</p>');
  else parts.push('<p class="tx-io-note">（无输出）</p>');
  return parts.join('');
}

/**
 * The diff itself, built node by node: `textContent` for every line, because a diff is engine output
 * and routinely contains `<img onerror=…>` or `</script>` as data. Expanding a clamped diff rebuilds
 * the figure from the same model, never from HTML.
 */
function renderDiffFigure(entry, model, expanded) {
  const figure = document.createElement('figure');
  const total = model.lines.length;
  const clamped = total > DIFF_CLAMP_TOTAL && !expanded;
  figure.className = 'tx-diff';
  figure.dataset.clamped = clamped ? 'true' : 'false';
  figure.dataset.numbers = model.numbers ? 'true' : 'false';

  const limit = clamped ? DIFF_CLAMP_LINES : DIFF_MAX_LINES;
  const shown = model.lines.slice(0, limit);
  const list = document.createElement('div');
  list.className = 'tx-diff-lines';
  for (const line of shown) {
    const row = document.createElement('div');
    row.className = 'tx-diff-line';
    row.dataset.kind = line.kind;
    const num = document.createElement('span');
    num.className = 'tx-diff-num';
    num.textContent = model.numbers && line.num !== null ? String(line.num) : '';
    const sign = document.createElement('span');
    sign.className = 'tx-diff-sign';
    sign.dataset.kind = line.kind;
    sign.textContent = line.sign;
    const code = document.createElement('span');
    code.className = 'tx-diff-code';
    code.textContent = line.text;
    row.append(num, sign, code);
    list.append(row);
  }
  figure.append(list);

  if (total > DIFF_CLAMP_TOTAL) {
    const more = document.createElement('button');
    more.type = 'button';
    more.className = 'tx-diff-more';
    more.dataset.tx = 'diff-expand';
    more.dataset.id = entry.id;
    more.setAttribute('aria-expanded', expanded ? 'true' : 'false');
    more.textContent = expanded ? '收起' : `展开其余 ${total - DIFF_CLAMP_LINES} 行`;
    figure.append(more);
  }
  if (!clamped && total > DIFF_MAX_LINES) {
    const note = document.createElement('p');
    note.className = 'tx-diff-note';
    note.textContent = 'diff 过长，已截断';
    figure.append(note);
  }
  return figure;
}

/** Put the diff figure (and the raw-input disclosure it replaced) into a tool row's body. */
function attachToolDiff(container, entry, ui, source) {
  const body = container.querySelector?.('.tx-row-body') ?? container;
  if (!body || !source) return null;
  const figure = renderDiffFigure(entry, source.model, ui.diffExpanded.has(entry.id));
  body.insertBefore(figure, body.firstChild);
  const input = entry.tool?.input;
  if (source.replacedInput && input) {
    const raw = document.createElement('details');
    raw.className = 'tx-diff-raw';
    const summary = document.createElement('summary');
    summary.textContent = '原始输入';
    const pre = document.createElement('pre');
    pre.textContent = input;
    raw.append(summary, pre);
    figure.after(raw);
  }
  return figure;
}

/** A tool row as a node: the string markup plus the DOM-built diff body. */
function toolNode(entry, ui) {
  const source = diffSourceOf(entry);
  const node = nodeFromHtml(toolHtml(entry, ui, source));
  if (source) attachToolDiff(node, entry, ui, source);
  return node;
}

function toolHtml(entry, ui, source = diffSourceOf(entry)) {
  const t = entry.tool || {};
  const open = ui.open.has(entry.id);
  const duration = t.ended_at && t.started_at ? fmtDuration(t.ended_at - t.started_at) : '';
  const title = t.title || firstLine(t.input) || '';
  return `<div class="tx-row tx-tool" data-status="${escapeHtml(t.status || 'unknown')}">
    <button type="button" class="tx-row-head" data-tx="row" data-id="${escapeHtml(entry.id)}" aria-expanded="${open}"
      title="${escapeHtml(`${t.name || 'tool'} · ${TOOL_STATUS_LABELS[t.status] || ''}${t.started_at ? ` · ${formatWhen(t.started_at)}` : ''}`)}">
      <span class="tx-row-icon">${toolStatusIcon(t.status)}</span>
      <span class="tx-tool-name">${escapeHtml(t.name || 'tool')}</span>
      <span class="tx-row-title">${escapeHtml(title)}</span>
      <span class="tx-row-meta">${escapeHtml(duration)}</span>
      <span class="tx-chevron">${icon('chevron-down', 'icon-xs')}</span>
    </button>
    <div class="tx-row-body"${open ? '' : ' hidden'}>${open ? toolBodyHtml(entry, source) : ''}</div>
  </div>`;
}

function thinkingHtml(entry, ui) {
  const open = ui.open.has(entry.id);
  return `<div class="tx-row tx-thinking">
    <button type="button" class="tx-row-head" data-tx="row" data-id="${escapeHtml(entry.id)}" aria-expanded="${open}">
      <span class="tx-row-icon">${icon('compass', 'icon-xs')}</span>
      <span class="tx-tool-name">思考</span>
      <span class="tx-row-title">${escapeHtml(firstLine(entry.text))}</span>
      <span class="tx-row-meta">${fmtTime(entry.timestamp)}</span>
      <span class="tx-chevron">${icon('chevron-down', 'icon-xs')}</span>
    </button>
    <div class="tx-row-body"${open ? '' : ' hidden'}>${open ? `<div class="tx-thought">${escapeHtml(entry.text)}</div>` : ''}</div>
  </div>`;
}

function interactionState(entry) {
  if (entry.pending) return { state: 'pending', text: '等待回复' };
  const r = entry.resolution;
  if (r?.by === 'auto') return { state: 'auto', text: r.text || '已自动批准' };
  if (r) return { state: 'answered', text: firstLine(r.text, 80) };
  return { state: 'closed', text: '已结束' };
}

// A generic title ("需要审批", an engine's modal name) says less than the request itself.
function interactionHeadline(view, approval) {
  return view.summary || view.title || (approval ? '需要审批' : '需要回答');
}

function interactionHtml(entry, ui) {
  const view = entry.interaction || {};
  const approval = view.kind === 'approval_request';
  const { state, text } = interactionState(entry);
  const open = ui.open.has(entry.id);
  const options = (view.options || []).map((option) => `<li>${escapeHtml(option)}</li>`).join('');
  const glyph = state === 'closed' ? '<span class="tx-dot" aria-hidden="true"></span>'
    : icon(state === 'pending' ? (approval ? 'alert' : 'message') : 'check', 'icon-xs');
  return `<div class="tx-ask" data-state="${state}">
    <button type="button" class="tx-ask-head" data-tx="row" data-id="${escapeHtml(entry.id)}" aria-expanded="${open}"
      title="${escapeHtml(view.title || '')}">
      <span class="tx-row-icon">${glyph}</span>
      <span class="tx-ask-kind">${approval ? '审批' : '提问'}</span>
      <span class="tx-ask-title">${escapeHtml(interactionHeadline(view, approval))}</span>
      <span class="tx-ask-state">${escapeHtml(text)}</span>
      ${fmtTime(entry.resolution?.timestamp || entry.timestamp)}
      <span class="tx-chevron">${icon('chevron-down', 'icon-xs')}</span>
    </button>
    <div class="tx-row-body"${open ? '' : ' hidden'}>${open ? `
      ${view.prompt ? `<div class="tx-md tx-ask-prompt">${renderMarkdown(view.prompt)}</div>` : ''}
      ${options ? `<ul class="tx-ask-options">${options}</ul>` : ''}
      ${entry.resolution ? `<p class="tx-ask-answer">${escapeHtml(entry.resolution.by === 'auto' ? entry.resolution.text : `主 Agent 回复：${entry.resolution.text}`)}</p>` : ''}` : ''}
    </div>
  </div>`;
}

function noticeHtml(entry) {
  const tone = entry.tone || 'info';
  const glyph = tone === 'error' ? 'alert' : tone === 'warn' ? 'alert' : 'info';
  return `<div class="tx-notice" data-tone="${tone}">${icon(glyph, 'icon-xs')}<span>${escapeHtml(entry.text)}</span>${fmtTime(entry.timestamp)}</div>`;
}

function entryHtml(entry, ui) {
  switch (entry.kind) {
    case 'tool': return toolHtml(entry, ui);
    case 'thinking': return thinkingHtml(entry, ui);
    case 'interaction': return interactionHtml(entry, ui);
    case 'notice': return noticeHtml(entry);
    default: return messageHtml(entry, ui);
  }
}

/** One entry as a node. Tool rows are built as DOM so their diff never passes through innerHTML. */
function entryNode(entry, ui) {
  return entry.kind === 'tool' ? toolNode(entry, ui) : nodeFromHtml(entryHtml(entry, ui));
}

// ------------------------------------------------------------------ groups
/** A tool's own duration in ms: the feed's `duration_ms` first, else its start/end pair. */
function toolDurationMs(tool) {
  const declared = tool?.duration_ms;
  // `null` is "the feed did not measure it", which is not the same answer as zero.
  if (declared !== null && declared !== undefined && declared !== '') {
    const value = Number(declared);
    if (Number.isFinite(value) && value >= 0) return value;
  }
  const started = timeOrNull(tool?.started_at);
  const ended = timeOrNull(tool?.ended_at);
  if (started !== null && ended !== null && ended >= started) return (ended - started) * 1000;
  return null;
}

/** A timestamp as a number, or `null` when the feed sent nothing (0 is a real epoch second). */
function timeOrNull(value) {
  if (value === null || value === undefined || value === '') return null;
  const time = Number(value);
  return Number.isFinite(time) ? time : null;
}

function groupSummary(entries) {
  const counts = new Map();
  let thinking = 0;
  let errors = 0;
  let running = false;
  let tools = 0;
  let timed = 0;
  let durationMs = 0;
  for (const entry of entries) {
    if (entry.kind === 'thinking') { thinking += 1; continue; }
    const t = entry.tool || {};
    tools += 1;
    counts.set(t.name || 'tool', (counts.get(t.name || 'tool') || 0) + 1);
    if (t.status === 'error') errors += 1;
    if (t.status === 'running') running = true;
    const ms = toolDurationMs(t);
    if (ms !== null) { durationMs += ms; timed += 1; }
  }
  const names = [...counts.entries()].sort((a, b) => b[1] - a[1]).slice(0, 3)
    .map(([name, n]) => (n > 1 ? `${name} ×${n}` : name));
  if (counts.size > 3) names.push('…');
  return {
    tools, thinking, errors, running, names,
    durationMs,
    // Some tools never reported a duration: the sum is a floor, and says so with a `~`.
    partial: tools > 0 && timed < tools,
  };
}

/** The changed files of a group: one chip per path, pointing at the newest tool that touched it. */
function groupFiles(entries) {
  const byPath = new Map();
  for (const entry of entries) {
    if (entry.kind !== 'tool') continue;
    for (const file of filesOf(entry)) {
      const previous = byPath.get(file.path);
      byPath.set(file.path, {
        path: file.path,
        entryId: entry.id,
        status: file.status === 'error' || entry.tool?.status === 'error' ? 'error' : 'ok',
        // The newest call owns the chip; a later call that omits the counts keeps the earlier ones.
        add: file.add ?? previous?.add ?? null,
        del: file.del ?? previous?.del ?? null,
      });
    }
  }
  return [...byPath.values()];
}

/** `css/view.css` beside `js/view.css`: the parent directory appears only to break a tie. */
function fileChipLabels(files) {
  const base = (path) => path.split(/[\\/]/).pop() || path;
  const parent = (path) => {
    const parts = path.split(/[\\/]/).filter(Boolean);
    return parts.length > 1 ? parts[parts.length - 2] : '';
  };
  const seen = new Map();
  for (const file of files) seen.set(base(file.path), (seen.get(base(file.path)) || 0) + 1);
  return new Map(files.map((file) => {
    const name = base(file.path);
    const dir = parent(file.path);
    return [file.path, (seen.get(name) || 0) > 1 && dir ? `${dir}/${name}` : name];
  }));
}

function groupHeadHtml(block, open) {
  const s = groupSummary(block.entries);
  const first = block.entries[0];
  const last = block.entries[block.entries.length - 1];
  const lastTool = [...block.entries].reverse().find((entry) => entry.kind === 'tool');
  const end = last.tool?.ended_at || last.timestamp;
  const span = first.timestamp && end ? fmtDuration(end - first.timestamp) : '';
  const parts = [];
  if (s.tools) parts.push(`${s.tools} 次工具调用`);
  if (s.thinking) parts.push(`${s.thinking} 段思考`);
  const preview = !open && lastTool ? (lastTool.tool?.title || firstLine(lastTool.tool?.input)) : '';
  const total = s.durationMs > 0 ? `${s.partial ? '~' : ''}${fmtDuration(s.durationMs / 1000)}` : '';
  const metaTitle = s.partial ? '含部分计时：部分工具没有记录时长' : '';
  return `<button type="button" class="tx-group-head" data-tx="group" data-key="${escapeHtml(block.key)}" aria-expanded="${open}">
    <span class="tx-row-icon">${s.running ? '<span class="tx-spin"></span>' : icon('layers', 'icon-xs')}</span>
    <span class="tx-group-count">${escapeHtml(parts.join(' · '))}</span>
    <span class="tx-group-names">${escapeHtml(s.names.join('、'))}</span>
    ${s.errors ? `<span class="tx-badge" data-tone="error">${s.errors} 个失败</span>` : ''}
    <span class="tx-group-preview">${escapeHtml(preview || '')}</span>
    <span class="tx-row-meta"${metaTitle ? ` title="${escapeHtml(metaTitle)}"` : ''}>${escapeHtml(total || span)}</span>
    <span class="tx-chevron">${icon('chevron-down', 'icon-xs')}</span>
  </button>`;
}

/**
 * The sibling file-chip row: a `role="group"` div *beside* the head button, never inside it — a
 * `<button>` inside a `<button>` is invalid markup and swallows its own clicks.
 */
function renderGroupFiles(block, files) {
  const wrap = document.createElement('div');
  wrap.className = 'tx-group-files';
  wrap.setAttribute('role', 'group');
  wrap.setAttribute('aria-label', '改动文件');
  const labels = fileChipLabels(files);
  for (const file of files.slice(0, FILE_CHIP_LIMIT)) {
    const chip = document.createElement('button');
    chip.type = 'button';
    chip.className = 'tx-file-chip';
    chip.dataset.tx = 'file-jump';
    chip.dataset.target = file.entryId;
    chip.dataset.status = file.status;
    chip.title = file.path;
    chip.append(document.createTextNode(labels.get(file.path) || file.path));
    if (file.add !== null || file.del !== null) {
      const delta = document.createElement('span');
      delta.className = 'tx-file-chip-delta';
      if (file.add) {
        const add = document.createElement('b');
        add.dataset.sign = 'add';
        add.textContent = `+${file.add}`;
        delta.append(add);
      }
      if (file.del) {
        const del = document.createElement('b');
        del.dataset.sign = 'del';
        del.textContent = `−${file.del}`;
        delta.append(del);
      }
      if (delta.childNodes.length) chip.append(delta);
    }
    wrap.append(chip);
  }
  if (files.length > FILE_CHIP_LIMIT) {
    const more = document.createElement('span');
    more.className = 'tx-file-chip-more';
    more.textContent = `+${files.length - FILE_CHIP_LIMIT}`;
    wrap.append(more);
  }
  return wrap;
}

// ------------------------------------------------------------------ reconcile
function nodeFromHtml(html) {
  const tpl = document.createElement('template');
  tpl.innerHTML = html.trim();
  return tpl.content.firstElementChild;
}

/**
 * Make `container`'s keyed children match `items` in order. A node is reused while its signature
 * is unchanged (or patched in place when `patch` is given) and replaced only when it changed.
 */
function reconcile(container, items, { key, sig, render, patch }) {
  const existing = new Map();
  for (const child of [...container.children]) {
    if (child.dataset.key) existing.set(child.dataset.key, child);
    else child.remove();
  }
  let index = 0;
  for (const item of items) {
    const k = key(item);
    let node = existing.get(k);
    existing.delete(k);
    if (node && patch) {
      patch(node, item);
    } else {
      const s = sig(item);
      if (!node || node.dataset.sig !== s) {
        const fresh = render(item);
        fresh.dataset.key = k;
        fresh.dataset.sig = s;
        if (node) node.replaceWith(fresh);
        node = fresh;
      }
    }
    const at = container.children[index];
    if (at !== node) container.insertBefore(node, at || null);
    index += 1;
  }
  for (const stale of existing.values()) stale.remove();
}

// ------------------------------------------------------------------ the view
/**
 * `onSend` is accepted for compatibility with the legacy caller, but composing moved out of this
 * module: the Preact `SteerComposer` (console-ui/src/SteerComposer.tsx) owns the message box, the
 * four send modes and the delivery strip now, so nothing here builds a `form.tx-compose`.
 */
export function createTranscriptView(host, ui, {
  onRespond, onLoadMore, onRetry, pendingMode = 'inline',
}) {
  const externalPending = pendingMode === 'external';
  host.innerHTML = `
    <div class="tx">
      <div class="tx-list">
        <div class="tx-top" data-ref="top"></div>
        <div class="tx-blocks" data-ref="blocks"></div>
        <div class="tx-live" data-ref="live" hidden><span class="tx-pulse"></span><span data-ref="live-text">Agent 正在工作…</span></div>
        <div class="tx-empty" data-ref="empty" hidden></div>
      </div>
      <div class="tx-dock" data-ref="dock">
        <button type="button" class="tx-jump" data-tx="jump" hidden><svg class="icon icon-xs" aria-hidden="true"><use href="#i-chevron-down" /></svg><span class="tx-jump-note">已暂停跟随</span><span data-ref="jump-text">回到最新</span></button>
        <div data-ref="pending"></div>
      </div>
    </div>`;
  const ref = (name) => host.querySelector(`[data-ref="${name}"]`);
  const els = {
    top: ref('top'), blocks: ref('blocks'), live: ref('live'), liveText: ref('live-text'),
    empty: ref('empty'), jump: ref('jump-text').parentElement, jumpText: ref('jump-text'),
    jumpNote: ref('jump-text').parentElement.querySelector('.tx-jump-note'), pending: ref('pending'),
  };
  let composeLock = null; // { hint } while the caller knows a send cannot succeed (see setCompose)
  let snapshotPending;
  let transcriptPending = false;
  const byId = new Map();
  let data = null;
  let lastEntryIds = new Set();
  // "Load earlier" keeps the block the reader was looking at in place (see captureAnchor).
  let anchor = null;
  let rendered = false;
  /** The last rendered block list, so a chip click can find the group that holds its entry. */
  let lastBlocks = [];
  /** Row element -> pending flash timer; one timer per row, restarted by a repeated click. */
  const flashTimers = new Map();

  const nearBottom = () => host.scrollHeight - host.clientHeight - host.scrollTop < FOLLOW_SLACK;
  // `disarmScroll()` first: this is a programmatic write, so it must never be able to explain a
  // trailing `scroll` event. A wheel that armed follow, then a reveal/repin landing in the bottom
  // band, would otherwise resume follow for a scroll the reader never made.
  const scrollToBottom = () => { disarmScroll(); host.scrollTop = host.scrollHeight; };

  /**
   * A `scroll` event is not proof of a reader: `jumpToEntry`, `restoreAnchor`, `reveal()` and the
   * resize observer all write `scrollTop` themselves. A chip jump whose target happens to land in
   * the bottom 72px band would otherwise hand back the very pause it just set. So only a gesture
   * that can mean "I am scrolling" — wheel, touch, a scrollbar drag on the host itself, or a scroll
   * key — arms the resume; a programmatic write never does.
   *
   * The arm is a moment, not a state. A gesture arms it for one short window only: an arm that
   * outlived its gesture would still be standing when something else moved the pane, and would
   * resume follow for a scroll the reader never made. A horizontal wheel says nothing about
   * vertical follow either, however wide the diff it scrolls.
   */
  let scrollArmed = false;
  let scrollArmedTimer = null;
  let scrollbarDragging = false;
  const SCROLL_ARM_MS = 180; // how long one gesture remains the reason the pane moved
  const SCROLL_KEYS = new Set(['ArrowUp', 'ArrowDown', 'PageUp', 'PageDown', 'Home', 'End', ' ', 'Spacebar']);

  function clearScrollArmTimer() {
    if (scrollArmedTimer === null) return;
    clearTimeout(scrollArmedTimer);
    scrollArmedTimer = null;
  }

  function armScroll() {
    scrollArmed = true;
    clearScrollArmTimer();
    scrollArmedTimer = setTimeout(() => {
      scrollArmedTimer = null;
      scrollArmed = false;
    }, SCROLL_ARM_MS);
  }

  /** Called before every programmatic `scrollTop` write: nothing else may explain that scroll. */
  function disarmScroll() {
    clearScrollArmTimer();
    scrollArmed = false;
    scrollbarDragging = false;
  }

  function armScrollWheel(event) {
    // Horizontal-only or horizontal-dominant gestures scroll a wide diff sideways, not the pane.
    const dy = Number(event?.deltaY) || 0;
    const dx = Number(event?.deltaX) || 0;
    if (dy === 0 || Math.abs(dy) < Math.abs(dx)) return;
    armScroll();
  }

  function armScrollKey(event) {
    if (!SCROLL_KEYS.has(event.key)) return;
    // Space and the arrow keys are typing in a reply box, not scrolling the transcript.
    const target = event.target;
    if (target && (target.tagName === 'INPUT' || target.tagName === 'TEXTAREA'
      || target.tagName === 'SELECT' || target.isContentEditable)) return;
    armScroll();
  }

  function armScrollPointer(event) {
    // Only the host's own box is the scrollbar; a pointerdown on a chip is a click, not a scroll.
    if (event.target !== host) return;
    // A scrollbar drag is one long gesture: it stays armed while held, and expires after the release.
    scrollbarDragging = true;
    clearScrollArmTimer();
    scrollArmed = true;
  }

  function endScrollDrag() {
    if (!scrollbarDragging) return;
    scrollbarDragging = false;
    armScroll();
  }

  /**
   * Reading history is a decision, not a position: once the reader opens a historical group the
   * view stops following, and only a real scroll back to the bottom (or .tx-jump) undoes that.
   * Every caller runs this BEFORE patching the DOM, so no layout change can re-pin the view first.
   */
  function pauseFollow() {
    ui.followPaused = true;
    ui.follow = false;
    disarmScroll();
  }

  function updateJump() {
    const paused = !ui.follow;
    els.jump.hidden = !paused;
    const hasNew = ui.unseen > 0;
    els.jump.classList.toggle('has-new', hasNew);
    els.jumpNote.hidden = hasNew;
    els.jumpText.textContent = hasNew ? `回到最新（${ui.unseen} 条新）` : '回到最新';
  }

  // The first block below the top edge, skipping the topmost one: older entries can merge into
  // that block (an activity group is keyed by its first entry) and change its key.
  function captureAnchor() {
    const hostTop = host.getBoundingClientRect().top;
    const nodes = [...els.blocks.children];
    const first = nodes.findIndex((item, index) => index > 0 && item.getBoundingClientRect().bottom > hostTop);
    // Several candidates: the first activity group re-keys when earlier entries merge into it.
    const candidates = (first < 0 ? [] : nodes.slice(first, first + 4))
      .filter((item) => item.dataset.key)
      .map((item) => ({ key: item.dataset.key, offset: item.getBoundingClientRect().top - hostTop }));
    return { candidates, fromBottom: host.scrollHeight - host.scrollTop, limit: Number(data?.limit) || 0 };
  }

  function restoreAnchor(saved) {
    for (const { key, offset } of saved.candidates) {
      const node = els.blocks.querySelector(`:scope > [data-key="${CSS.escape(key)}"]`);
      if (!node) continue;
      disarmScroll();
      host.scrollTop += node.getBoundingClientRect().top - host.getBoundingClientRect().top - offset;
      return;
    }
    disarmScroll();
    host.scrollTop = host.scrollHeight - saved.fromBottom;
  }

  function onScroll() {
    // Collapsing to zero height clamps scrollTop and fires a scroll the reader never made.
    if (!host.clientHeight) return;
    ui.scrollTop = host.scrollTop;
    const follow = nearBottom();
    if (follow) {
      // The one gesture that un-pauses: the reader themselves returned to the newest entry. A jump
      // or anchor restore that merely landed inside the band is not that gesture (see scrollArmed).
      if (ui.followPaused && !scrollArmed) return;
      scrollArmed = false;
      ui.followPaused = false;
      ui.follow = true;
      ui.unseen = 0;
      updateJump();
      return;
    }
    if (ui.followPaused || !ui.follow) return;
    ui.follow = false;
    updateJump();
  }
  host.addEventListener('scroll', onScroll, { passive: true });
  host.addEventListener('wheel', armScrollWheel, { passive: true });
  host.addEventListener('touchmove', armScroll, { passive: true });
  host.addEventListener('pointerdown', armScrollPointer, { passive: true });
  host.addEventListener('keydown', armScrollKey);
  window.addEventListener('pointerup', endScrollDrag);
  window.addEventListener('pointercancel', endScrollDrag);

  // A layout switch, window resize or the reply card growing changes the viewport without a
  // scroll: keep a following reader pinned to the newest entry.
  const resizeObserver = typeof ResizeObserver === 'function'
    ? new ResizeObserver(() => {
      if (!host.clientHeight) return;
      if (ui.follow) scrollToBottom();
      else if (anchor === null && ui.scrollTop != null && host.scrollTop === 0) {
        disarmScroll();
        host.scrollTop = ui.scrollTop;
      }
    })
    : null;
  resizeObserver?.observe(host);

  // A group is keyed by its first entry, so older entries merging into it (load earlier) give it
  // a new key: carry the reader's open / show-all choice over from the group it grew out of.
  let groupOfEntry = new Map(); // entry id -> key of the group it was shown in
  function carryGroupState(blocks) {
    const next = new Map();
    for (const block of blocks) {
      if (block.type !== 'group') continue;
      for (const entry of block.entries) next.set(entry.id, block.key);
      if (ui.groups.has(block.key) || ui.groupAll.has(block.key)) continue;
      const before = block.entries.map((entry) => groupOfEntry.get(entry.id)).find((key) => key && key !== block.key);
      if (!before) continue;
      if (ui.groups.has(before)) ui.groups.set(block.key, ui.groups.get(before));
      if (ui.groupAll.has(before)) ui.groupAll.add(block.key);
    }
    groupOfEntry = next;
  }

  function groupOpen(block, isTail) {
    if (ui.groups.has(block.key)) return ui.groups.get(block.key);
    // The live tail stays open while the agent works; a row the user opened keeps its group open.
    return (isTail && LIVE_STATUSES.has(String(data?.status || ''))) || block.entries.some((entry) => ui.open.has(entry.id));
  }

  function renderGroupNode(block, isTail) {
    const node = document.createElement('div');
    node.className = 'tx-group';
    node.innerHTML = '<div data-part="head"></div><div data-part="files"></div><div class="tx-group-body" data-part="body"></div>';
    patchGroupNode(node, block, isTail);
    return node;
  }

  function patchGroupNode(node, block, isTail) {
    const open = groupOpen(block, isTail);
    const s = groupSummary(block.entries);
    node.dataset.open = open ? '1' : '0';
    node.dataset.status = s.running ? 'running' : s.errors ? 'error' : 'ok';
    const head = node.querySelector('[data-part="head"]');
    const headSig = `${open}|${block.entries.length}|${s.errors}|${s.running}|${s.durationMs}|${s.partial}|${block.entries.at(-1)?.tool?.ended_at || ''}`;
    if (head.dataset.sig !== headSig) {
      head.innerHTML = groupHeadHtml(block, open);
      head.dataset.sig = headSig;
    }
    // The chip row sits between the head and the body, outside the head button (see renderGroupFiles).
    const filesSlot = node.querySelector('[data-part="files"]');
    const files = groupFiles(block.entries);
    const filesSig = files.map((file) => `${file.path}:${file.entryId}:${file.status}:${file.add}:${file.del}`).join('|');
    if (filesSlot.dataset.sig !== filesSig) {
      filesSlot.dataset.sig = filesSig;
      filesSlot.replaceChildren(...(files.length ? [renderGroupFiles(block, files)] : []));
    }
    const body = node.querySelector('[data-part="body"]');
    body.hidden = !open;
    if (!open) {
      body.replaceChildren();
      return;
    }
    const showAll = ui.groupAll.has(block.key) || block.entries.length <= GROUP_TAIL + 2;
    const visible = showAll ? block.entries : block.entries.slice(-GROUP_TAIL);
    const items = showAll ? visible : [{ id: `more:${block.key}`, kind: '__more', hidden: block.entries.length - visible.length }, ...visible];
    reconcile(body, items, {
      key: (entry) => entry.id,
      sig: (entry) => (entry.kind === '__more' ? `more|${entry.hidden}` : entrySig(entry, ui)),
      render: (entry) => (entry.kind === '__more'
        ? nodeFromHtml(`<button type="button" class="tx-link tx-group-more" data-tx="group-all" data-group="${escapeHtml(block.key)}">显示前面 ${entry.hidden} 个步骤</button>`)
        : entryNode(entry, ui)),
    });
  }

  function renderTop() {
    const parts = [];
    if (data?.has_more) {
      const atMax = (data.limit || 0) >= 400;
      parts.push(atMax
        ? '<p class="tx-top-note">更早的记录未载入（已达单页上限）。完整过程可在 TUI 或会话归档中查看。</p>'
        : `<button type="button" class="tx-load-more" data-tx="more">${icon('refresh', 'icon-xs')}载入更早的记录${data.hidden_count ? `（还有 ${data.hidden_count} 条）` : ''}</button>`);
    }
    if (data?.error && (data.entries || []).length) {
      parts.push(`<p class="tx-top-note" data-tone="warn">${icon('alert', 'icon-xs')}刷新失败：${escapeHtml(data.error)}（显示的是上次载入的内容）</p>`);
    }
    const html = parts.join('');
    if (els.top.dataset.html !== html) {
      els.top.innerHTML = html;
      els.top.dataset.html = html;
    }
  }

  function renderPending(entries) {
    // The response's pending_interaction is authoritative: its entry may lie before the loaded window.
    const pending = [...entries].reverse().find((entry) => entry.kind === 'interaction' && entry.pending);
    const view = data?.pending_interaction || pending?.interaction;
    transcriptPending = Boolean(view || pending);
    if (externalPending) return;
    if (!view) {
      els.pending.replaceChildren();
      els.pending.dataset.sig = '';
      return;
    }
    const sig = `${view.request_id}|${view.waiting_on || ''}|${shortSig(view.prompt)}|${(view.options || []).join('\u0001')}`;
    if (els.pending.dataset.sig === sig) return; // keep the reply being typed
    els.pending.dataset.sig = sig;
    const approval = view.kind === 'approval_request';
    const reviewing = view.waiting_on === 'reviewer';
    const awaitingConfirmation = view.waiting_on === 'confirmation';
    if (ui.draft.requestId !== view.request_id) ui.draft = { requestId: view.request_id, text: '' };
    const buttons = (view.options || []).map((option, index) => `<button type="button" class="tx-choice${approval && /reject|deny|拒绝/i.test(option) ? ' is-danger' : ''}" data-tx="option" data-index="${index + 1}">${escapeHtml(option)}</button>`).join('');
    els.pending.innerHTML = `<section class="tx-pending" data-request-id="${escapeHtml(view.request_id || '')}" data-kind="${approval ? 'approval' : 'question'}">
      <header class="tx-pending-head">
        <span class="tx-pending-dot"></span>
        <span class="tx-pending-kind">${reviewing ? '审批代理评审中 · 可直接接管' : awaitingConfirmation ? '等待终端确认' : approval ? '需要审批' : '需要回答'}</span>
        <strong>${escapeHtml(view.title || '')}</strong>
        ${fmtTime(pending?.timestamp)}
      </header>
      ${view.prompt ? `<div class="tx-md tx-pending-prompt">${renderMarkdown(view.prompt)}</div>` : ''}
      ${view.review?.summary ? `<p>模型生成，请以原始命令为准：${escapeHtml(view.review.summary)}</p>` : ''}
      ${!awaitingConfirmation && buttons ? `<div class="tx-choices">${buttons}</div>` : ''}
      <div class="tx-reply" ${awaitingConfirmation ? 'hidden' : ''}>
        <input class="tx-reply-input" type="text" data-ref="reply" placeholder="${buttons ? '或输入自定义回复…' : '输入回复…'}" value="${escapeHtml(ui.draft.text)}" />
        <div class="tx-ctx" data-ref="pending-ctx" hidden></div>
        <button type="button" class="btn btn-sm btn-primary" data-tx="submit">发送</button>
      </div>
    </section>`;
  }

  function isExternallyLocked() {
    return externalPending && (snapshotPending ?? transcriptPending);
  }

  // The gauge sits in the reply card (whose markup is only rebuilt for a new question, so its slot
  // is filled here on every poll). Unchanged markup is left alone; changed markup is patched in
  // place so an open details card stays open.
  function paintContextWindow(slot, html) {
    if (!slot) return;
    if (slot.hidden !== !html) slot.hidden = !html;
    if ((slot.dataset.html ?? '') === html) return;
    slot.dataset.html = html;
    const current = slot.firstElementChild;
    const template = document.createElement('template');
    template.innerHTML = html;
    const next = template.content.firstElementChild;
    if (current && next && current.nodeName === next.nodeName && slot.childElementCount === 1) morphElement(current, next);
    else slot.innerHTML = html;
  }

  function renderContextWindow() {
    const html = renderContextWindowHtml(data?.context_window);
    paintContextWindow(els.pending.querySelector('[data-ref="pending-ctx"]'), html);
  }

  /**
   * The message box moved to the Preact `SteerComposer` (console-ui/src/SteerComposer.tsx). What is
   * still this view's is the reply card for a pending question: a lock the caller already knows
   * about (an archive record that cannot be resumed) says why instead of accepting a dead send.
   */
  function renderReplyLock() {
    const card = els.pending.querySelector('.tx-pending');
    if (!card) return;
    const hint = isExternallyLocked() ? '请先处理待回复请求' : composeLock?.hint || '';
    card.dataset.locked = hint ? 'true' : 'false';
    const input = card.querySelector('[data-ref="reply"]');
    if (input && input.dataset.hint !== hint) {
      input.dataset.hint = hint;
      input.placeholder = hint || (card.querySelector('[data-tx="option"]') ? '或输入自定义回复…' : '输入回复…');
      input.disabled = Boolean(hint);
    }
    const submit = card.querySelector('[data-tx="submit"]');
    if (submit) submit.disabled = Boolean(hint);
    for (const button of card.querySelectorAll('[data-tx="option"]')) button.disabled = Boolean(hint);
  }

  function renderEmpty(entries) {
    let text = '';
    if (!entries.length) {
      if (data?.error) text = `<p>载入失败：${escapeHtml(data.error)}</p><button type="button" class="btn btn-sm" data-tx="retry">重试</button>`;
      else if (!data) text = '<p><span class="tx-spin"></span>正在载入记录…</p>';
      else text = LIVE_STATUSES.has(String(data.status || '')) ? '<p>Agent 尚未产生可读的记录，稍候会自动出现。</p>' : '<p>这个会话没有可读的记录。</p>';
    }
    els.empty.hidden = !text;
    if (els.empty.dataset.html !== text) {
      els.empty.innerHTML = text;
      els.empty.dataset.html = text;
    }
  }

  function update(next) {
    data = next;
    const entries = Array.isArray(next?.entries) ? next.entries : [];
    // A pane without height (hidden, or mid-layout) cannot measure: keep the reader's last intent.
    const measurable = host.clientHeight > 0;
    const wasNearBottom = !rendered || (measurable ? nearBottom() : ui.follow);
    byId.clear();
    for (const entry of entries) byId.set(entry.id, entry);

    const blocks = buildBlocks(entries);
    lastBlocks = blocks;
    carryGroupState(blocks);
    const tailKey = blocks.at(-1)?.key;
    reconcile(els.blocks, blocks, {
      key: (block) => block.key,
      sig: (block) => (block.type === 'group' ? 'group' : entrySig(block.entry, ui)),
      render: (block) => (block.type === 'group' ? renderGroupNode(block, block.key === tailKey) : entryNode(block.entry, ui)),
      patch: null,
    });
    // Groups are persistent nodes patched in place (their rows are reconciled one level down).
    for (const block of blocks) {
      if (block.type !== 'group') continue;
      const node = els.blocks.querySelector(`:scope > [data-key="${CSS.escape(block.key)}"]`);
      if (node) patchGroupNode(node, block, block.key === tailKey);
    }

    // New entries after the newest one already shown (older pages prepended do not count), whether
    // they open a block of their own or join an activity group.
    let lastKnown = -1;
    entries.forEach((entry, index) => { if (lastEntryIds.has(entry.id)) lastKnown = index; });
    const added = lastEntryIds.size ? entries.length - 1 - lastKnown : 0;
    lastEntryIds = new Set(entries.map((entry) => entry.id));

    renderTop();
    renderPending(entries);
    renderContextWindow();
    renderReplyLock();
    renderEmpty(entries);
    const live = LIVE_STATUSES.has(String(next?.status || '')) && !next?.pending_interaction
      && !entries.some((e) => e.kind === 'interaction' && e.pending);
    const lastEntry = entries.at(-1);
    const toolRunning = lastEntry?.kind === 'tool' && lastEntry.tool?.status === 'running';
    els.live.hidden = !live || toolRunning || !entries.length;

    if (!measurable) {
      if (rendered && added > 0 && !ui.follow) ui.unseen += added;
      rendered = true;
      updateJump();
      return; // the resize observer settles the position once the pane has a size
    }
    if (anchor && ((Number(next?.limit) || 0) > anchor.limit || next?.error)) {
      restoreAnchor(anchor);
      anchor = null;
    } else if (anchor) {
      // A poll that started before "load earlier" was clicked: keep the reader where they are
      // (and give up on the anchor if the larger page never comes).
      anchor.waits = (anchor.waits || 0) + 1;
      if (anchor.waits > 3) anchor = null;
    } else if (wasNearBottom && ui.follow) {
      scrollToBottom();
    } else if (rendered && added > 0) {
      ui.unseen += added;
    }
    rendered = true;
    // A paused reader stays paused: only onScroll (a real scroll into the bottom band) or .tx-jump
    // may re-pin the view, never a poll or a layout pass.
    if (!ui.followPaused) ui.follow = nearBottom() || (wasNearBottom && ui.follow);
    updateJump();
  }

  /** Reveal one tool row, pausing follow first so no render can yank the reader back to the tail. */
  function jumpToEntry(entryId) {
    if (!entryId) return;
    pauseFollow();
    const block = lastBlocks.find((item) => item.type === 'group' && item.entries.some((entry) => entry.id === entryId));
    if (block) {
      if (groupOpen(block, false) !== true) ui.groups.set(block.key, true);
      const index = block.entries.findIndex((entry) => entry.id === entryId);
      // The newest rows are shown by default; an older one needs the whole group unfolded.
      if (index >= 0 && index < Math.max(0, block.entries.length - GROUP_TAIL)) ui.groupAll.add(block.key);
    }
    if (data) update(data);
    const row = [...els.blocks.querySelectorAll('[data-key]')].find((node) => node.dataset.key === entryId);
    if (!row) return;
    const hostRect = host.getBoundingClientRect();
    const rowRect = row.getBoundingClientRect();
    // Centre the row, so a chip jump lands on the change instead of just above the fold. The write
    // is the view's own: disarmed first, so a landing inside the band cannot resume follow.
    disarmScroll();
    host.scrollTop += rowRect.top - hostRect.top - Math.max(0, (host.clientHeight - rowRect.height) / 2);
    const head = row.querySelector('.tx-row-head') || row;
    if (typeof head.focus === 'function') head.focus({ preventScroll: true });
    flashRow(row);
  }

  /** Highlight a row that was just jumped to; a repeated jump restarts the same 1200 ms window. */
  function flashRow(row) {
    const pending = flashTimers.get(row);
    if (pending) clearTimeout(pending);
    row.dataset.flash = '';
    const timer = setTimeout(() => {
      flashTimers.delete(row);
      delete row.dataset.flash;
    }, FLASH_MS);
    flashTimers.set(row, timer);
  }

  function toggleRow(id, button) {
    const entry = byId.get(id);
    if (!entry) return;
    const open = !ui.open.has(id);
    if (open) ui.open.add(id); else ui.open.delete(id);
    const row = button.closest('.tx-row, .tx-ask');
    const body = row?.querySelector('.tx-row-body');
    button.setAttribute('aria-expanded', String(open));
    if (body) {
      body.hidden = !open;
      if (open) {
        if (entry.kind === 'tool') {
          // The body string never carries the diff: the figure is built as DOM (renderDiffFigure).
          const source = diffSourceOf(entry);
          body.innerHTML = toolBodyHtml(entry, source);
          if (source) attachToolDiff(body, entry, ui, source);
        } else if (entry.kind === 'thinking') {
          body.innerHTML = `<div class="tx-thought">${escapeHtml(entry.text)}</div>`;
        } else {
          body.innerHTML = nodeFromHtml(interactionHtml(entry, ui)).querySelector('.tx-row-body').innerHTML;
        }
      } else body.replaceChildren();
    }
    const holder = row?.closest('[data-key]');
    if (holder && holder.parentElement && !holder.classList.contains('tx-group')) holder.dataset.sig = entrySig(entry, ui);
  }

  function readField(id, field) {
    const entry = byId.get(id);
    if (!entry) return '';
    if (field === 'input') return entry.tool?.input || '';
    if (field === 'output') return entry.tool?.output || '';
    return entry.text || '';
  }

  async function submit(trigger, optionIndex) {
    const card = els.pending.querySelector('.tx-pending');
    if (!card) return;
    const input = card.querySelector('[data-ref="reply"]');
    const custom = input?.value?.trim() || '';
    if (!optionIndex && !custom) {
      input?.focus();
      input?.classList.add('is-invalid');
      setTimeout(() => input?.classList.remove('is-invalid'), 900);
      return;
    }
    const buttons = [...card.querySelectorAll('button')];
    buttons.forEach((button) => { button.disabled = true; });
    const ok = await onRespond({
      request_id: card.dataset.requestId || undefined,
      ...(optionIndex ? { option_index: optionIndex } : { custom_input: custom }),
    }, trigger);
    if (ok) {
      ui.draft = { requestId: '', text: '' };
      els.pending.dataset.sig = '';
    } else buttons.forEach((button) => { button.disabled = false; });
  }

  function onClick(ev) {
    const target = ev.target.closest('[data-tx]');
    if (!target || !host.contains(target)) return;
    const action = target.dataset.tx;
    switch (action) {
      case 'row':
        toggleRow(target.dataset.id, target);
        break;
      case 'group': {
        const key = target.dataset.key;
        const node = target.closest('.tx-group');
        const open = node?.dataset.open !== '1';
        ui.groups.set(key, open);
        // Opening a historical group is the reader saying "show me the past": stop following BEFORE
        // the patch, so the taller layout cannot land them back at the tail.
        if (open) pauseFollow();
        if (data) update(data);
        break;
      }
      case 'group-all':
        // Not data-key: reconcile() stamps the row key (`more:<group>`) on the button's data-key.
        pauseFollow();
        ui.groupAll.add(target.dataset.group);
        if (data) update(data);
        break;
      case 'file-jump':
        jumpToEntry(target.dataset.target);
        break;
      case 'diff-expand': {
        const id = target.dataset.id;
        const entry = byId.get(id);
        const source = entry ? diffSourceOf(entry) : null;
        const expanded = !ui.diffExpanded.has(id);
        if (expanded) ui.diffExpanded.add(id); else ui.diffExpanded.delete(id);
        const figure = target.closest('.tx-diff');
        const holder = target.closest('[data-key]');
        if (figure && entry && source) {
          const next = renderDiffFigure(entry, source.model, expanded);
          const top = host.scrollTop;
          figure.replaceWith(next);
          next.querySelector('.tx-diff-more')?.focus({ preventScroll: true });
          // Re-clamping shrinks the row; keep the reader's line where it was.
          if (!expanded) {
            disarmScroll();
            host.scrollTop = top;
          }
        }
        if (holder && entry) holder.dataset.sig = entrySig(entry, ui);
        break;
      }
      case 'clamp': {
        const id = target.dataset.id;
        if (ui.expanded.has(id)) ui.expanded.delete(id); else ui.expanded.add(id);
        const body = target.parentElement?.querySelector('.tx-msg-body');
        const expanded = ui.expanded.has(id);
        body?.classList.toggle('is-clamped', !expanded);
        target.textContent = expanded ? '收起' : '展开全文';
        const holder = target.closest('[data-key]');
        const entry = byId.get(id);
        if (holder && entry) holder.dataset.sig = entrySig(entry, ui);
        break;
      }
      case 'copy': {
        const text = readField(target.dataset.id, target.dataset.field);
        if (text) copyText(text, target, '已复制');
        break;
      }
      case 'jump':
        // Explicit "take me to the newest": the one gesture besides a real scroll that resumes.
        ui.followPaused = false;
        ui.follow = true;
        ui.unseen = 0;
        host.scrollTo({ top: host.scrollHeight, behavior: 'smooth' });
        updateJump();
        break;
      case 'more':
        anchor = captureAnchor();
        target.disabled = true;
        onLoadMore();
        break;
      case 'retry':
        onRetry();
        break;
      case 'option':
        submit(target, Number(target.dataset.index));
        break;
      case 'submit':
        submit(target, null);
        break;
      default:
        break;
    }
  }

  function onKeydown(ev) {
    // Enter sends; Shift+Enter is a new line; Enter that confirms an IME composition is neither.
    const plainEnter = ev.key === 'Enter' && !ev.shiftKey && !ev.isComposing && ev.keyCode !== 229;
    if (ev.key === 'Escape' && ev.target.matches?.('.tx-ctx-trigger')) {
      ev.target.blur(); // closes the context window details opened by focus
    } else if (ev.target.matches?.('[data-ref="reply"]') && plainEnter) {
      ev.preventDefault();
      submit(els.pending.querySelector('[data-tx="submit"]'), null);
    }
  }

  function onInput(ev) {
    if (ev.target.matches?.('[data-ref="reply"]')) ui.draft.text = ev.target.value;
  }

  host.addEventListener('click', onClick);
  host.addEventListener('keydown', onKeydown);
  host.addEventListener('input', onInput);

  return {
    update,
    jumpToFile(path) {
      const entries = data?.entries ?? [];
      for (let index = entries.length - 1; index >= 0; index--) {
        const entry = entries[index];
        if (entry.kind !== 'tool' || !filesOf(entry).some((file) => file.path === path)) continue;
        jumpToEntry(entry.id);
        return true;
      }
      return false;
    },
    /** Called after the pane becomes visible again (a hidden pane cannot measure). */
    reveal() {
      if (ui.follow) scrollToBottom();
      else if (ui.scrollTop != null) {
        disarmScroll();
        host.scrollTop = ui.scrollTop;
      }
    },
    /**
     * `{ disabled: true, hint }` says a send cannot succeed and why; null clears it. The message box
     * itself now lives in `SteerComposer`, so this only annotates the pending reply card.
     */
    setCompose(lock) {
      composeLock = lock?.disabled ? { hint: String(lock.hint || '') } : null;
      renderReplyLock();
    },
    setPendingInteraction(pending) {
      snapshotPending = Boolean(pending);
      renderReplyLock();
    },
    dispose() {
      resizeObserver?.disconnect();
      for (const timer of flashTimers.values()) clearTimeout(timer);
      flashTimers.clear();
      clearScrollArmTimer();
      host.removeEventListener('scroll', onScroll);
      host.removeEventListener('wheel', armScrollWheel);
      host.removeEventListener('touchmove', armScroll);
      host.removeEventListener('pointerdown', armScrollPointer);
      host.removeEventListener('keydown', armScrollKey);
      window.removeEventListener('pointerup', endScrollDrag);
      window.removeEventListener('pointercancel', endScrollDrag);
      host.removeEventListener('click', onClick);
      host.removeEventListener('keydown', onKeydown);
      host.removeEventListener('input', onInput);
    },
  };
}
