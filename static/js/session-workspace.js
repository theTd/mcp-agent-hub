// Session list in the sidebar plus the terminal / web GUI panes in the workspace.
import { hubApi, errorText } from './hub-api.js';
import { state, on, emit, setActiveSession, removeSession, upsertSession } from './console-state.js';
import {
  $, $$, escapeHtml, icon, formatDuration, shortPath, banner, snackbar, confirmDialog, setBusy,
  openModal, closeModal, registerModal, copyText, formatWhen, morph,
} from './ui-kit.js';
import { readTerminalTheme } from '../dist/wave0.mjs';
import { statusLabel, statusTone, endReasonLabel } from './session-status-text.js';
import {
  isLive, isQueued, engineKey, profileLabel, sessionTitle, formatRuntimeHms, cwdBase, modelLine,
  bypassBadgeHtml, reviewerBadgeHtml, reviewerStatusKey, activityText, idleText, pendingQuestionText,
  queueText, queuePositionText, queueGroup,
} from './session-card-fields.js';
import { createTranscriptView, createTranscriptUiState } from './transcript-view.js';

const HISTORY_MODAL = 'historyModal';
const REVIEW_HISTORY_MODAL = 'reviewHistoryModal';
const REVIEWER_ENGINES = new Set(['omp', 'agy', 'doubao', 'claude', 'codex', 'kimi']);
const reviewerUpdates = new Set();
let reviewHistoryRequest = 0;
const ARCHIVE_PAGE_SIZE = 50;
const QUICK_KEYS = {
  enter: { text: '\r', label: '⏎', title: '发送 Enter' },
  yes: { text: 'y\r', label: 'y⏎', title: '发送 y + Enter（确认）' },
  esc: { text: '\x1b', label: 'Esc', title: '发送 Esc' },
  interrupt: { text: '\x03', label: '^C', title: '发送 Ctrl+C（中断）' },
};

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
  clearTimeout(t.replayTimer);
  const pending = t.replayChunks.join('').replace(OSC_COLOR_QUERY_RE, '');
  t.replayChunks = [];
  t.replayPending = false;
  if (!pending) {
    t.replaying = false;
    if (t.sessionId) scheduleFit(t.sessionId);
    return;
  }
  t.term.write(withResumeGap(pending, t.term.rows), () => {
    t.replaying = false;
    if (t.sessionId) scheduleFit(t.sessionId);
  });
}

// xterm paints into a canvas, so its palette must be opaque: `readTerminalTheme()` reads the live
// `--term-*` values from tokens.css (and falls back to the same constants when the sheet is absent).
// It runs per terminal, so a theme flip only has to repaint the ones already open.

const cards = new Map(); // session_id -> { el, sig }
const archiveRows = new Map(); // session_id -> { el, sig } for the 归档 list (R7 keeps scroll + focus)
const panes = new Map(); // session_id -> { el, head, body, refs, headSig, mounted }
const terminals = new Map(); // session_id -> { term, fit, ws, host, ro, opened, disposed, wsOpen }
const transcriptViews = new Map(); // session_id -> { mode, data, version, fullAt, loading, limit, ui, controller }
const TRANSCRIPT_PAGE = 80;
const TRANSCRIPT_PAGE_STEP = 120;
const TRANSCRIPT_MAX = 400;
// Visible transcripts are polled this often; a poll that finds nothing new costs the hub almost
// nothing (the answer is { unchanged: true }), so the pace sets the delay, not the load.
const TRANSCRIPT_POLL_MS = 250;
// A full transcript is fetched at least this often anyway, as a safety net.
const TRANSCRIPT_FULL_REFRESH_MS = 10000;

let sessionsMode = 'live'; // 'live' | 'history'
let historyRecordId = null;
let historyRec = null;

// 归档 (archive spec §7): paged 50 at a time, filtered by the search box, newest first.
// A queued session is an admitted-but-not-started launch, never an archived record, so it is kept
// out of the archive list even if a stale row with that status slips in.
let archiveItems = [];
let archiveTotal = 0; // total matching the current query (paging needs it)
let archiveGrandTotal = 0; // unfiltered archive size, mirrors state.archiveTotal when known
let archiveQuery = '';
let archiveLoading = false;
let archiveLoaded = false;
let archiveSearchTimer = 0;
let historyScrollbackText = null;
let historyTerm = null; // { term, host } read-only xterm inside the record modal
let historyView = 'transcript'; // the record modal shows 'transcript' or 'terminal'
let historyTranscript = null; // { id, ui, controller, data, limit, loading } of the record modal
let historyFinalText = ''; // what 复制最终回复 copies

export function initSessionWorkspace() {
  $('#sessionList').addEventListener('click', onSessionListClick);
  $('#sessionList').addEventListener('keydown', onSessionListKeydown);
  $('#gridContainer').addEventListener('click', onWorkspaceClick);
  $('#gridContainer').addEventListener('dblclick', onWorkspaceDblClick);
  $$('[data-session-tab]').forEach((tab) => tab.addEventListener('click', () => setSessionsMode(tab.dataset.sessionTab)));
  $('#historyModal').addEventListener('click', onHistoryModalClick);
  // A theme flip repaints every open terminal in place: xterm owns its colours on a canvas, so the
  // palette has to be handed to it again rather than read from CSS at paint time.
  document.documentElement.addEventListener('hub:themechange', () => {
    const palette = readTerminalTheme();
    for (const t of terminals.values()) {
      if (!t?.term) continue;
      t.term.options.theme = palette.theme;
      t.term.options.minimumContrastRatio = palette.minimumContrastRatio;
    }
    if (historyTerm?.term) {
      historyTerm.term.options.theme = palette.theme;
      historyTerm.term.options.minimumContrastRatio = palette.minimumContrastRatio;
    }
  });
  $('#archiveSearch').addEventListener('input', (ev) => {
    clearTimeout(archiveSearchTimer);
    archiveSearchTimer = setTimeout(() => {
      archiveQuery = ev.target.value.trim();
      loadArchive(true);
    }, 250);
  });
  $('#archiveSearch').addEventListener('keydown', (ev) => {
    if (ev.key !== 'Enter') return;
    ev.preventDefault();
    clearTimeout(archiveSearchTimer);
    archiveQuery = ev.target.value.trim();
    loadArchive(true);
  });
  registerModal(REVIEW_HISTORY_MODAL, { afterClose: () => { reviewHistoryRequest++; } });
  registerModal(HISTORY_MODAL, {
    afterClose: () => {
      historyRecordId = null;
      historyScrollbackText = null;
      historyFinalText = '';
      disposeHistoryTranscript();
      setHistoryView('transcript');
      disposeHistoryTerminal();
      $('#historyTermHost').innerHTML = '';
    },
  });

  on('sessions:changed', () => {
    renderAll();
    // A poll that reports a different archive size (a session was archived, resumed or deleted)
    // refreshes page one; paging itself is never reset by a poll.
    if (sessionsMode === 'history' && !archiveLoading && !archiveQuery
        && state.archiveTotal !== archiveGrandTotal) {
      loadArchive(true, { quiet: true });
    }
  });
  on('session:activated', () => {
    renderAll();
    focusActiveSession();
  });
  on('layout:changed', renderWorkspace);
  on('layout:resized', scheduleFitAll);
  on('session:open', openSessionOrHistory);
  // The session board (会话总览) asks through the bus; it never reaches into the panes itself.
  on('session:close-request', (id) => closeSession(id));
  on('session:focus-request', onFocusRequest);
  on('board:changed', (open) => {
    if (open) return;
    scheduleFitAll(); // the panes were hidden under the board: their terminals need a fit
    refreshVisibleTranscripts();
  });
  on('history:open', openHistoryRecord);
  window.addEventListener('resize', scheduleFitAll);
  window.addEventListener('focus', scheduleFitAll);
  document.fonts?.ready?.then(() => scheduleFitAll()).catch(() => {});
  if (window.ResizeObserver) {
    const gridRo = new ResizeObserver(() => scheduleFitAll());
    gridRo.observe($('#gridContainer'));
    const historyHost = $('#historyTermHost');
    if (historyHost) {
      const historyRo = new ResizeObserver(() => {
        if (historyTerm?.fit && historyView === 'terminal') {
          try { historyTerm.fit.fit(); } catch { /* ignore */ }
        }
      });
      historyRo.observe(historyHost);
    }
  }
  setInterval(tickSessionDurations, 1000);
  setInterval(refreshVisibleTranscripts, TRANSCRIPT_POLL_MS);
  // Alt+↑ / Alt+↓ also works while the terminal has focus (capture phase sees it first).
  document.addEventListener('keydown', onGlobalKeydown, true);
  renderAll();
}

export function setSessionsMode(mode) {
  sessionsMode = mode === 'history' ? 'history' : 'live';
  if (sessionsMode === 'history') {
    archiveQuery = $('#archiveSearch').value.trim();
    loadArchive(true);
  }
  renderSessionList();
}

function renderAll() {
  disposeGoneSessions();
  renderSessionList();
  renderWorkspace();
}

// ---------------------------------------------------------- session shapes

function tickSessionDurations() {
  if (sessionsMode !== 'live' || document.hidden) return;
  for (const s of state.sessions) {
    const card = cards.get(s.session_id);
    if (!card) continue;
    const durEl = card.el.querySelector('[data-ref="duration"]');
    if (durEl) durEl.textContent = formatRuntimeHms(s);
  }
}

function orderedSessions() {
  return [...state.sessions].reverse(); // newest first
}

function archiveEntries() {
  return archiveItems.filter((rec) => !isQueued(rec));
}

// A14: every archive load carries a sequence number. A page or a query that started earlier must
// never paint its rows over a newer query - the newest request wins and the rest are dropped.
// (The old code returned early while a load was in flight, so a query typed during one was lost.)
let archiveReqSeq = 0;

/** Archive spec §6: one page of the hub's archive, newest first, optionally filtered by q. */
async function loadArchive(reset = true, { quiet = false } = {}) {
  const seq = ++archiveReqSeq;
  const query = archiveQuery;
  const offset = reset ? 0 : archiveItems.length;
  archiveLoading = true;
  try {
    const data = await hubApi.listArchive({ limit: ARCHIVE_PAGE_SIZE, offset, q: query });
    if (seq !== archiveReqSeq) return; // a newer query or page already won
    const items = Array.isArray(data.sessions) ? data.sessions : [];
    archiveItems = reset ? items : archiveItems.concat(items);
    archiveTotal = Number(data.total) || 0;
    // The badge shows the unfiltered archive size; only an unfiltered load may update it here,
    // otherwise a running search would fight the 2.5 s poll over the same number.
    if (!query) archiveGrandTotal = archiveTotal;
    archiveLoaded = true;
    renderSessionList();
  } catch (err) {
    if (seq !== archiveReqSeq) return;
    if (!quiet) {
      banner({
        id: 'archive-load',
        tone: 'danger',
        message: `加载归档失败：${err.message}`,
        action: { label: '重试', run: () => { void loadArchive(true); } },
      });
    }
  } finally {
    if (seq === archiveReqSeq) archiveLoading = false;
  }
}

// ------------------------------------------------------------- session list
function renderSessionList() {
  const list = $('#sessionList');
  $('#liveCount').textContent = String(state.sessions.length);
  $('#historyCount').textContent = String(state.archiveTotal || 0);
  $('#archiveSearch').hidden = sessionsMode !== 'history';
  $$('[data-session-tab]').forEach((tab) =>
    tab.setAttribute('aria-pressed', String(tab.dataset.sessionTab === sessionsMode)));
  const waiting = state.sessions.filter((s) => s.status === 'waiting_parent').length;
  const queued = state.sessions.filter(isQueued).length;
  // 进行中 counts every listed session; the queued ones get their own note so the total never
  // reads as "that many processes are running".
  const bits = [];
  if (queued) bits.push(`<span class="queue-count">${queued} 个排队中</span>`);
  if (waiting) bits.push(`<span class="warn">${waiting} 个待回复</span>`);
  $('#sessionSummary').innerHTML = bits.join('<span class="dot-sep"></span>');
  const liveTab = $('[data-session-tab="live"]');
  if (liveTab) liveTab.title = queued ? `含 ${queued} 个排队中（尚未启动）` : '';

  if (sessionsMode === 'history') {
    renderArchiveList(list);
    return;
  }

  const ordered = orderedSessions();
  if (!ordered.length) {
    list.innerHTML = state.sessionsLoaded ? '<div class="list-empty">暂无会话</div>' : '';
    cards.clear();
    return;
  }
  list.querySelector('.list-empty')?.remove();
  // Coming back from 归档: the list holds archive rows, not cards.
  if (list.querySelector('.history-item')) {
    list.innerHTML = '';
    archiveRows.clear();
  }

  ordered.forEach((s, index) => {
    let card = cards.get(s.session_id);
    if (!card) {
      const el = document.createElement('div');
      el.className = 'session-card';
      el.dataset.id = s.session_id;
      el.tabIndex = 0;
      el.setAttribute('role', 'option');
      card = { el, sig: '' };
      cards.set(s.session_id, card);
    }
    const sig = [
      sessionTitle(s), s.status, s.process_alive, s.engine, s.kind,
      s.effective_model, s.effective_thinking_level, s.cwd, s.high_risk_approval,
      reviewerStatusKey(s), s.pending_interaction?.waiting_on,
      // Queue position and channel are baked into the card, so a move in line must rebuild it.
      isQueued(s) ? `${s.queue?.position ?? ''}|${queueGroup(s)}` : '',
    ].join('|');
    if (sig !== card.sig) {
      card.el.innerHTML = sessionCardHtml(s);
      card.sig = sig;
    }
    card.el.setAttribute('aria-selected', String(s.session_id === state.activeSessionId));
    card.el.querySelector('[data-ref="activity"]').textContent = isQueued(s) ? queueText(s) : activityText(s);
    card.el.querySelector('[data-ref="idle"]').textContent = idleText(s);
    const durEl = card.el.querySelector('[data-ref="duration"]');
    if (durEl) durEl.textContent = formatRuntimeHms(s);
    if (list.children[index] !== card.el) list.insertBefore(card.el, list.children[index] || null);
  });
}

/** Model · thinking on its own meta line so it stays readable (V-2). */
function modelMetaHtml(s) {
  const model = modelLine(s);
  return model ? `<span class="sc-meta-model" title="${escapeHtml(model)}">${escapeHtml(model)}</span>` : '';
}

/** Runtime duration (fixed xx:xx:xx) + folder + short id on the line below the model (V-2). */
function pathMetaHtml(s) {
  const bits = [
    `<span class="sc-meta-duration" data-ref="duration" title="运行时长">${escapeHtml(formatRuntimeHms(s))}</span>`,
  ];
  const folder = cwdBase(s.cwd);
  if (folder) bits.push(`<span class="sc-meta-text" title="${escapeHtml(s.cwd || '')}">${icon('folder', 'icon-xs')}${escapeHtml(folder)}</span>`);
  const tail = String(s.session_id || '').slice(-6);
  if (tail) bits.push(`<span class="sc-meta-id" title="${escapeHtml(s.session_id || '')}">${escapeHtml(tail)}</span>`);
  return bits.join('<span class="dot-sep"></span>');
}

function sessionCardHtml(s) {
  const live = isLive(s);
  const queued = isQueued(s);
  const path = pathMetaHtml(s);
  const group = queued ? queueGroup(s) : '';
  const closeTitle = queued ? '取消启动' : (live ? '终止会话' : '移除');
  return `
    <div class="sc-row">
      <span class="status-dot" data-status="${escapeHtml(s.status)}" title="${escapeHtml(statusLabel(s.status, s.pending_interaction))}"></span>
      <span class="sc-title" title="${escapeHtml(sessionTitle(s))}">${escapeHtml(sessionTitle(s))}</span>
      <button type="button" class="icon-btn sm danger sc-close" data-action="close"
        title="${closeTitle}" aria-label="${closeTitle}">${icon('x')}</button>
    </div>
    <div class="sc-activity" data-ref="activity"></div>
    <div class="sc-meta">
      <span class="engine-badge" data-engine="${escapeHtml(engineKey(s))}">${escapeHtml(engineKey(s))}</span>
      ${group ? `<span class="queue-tag" title="模型分组 ${escapeHtml(group)}">${escapeHtml(group)}</span>` : ''}
      ${bypassBadgeHtml(s)}
      ${reviewerBadgeHtml(s)}
      <span class="status-text" data-tone="${statusTone(s.status)}">${escapeHtml(statusLabel(s.status, s.pending_interaction))}</span>
      ${modelMetaHtml(s)}
      <span data-ref="idle"></span>
    </div>
    ${path ? `<div class="sc-meta sc-meta-sub">${path}</div>` : ''}`;
}

function archiveSignature(entries) {
  return entries.map((rec) => [
    rec.session_id, sessionTitle(rec), rec.status, rec.end_reason, rec.exit_code,
    rec.ended_at || rec.archived_at || rec.created_at,
    rec.effective_model, rec.effective_thinking_level, rec.resumable, rec.resume_block_reason,
  ].join('|')).join('\n');
}

let archiveSig = '';

function renderArchiveList(list) {
  const entries = archiveEntries();
  const sig = archiveSignature(entries) + `#${archiveTotal}#${archiveQuery}#${archiveLoaded}`;
  // R7: a poll that renders the same records must not rebuild the list — that is what threw away
  // the scroll position and the focused row every 2.5 s.
  if (sig === archiveSig && list.querySelector('.history-item, .list-empty')) {
    syncArchiveMore(list);
    return;
  }
  archiveSig = sig;
  if (!entries.length) {
    list.innerHTML = archiveLoaded
      ? `<div class="list-empty">${archiveQuery ? '没有匹配的归档会话' : '暂无归档会话'}</div>`
      : '<div class="list-empty">加载中…</div>';
    archiveRows.clear();
    return;
  }
  list.querySelector('.list-empty')?.remove();
  if (list.querySelector('.session-card')) {
    list.innerHTML = '';
    archiveRows.clear();
  }
  entries.forEach((rec, index) => {
    let row = archiveRows.get(rec.session_id);
    if (!row) {
      const el = document.createElement('div');
      el.className = 'history-item';
      el.dataset.id = rec.session_id;
      el.tabIndex = 0;
      el.setAttribute('role', 'option');
      el.innerHTML = archiveItemHtml(rec);
      row = { el, sig: archiveSignature([rec]) };
      archiveRows.set(rec.session_id, row);
    } else {
      const rowSig = archiveSignature([rec]);
      if (row.sig !== rowSig) {
        row.el.innerHTML = archiveItemHtml(rec);
        row.sig = rowSig;
      }
    }
    if (list.children[index] !== row.el) list.insertBefore(row.el, list.children[index] || null);
  });
  const keep = new Set(entries.map((rec) => rec.session_id));
  for (const [id, row] of archiveRows) {
    if (keep.has(id)) continue;
    row.el.remove();
    archiveRows.delete(id);
  }
  syncArchiveMore(list);
}

/** The 「加载更多」 button is part of the list, after the last rendered record. */
function syncArchiveMore(list) {
  let more = list.querySelector('.archive-more');
  if (archiveItems.length >= archiveTotal) {
    more?.remove();
    return;
  }
  if (!more) {
    more = document.createElement('button');
    more.type = 'button';
    more.className = 'btn archive-more';
    more.dataset.action = 'archive-more';
    more.textContent = '加载更多';
    list.appendChild(more);
  } else if (more !== list.lastElementChild) {
    list.appendChild(more);
  }
}

function archiveItemHtml(rec) {
  const model = rec.model_line
    || [rec.effective_model, rec.effective_thinking_level].filter(Boolean).join(' · ');
  const when = formatWhen(rec.ended_at || rec.archived_at || rec.created_at);
  const reason = endReasonLabel(rec.end_reason) || statusLabel(rec.status);
  const resumable = rec.resumable === true;
  const tagTitle = resumable ? '可恢复：恢复后沿用同一个会话 ID 与原来的对话' : (rec.resume_block_reason || '该会话不可恢复');
  return `
      <div class="hi-row">
        <span class="status-dot" data-status="${escapeHtml(rec.end_reason || rec.status || '')}"></span>
        <span class="hi-title" title="${escapeHtml(sessionTitle(rec))}">${escapeHtml(sessionTitle(rec))}</span>
        <span class="hi-tag ${resumable ? 'is-ok' : 'is-no'}" title="${escapeHtml(tagTitle)}">${resumable ? '可恢复' : '不可恢复'}</span>
      </div>
      <div class="hi-meta">
        <span class="status-text" data-tone="${statusTone(rec.end_reason || rec.status)}">${escapeHtml(reason || '已结束')}</span>
        ${when ? `<span class="dot-sep"></span><span>结束 ${escapeHtml(when)}</span>` : ''}
        ${model ? `<span class="dot-sep"></span><span class="hi-model" title="${escapeHtml(model)}">${escapeHtml(model)}</span>` : ''}
      </div>`;
}

async function onSessionListClick(ev) {
  if (sessionsMode === 'history') {
    if (ev.target.closest('.archive-more')) {
      loadArchive(false);
      return;
    }
    const item = ev.target.closest('.history-item');
    if (item) openHistoryRecord(item.dataset.id);
    return;
  }
  const card = ev.target.closest('.session-card');
  if (!card) return;
  if (ev.target.closest('[data-action="close"]')) {
    ev.stopPropagation();
    await closeSession(card.dataset.id);
    return;
  }
  if (state.activeSessionId === card.dataset.id) focusActiveSession();
  else setActiveSession(card.dataset.id);
}

function onSessionListKeydown(ev) {
  if (sessionsMode === 'history') {
    const item = ev.target.closest('.history-item');
    if (!item || ev.target !== item) return;
    if (ev.key === 'Enter' || ev.key === ' ') {
      ev.preventDefault();
      openHistoryRecord(item.dataset.id);
    }
    return;
  }
  const card = ev.target.closest('.session-card');
  if (!card || ev.target !== card) return;
  if (ev.key === 'Enter' || ev.key === ' ') {
    ev.preventDefault();
    setActiveSession(card.dataset.id);
    focusActiveSession();
  } else if (ev.key === 'ArrowDown' || ev.key === 'ArrowUp') {
    ev.preventDefault();
    const next = ev.key === 'ArrowDown' ? card.nextElementSibling : card.previousElementSibling;
    next?.focus();
  } else if (ev.key === 'Delete') {
    ev.preventDefault();
    closeSession(card.dataset.id);
  }
}

// ---------------------------------------------------------------- workspace
function visibleSessions() {
  return state.layoutMode === 'single'
    ? state.sessions.filter((s) => s.session_id === state.activeSessionId)
    : state.sessions;
}

/**
 * R15: a pane created lazily goes to its newest-first slot — before the first existing pane of an
 * older session — while panes that are already attached are never moved.
 */
function insertPaneInOrder(grid, paneEl, sessionId) {
  const ranked = new Map(orderedSessions().map((s, index) => [s.session_id, index]));
  const rank = ranked.get(sessionId);
  if (rank === undefined) {
    grid.insertBefore(paneEl, grid.firstChild);
    return;
  }
  for (const child of grid.children) {
    if (!child.classList.contains('pane') || !child.dataset.id) continue;
    const childRank = ranked.get(child.dataset.id);
    if (childRank === undefined || childRank > rank) {
      grid.insertBefore(paneEl, child);
      return;
    }
  }
  grid.appendChild(paneEl);
}

function renderWorkspace() {
  const grid = $('#gridContainer');
  grid.className = `grid ${state.layoutMode === 'single' ? 'grid-single' : 'grid-matrix'}`;
  const visible = visibleSessions();
  const visibleIds = new Set(visible.map((s) => s.session_id));

  // Hidden panes stay in the DOM (display:none): detaching would reload web GUI iframes.
  for (const [id, pane] of panes) {
    if (!visibleIds.has(id)) {
      pane.el.hidden = true;
    }
  }

  const placeholder = grid.querySelector('.empty-state, .loading-state');
  if (!visible.length) {
    const html = state.sessionsLoaded ? emptyStateHtml() : loadingStateHtml();
    if (!placeholder || placeholder.dataset.kind !== (state.sessionsLoaded ? 'empty' : 'loading')) {
      placeholder?.remove();
      grid.insertAdjacentHTML('beforeend', html);
    }
    return;
  }
  placeholder?.remove();

  // Walking oldest → newest and prepending keeps the DOM in newest-first order while
  // never moving a pane that is already attached (moving an iframe reloads it).
  for (const s of [...orderedSessions()].reverse()) {
    const isVisible = visibleIds.has(s.session_id);
    let pane = panes.get(s.session_id);
    if (!pane) {
      if (!isVisible) continue; // panes (and their terminals) are created lazily on first view
      pane = createPane(s);
      panes.set(s.session_id, pane);
    }
    const wasHidden = pane.el.hidden;
    pane.el.hidden = !isVisible;
    updatePane(pane, s);
    // A hidden pane loses its scroll offset; put the transcript back where the reader left it.
    if (isVisible && wasHidden && pane.mounted) transcriptViews.get(s.session_id)?.controller?.reveal();
    if (!pane.el.isConnected) insertPaneInOrder(grid, pane.el, s.session_id);
    // Queued sessions show a queue panel instead of a terminal; when the hub admits one the body is
    // swapped for the real one, and the terminal is only then requested.
    const kind = isQueued(s) ? 'queued' : 'session';
    if (isVisible && (!pane.mounted || pane.bodyKind !== kind)) {
      mountPaneBody(pane, s);
      pane.mounted = true;
    }
  }
  scheduleFitAll();
}

function loadingStateHtml() {
  return `<div class="loading-state" data-kind="loading"><span class="spinner"></span>正在连接 Hub…</div>`;
}

function emptyStateHtml() {
  return `
    <div class="empty-state" data-kind="empty">
      <div class="empty-illus">${icon('terminal', 'icon-xl')}</div>
      <h2 class="empty-title">还没有运行中的 Sub-Agent</h2>
      <p class="empty-desc">展开左侧「启动 Sub-Agent」选择 Profile 后启动，或让任意 MCP 客户端调用 <code>spawn_subagent</code>。</p>
      <div class="empty-actions">
        <button type="button" class="btn btn-primary" data-cmd="focus-launcher">${icon('play')}启动 Sub-Agent</button>
        <button type="button" class="btn" data-cmd="open-mcp-guide">${icon('plug')}MCP 接入指南</button>
      </div>
    </div>`;
}

function createPane(s) {
  const el = document.createElement('section');
  el.className = 'pane';
  el.dataset.id = s.session_id;
  el.innerHTML = `
    <header class="pane-head" data-ref="head"></header>
    <div class="pane-body" data-ref="body"></div>
    <footer class="pane-foot">
      <span class="pf-status"><span class="status-dot" data-ref="dot"></span><span class="status-text" data-ref="status"></span></span>
      <span class="pf-step" data-ref="step"></span>
      <span class="pf-activity" data-ref="activity"></span>
      <span class="pf-cwd" data-ref="cwd">${icon('folder', 'icon-xs')}<span></span></span>
      <span class="pf-idle" data-ref="idle"></span>
    </footer>`;
  const ref = (name) => el.querySelector(`[data-ref="${name}"]`);
  return {
    el,
    head: ref('head'),
    body: ref('body'),
    refs: {
      dot: ref('dot'), status: ref('status'), step: ref('step'),
      activity: ref('activity'), cwd: ref('cwd'), idle: ref('idle'),
    },
    headSig: '',
    mounted: false,
    // 'queued' | 'session' | null; syncQueuedPanel only repaints while this is 'queued'.
    bodyKind: null,
    queueSig: null,
  };
}

function paneHeadHtml(s) {
  const live = isLive(s);
  const queued = isQueued(s);
  const reviewerSupported = s.kind === 'tui' && REVIEWER_ENGINES.has(engineKey(s));
  const reviewerRequested = s.approval_reviewer_status?.requested === true;
  const wsOpen = !!terminals.get(s.session_id)?.wsOpen;
  const view = transcriptViews.get(s.session_id)?.mode || 'transcript';
  const keys = Object.entries(QUICK_KEYS).map(([key, k]) => {
    const enabled = live && wsOpen;
    const title = enabled ? k.title : '终端未连接';
    return `<button type="button" data-action="key" data-key="${key}" title="${escapeHtml(title)}" ${enabled ? '' : 'disabled'}>${k.label}</button>`;
  }).join('');
  const closeTitle = queued ? '取消启动' : (live ? '终止会话' : '移除');
  return `
    <div class="pane-title">
      <span class="engine-badge" data-engine="${escapeHtml(engineKey(s))}">${escapeHtml(engineKey(s))}</span>
      <strong title="${escapeHtml(sessionTitle(s))}">${escapeHtml(sessionTitle(s))}</strong>
      ${bypassBadgeHtml(s)}
      ${reviewerBadgeHtml(s)}
      ${pillsHtml(s)}
      ${queued ? `<span class="queue-tag" title="排队中：轮到时自动启动">排队中</span>` : ''}
    </div>
    <div class="pane-actions">
      ${reviewerSupported && live && !queued ? `<button type="button" class="btn btn-ghost btn-sm" data-action="reviewer-toggle" aria-pressed="${reviewerRequested}">Hub 审批代理 ${reviewerRequested ? '开' : '关'}</button>` : ''}
      ${reviewerSupported && !queued ? '<button type="button" class="btn btn-ghost btn-sm" data-action="reviewer-history">审批记录</button>' : ''}
      ${queued ? '' : `<div class="view-switch" role="group" aria-label="会话视图">
        <button type="button" data-action="view" data-view="transcript" aria-pressed="${view === 'transcript'}" title="结构化记录：消息、工具调用与审批（默认）">记录</button>
        <button type="button" data-action="view" data-view="tui" aria-pressed="${view === 'tui'}" title="原始 TUI 终端画面">TUI</button>
      </div>`}
      ${!queued && view === 'tui' ? `<div class="key-group" role="group" aria-label="快捷按键">${keys}</div>` : ''}
      ${state.layoutMode === 'matrix'
        ? `<button type="button" class="icon-btn sm" data-action="focus-single" title="在单窗口视图中打开（或双击标题栏）" aria-label="在单窗口视图中打开">${icon('maximize')}</button>`
        : ''}
      ${queued
        ? `<button type="button" class="btn btn-ghost btn-sm btn-danger-text" data-action="cancel-queue" title="从队列中移除，不再自动启动">${icon('x', 'icon-sm')}<span class="btn-label">取消启动</span></button>`
        : live ? '' : `<button type="button" class="btn btn-sm" data-action="resume" title="恢复这个会话（沿用同一个会话 ID）">${icon('play', 'icon-sm')}<span class="btn-label">恢复</span></button>`}
      <button type="button" class="icon-btn sm danger" data-action="close" title="${closeTitle}" aria-label="${closeTitle}">${icon('x')}</button>
    </div>`;
}

function pillsHtml(s) {
  const model = s.effective_model ? `<span class="pill pill-model" title="模型">${escapeHtml(s.effective_model)}</span>` : '';
  const effort = s.effective_thinking_level
    ? `<span class="pill pill-effort" title="思考等级">${icon('gauge')}${escapeHtml(s.effective_thinking_level)}</span>`
    : '';
  return model + effort;
}

function updatePane(pane, s) {
  const sig = [
    state.layoutMode, sessionTitle(s), s.status, s.process_alive, s.kind, s.engine,
    s.effective_model, s.effective_thinking_level, s.high_risk_approval, reviewerStatusKey(s),
    terminals.get(s.session_id)?.wsOpen ? '1' : '0', transcriptViews.get(s.session_id)?.mode || 'transcript',
  ].join('|');
  if (sig !== pane.headSig) {
    pane.head.innerHTML = paneHeadHtml(s);
    pane.headSig = sig;
  }
  pane.el.dataset.status = s.status;
  pane.el.classList.toggle('focused', s.session_id === state.activeSessionId);
  pane.refs.dot.dataset.status = s.status;
  pane.refs.status.textContent = statusLabel(s.status, s.pending_interaction);
  pane.refs.status.dataset.tone = statusTone(s.status);
  pane.refs.step.textContent = s.step_count ? `第 ${s.step_count} 步` : '';
  pane.refs.activity.textContent = activityText(s);
  pane.refs.activity.title = activityText(s);
  pane.refs.cwd.hidden = !s.cwd;
  pane.refs.cwd.title = s.cwd || '';
  pane.refs.cwd.querySelector('span').textContent = shortPath(s.cwd);
  // A queued session has no process, so "空闲 N 秒" would be a lie; the panel says where it stands.
  pane.refs.idle.textContent = isQueued(s) ? '' : `空闲 ${formatDuration(s.idle_seconds)}`;
  syncQueuedPanel(pane, s);
  updateWaitingBanner(pane, s);
}

function updateWaitingBanner(pane, s) {
  // In the transcript view the question sits in the transcript's own reply dock.
  const transcriptShown = (transcriptViews.get(s.session_id)?.mode || 'transcript') === 'transcript';
  const waiting = s.status === 'waiting_parent' && !transcriptShown;
  let banner = pane.el.querySelector('.pane-banner');
  if (!waiting) {
    banner?.remove();
    return;
  }
  const question = pendingQuestionText(s);
  if (!banner) {
    banner = document.createElement('div');
    banner.className = 'pane-banner';
    banner.innerHTML = `
      <span class="pb-icon">${icon('message')}</span>
      <div class="pb-text"><div class="pb-title">等待主 Agent 回复</div><div class="pb-question"></div></div>
      <button type="button" class="icon-btn sm" data-action="copy-question" title="复制问题">${icon('copy')}</button>`;
    pane.el.insertBefore(banner, pane.body);
  }
  banner.querySelector('.pb-question').textContent = question;
  banner.dataset.question = question;
}

function transcriptState(sessionId) {
  let view = transcriptViews.get(sessionId);
  if (!view) {
    view = {
      mode: 'transcript', data: null, version: null, fullAt: 0, loading: false, queued: false,
      limit: TRANSCRIPT_PAGE, ui: createTranscriptUiState(), controller: null,
    };
    transcriptViews.set(sessionId, view);
  }
  return view;
}

function setPaneView(sessionId, mode) {
  const view = transcriptState(sessionId);
  const session = state.sessions.find((item) => item.session_id === sessionId);
  view.mode = mode === 'tui' ? 'tui' : 'transcript';
  const pane = panes.get(sessionId);
  if (pane) {
    pane.headSig = '';
    if (session) updatePane(pane, session);
    applyPaneView(pane, sessionId);
  }
  if (view.mode === 'transcript') refreshTranscript(sessionId, true);
}

function applyPaneView(pane, sessionId) {
  const view = transcriptState(sessionId);
  const transcript = pane.body.querySelector('[data-ref="transcript"]');
  const alternate = pane.body.querySelector('[data-ref="alternate"]');
  if (!transcript) return;
  transcript.hidden = view.mode !== 'transcript';
  if (alternate) alternate.hidden = view.mode === 'transcript';
  if (view.mode === 'tui') scheduleFit(sessionId);
  else view.controller?.reveal();
}

function refreshVisibleTranscripts() {
  // Nothing in the workspace is visible under the session board; its transcripts wait.
  if (document.hidden || state.sessionListView === 'board') return;
  for (const session of visibleSessions()) {
    // A queued session has no transcript yet (its pane is the queue panel): polling it would cost
    // one request every 250 ms for an answer that cannot change.
    if (isQueued(session)) continue;
    if ((transcriptViews.get(session.session_id)?.mode || 'transcript') === 'transcript') {
      refreshTranscript(session.session_id);
    }
  }
}

function mountTranscript(pane, s) {
  const view = transcriptState(s.session_id);
  const host = pane.body.querySelector('[data-ref="transcript"]');
  view.controller?.dispose();
  view.controller = createTranscriptView(host, view.ui, {
    onRespond: (body, trigger) => respondFromTranscript(s.session_id, body, trigger),
    onLoadMore: () => {
      view.limit = Math.min(TRANSCRIPT_MAX, view.limit + TRANSCRIPT_PAGE_STEP);
      refreshTranscript(s.session_id, true);
    },
    onRetry: () => refreshTranscript(s.session_id, true),
    onSend: (text) => sendFromTranscript(s.session_id, text),
  });
  if (view.data) view.controller.update(view.data);
  refreshTranscript(s.session_id, true);
}

async function refreshTranscript(sessionId, force = false) {
  const view = transcriptState(sessionId);
  if (view.mode !== 'transcript' && !force) return;
  if (view.loading) {
    // A forced refresh (load earlier, a reply, a view switch) must not be lost to a poll in flight.
    if (force) view.queued = true;
    return;
  }
  view.loading = true;
  // A forced refresh, or one past the safety interval, asks for the whole transcript.
  const since = !force && view.version && Date.now() - view.fullAt < TRANSCRIPT_FULL_REFRESH_MS ? view.version : '';
  let changed = true;
  try {
    const res = (await hubApi.transcript(sessionId, view.limit, since)) || { entries: [] };
    if (res.unchanged) {
      // Nothing new; only a refresh error shown since the last full answer goes away.
      changed = Boolean(view.data?.error);
      if (changed) view.data = { ...view.data, error: undefined };
    } else {
      view.data = res;
      view.version = res.version || null;
      view.fullAt = Date.now();
      noteTranscriptStatus(sessionId, res.status);
    }
  } catch (err) {
    // A session can disappear between the session poll and this request: keep the last readable
    // transcript and say that the refresh failed.
    view.data = { ...(view.data || { entries: [] }), error: err.message || String(err) };
  } finally {
    view.loading = false;
  }
  if (changed) view.controller?.update(view.data);
  if (view.queued && transcriptViews.get(sessionId) === view) {
    view.queued = false;
    refreshTranscript(sessionId, true);
  }
}

/** The pane header comes from the slower session list: refresh it when the transcript is ahead. */
function noteTranscriptStatus(sessionId, status) {
  const session = state.sessions.find((item) => item.session_id === sessionId);
  if (session && status && session.status !== status) emit('sessions:refresh-request');
}

/** The transcript's message box: `{ ok, error? }` for the view, which keeps the text on failure. */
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

async function sendFromTranscript(id, text) {
  const result = await sendMessage(id, text);
  if (result.res?.resumed) snackbar({ message: '会话已恢复，消息已发送', tone: 'success', durationMs: 2_200 });
  refreshTranscript(id, true);
  return result;
}

async function respondFromTranscript(id, body, trigger) {
  setBusy(trigger, true);
  try {
    await hubApi.respondInteraction(id, body);
    morph(trigger, { state: 'success', text: '已发送', timeoutMs: 1_400 });
    emit('sessions:refresh-request');
    await refreshTranscript(id, true);
    return true;
  } catch (err) {
    banner({ id: `respond-${id}`, tone: 'danger', message: `发送失败：${err.message}` });
    return false;
  } finally {
    setBusy(trigger, false);
  }
}

function mountPaneBody(pane, s) {
  if (isQueued(s)) {
    // No terminal and no terminal-ticket: a queued session has no process to attach to yet, so
    // opening it must never open a WebSocket. The panel explains the wait instead.
    pane.body.innerHTML = queuedPanelHtml(s);
    pane.bodyKind = 'queued';
    pane.queueSig = queuedPanelSig(s);
    return;
  }
  pane.body.innerHTML = `
    <div class="transcript-slot" data-ref="transcript"></div>
    <div class="term-slot" data-ref="alternate"></div>`;
  pane.bodyKind = 'session';
  // P0: the queued → live handoff ends on the real terminal body. Clearing the queue signature keeps
  // this pane's state honest: the body it holds now is the live one, not whatever the queue panel
  // last painted, so a later queue render can never be skipped as "already up to date".
  pane.queueSig = null;
  attachTerminal(s.session_id, pane.body.querySelector('[data-ref="alternate"]'));
  mountTranscript(pane, s);
  applyPaneView(pane, s.session_id);
}

/** `活跃 1 / 2，排队 2`; "" when the hub reported none of the three numbers. */
function occupancyText(limit, active, queued) {
  if (limit === undefined && !Number.isFinite(active) && !Number.isFinite(queued)) return '';
  const activeText = Number.isFinite(active) ? String(active) : '0';
  // `null` is "unlimited"; a missing field is unknown and simply not printed.
  const limitText = limit === null ? '不限' : (Number.isFinite(limit) ? String(limit) : '');
  const queuedText = Number.isFinite(queued) && queued > 0 ? `，排队 ${queued}` : '';
  return limitText ? `活跃 ${activeText} / ${limitText}${queuedText}` : `活跃 ${activeText}${queuedText}`;
}

function queuedPanelSig(s) {
  return JSON.stringify([queueText(s), queueGroup(s), s.queue || null]);
}

function queuedPanelHtml(s) {
  const q = s.queue && typeof s.queue === 'object' ? s.queue : {};
  const engine = q.engine || s.engine || '';
  const group = queueGroup(s);
  const rows = [];
  const position = queuePositionText(s);
  if (position) rows.push(['队列位置', position]);
  if (engine) rows.push(['引擎', engine]);
  if (group) rows.push(['模型分组', group]);
  const engineOccupancy = occupancyText(q.engine_limit, q.engine_active, q.engine_queued);
  if (engineOccupancy) rows.push(['引擎占用', engineOccupancy]);
  const groupOccupancy = occupancyText(q.group_limit, q.group_active, q.group_queued);
  if (groupOccupancy) rows.push(['分组占用', groupOccupancy]);
  if (Number.isFinite(Number(q.ahead))) rows.push(['前方', `${Number(q.ahead)} 个`]);
  if (Number.isFinite(Number(q.queued_at)) && Number(q.queued_at) > 0) rows.push(['排队开始', formatWhen(Number(q.queued_at))]);
  return `
    <div class="pane-queue-wrap">
      <div class="pane-queue">
        <div class="pq-head">
          <span class="status-dot" data-status="queued"></span>
          <strong>${escapeHtml(queueText(s))}</strong>
          ${group ? `<span class="queue-tag" title="模型分组 ${escapeHtml(group)}">${escapeHtml(group)}</span>` : ''}
        </div>
        <p class="pq-sub">引擎并发已占满，这张排队已登记：轮到它时会自动启动，排队期间不连接终端、不占用模型额度。</p>
        ${rows.length ? `<dl class="kv-list pq-facts">${rows.map(([key, value]) =>
          `<dt>${escapeHtml(key)}</dt><dd>${escapeHtml(String(value))}</dd>`).join('')}</dl>` : ''}
        <div class="pq-actions">
          <button type="button" class="btn btn-ghost btn-sm btn-danger-text" data-action="cancel-queue">取消启动</button>
        </div>
      </div>
    </div>`;
}

/**
 * The queue panel follows the poll (position, ahead, caps) without touching anything else.
 * P0: it may only repaint a pane that is actually showing the queue panel. `updatePane` runs on every
 * poll and on every terminal event (activity text, ws open/close), so a live pane whose
 * `current_activity` changed would otherwise have its xterm and transcript DOM replaced by this HTML.
 */
function syncQueuedPanel(pane, s) {
  if (!pane.mounted || !isQueued(s) || pane.bodyKind !== 'queued') return;
  const sig = queuedPanelSig(s);
  if (pane.queueSig === sig) return;
  pane.queueSig = sig;
  pane.body.innerHTML = queuedPanelHtml(s);
}

function disposeGoneSessions() {
  const alive = new Set(state.sessions.map((s) => s.session_id));
  for (const [id, t] of terminals) {
    if (alive.has(id)) continue;
    t.disposed = true;
    clearTimeout(t.retryTimer);
    t.ro.disconnect();
    try { t.ws.close(); } catch { /* already closed */ }
    try { t.term.dispose(); } catch { /* already disposed */ }
    t.host.remove();
    terminals.delete(id);
  }
  for (const [id, pane] of panes) {
    if (alive.has(id)) continue;
    pane.el.remove();
    panes.delete(id);
  }
  for (const [id, view] of [...transcriptViews]) {
    if (alive.has(id)) continue;
    view.controller?.dispose();
    transcriptViews.delete(id);
  }
  for (const [id, card] of cards) {
    if (alive.has(id)) continue;
    card.el.remove();
    cards.delete(id);
  }
}

// ---------------------------------------------------------------- terminals
function createTerminal(sessionId) {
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
    lastSentCols: 0, lastSentRows: 0, lastSentLayoutMode: '', sendResize: null,
  };
  const sendResize = (force = false) => {
    if (!t.opened || t.ws?.readyState !== WebSocket.OPEN) return;
    const cols = term.cols;
    const rows = term.rows;
    if (!Number.isFinite(cols) || !Number.isFinite(rows) || cols < 2 || rows < 2) return;
    const propagate = state.layoutMode === 'single';
    if (!force && t.lastSentCols === cols && t.lastSentRows === rows && t.lastSentLayoutMode === state.layoutMode) {
      return;
    }
    t.lastSentCols = cols;
    t.lastSentRows = rows;
    t.lastSentLayoutMode = state.layoutMode;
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
    const attempt = ++attemptSeq;
    clearTimeout(t.retryTimer);
    let ticket;
    try {
      ticket = await hubApi.terminalTicket(sessionId);
    } catch (err) {
      if (t.disposed || attempt !== attemptSeq) return;
      if (err?.status === 404) {
        // A closed pane, not a hub restart: refresh what the sidebar believes, then say it once.
        refreshPaneHead(sessionId);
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
      // The server replays the whole history on every connect, so start from a clean screen.
      if (t.retries > 0) term.reset();
      t.retries = 0;
      t.wsOpen = true;
      t.lastSentCols = 0;
      t.lastSentRows = 0;
      t.lastSentLayoutMode = '';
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
      refreshPaneHead(sessionId);
    };
    ws.onmessage = (ev) => {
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
      if (t.ws !== ws) return;
      t.wsOpen = false;
      refreshPaneHead(sessionId);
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
  term.onResize(sendResize);
  connect();

  t.ro = new ResizeObserver(() => scheduleFit(sessionId));
  t.ro.observe(host);
  terminals.set(sessionId, t);
  return t;
}

function refreshPaneHead(sessionId) {
  const pane = panes.get(sessionId);
  const session = state.sessions.find((x) => x.session_id === sessionId);
  if (pane && session) updatePane(pane, session);
}

function attachTerminal(sessionId, container) {
  const t = terminals.get(sessionId) || createTerminal(sessionId);
  container.appendChild(t.host);
  if (!t.opened) {
    t.term.open(t.host);
    t.opened = true;
  }
  scheduleFit(sessionId);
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

/** The board opened a session: focus it, or its reply box when the tile's 去回复 was used. */
function onFocusRequest({ id, reply } = {}) {
  if (!id || id !== state.activeSessionId) return;
  if (reply) focusReplyBox(id);
  else focusActiveSession();
}

// A pane mounts and loads its transcript asynchronously, so the reply box may not exist yet.
function focusReplyBox(id, triesLeft = 20) {
  if (id !== state.activeSessionId) return;
  const pane = panes.get(id);
  const visible = (el) => el && !el.disabled && el.offsetParent !== null;
  const reply = pane?.el.querySelector('[data-ref="reply"]');
  const compose = pane?.el.querySelector('[data-ref="compose-input"]');
  const input = visible(reply) ? reply : visible(compose) ? compose : null;
  if (input) {
    if (state.layoutMode === 'matrix') pane.el.scrollIntoView({ block: 'nearest' });
    input.focus();
    return;
  }
  if (triesLeft > 0) setTimeout(() => focusReplyBox(id, triesLeft - 1), 100);
  else focusActiveSession(); // TUI view: there is no reply box, the terminal takes the answer
}

function focusActiveSession() {
  const id = state.activeSessionId;
  const pane = panes.get(id);
  if (pane && state.layoutMode === 'matrix') pane.el.scrollIntoView({ block: 'nearest' });
  requestAnimationFrame(() => terminals.get(id)?.term.focus());
}

function onGlobalKeydown(ev) {
  if (!ev.altKey || (ev.key !== 'ArrowUp' && ev.key !== 'ArrowDown')) return;
  if (document.querySelector('.modal-backdrop:not([hidden])')) return;
  const ordered = orderedSessions();
  if (!ordered.length) return;
  ev.preventDefault();
  ev.stopPropagation();
  const delta = ev.key === 'ArrowDown' ? 1 : -1;
  const index = ordered.findIndex((s) => s.session_id === state.activeSessionId);
  let nextIndex;
  if (index < 0) nextIndex = delta > 0 ? 0 : ordered.length - 1;
  else nextIndex = Math.min(ordered.length - 1, Math.max(0, index + delta));
  if (nextIndex !== index) setActiveSession(ordered[nextIndex].session_id);
}

// ------------------------------------------------------------- pane actions
async function onWorkspaceClick(ev) {
  const paneEl = ev.target.closest('.pane');
  if (!paneEl) return;
  const id = paneEl.dataset.id;
  if (state.activeSessionId !== id) {
    state.activeSessionId = id;
    renderSessionList();
    for (const [pid, pane] of panes) pane.el.classList.toggle('focused', pid === id);
  }
  const action = ev.target.closest('[data-action]');
  if (!action) return;
  switch (action.dataset.action) {
    case 'reviewer-toggle':
      await toggleSessionReviewer(id, action);
      break;
    case 'reviewer-history':
      await openReviewerHistory(id);
      break;
    case 'view':
      setPaneView(id, action.dataset.view);
      break;
    case 'key':
      sendKey(id, action.dataset.key);
      break;
    case 'resume':
      await resumeSession(id, action);
      break;
    case 'close':
      await closeSession(id);
      break;
    case 'cancel-queue':
      await closeSession(id);
      break;
    case 'focus-single':
      openInSingleView(id);
      break;
    case 'copy-question': {
      const question = paneEl.querySelector('.pane-banner')?.dataset.question || '';
      if (question) copyText(question, action, '已复制问题');
      break;
    }
    default:
      break;
  }
}

async function toggleSessionReviewer(id, button) {
  if (reviewerUpdates.has(id)) return;
  reviewerUpdates.add(id);
  setBusy(button, true);
  try {
    const result = await hubApi.setSessionApprovalReviewer(id, {
      enabled: button.getAttribute('aria-pressed') !== 'true',
    });
    const current = state.sessions.find((session) => session.session_id === id);
    if (current) upsertSession({ ...current, ...result });
    emit('sessions:refresh-request');
  } catch (err) {
    banner({ id: `reviewer-toggle-${id}`, tone: 'danger', message: errorText(err) });
  } finally {
    reviewerUpdates.delete(id);
    setBusy(button, false);
  }
}

async function openReviewerHistory(id) {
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

function onWorkspaceDblClick(ev) {
  if (state.layoutMode !== 'matrix' || ev.target.closest('button')) return;
  const head = ev.target.closest('.pane-head');
  if (head) openInSingleView(head.closest('.pane').dataset.id);
}

function openInSingleView(id) {
  setActiveSession(id);
  emit('layout:set', 'single');
  focusActiveSession();
}

/** Quick keys go through the pane's PTY WebSocket, never through the REST /input route. */
function sendKey(id, key) {
  const k = QUICK_KEYS[key];
  if (!k) return;
  const t = terminals.get(id);
  if (!t || t.ws?.readyState !== WebSocket.OPEN) {
    banner({
      id: `terminal-offline-${id}`,
      tone: 'warning',
      message: '终端未连接，无法发送按键',
      autoClearMs: 4_000,
    });
    return;
  }
  t.ws.send(JSON.stringify({ type: 'input', data: k.text }));
  t.term.focus();
}

async function closeSession(id) {
  const s = state.sessions.find((x) => x.session_id === id);
  if (!s) return;
  const queued = isQueued(s);
  const live = isLive(s);
  const label = profileLabel(s);
  // 取消启动 is the queue's own delete: nothing is running, so there is nothing to confirm.
  if (queued) {
    try {
      const res = await hubApi.terminateSession(id);
      removeSession(id);
      emit('sessions:refresh-request');
      snackbar({
        message: res?.cancelled === false ? `已移除 ${label}` : `已取消排队 ${label}`,
        tone: 'success',
        durationMs: 2_200,
      });
    } catch (err) {
      banner({ id: `cancel-queue-${id}`, tone: 'danger', message: `取消排队失败：${errorText(err)}` });
    }
    return;
  }
  if (live) {
    const ok = await confirmDialog({
      title: '终止这个会话？',
      message: `「${label}」仍在运行。终止后进程会被结束，未完成的任务将中断。`,
      confirmText: '终止会话',
      danger: true,
    });
    if (!ok) return;
  }
  try {
    await hubApi.terminateSession(id);
    removeSession(id);
    emit('sessions:refresh-request');
    // Removing an ended session archives it (spec §5); refresh the archive so it appears there.
    if (sessionsMode === 'history') setTimeout(() => loadArchive(true, { quiet: true }), 250);
    snackbar({ message: live ? `已终止 ${label}` : `已移除 ${label}`, tone: 'success', durationMs: 2_000 });
  } catch (err) {
    banner({ id: `session-close-${id}`, tone: 'danger', message: `关闭失败：${err.message}` });
  }
}

// ------------------------------------------------------------ history record
function openSessionOrHistory(id) {
  if (!id) return;
  const session = state.sessions.find((s) => s.session_id === id);
  const queued = !!session && isQueued(session);
  // S1: a session still in the live list but with no live process opens its record, not a dead pane.
  // A queued one is the exception: it still becomes a session, so it opens its queue panel instead.
  if (session && (isLive(session) || queued)) {
    $$('.modal-backdrop:not([hidden])').forEach((el) => {
      if (el.id) closeModal(el.id, { force: true });
    });
    if (sessionsMode !== 'live') setSessionsMode('live');
    if (state.layoutMode === 'matrix') emit('layout:set', 'single');
    setActiveSession(id);
    requestAnimationFrame(() => {
      cards.get(id)?.el?.scrollIntoView({ block: 'nearest' });
      // No terminal exists for a queued session, so focus lands on its queue panel instead.
      if (queued) panes.get(id)?.el?.scrollIntoView({ block: 'nearest' });
      else focusActiveSession();
    });
    return;
  }
  openHistoryRecord(id);
}

function findHistoryRecord(id) {
  return archiveItems.find((r) => r.session_id === id)
    || state.persistedSessions.find((r) => r.session_id === id)
    || state.sessions.find((s) => s.session_id === id)
    || { session_id: id };
}

function openHistoryRecord(id) {
  if (!id) return;
  historyRecordId = id;
  historyScrollbackText = null;
  historyRec = findHistoryRecord(id);
  historyFinalText = '';
  disposeHistoryTerminal();
  $('#historyTermHost').innerHTML = '';
  mountHistoryTranscript(id);
  setHistoryView('transcript');
  renderHistoryMeta(historyRec, null);
  updateHistoryActions(historyRec);
  openModal(HISTORY_MODAL);
  loadHistoryRecord(id, historyRec);
}

async function loadHistoryRecord(id, rec) {
  const [finalRes, recRes] = await Promise.allSettled([
    hubApi.sessionFinal(id),
    hubApi.archiveRecord(id),
  ]);
  if (historyRecordId !== id) return;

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
    onRespond: async () => false, // an ended session has no reply card (see loadHistoryTranscript)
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
  if (host) host.innerHTML = '';
}

async function loadHistoryTranscript(entry) {
  if (entry.loading) return;
  entry.loading = true;
  let data;
  try {
    data = (await hubApi.transcript(entry.id, entry.limit)) || { entries: [] };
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
  if (sessionsMode === 'history') setTimeout(() => loadArchive(true, { quiet: true }), 400);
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
  if (!id) return;
  if (historyScrollbackText !== null) {
    renderHistoryScrollback(historyScrollbackText);
    return;
  }
  const host = $('#historyTermHost');
  host.innerHTML = '<div class="term-loading"><span class="spinner"></span>正在加载终端记录…</div>';
  try {
    const text = await hubApi.archiveScrollback(id);
    if (historyRecordId !== id) return;
    historyScrollbackText = text;
    renderHistoryScrollback(text);
  } catch (err) {
    if (historyRecordId !== id) return;
    host.innerHTML = `<div class="history-pre is-error">加载失败：${escapeHtml(err.message)}</div>`;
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
    if (sessionsMode === 'history') setTimeout(() => loadArchive(true, { quiet: true }), 400);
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
    archiveItems = archiveItems.filter((item) => item.session_id !== id);
    archiveTotal = Math.max(0, archiveTotal - 1);
    archiveGrandTotal = Math.max(0, archiveGrandTotal - 1);
    state.archiveTotal = Math.max(0, (state.archiveTotal || 0) - 1);
    archiveSig = '';
    renderSessionList();
    snackbar({ message: '已删除归档记录', tone: 'success' });
    if (sessionsMode === 'history') loadArchive(true, { quiet: true });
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
