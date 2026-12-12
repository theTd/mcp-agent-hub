// Console entry point and the bridge between the Wave 1 shell and the legacy controls.
import { hubApi } from './hub-api.js';
import {
  state, prefs, savePrefs, on, setHubConnected, reloadProfiles, getActiveSessionCount,
  bindSessionStore, syncLegacySessions, emit,
} from './console-state.js';
import { $, $$, banner, copyText, openModal, closeModal, registerModal, initModalSystem } from './ui-kit.js';
import { mountWave0, mountWave1 } from '../dist/wave0.mjs';
import { initSessionLauncher, openLauncher, closeLauncher, launchSession } from './session-launcher.js';
import {
  initSessionWorkspace, createTranscriptUiState, mountTranscript, openArchive, closeArchive,
  sendSteerMessage, clearSessionDraft,
} from './session-workspace.js';
import { initProfileManager, openProfileManager } from './profile-manager.js';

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
  $('#endpointChip').title = ok === false ? '与 Hub 的连接已断开 · MCP 接入指南' : 'MCP 接入指南';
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
  state.activeSessionId = snapshot.splitSlots[snapshot.activeSlot];
  for (const button of $$('.tb-view [data-view]')) {
    button.setAttribute('aria-pressed', String(button.dataset.view === snapshot.viewMode));
  }
  if (snapshot.error) setConnected(false);
  else if (snapshot.fetchedAt !== null) setConnected(true);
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
  'open-settings': () => openProfileManager(),
  'open-mcp-guide': () => openModal('mcpModal'),
  'copy-target': (element) => copyText($(element.dataset.target)?.textContent ?? '', element, '已复制'),
};

function init() {
  $('#endpointUrl').textContent = endpoint;
  $('#mcpConfigSnippet').textContent = JSON.stringify(
    { mcpServers: { 'subagent-hub': { type: 'http', url: endpoint } } }, null, 2,
  );
  setFleetCollapsed(prefs.fleetCollapsed);
  setConnected(null);
  initSessionLauncher();
  initSessionWorkspace((record) => wave?.setArchiveRecord(record),
    (signal, start) => wave.startArchiveGet(signal, start));
  initProfileManager();
  mountWave0({ client: { kind: 'desktop' }, getActiveSessionCount });

  wave = mountWave1({
    api: { ...hubApi, deleteSession: hubApi.terminateSession },
    adapters: {
      createTranscriptUiState, mountTranscript, openArchive, closeArchive,
      cancelSession: hubApi.terminateSession,
    },
    onSendMessage: sendSteerMessage,
    onClearDraft: clearSessionDraft,
    launcher: {
      modal: { open: openModal, close: closeModal, register: registerModal },
      onOpen: openLauncher, onClose: closeLauncher, submit: launchSession,
    },
    storage: window.localStorage,
    syncLegacy(snapshot) {
      syncLegacySessions(snapshot);
      openDeepLink();
    },
    onShellChange: syncShell,
    openSettings: commands['open-settings'],
    revealFleet: () => setFleetCollapsed(false),
  });
  bindSessionStore(wave.store);
  openDeepLink();
  // The Wave 1 capture handler offers Escape to the existing modal system first.
  initModalSystem();

  on('sessions:refresh-request', wave.store.refreshSessions);
  document.addEventListener('click', (event) => {
    const command = event.target.closest('[data-cmd]');
    if (command) commands[command.dataset.cmd]?.(command);
  });
  for (const button of $$('.tb-view [data-view]')) {
    button.addEventListener('click', () => wave.store.setViewMode(button.dataset.view));
  }

  const loadProfiles = () => reloadProfiles(false).catch((error) => banner({
    id: 'profiles-load',
    tone: 'danger',
    message: `加载 Profile 失败：${error.message}`,
    action: { label: '重试', run: loadProfiles },
  }));
  void loadProfiles();
}

init();
