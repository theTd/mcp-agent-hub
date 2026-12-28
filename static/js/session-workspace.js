// Structured transcripts and the archive record modal.
import { hubApi, errorText } from './hub-api.js';
import { state, emit, setActiveSession, upsertSession } from './console-state.js';
import {
  $, $$, escapeHtml, banner, snackbar, confirmDialog, setBusy,
  openModal, closeModal, registerModal, copyText, formatWhen,
} from './ui-kit.js';
import { readTerminalTheme, withResumeGap } from '../dist/wave0.mjs';
import { statusLabel, endReasonLabel } from './session-status-text.js';
import { createTranscriptView, createTranscriptUiState } from './transcript-view.js';

export { createTranscriptUiState };

const HISTORY_MODAL = 'historyModal';
const TRANSCRIPT_PAGE = 80;
const TRANSCRIPT_PAGE_STEP = 120;
const TRANSCRIPT_MAX = 400;

let onArchiveRecord;
let startArchiveGet;
let historyRecordId = null;
let historyRec = null;
let historyRead = null;
let historyScrollback = null;
let historyScrollbackLoading = false;
let historyTerm = null;
let historyView = 'transcript';
let historyTranscript = null;
let historyFinalText = '';

export function initSessionWorkspace(onRecord = () => {}, get = (_signal, start) => start()) {
  onArchiveRecord = onRecord;
  startArchiveGet = get;
  $('#historyModal').addEventListener('click', onHistoryModalClick);
  window.addEventListener('resize', fitHistory);
  registerModal(HISTORY_MODAL, {
    afterClose: () => {
      historyRead?.abort();
      historyRead = null;
      historyRecordId = null;
      historyScrollback = null;
      historyScrollbackLoading = false;
      historyFinalText = '';
      disposeHistoryTranscript();
      disposeHistoryTerminal();
      $('#historyTermHost').replaceChildren();
      setHistoryView('transcript');
      onArchiveRecord(null);
    },
  });
  document.documentElement.addEventListener('hub:themechange', () => {
    if (!historyTerm) return;
    const palette = readTerminalTheme();
    historyTerm.term.options.theme = palette.theme;
    historyTerm.term.options.minimumContrastRatio = palette.minimumContrastRatio;
  });
  const historyHost = $('#historyTermHost');
  if (window.ResizeObserver && historyHost) {
    const observer = new ResizeObserver(fitHistory);
    observer.observe(historyHost);
  }
}

export async function sendSteerMessage(id, { text, intent }) {
  try {
    const result = await hubApi.sendMessage(id, text, { intent });
    if (result.session) upsertSession(result.session);
    emit('sessions:refresh-request');
    return { ok: result.ok, code: result.error, error: result.error, delivery: result.steer_delivery };
  } catch (error) {
    return { ok: false, status: error.status, code: error.data?.error, error: errorText(error) };
  }
}

export async function clearSessionDraft(id) {
  try {
    const result = await hubApi.clearSessionDraft(id);
    emit('sessions:refresh-request');
    return { ok: result.ok, code: result.code };
  } catch (error) {
    return { ok: false, code: error.data?.error, error: errorText(error) };
  }
}

export function closeArchive() {
  void closeModal(HISTORY_MODAL, { force: true });
}

export function mountTranscript(host, ui, { onLoadMore, onRetry }) {
  return createTranscriptView(host, ui, { onLoadMore, onRetry });
}

function findHistoryRecord(id) {
  return state.persistedSessions.find((r) => r.session_id === id)
    || state.sessions.find((s) => s.session_id === id)
    || { session_id: id, read_only: true }; // nothing to continue until the Hub says what it is
}

export function openArchive(id, path) {
  if (!id) return;
  historyRead?.abort();
  historyRead = new AbortController();
  historyRecordId = id;
  historyScrollbackLoading = false;
  historyScrollback = null;
  historyRec = findHistoryRecord(id);
  historyFinalText = '';
  disposeHistoryTerminal();
  $('#historyTermHost').replaceChildren();
  mountHistoryTranscript(id, path);
  setHistoryView('transcript');
  renderHistoryMeta(historyRec, null);
  updateHistoryActions(historyRec);
  openModal(HISTORY_MODAL);
  onArchiveRecord(historyRec);
  void loadHistoryRecord(id, historyRec, historyRead.signal);
}

async function loadHistoryRecord(id, rec, signal) {
  const [finalRes, recRes] = await Promise.allSettled([
    startArchiveGet(signal, () => hubApi.sessionFinal(id, signal)),
    startArchiveGet(signal, () => hubApi.archiveRecord(id, signal)),
  ]);
  if (signal.aborted || historyRecordId !== id) return;

  const final = finalRes.status === 'fulfilled' ? finalRes.value || {} : {};
  historyFinalText = String(final.final_response || '').trim();
  // The archive record carries 结束原因 / 可恢复 / 不可恢复原因; a live ended session has them too.
  historyRec = recRes.status === 'fulfilled'
    ? { ...(rec || {}), read_only: false, ...(recRes.value || {}) }
    : { ...(rec || {}) };
  renderHistoryMeta(historyRec, final);
  updateHistoryActions(historyRec);
  onArchiveRecord(historyRec);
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
  else {
    disposeHistoryTerminal();
    $('#historyTermHost').replaceChildren();
    historyTranscript?.controller?.reveal();
  }
}

// The record modal shows the same structured transcript as a pane: fetched once (an ended session
// does not change) and paged with 载入更早的记录.
function mountHistoryTranscript(id, path) {
  disposeHistoryTranscript();
  const entry = { id, ui: createTranscriptUiState(), controller: null, data: null, path, limit: TRANSCRIPT_PAGE, loading: false };
  entry.controller = createTranscriptView($('#historyTranscriptHost'), entry.ui, {
    onLoadMore: () => {
      entry.limit = Math.min(TRANSCRIPT_MAX, entry.limit + TRANSCRIPT_PAGE_STEP);
      loadHistoryTranscript(entry);
    },
    onRetry: () => loadHistoryTranscript(entry),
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
  const signal = historyRead?.signal;
  if (entry.loading || !signal || signal.aborted) return;
  entry.loading = true;
  let data;
  try {
    data = await startArchiveGet(signal, () => hubApi.transcript(entry.id, entry.limit, '', signal)) || { entries: [] };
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
  if (entry.path && historyView === 'transcript' && !data.error) {
    if (entry.controller.jumpToFile(entry.path) || !data.has_more || entry.limit >= TRANSCRIPT_MAX) {
      entry.path = null;
    } else {
      entry.limit = Math.min(TRANSCRIPT_MAX, entry.limit + TRANSCRIPT_PAGE_STEP);
      void loadHistoryTranscript(entry);
    }
  }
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
    ['说明', rec.read_only ? rec.resume_block_reason : ''],
  ].filter(([, value]) => value !== '' && value !== null && value !== undefined);
  $('#historyMeta').innerHTML = `<dl class="kv-list">${rows
    .map(([key, value]) => `<dt>${escapeHtml(key)}</dt><dd>${key === '工作目录' ? `<code>${escapeHtml(String(value))}</code>` : escapeHtml(String(value))}</dd>`)
    .join('')}</dl>`;
}

/** 恢复会话 is disabled with the 不可恢复 reason, and absent from a record that is only for reading. */
function updateHistoryActions(rec) {
  const resumeBtn = $('#historyResumeBtn');
  const deleteBtn = $('#historyDeleteBtn');
  if (!resumeBtn || !deleteBtn) return;
  const resumable = rec?.resumable === true;
  resumeBtn.hidden = rec?.read_only === true;
  const reason = rec?.resume_block_reason || '该会话不可恢复';
  resumeBtn.disabled = !resumable;
  resumeBtn.title = resumable ? '恢复该会话（沿用同一个会话 ID）' : reason;
  // A Hub that can delete a record also says who is in charge of it.
  deleteBtn.hidden = rec?.archived !== true || rec.read_only === true || typeof rec.needs_takeover !== 'boolean';
  const copyBtn = $('#historyCopyFinalBtn');
  if (copyBtn) copyBtn.disabled = !historyFinalText;
}

// ------------------------------------------------------------ 终端记录 (archive)
async function loadHistoryScrollback() {
  const id = historyRecordId;
  const signal = historyRead?.signal;
  if (!id || !signal || signal.aborted || historyScrollbackLoading) return;
  if (historyScrollback) {
    renderHistoryScrollback(historyScrollback);
    return;
  }
  const host = $('#historyTermHost');
  host.innerHTML = '<div class="term-loading"><span class="spinner"></span>正在加载终端记录…</div>';
  try {
    historyScrollbackLoading = true;
    const record = await startArchiveGet(signal, () => hubApi.archiveScrollback(id, signal));
    if (signal.aborted || historyRecordId !== id) return;
    historyScrollback = record;
    if (historyView === 'terminal') renderHistoryScrollback(record);
  } catch (err) {
    if (signal.aborted || historyRecordId !== id || historyView !== 'terminal') return;
    host.innerHTML = `<div class="history-pre is-error">加载失败：${escapeHtml(err.message)}</div>`;
  } finally {
    if (!signal.aborted) historyScrollbackLoading = false;
  }
}

function fitHistory() {
  if (historyView !== 'terminal') return;
  try { historyTerm?.fit?.fit(); } catch { /* not measurable yet */ }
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
  requestAnimationFrame(() => { if (historyTerm?.term === term) fitHistory(); });
  return historyTerm;
}

function renderHistoryScrollback({ text, plain, truncated }) {
  // Plain text has no control sequences left to replay. Without xterm the raw text is still readable.
  const t = plain ? null : ensureHistoryTerminal();
  if (!t) {
    const note = truncated ? '（只保留了最后一部分终端内容）\n\n' : '';
    $('#historyTermHost').innerHTML = `<pre class="history-pre" tabindex="0" aria-label="终端记录">${escapeHtml(note + (text || '（没有终端记录）'))}</pre>`;
    return;
  }
  t.term.reset();
  t.term.write(withResumeGap(text || '\r\n\x1b[90m（没有终端记录）\x1b[0m\r\n', t.term.rows));
  requestAnimationFrame(() => { if (historyTerm === t) fitHistory(); });
}

// ------------------------------------------------------------- record actions
async function resumeSession(id, button) {
  if (!id || historyRec?.read_only) return;
  // Resuming starts a turn, and a turn needs something to do: send the reader to the message box.
  const box = $('#historyComposerMount textarea');
  if (box) {
    box.focus();
    snackbar({ message: '写下要继续做什么，发送后会恢复这个会话' });
    return;
  }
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
