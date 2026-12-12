// Shared console state, persisted user preferences and the event bus between console modules.
import { isLive, isQueued } from './session-card-fields.js';

export const state = {
  sessions: [],
  persistedSessions: [],
  sessionsLoaded: false,
  // null = no poll answered yet, true = connected, false = the last poll failed.
  hubConnected: null,
};

// ------------------------------------------------------------------ event bus
const listeners = new Map();

export function on(event, fn) {
  if (!listeners.has(event)) listeners.set(event, new Set());
  listeners.get(event).add(fn);
  return () => listeners.get(event)?.delete(fn);
}

export function emit(event, payload) {
  for (const fn of listeners.get(event) || []) {
    try { fn(payload); } catch (err) { console.error(`[console-state] listener for "${event}" failed`, err); }
  }
}

// ---------------------------------------------------------------- preferences
const PREFS_KEY = 'subAgentHub.console.prefs.v1';
const PREF_DEFAULTS = {
  fleetCollapsed: false,
};

export const prefs = (() => {
  try {
    return { ...PREF_DEFAULTS, ...JSON.parse(localStorage.getItem(PREFS_KEY) || '{}') };
  } catch {
    return { ...PREF_DEFAULTS };
  }
})();

export function savePrefs(patch) {
  Object.assign(prefs, patch);
  try {
    const saved = JSON.parse(localStorage.getItem(PREFS_KEY) || '{}');
    localStorage.setItem(PREFS_KEY, JSON.stringify({ ...saved, ...patch }));
  } catch { /* storage unavailable */ }
}

// ------------------------------------------------------------------- sessions
let sessionStore;

export function bindSessionStore(store) {
  sessionStore = store;
}

export function syncLegacySessions(snapshot) {
  const persisted = new Set(snapshot.persistedSessions);
  state.sessions = snapshot.sessions.filter((session) => !persisted.has(session));
  state.persistedSessions = snapshot.persistedSessions;
  state.sessionsLoaded ||= snapshot.fetchedAt !== null;
}

export function setActiveSession(id) {
  sessionStore?.openSession(id);
}

export function upsertSession(session) {
  sessionStore?.upsertSession(session);
}

export function setHubConnected(ok) {
  state.hubConnected = ok;
}

/**
 * How many sub-agents a restart would interrupt: live processes, never the queued ones that have no
 * process yet. The ready-to-restart callout quotes this number.
 */
export function getActiveSessionCount() {
  return state.sessions.filter((session) => isLive(session) && !isQueued(session)).length;
}
