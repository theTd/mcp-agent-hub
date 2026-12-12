// Legacy terminal and transcript renderers. Workspace owns their mounted lifetimes.
import { hubApi, errorText } from './hub-api.js';
import { state, on, emit, setActiveSession, upsertSession } from './console-state.js';
import {
  $, $$, escapeHtml, banner, snackbar, confirmDialog, setBusy,
  openModal, closeModal, registerModal, copyText, formatWhen,
} from './ui-kit.js';
import { readTerminalTheme } from '../dist/wave0.mjs';
import { statusLabel, endReasonLabel } from './session-status-text.js';
import { isLive } from './session-card-fields.js';
import { createTranscriptView, createTranscriptUiState } from './transcript-view.js';

export { createTranscriptUiState };

const HISTORY_MODAL = 'historyModal';
const REVIEW_HISTORY_MODAL = 'reviewHistoryModal';
const TRANSCRIPT_PAGE = 80;
const TRANSCRIPT_PAGE_STEP = 120;
const TRANSCRIPT_MAX = 400;

const terminals = new Map();
let reviewHistoryRequest = 0;
let historyRecordId = null;
let historyRec = null;
let historyRead = null;
let historyScrollbackText = null;
let historyScrollbackLoading = false;
let historyTerm = null;
let historyView = 'transcript';
let historyTranscript = null;
let historyFinalText = '';

export function initSessionWorkspace() {
  $('#historyModal').addEventListener('click', onHistoryModalClick);
  registerModal(REVIEW_HISTORY_MODAL, { afterClose: () => { reviewHistoryRequest++; } });
  registerModal(HISTORY_MODAL, {
    afterClose: () => {
      historyRead?.abort();
      historyRead = null;
      historyRecordId = null;
      historyScrollbackText = null;
      historyScrollbackLoading = false;
      historyFinalText = '';
      disposeHistoryTranscript();
      disposeHistoryTerminal();
      $('#historyTermHost').replaceChildren();
      setHistoryView('transcript');
    },
  });
  document.documentElement.addEventListener('hub:themechange', () => {
    const palette = readTerminalTheme();
    for (const t of [...terminals.values(), historyTerm]) {
      if (!t) continue;
      t.term.options.theme = palette.theme;
      t.term.options.minimumContrastRatio = palette.minimumContrastRatio;
    }
  });
  on('layout:resized', scheduleFitAll);
  window.addEventListener('resize', scheduleFitAll);
  window.addEventListener('focus', scheduleFitAll);
  document.fonts?.ready?.then(() => scheduleFitAll()).catch(() => {});
  const historyHost = $('#historyTermHost');
  if (window.ResizeObserver && historyHost) {
    const observer = new ResizeObserver(() => {
      if (historyTerm?.fit && historyView === 'terminal') {
        try { historyTerm.fit.fit(); } catch { /* not measurable yet */ }
      }
    });
    observer.observe(historyHost);
  }
}

export function closeArchive() {
  void closeModal(HISTORY_MODAL, { force: true });
  void closeModal(REVIEW_HISTORY_MODAL, { force: true });
}

export function mountTranscript(host, ui, { id, onLoadMore, onRetry }) {
  return createTranscriptView(host, ui, {
    pendingMode: 'external',
    onLoadMore,
    onRetry,
    onSend: async (text) => {
      const result = await sendMessage(id, text);
      if (result.res?.resumed) snackbar({ message: '会话已恢复，消息已发送', tone: 'success' });
      onRetry();
      return result;
    },
  });
}

// V3: xterm answers device-attribute / cursor-position / OSC color queries found in replayed
// history through onData. Those answers are replies, not typing, and must never be forwarded
// into the PTY (where a late OSC reply's leading ESC triggers TUI "esc to interrupt").
const OSC_COLOR_QUERY_RE = /\x1b\](?:4;\d+|1[0-9]);\?(?:\x07|\x1b\\)/g;
const OSC_TERMINAL_REPLY_RE = /\x1b\](?:4;\d+|1[0-9]|52|1[01]\d);[^\x07\x1b]*(?:\x07|\x1b\\)/g;
const TERMINAL_REPLY_RE = /^(?:\x1b\[[?>]?[0-9;]*[cRn]|\x1b\](?:4;\d+|1[0-9]|52|1[01]\d);[^\x07\x1b]*(?:\x07|\x1b\\)|\x1bP[^\x1b]*\x1b\\)+$/;

/** The server's explicit end-of-replay marker; every other frame is raw terminal output. */
function isReplayEndFrame(data) {
  if (typeof data !== 'string' || !data.startsWith('{')) return false;
  try {
    const msg = JSON.parse(data);
    return !!msg && msg.type === 'replay_end';
  } catch {
    return false;
  }
}

/**
 * Q1: writes the buffered replay and clears `replaying` in xterm's write callback, i.e. only after
 * xterm has really parsed it. xterm's write callbacks fire in order, so the reply-drop window still
 * covers every query inside the replay and is already closed by the time live output is parsed.
 */
// W7: a resumed session's replay is the archived output, the banner, then the CLI's own stream.
// The CLI starts that stream from row 1 of ITS screen, so appending it as-is paints the new
// output on top of the archived text. Put the pre-banner part into the scrollback first (a full
// screen of newlines), leaving the banner just above the viewport and a blank screen for the
// CLI's row-1 addresses. No banner means an ordinary replay, untouched.
function withResumeGap(text, rows) {
  const marker = '── 已恢复（';
  const at = text.lastIndexOf(marker);
  if (at < 0) return text;
  const lineEnd = text.indexOf('\r\n', at);
  if (lineEnd < 0) return text;
  const split = lineEnd + 2;
  const gap = '\r\n'.repeat(Math.max(1, Number(rows) || 24));
  return text.slice(0, split) + gap + text.slice(split);
}

function finishReplay(t) {
  if (!t.replayPending || t.disposed) return;
  clearTimeout(t.replayTimer);
  const pending = t.replayChunks.join('').replace(OSC_COLOR_QUERY_RE, '');
  t.replayChunks = [];
  t.replayPending = false;
  if (!pending) {
    t.replaying = false;
    if (!t.disposed) scheduleFit(t.sessionId);
    return;
  }
  t.term.write(withResumeGap(pending, t.term.rows), () => {
    t.replaying = false;
    if (!t.disposed) scheduleFit(t.sessionId);
  });
}

async function sendMessage(id, text) {
  try {
    const res = await hubApi.sendMessage(id, text);
    if (res?.session) upsertSession(res.session);
    emit('sessions:refresh-request');
    if (!res?.ok) return { ok: false, error: res?.error || '消息未送达', res };
    return { ok: true, res };
  } catch (err) {
    // A 409 here means the engine is full: the hub's capacity block is what the reader needs.
    return { ok: false, error: `发送失败：${errorText(err)}` };
  }
}

function createTerminal(sessionId, shouldPropagate) {
  const host = document.createElement('div');
  host.className = 'term-host';
  // Every new terminal starts in the theme that is on screen right now.
  const palette = readTerminalTheme();
  const term = new window.Terminal({
    cursorBlink: palette.cursorBlink,
    fontSize: 13,
    fontFamily: '"Cascadia Mono", "Cascadia Code", Consolas, monospace',
    scrollback: 5000,
    theme: palette.theme,
    minimumContrastRatio: palette.minimumContrastRatio,
  });
  const fit = new window.FitAddon.FitAddon();
  term.loadAddon(fit);

  const t = {
    sessionId,
    term, fit, host, ws: null, ro: null, opened: false, disposed: false, retries: 0, retryTimer: 0,
    wsOpen: false, replaying: false, replayPending: false, replayChunks: [], replayTimer: 0,
    lastSentCols: 0, lastSentRows: 0, lastPropagate: null, sendResize: null,
  };
  const sendResize = (force = false) => {
    if (!t.opened || t.ws?.readyState !== WebSocket.OPEN) return;
    const cols = term.cols;
    const rows = term.rows;
    if (!Number.isFinite(cols) || !Number.isFinite(rows) || cols < 2 || rows < 2) return;
    const propagate = shouldPropagate();
    if (!force && t.lastSentCols === cols && t.lastSentRows === rows && t.lastPropagate === propagate) {
      return;
    }
    t.lastSentCols = cols;
    t.lastSentRows = rows;
    t.lastPropagate = propagate;
    t.ws.send(JSON.stringify({ type: 'resize', cols, rows, propagate }));
  };
  t.sendResize = sendResize;
  // The two ways a pane loses its terminal (a ticket fetch that fails, a socket that closes) share
  // one decision and one backoff. A 404 is not a reconnect: the hub no longer lists the id or the
  // core's entry is gone, so the pane is closed and its session list is refreshed.
  const terminalClosed = () => {
    term.write('\r\n\x1b[90m── 终端连接已关闭 ──\x1b[0m\r\n');
    emit('sessions:refresh-request');
  };
  const reconnect = () => {
    if (t.disposed) return;
    const session = state.sessions.find((x) => x.session_id === sessionId);
    if (!session || !isLive(session)) {
      terminalClosed();
      return;
    }
    if (t.retries === 0) term.write('\r\n\x1b[90m── 终端连接已断开，正在重连… ──\x1b[0m\r\n');
    t.retries += 1;
    const delay = Math.min(10000, 1000 * 2 ** (t.retries - 1));
    t.retryTimer = setTimeout(() => { if (!t.disposed) connect(); }, delay);
  };
  // One attempt identity per ticket fetch: a ticket is single use, and a response that lands after
  // the pane was removed or after a newer attempt started must open nothing and schedule nothing.
  let attemptSeq = 0;
  const connect = async () => {
    const controller = new AbortController();
    t.ticketController = controller;
    const attempt = ++attemptSeq;
    clearTimeout(t.retryTimer);
    let ticket;
    try {
      ticket = await hubApi.terminalTicket(sessionId, controller.signal);
    } catch (err) {
      if (t.disposed || attempt !== attemptSeq) return;
      if (err?.status === 404) {
        terminalClosed();
        return;
      }
      reconnect();
      return;
    }
    if (t.disposed || attempt !== attemptSeq) return;
    const url = ticket?.url;
    if (!url) {
      // A hub that answers without a URL cannot be connected to; take the reconnect path.
      reconnect();
      return;
    }
    let ws;
    try {
      ws = new WebSocket(url);
    } catch {
      reconnect();
      return;
    }
    t.ws = ws;
    ws.onopen = () => {
      if (t.disposed || t.ws !== ws) return;
      // The server replays the whole history on every connect, so start from a clean screen.
      if (t.retries > 0) term.reset();
      t.retries = 0;
      t.wsOpen = true;
      t.lastSentCols = 0;
      t.lastSentRows = 0;
      t.lastPropagate = null;
      // V3: the replay arrives first, then a replay_end marker. While the terminal is parsing the
      // history, the query replies xterm generates (DA / DSR) must not be typed into the session.
      t.replaying = true;
      t.replayPending = true;
      t.replayChunks = [];
      clearTimeout(t.replayTimer);
      // A hub that predates the marker never sends one; write what arrived and leave replay mode.
      t.replayTimer = setTimeout(() => finishReplay(t), 1500);
      if (t.opened && t.host.isConnected && t.host.clientWidth && t.host.clientHeight) {
        try { t.fit.fit(); } catch { /* ignore */ }
      }
      sendResize(true);
      scheduleFit(sessionId);
    };
    ws.onmessage = (ev) => {
      if (t.disposed || t.ws !== ws) return;
      const data = ev.data;
      // Q9: the end-of-replay marker is control data, never terminal output. Swallow it whatever the
      // replay flag says; before this fix a marker that arrived after the flag dropped was typed
      // into the terminal as JSON.
      if (isReplayEndFrame(data)) {
        finishReplay(t);
        return;
      }
      if (t.replayPending) {
        // Q1: hold the replay frames until the marker, so the terminal write and the end of the
        // reply-drop window can be one write callback. xterm parses writes asynchronously, so
        // clearing `replaying` when the marker frame arrives drops replies too early.
        t.replayChunks.push(data);
        return;
      }
      term.write(data);
    };
    ws.onclose = () => {
      // A socket a newer attempt already replaced (a retry that fired while this one was closing)
      // must not schedule a second reconnect.
      if (t.disposed || t.ws !== ws) return;
      clearTimeout(t.replayTimer);
      t.wsOpen = false;
      reconnect();
    };
  };
  term.onData((data) => {
    // V3: terminal queries in the replayed history make xterm answer by itself; those answers are
    // not user input. OSC color replies are always stripped so they never send ESC into a running TUI.
    if (t.replaying && TERMINAL_REPLY_RE.test(data)) return;
    const cleaned = data.replace(OSC_TERMINAL_REPLY_RE, '');
    if (!cleaned) return;
    if (t.ws?.readyState === WebSocket.OPEN) t.ws.send(JSON.stringify({ type: 'input', data: cleaned }));
  });
  term.onResize(() => sendResize());
  if (window.ResizeObserver) {
    t.ro = new ResizeObserver(() => scheduleFit(sessionId));
    t.ro.observe(host);
  }
  terminals.set(sessionId, t);
  t.connect = connect;
  return t;
}

export function mountTerminal(container, sessionId, shouldPropagate) {
  if (!window.Terminal || !window.FitAddon) {
    container.textContent = '终端组件无法加载';
    return () => container.replaceChildren();
  }
  const t = createTerminal(sessionId, shouldPropagate);
  container.append(t.host);
  t.term.open(t.host);
  t.opened = true;
  scheduleFit(sessionId);
  void t.connect();
  return () => {
    t.disposed = true;
    clearTimeout(t.retryTimer);
    clearTimeout(t.replayTimer);
    t.ticketController?.abort();
    t.ro?.disconnect();
    const ws = t.ws;
    t.ws = null;
    if (ws) {
      ws.onopen = ws.onmessage = ws.onclose = null;
      try { ws.close(); } catch { /* already closed */ }
    }
    t.term.dispose();
    t.host.remove();
    fitQueue.delete(sessionId);
    if (terminals.get(sessionId) === t) terminals.delete(sessionId);
  };
}

const fitQueue = new Set();
let fitFrame = 0;

function scheduleFit(sessionId) {
  fitQueue.add(sessionId);
  if (!fitFrame) fitFrame = requestAnimationFrame(flushFits);
}

function scheduleFitAll() {
  for (const id of terminals.keys()) fitQueue.add(id);
  if (!fitFrame) fitFrame = requestAnimationFrame(flushFits);
}

function flushFits() {
  fitFrame = 0;
  const retryIds = [];
  for (const id of fitQueue) {
    const t = terminals.get(id);
    if (!t || !t.opened || !t.host.isConnected || !t.host.clientWidth || !t.host.clientHeight) continue;
    try {
      const dims = t.fit.proposeDimensions?.();
      if (!dims || !Number.isFinite(dims.cols) || !Number.isFinite(dims.rows) || dims.cols < 2 || dims.rows < 2) {
        retryIds.push(id);
        continue;
      }
      t.fit.fit();
      t.sendResize?.();
    } catch {
      retryIds.push(id);
    }
  }
  fitQueue.clear();
  if (retryIds.length) {
    setTimeout(() => {
      for (const id of retryIds) scheduleFit(id);
    }, 60);
  }
}

export async function openReviewerHistory(id) {
  const output = $('#reviewHistoryList');
  const request = ++reviewHistoryRequest;
  output.textContent = '加载审批记录…';
  openModal(REVIEW_HISTORY_MODAL);
  try {
    const { reviews } = await hubApi.getSessionApprovalReviews(id);
    if (request !== reviewHistoryRequest) return;
    if (!reviews?.length) {
      output.textContent = '暂无审批记录';
      return;
    }
    output.innerHTML = reviews.map((row) => `
      <article class="review-history-entry">
        <strong>${escapeHtml(row.decision || row.state || '')}</strong>
        <time>${escapeHtml(formatWhen(row.created_at))}</time>
        <div>${[row.actor, row.reason_code, row.executed_state].filter(Boolean).map(escapeHtml).join(' · ')}</div>
        ${row.summary ? `<p>${escapeHtml(row.summary)}</p>` : ''}
      </article>`).join('');
  } catch (err) {
    if (request === reviewHistoryRequest) output.textContent = errorText(err);
  }
}

function findHistoryRecord(id) {
  return state.persistedSessions.find((r) => r.session_id === id)
    || state.sessions.find((s) => s.session_id === id)
    || { session_id: id };
}

export function openArchive(id) {
  if (!id) return;
  historyRead?.abort();
  historyRead = new AbortController();
  historyRecordId = id;
  historyScrollbackLoading = false;
  historyScrollbackText = null;
  historyRec = findHistoryRecord(id);
  historyFinalText = '';
  disposeHistoryTerminal();
  $('#historyTermHost').replaceChildren();
  mountHistoryTranscript(id);
  setHistoryView('transcript');
  renderHistoryMeta(historyRec, null);
  updateHistoryActions(historyRec);
  openModal(HISTORY_MODAL);
  void loadHistoryRecord(id, historyRec, historyRead.signal);
}

async function loadHistoryRecord(id, rec, signal) {
  const [finalRes, recRes] = await Promise.allSettled([
    hubApi.sessionFinal(id, signal),
    hubApi.archiveRecord(id, signal),
  ]);
  if (signal.aborted || historyRecordId !== id) return;

  const final = finalRes.status === 'fulfilled' ? finalRes.value || {} : {};
  historyFinalText = String(final.final_response || '').trim();
  // The archive record carries 结束原因 / 可恢复 / 不可恢复原因; a live ended session has them too.
  historyRec = recRes.status === 'fulfilled'
    ? { ...(rec || {}), ...(recRes.value || {}) }
    : { ...(rec || {}) };
  renderHistoryMeta(historyRec, final);
  updateHistoryActions(historyRec);
}

/** 记录 / 终端记录 in the record modal; the terminal replay loads on first view. */
function setHistoryView(view) {
  historyView = view === 'terminal' ? 'terminal' : 'transcript';
  $$('#historyModal [data-history-view]').forEach((button) => {
    button.setAttribute('aria-pressed', String(button.dataset.historyView === historyView));
  });
  $('#historyTranscriptBox').hidden = historyView !== 'transcript';
  $('#historyTermBox').hidden = historyView !== 'terminal';
  if (historyView === 'terminal') loadHistoryScrollback();
  else historyTranscript?.controller?.reveal();
}

// The record modal shows the same structured transcript as a pane: fetched once (an ended session
// does not change), paged with 载入更早的记录, and its message box resumes the session.
function mountHistoryTranscript(id) {
  disposeHistoryTranscript();
  const entry = { id, ui: createTranscriptUiState(), controller: null, data: null, limit: TRANSCRIPT_PAGE, loading: false };
  entry.controller = createTranscriptView($('#historyTranscriptHost'), entry.ui, {
    pendingMode: 'external',
    onLoadMore: () => {
      entry.limit = Math.min(TRANSCRIPT_MAX, entry.limit + TRANSCRIPT_PAGE_STEP);
      loadHistoryTranscript(entry);
    },
    onRetry: () => loadHistoryTranscript(entry),
    onSend: (text) => continueFromHistory(id, text),
  });
  historyTranscript = entry;
  loadHistoryTranscript(entry);
}

function disposeHistoryTranscript() {
  historyTranscript?.controller?.dispose();
  historyTranscript = null;
  const host = $('#historyTranscriptHost');
  host?.replaceChildren();
}

async function loadHistoryTranscript(entry) {
  if (entry.loading) return;
  entry.loading = true;
  let data;
  try {
    data = (await hubApi.transcript(entry.id, entry.limit, '', historyRead.signal)) || { entries: [] };
    // A question the session left open can no longer be answered: show it as history.
    data = {
      ...data,
      pending_interaction: null,
      entries: (data.entries || []).map((item) => (item.pending ? { ...item, pending: false } : item)),
    };
  } catch (err) {
    data = { ...(entry.data || { entries: [] }), error: err.message || String(err) };
  } finally {
    entry.loading = false;
  }
  if (historyTranscript !== entry) return;
  entry.data = data;
  entry.controller.update(data);
}

async function continueFromHistory(id, text) {
  const result = await sendMessage(id, text);
  if (!result.ok) return result;
  if (historyRecordId === id) closeModal(HISTORY_MODAL, { force: true });
  setActiveSession(id);
  snackbar({
    message: result.res?.resumed ? '会话已恢复，消息已发送' : '消息已发送',
    tone: 'success',
    durationMs: 2_200,
  });
  return result;
}

function renderHistoryMeta(rec, final) {
  const model = [
    rec.effective_model ?? final?.effective_model,
    rec.effective_thinking_level ?? final?.effective_thinking_level,
  ].filter(Boolean).join(' · ');
  const status = rec.status || final?.lifecycle_status;
  const endReason = rec.end_reason || '';
  const exitCode = rec.exit_code ?? final?.exit_code;
  const start = rec.created_at || final?.created_at;
  const end = rec.ended_at || final?.ended_at;
  const rows = [
    ['Profile', rec.profile_name || rec.profile_id || final?.profile_id || ''],
    ['模型', model],
    ['工作目录', rec.cwd || ''],
    ['开始', formatWhen(start)],
    ['结束', formatWhen(end)],
    ['结束原因', endReasonLabel(endReason) || (status ? statusLabel(status) : '')],
    ['退出码', exitCode === null || exitCode === undefined ? '' : String(exitCode)],
    ['恢复次数', rec.resume_count ? `${rec.resume_count} 次` : ''],
    ['状态', status ? statusLabel(status) : ''],
  ].filter(([, value]) => value !== '' && value !== null && value !== undefined);
  $('#historyMeta').innerHTML = `<dl class="kv-list">${rows
    .map(([key, value]) => `<dt>${escapeHtml(key)}</dt><dd>${key === '工作目录' ? `<code>${escapeHtml(String(value))}</code>` : escapeHtml(String(value))}</dd>`)
    .join('')}</dl>`;
}

/** 恢复会话 is disabled with the 不可恢复 reason; 删除记录 exists only for an archived record. */
function updateHistoryActions(rec) {
  const resumeBtn = $('#historyResumeBtn');
  const deleteBtn = $('#historyDeleteBtn');
  if (!resumeBtn || !deleteBtn) return;
  const resumable = rec?.resumable === true;
  const reason = rec?.resume_block_reason || '该会话不可恢复';
  resumeBtn.disabled = !resumable;
  resumeBtn.title = resumable ? '恢复该会话（沿用同一个会话 ID）' : reason;
  deleteBtn.hidden = rec?.archived !== true;
  const copyBtn = $('#historyCopyFinalBtn');
  if (copyBtn) copyBtn.disabled = !historyFinalText;
  // Known not to be resumable: the message box would only fail, so it says why instead.
  historyTranscript?.controller?.setCompose(rec?.resumable === false ? { disabled: true, hint: `无法继续：${reason}` } : null);
}

// ------------------------------------------------------------ 终端记录 (archive)
async function loadHistoryScrollback() {
  const id = historyRecordId;
  const signal = historyRead?.signal;
  if (!id || !signal || signal.aborted || historyScrollbackLoading) return;
  if (historyScrollbackText !== null) {
    renderHistoryScrollback(historyScrollbackText);
    return;
  }
  const host = $('#historyTermHost');
  host.innerHTML = '<div class="term-loading"><span class="spinner"></span>正在加载终端记录…</div>';
  try {
    historyScrollbackLoading = true;
    const text = await hubApi.archiveScrollback(id, signal);
    if (signal.aborted || historyRecordId !== id) return;
    historyScrollbackText = text;
    if (historyView === 'terminal') renderHistoryScrollback(text);
  } catch (err) {
    if (signal.aborted || historyRecordId !== id) return;
    host.innerHTML = `<div class="history-pre is-error">加载失败：${escapeHtml(err.message)}</div>`;
  } finally {
    if (!signal.aborted) historyScrollbackLoading = false;
  }
}

function disposeHistoryTerminal() {
  try { historyTerm?.term.dispose(); } catch { /* already disposed */ }
  historyTerm = null;
}

/** A read-only xterm (no onData forwarding) so the archived stream renders exactly as it ran. */
function ensureHistoryTerminal() {
  if (!window.Terminal) return null;
  if (historyTerm) return historyTerm;
  const host = $('#historyTermHost');
  host.innerHTML = '';
  const palette = readTerminalTheme();
  const term = new window.Terminal({
    cursorBlink: palette.cursorBlink,
    disableStdin: true,
    fontSize: 12,
    fontFamily: '"Cascadia Mono", "Cascadia Code", Consolas, monospace',
    scrollback: 5000,
    theme: palette.theme,
    minimumContrastRatio: palette.minimumContrastRatio,
  });
  const fit = window.FitAddon ? new window.FitAddon.FitAddon() : null;
  if (fit) term.loadAddon(fit);
  term.open(host);
  historyTerm = { term, fit, host };
  requestAnimationFrame(() => { try { fit?.fit(); } catch { /* not measurable yet */ } });
  return historyTerm;
}

function renderHistoryScrollback(text) {
  const t = ensureHistoryTerminal();
  if (!t) {
    // xterm is a CDN script; without it the raw text is still readable.
    $('#historyTermHost').innerHTML = `<pre class="history-pre">${escapeHtml(text || '（没有终端记录）')}</pre>`;
    return;
  }
  t.term.reset();
  t.term.write(withResumeGap(text || '\r\n\x1b[90m（没有终端记录）\x1b[0m\r\n', t.term.rows));
  requestAnimationFrame(() => { try { t.fit?.fit(); } catch { /* not measurable yet */ } });
}

// ------------------------------------------------------------- record actions
async function resumeSession(id, button) {
  if (!id) return;
  setBusy(button, true);
  try {
    const res = await hubApi.resumeSession(id);
    if (res.session) upsertSession(res.session);
    if (historyRecordId === id) closeModal(HISTORY_MODAL, { force: true });
    emit('sessions:refresh-request');
    setActiveSession(id);
    snackbar({ message: `会话已恢复（第 ${res.resume_count || 1} 次）`, tone: 'success' });
  } catch (err) {
    banner({ id: 'resume-record', tone: 'danger', message: `恢复失败：${errorText(err)}` });
  } finally {
    setBusy(button, false);
  }
}

async function deleteHistoryRecord(id, button) {
  if (!id) return;
  const rec = historyRec || {};
  const engine = rec.engine || rec.profile_id || 'Sub-Agent';
  const ok = await confirmDialog({
    title: '删除归档记录？',
    message: `只删除 Hub 的归档记录，不会删除 ${engine} 自己的会话文件。继续？`,
    confirmText: '删除记录',
    danger: true,
  });
  if (!ok) return;
  setBusy(button, true);
  try {
    await hubApi.deleteArchive(id);
    closeModal(HISTORY_MODAL, { force: true });
    emit('sessions:refresh-request');
    snackbar({ message: '已删除归档记录', tone: 'success' });
  } catch (err) {
    banner({ id: 'delete-record', tone: 'danger', message: `删除失败：${err.message}` });
  } finally {
    setBusy(button, false);
  }
}

function onHistoryModalClick(ev) {
  const resumeBtn = ev.target.closest('[data-action="resume-record"]');
  if (resumeBtn) {
    resumeSession(historyRecordId, resumeBtn);
    return;
  }
  const deleteBtn = ev.target.closest('[data-action="delete-record"]');
  if (deleteBtn) {
    deleteHistoryRecord(historyRecordId, deleteBtn);
    return;
  }
  const viewBtn = ev.target.closest('[data-history-view]');
  if (viewBtn) {
    setHistoryView(viewBtn.dataset.historyView);
    return;
  }
  const btn = ev.target.closest('[data-action="copy-final"]');
  if (!btn) return;
  // With no final reply the control stays inert: it is already rendered disabled, so there is
  // nothing to say, only something to prevent.
  if (!historyFinalText) return;
  copyText(historyFinalText, btn, '已复制最终回复');
}
