// REST / WebSocket client for the hub's console API (server.py, section 4).

async function request(method, url, body, { timeoutMs } = {}) {
  const init = { method, headers: {} };
  if (timeoutMs) init.signal = AbortSignal.timeout(timeoutMs);
  if (body !== undefined) {
    init.headers['Content-Type'] = 'application/json';
    init.body = JSON.stringify(body);
  }
  const res = await fetch(url, init);
  const text = await res.text();
  let data = null;
  if (text) {
    try { data = JSON.parse(text); } catch { data = { raw: text }; }
  }
  if (!res.ok) {
    // FastAPI puts the actionable text in `detail`; surface it as the Error message.
    const detail = data?.detail ?? data?.error ?? `${res.status} ${res.statusText}`;
    const err = new Error(typeof detail === 'string' ? detail : JSON.stringify(detail));
    err.status = res.status;
    // The payload rides along: a 409's `capacity` block has to reach whoever explains the refusal.
    err.data = data ?? null;
    // Desktop-update throttling answers 429 with Retry-After; the caller has to say how long.
    const retryAfterHeader = res.headers?.get?.('Retry-After');
    const retryAfter = retryAfterHeader === null || retryAfterHeader === undefined || retryAfterHeader === ''
      ? Number.NaN : Number(retryAfterHeader);
    if (Number.isFinite(retryAfter) && retryAfter >= 0) err.retryAfter = retryAfter;
    throw err;
  }
  return data ?? {};
}

const enc = encodeURIComponent;

/** `3` / `null` as text, for the capacity sentences below. */
function limitText(limit) {
  return Number.isFinite(limit) ? String(limit) : '不限';
}

function countText(value) {
  return Number.isFinite(value) ? String(value) : '?';
}

/** `引擎 omp：活跃 3 / 3，排队 2；分组 google：活跃 2 / 2` — the capacity block as one sentence. */
export function capacityFactsText(capacity) {
  if (!capacity || typeof capacity !== 'object') return '';
  const bits = [];
  if (capacity.engine) {
    const queued = Number.isFinite(capacity.engine_queued) && capacity.engine_queued > 0
      ? `，排队 ${capacity.engine_queued}` : '';
    bits.push(`引擎 ${capacity.engine}：活跃 ${countText(capacity.engine_active)} / ${limitText(capacity.engine_limit)}${queued}`);
  }
  if (capacity.group) {
    const queued = Number.isFinite(capacity.group_queued) && capacity.group_queued > 0
      ? `，排队 ${capacity.group_queued}` : '';
    bits.push(`分组 ${capacity.group}：活跃 ${countText(capacity.group_active)} / ${limitText(capacity.group_limit)}${queued}`);
  }
  return bits.join('；');
}

/**
 * A refusal (409 when an engine or model group is full) turned into one readable sentence:
 * the hub's own `detail` / `message`, followed by the capacity it reported. `capacity` may be
 * absent, in which case the hub's text is already the whole answer.
 */
export function capacityErrorText(err) {
  const payload = err?.data && typeof err.data === 'object' ? err.data : {};
  const capacity = payload.capacity && typeof payload.capacity === 'object' ? payload.capacity : null;
  const raw = payload.detail ?? payload.message;
  let text = '';
  if (typeof raw === 'string') text = raw.trim();
  else if (raw && typeof raw === 'object') text = String(raw.message || raw.detail || '').trim();
  if (!text) text = String(err?.message || '').trim() || '并发已满';
  const facts = capacityFactsText(capacity);
  return facts ? `${text}（${facts}）` : text;
}

/** A concurrency refusal is worth explaining, anything else is just its message. */
export function errorText(err) {
  return err?.status === 409 ? capacityErrorText(err) : String(err?.message || err || '');
}

export const hubApi = {
  listProfiles: (refresh = false) => request('GET', refresh ? '/api/profiles?refresh=true' : '/api/profiles'),
  saveProfile: (profile) => request('POST', '/api/profiles', profile),
  deleteProfile: (id) => request('DELETE', `/api/profiles/${enc(id)}`),
  toggleEngine: (engine, enabled) =>
    request('POST', `/api/engines/${enc(engine)}/toggle`, { enabled }),
  toggleEngineModel: (engine, model, enabled) =>
    request('POST', `/api/engines/${enc(engine)}/models/toggle`, { model, enabled }),
  // One request for "全部启用" / "只保留默认" instead of one request per model.
  toggleEngineModelsBatch: (engine, models, enabled) =>
    request('POST', `/api/engines/${enc(engine)}/models/toggle-batch`, { models, enabled }),
  // Aggregator channels (`google`, `ollama-cloud`, …): one switch for a whole group of models.
  toggleEngineModelGroup: (engine, group, enabled) =>
    request('POST', `/api/engines/${enc(engine)}/model-groups/toggle`, { group, enabled }),
  // Engine and per-channel concurrency caps, counted in active turns; `null` means unlimited.
  setEngineConcurrency: (engine, payload) =>
    request('POST', `/api/engines/${enc(engine)}/concurrency`, payload),
  setModelNote: (engine, model, enabled, note) =>
    request('POST', `/api/engines/${enc(engine)}/models/toggle`, { model, enabled, note }),
  saveRoutingGuide: (text, timeoutMinutes) => request('POST', '/api/routing-guide', {
    global_routing_instructions: text,
    subagent_idle_timeout_minutes: timeoutMinutes,
  }),

  // Hub approval reviewer: the saved document, key status and the fixed-error probe.
  getApprovalReviewerConfig: () => request('GET', '/api/approval-reviewer'),
  saveApprovalReviewerConfig: (payload) => request('PUT', '/api/approval-reviewer', payload),
  testApprovalReviewerConfig: () => request('POST', '/api/approval-reviewer/test', {}),
  setSessionApprovalReviewer: (id, payload) =>
    request('PUT', `/api/sessions/${enc(id)}/approval-reviewer`, payload),
  getSessionApprovalReviews: (id, limit = 50) =>
    request('GET', `/api/sessions/${enc(id)}/approval-reviews?limit=${encodeURIComponent(limit)}`),

  listSessions: () => request('GET', '/api/sessions', undefined, { timeoutMs: 10000 }),
  // Archive spec §6: the 归档 list, one record, its raw scrollback, revive and delete.
  listArchive: ({ limit = 50, offset = 0, q = '' } = {}) => {
    const params = new URLSearchParams({ limit: String(limit), offset: String(offset) });
    if (q) params.set('q', q);
    return request('GET', `/api/archive?${params.toString()}`);
  },
  archiveRecord: (id) => request('GET', `/api/archive/${enc(id)}`),
  archiveScrollback: async (id) => {
    const res = await fetch(`/api/archive/${enc(id)}/scrollback`, { headers: { Accept: 'text/plain' } });
    const text = await res.text();
    if (!res.ok) {
      let detail = `${res.status} ${res.statusText}`;
      try { detail = JSON.parse(text).detail || detail; } catch { /* not JSON */ }
      throw new Error(detail);
    }
    return text;
  },
  resumeSession: (id, text) =>
    request('POST', `/api/sessions/${enc(id)}/resume`, text === undefined ? {} : { text }),
  deleteArchive: (id) => request('DELETE', `/api/archive/${enc(id)}`),
  createSession: (body) => request('POST', '/api/sessions', body),
  launchPreview: (body) => request('POST', '/api/launch-preview', body),
  sendInput: (id, text) => request('POST', `/api/sessions/${enc(id)}/input`, { text }),
  // The transcript's message box: delivered to a live session, or resumes an ended one with it.
  sendMessage: (id, text) => request('POST', `/api/sessions/${enc(id)}/message`, { text }),
  respondInteraction: (id, body) => request('POST', `/api/sessions/${enc(id)}/respond`, body),
  terminateSession: (id) => request('DELETE', `/api/sessions/${enc(id)}`),
  sessionFinal: (id) => request('GET', `/api/sessions/${enc(id)}/final`),
  // Bounded like listSessions: a hung request would otherwise stop this pane's refresh for good.
  // `since` (the last full answer's version) turns an unchanged transcript into { unchanged: true }.
  transcript: (id, limit = 80, since = '') => request('GET', `/api/sessions/${enc(id)}/transcript?limit=${encodeURIComponent(limit)}${since ? `&since=${encodeURIComponent(since)}` : ''}`, undefined, { timeoutMs: 10000 }),


  // The console's terminal socket is served by the terminal core, not by the hub, so the hub only
  // hands out a one-use ticket (§6.4). Bounded like listSessions: a hung ticket must reach the
  // pane's reconnect path instead of stalling the pane forever.
  terminalTicket: (id) => request('GET', `/api/sessions/${enc(id)}/terminal-ticket`, undefined, { timeoutMs: 5000 }),
  mcpEndpointUrl: () => `${location.origin}/mcp`,

  // Desktop update bridge (desktop_update_bridge.py): read the cached status, then queue one
  // console request. The console never restarts anything itself — `prompt` only asks the desktop
  // shell to show its own native confirmation dialog for that exact staged (stage_id, version).
  fetchDesktopUpdateStatus: () => request('GET', '/api/hub/desktop-update', undefined, { timeoutMs: 5000 }),
  requestDesktopUpdateCheck: () =>
    request('POST', '/api/hub/desktop-update/request', { action: 'check' }, { timeoutMs: 5000 }),
  requestDesktopUpdatePrompt: (stageId, version) =>
    request('POST', '/api/hub/desktop-update/request',
      { action: 'prompt', stage_id: stageId, version }, { timeoutMs: 5000 }),
};
