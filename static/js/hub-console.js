// Console entry point and the bridge between the Wave 1 shell and the legacy controls.
import { consoleLimits, desktopFetch, hubApi, needsHubToken, setHubToken, watchSessions } from './hub-api.js';
import {
  state, prefs, savePrefs, on, setHubConnected, getActiveSessionCount,
  bindSessionStore, syncLegacySessions, emit,
} from './console-state.js';
import { $, $$, initModalSystem } from './ui-kit.js';
import {
  createGetBudget, createHttpThemeMirror, createThemeController, hubConnectionState, mountWave0, mountWave1, setConsoleTheme,
} from '../dist/wave0.mjs';
import {
  initSessionWorkspace, createTranscriptUiState, mountTranscript, openArchive, closeArchive,
  sendSteerMessage, clearSessionDraft,
} from './session-workspace.js';

let wave;
let updateController;
let linkedId = null;
let tokenNeeded = false;
let tokenReason = '';
let pendingOpenSessionId = new URL(location.href).searchParams.get('session');
const fleet = $('#fleetRailMount');
const fleetToggle = $('.tb-fleet-toggle');
const endpoint = hubApi.mcpEndpointUrl();

/** On a narrow window the rail lies over the session, so it starts closed there. */
const railCovers = window.matchMedia?.('(max-width: 560px)');

function setFleetCollapsed(collapsed) {
  fleet.hidden = collapsed;
  fleetToggle.setAttribute('aria-expanded', String(!collapsed));
  emit('layout:resized');
}

function spriteIcon(name) {
  const namespace = 'http://www.w3.org/2000/svg';
  const svg = document.createElementNS(namespace, 'svg');
  svg.setAttribute('class', 'icon');
  svg.setAttribute('aria-hidden', 'true');
  const use = document.createElementNS(namespace, 'use');
  use.setAttribute('href', `#i-${name}`);
  svg.appendChild(use);
  return svg;
}

/** Shown in the connection banner while the Hub refuses this page. The token stays in memory. */
function tokenForm() {
  const form = document.createElement('form');
  form.className = 'conn-token';
  const input = document.createElement('input');
  Object.assign(input, {
    type: 'password', required: true, autocomplete: 'off', spellcheck: false, placeholder: '访问凭据',
  });
  input.setAttribute('aria-label', '访问凭据');
  const button = document.createElement('button');
  button.className = 'btn btn-sm';
  button.textContent = '连接';
  form.append(input, button);
  form.addEventListener('submit', (event) => {
    event.preventDefault();
    setHubToken(input.value);
    input.value = '';
    void wave.store.refreshSessions();
  });
  return form;
}

/** Left to the person, who may have unsent text to copy first. */
function reloadButton() {
  const button = document.createElement('button');
  button.type = 'button';
  button.className = 'btn btn-sm conn-reload';
  button.textContent = '重新载入';
  button.addEventListener('click', () => location.reload());
  return button;
}

/** Follows the outcome of every list read, which is the one request this page always makes. */
function setAuthorized(ok, { message: reason = '', code } = {}) {
  if (ok === !tokenNeeded && reason === tokenReason) return;
  tokenNeeded = !ok;
  tokenReason = reason;
  const notice = $('#connBanner');
  if (ok) {
    state.hubConnected = undefined;
    setConnected(null);
    void wave?.primeCatalog();
    void updateController?.refresh();
    return;
  }
  notice.hidden = false;
  notice.dataset.tone = 'pending';
  notice.replaceChildren(spriteIcon('info'), ...(code === 'window_expired' ? [`${reason}。`, reloadButton()]
    : [`${reason}，输入后只在本页使用，刷新页面需要重新输入。`, tokenForm()]));
}

async function listSessions() {
  try {
    const snapshot = await hubApi.listSessions();
    setAuthorized(true);
    return snapshot;
  } catch (error) {
    if (needsHubToken(error)) setAuthorized(false, error);
    throw error;
  }
}

function setConnected(ok) {
  if (state.hubConnected === ok && ok !== null) return;
  $('#connDot').dataset.state = ok === null ? 'pending' : ok ? 'ok' : 'error';
  const label = ok === null ? '正在连接 MCP' : ok ? 'MCP 已连接' : 'MCP 连接已断开';
  $('.tb-conn').title = `${label} · ${endpoint}`;
  setHubConnected(ok);
  if (tokenNeeded) return;
  const notice = $('#connBanner');
  notice.hidden = ok === true;
  notice.dataset.tone = ok === false ? 'danger' : 'pending';
  if (ok === true) notice.replaceChildren();
  else notice.replaceChildren(spriteIcon(ok === false ? 'alert' : 'info'),
    ok === false ? '与 Hub 的连接已断开，正在重试…' : '正在连接 Hub…');
}

function syncShell(snapshot) {
  if (prefs.fleetWidth !== snapshot.fleetWidth || !document.documentElement.style.getPropertyValue('--fleet-w')) {
    document.documentElement.style.setProperty('--fleet-w', `${snapshot.fleetWidth}px`);
    if (prefs.fleetWidth !== snapshot.fleetWidth) savePrefs({ fleetWidth: snapshot.fleetWidth });
  }
  for (const button of $$('.tb-view [data-view]')) {
    button.setAttribute('aria-pressed', String(button.dataset.view === snapshot.viewMode));
  }
  // One shared rule with the settings' MCP block: a single 503 on the 2 s poll is a hiccup, not a
  // disconnect, so the dot and the banner only change when that rule really changes its answer.
  const connection = hubConnectionState(snapshot);
  const next = connection === 'connected' ? true : connection === 'disconnected' ? false : null;
  if (next !== state.hubConnected) setConnected(next);
  emit('layout:resized');
}

function openDeepLink() {
  if (!wave || !pendingOpenSessionId || !state.sessionsLoaded) return;
  const id = pendingOpenSessionId;
  pendingOpenSessionId = null;
  void openLinked(id);
}

/** A link may name any session: an open one gets its tab, a filed one its record, as from the list. */
async function openLinked(id) {
  linkedId = id;
  let row;
  try {
    row = await hubApi.getSessionDetail(id);
  } catch { /* the tab says that there is no such session */ }
  if (linkedId !== id) return;
  if (row?.archived) wave.openArchive(id);
  else wave.openTab(id);
}

window.openHubSession = (id) => {
  const sessionId = String(id || '').trim();
  if (!sessionId) return;
  try {
    const url = new URL(location.href);
    url.searchParams.set('session', sessionId);
    history.replaceState(null, '', url);
  } catch { /* history unavailable */ }
  pendingOpenSessionId = sessionId;
  openDeepLink();
  void wave?.store.refreshSessions();
};

const commands = {
  'toggle-fleet': () => {
    setFleetCollapsed(!fleet.hidden);
    if (!railCovers?.matches) savePrefs({ fleetCollapsed: fleet.hidden });
  },
  'open-settings': () => wave.openSettings(),
  'open-mcp': () => wave.openSettings('mcp'),
  'open-search': () => wave.openPalette(),
};

function init() {
  const syncFleet = () => setFleetCollapsed(railCovers?.matches || prefs.fleetCollapsed);
  syncFleet();
  railCovers?.addEventListener?.('change', syncFleet);
  setConnected(null);
  initSessionWorkspace((record) => wave?.setArchiveRecord(record),
    (signal, start) => wave.startArchiveGet(signal, start));
  const getBudget = createGetBudget();
  // The desktop shell answers these in its own window. In a browser they are 404: the theme stays
  // local to this page and there is no update control.
  const theme = createThemeController({ mirror: createHttpThemeMirror({ fetchImpl: desktopFetch }) });
  setConsoleTheme(theme);
  ({ updateController } = mountWave0({
    getActiveSessionCount, theme, fetchImpl: desktopFetch,
    onOpenUpdateSettings: () => wave.openSettings('update'),
  }));

  wave = mountWave1({
    api: { ...hubApi, listSessions, deleteSession: hubApi.terminateSession },
    adapters: {
      createTranscriptUiState, mountTranscript, openArchive, closeArchive,
      cancelSession: hubApi.terminateSession,
    },
    onSendMessage: sendSteerMessage,
    onClearDraft: clearSessionDraft,
    getBudget, theme, updateController, limits: consoleLimits,
    storage: window.localStorage,
    syncLegacy(snapshot) {
      syncLegacySessions(snapshot);
      openDeepLink();
    },
    onShellChange: syncShell,
    revealFleet: () => setFleetCollapsed(false),
  });
  bindSessionStore(wave.store);
  openDeepLink();
  initModalSystem();

  watchSessions(() => { void wave.store.refreshSessions(); });
  on('sessions:refresh-request', wave.store.refreshSessions);
  document.addEventListener('click', (event) => {
    const command = event.target.closest('[data-cmd]');
    if (command) commands[command.dataset.cmd]?.(command);
  });
  for (const button of $$('.tb-view [data-view]')) {
    button.addEventListener('click', () => wave.store.setViewMode(button.dataset.view));
  }
}

init();
