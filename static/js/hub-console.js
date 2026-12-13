// Console entry point and the bridge between the Wave 1 shell and the legacy controls.
import { hubApi } from './hub-api.js';
import {
  state, prefs, savePrefs, on, setHubConnected, getActiveSessionCount,
  bindSessionStore, syncLegacySessions, emit,
} from './console-state.js';
import { $, $$, initModalSystem } from './ui-kit.js';
import { createGetBudget, createHttpThemeMirror, createThemeController, hubConnectionState, mountWave0, mountWave1, setConsoleTheme } from '../dist/wave0.mjs';
import {
  initSessionWorkspace, createTranscriptUiState, mountTranscript, openArchive, closeArchive,
  sendSteerMessage, clearSessionDraft,
} from './session-workspace.js';

let wave;
let pendingOpenSessionId = new URL(location.href).searchParams.get('session');
const fleet = $('#fleetRailMount');
const fleetToggle = $('.tb-fleet-toggle');
const endpoint = hubApi.mcpEndpointUrl();

function setFleetCollapsed(collapsed) {
  fleet.hidden = collapsed;
  fleetToggle.setAttribute('aria-expanded', String(!collapsed));
  if (prefs.fleetCollapsed !== collapsed) savePrefs({ fleetCollapsed: collapsed });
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

function setConnected(ok) {
  if (state.hubConnected === ok && ok !== null) return;
  $('#connDot').dataset.state = ok === null ? 'pending' : ok ? 'ok' : 'error';
  const label = ok === null ? '正在连接 MCP' : ok ? 'MCP 已连接' : 'MCP 连接已断开';
  $('.tb-conn').title = `${label} · ${endpoint}`;
  const notice = $('#connBanner');
  notice.hidden = ok === true;
  notice.dataset.tone = ok === false ? 'danger' : 'pending';
  if (ok === true) notice.replaceChildren();
  else notice.replaceChildren(spriteIcon(ok === false ? 'alert' : 'info'),
    ok === false ? '与 Hub 的连接已断开，正在重试…' : '正在连接 Hub…');
  setHubConnected(ok);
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
  wave.openTab(id);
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
  'toggle-fleet': () => setFleetCollapsed(!fleet.hidden),
  'open-settings': () => wave.openSettings(),
  'open-mcp': () => wave.openSettings('mcp'),
  'open-search': () => wave.openPalette(),
};

function init() {
  setFleetCollapsed(prefs.fleetCollapsed);
  setConnected(null);
  initSessionWorkspace((record) => wave?.setArchiveRecord(record),
    (signal, start) => wave.startArchiveGet(signal, start));
  const getBudget = createGetBudget();
  const fetchImpl = (url, init) => init?.method === 'GET'
    ? getBudget(init.signal ?? new AbortController().signal, () => fetch(url, init))
    : fetch(url, init);
  const theme = createThemeController({ mirror: createHttpThemeMirror({ fetchImpl }) });
  setConsoleTheme(theme);
  const { updateController } = mountWave0({
    client: { kind: 'desktop' }, getActiveSessionCount, fetchImpl, theme,
    onOpenUpdateSettings: () => wave.openSettings('update'),
  });

  wave = mountWave1({
    api: { ...hubApi, deleteSession: hubApi.terminateSession },
    adapters: {
      createTranscriptUiState, mountTranscript, openArchive, closeArchive,
      cancelSession: hubApi.terminateSession,
    },
    onSendMessage: sendSteerMessage,
    onClearDraft: clearSessionDraft,
    getBudget, updateController, theme,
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
