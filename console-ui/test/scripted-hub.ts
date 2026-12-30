/**
 * The composition tests' own Hub client: every console call becomes one plain, observable request,
 * so a test can count, delay or refuse it. It is a test double for the `hubApi` seam and nothing
 * the page ships; the shipped client is covered by `hub-api.test.ts` and `console-v1.test.ts`.
 */
type Options = { signal?: AbortSignal; timeoutMs?: number };

async function request(method: string, url: string, body?: unknown, { signal, timeoutMs }: Options = {}) {
  const limits = [signal, timeoutMs ? AbortSignal.timeout(timeoutMs) : undefined].filter((item) => item !== undefined);
  const res = await fetch(url, {
    method, headers: body === undefined ? {} : { 'Content-Type': 'application/json' },
    ...(limits.length ? { signal: AbortSignal.any(limits) } : {}),
    ...(body === undefined ? {} : { body: JSON.stringify(body) }),
  });
  const data = await res.json().catch(() => null);
  if (res.ok) return data ?? {};
  const text = [data?.message, data?.detail, data?.error].find((value) => typeof value === 'string' && value.trim());
  throw Object.assign(new Error(text ?? `${res.status} ${res.statusText}`), {
    status: res.status, code: data?.code ?? data?.error, data,
  });
}

const enc = encodeURIComponent;
const session = (id: string, path = '') => `/api/sessions/${enc(id)}${path}`;
const get = (url: string, signal?: AbortSignal) => request('GET', url, undefined, { signal });

export const scriptedHub = {
  engineAccounts: (op?: unknown) => request(op ? 'POST' : 'GET', '/api/engine-accounts', op),
  listProfiles: (refresh = false) => get(refresh ? '/api/profiles?refresh=true' : '/api/profiles'),
  rescanProfiles: () => request('POST', '/api/profiles/rescan'),
  saveProfile: (profile: object, { createOnly }: { createOnly?: boolean } = {}) =>
    request('POST', '/api/profiles', createOnly ? { ...profile, create_only: true } : profile),
  deleteProfile: (id: string) => request('DELETE', `/api/profiles/${enc(id)}`),
  toggleEngine: (engine: string, enabled: boolean) => request('POST', `/api/engines/${enc(engine)}/toggle`, { enabled }),
  toggleEngineModel: (engine: string, model: string, enabled: boolean) =>
    request('POST', `/api/engines/${enc(engine)}/models/toggle`, { model, enabled }),
  toggleEngineModelsBatch: (engine: string, models: string[], enabled: boolean) =>
    request('POST', `/api/engines/${enc(engine)}/models/toggle-batch`, { models, enabled }),
  toggleEngineModelGroup: (engine: string, group: string, enabled: boolean) =>
    request('POST', `/api/engines/${enc(engine)}/model-groups/toggle`, { group, enabled }),
  setEngineConcurrency: (engine: string, payload: unknown) =>
    request('POST', `/api/engines/${enc(engine)}/concurrency`, payload),
  setModelNote: (engine: string, model: string, note: string | null, enabled?: boolean) =>
    request('POST', `/api/engines/${enc(engine)}/models/toggle`, { model, note, enabled }),
  saveGlobalConcurrency: (body: unknown) => request('PATCH', '/api/concurrency', body),
  routingStatus: (signal: AbortSignal) => get('/api/routing-guide/status', signal),
  saveRoutingGuide: (body: unknown) => request('POST', '/api/routing-guide', body),
  requestDesktopApp: (body: unknown) => request('POST', '/api/hub/desktop-update/app-request', body),
  getRoutingCriticConfig: () => get('/api/routing-critic'),
  saveRoutingCriticConfig: (payload: unknown) => request('PUT', '/api/routing-critic', payload),
  testRoutingCriticConfig: () => request('POST', '/api/routing-critic/probe'),
  getRoutingCriticRecent: ({ limit = 50, windowHours = 168 }: { limit?: number; windowHours?: number } = {}) =>
    get(`/api/routing-critic/recent?${new URLSearchParams({ limit: String(limit), window_hours: String(windowHours) })}`),
  getApprovalReviewerConfig: () => get('/api/approval-reviewer'),
  saveApprovalReviewerConfig: (payload: unknown) => request('PUT', '/api/approval-reviewer', payload),
  testApprovalReviewerConfig: () => request('POST', '/api/approval-reviewer/probe', {}),
  setSessionApprovalReviewer: (id: string, payload: unknown) => request('PUT', session(id, '/approval-reviewer'), payload),
  getSessionApprovalReviews: (id: string, limit = 50, signal?: AbortSignal) =>
    get(session(id, `/approval-reviews?limit=${limit}`), signal),
  getSessionDetail: (id: string, signal?: AbortSignal) => get(session(id), signal),
  ackRestartResult: (id: string) => request('POST', '/api/hub/restart-result/ack', { restart_id: id }),
  listSessions: () => request('GET', '/api/sessions', undefined, { timeoutMs: 10000 }),
  listArchive: ({ limit = 50, offset = 0, q = '' } = {}, { signal }: Options = {}) =>
    get(`/api/archive?${new URLSearchParams({ limit: String(limit), offset: String(offset), ...(q ? { q } : {}) })}`, signal),
  archiveRecord: (id: string, signal?: AbortSignal) => get(`/api/archive/${enc(id)}`, signal),
  archiveScrollback: async (id: string, signal?: AbortSignal) =>
    ({ text: await (await fetch(`/api/archive/${enc(id)}/scrollback`, { signal })).text() }),
  resumeSession: (id: string, text?: string) => request('POST', session(id, '/resume'), text === undefined ? {} : { text }),
  deleteArchive: (id: string) => request('DELETE', `/api/archive/${enc(id)}`),
  createSession: (body: unknown) => request('POST', '/api/sessions', body),
  launchPreview: (body: unknown, signal?: AbortSignal) => request('POST', '/api/launch-preview', body, { signal }),
  sendMessage: (id: string, text: string, { intent }: { intent?: string } = {}) =>
    request('POST', session(id, '/message'), { text, intent }),
  clearSessionDraft: (id: string) => request('POST', session(id, '/input'), { text: '', clear_input: true }),
  respondInteraction: (id: string, body: unknown) => request('POST', session(id, '/respond'), body),
  listApprovalPrinciples: (id: string, signal?: AbortSignal) => get(session(id, '/approval-principles'), signal),
  revokeApprovalPrinciple: (id: string, principle: string) =>
    request('DELETE', session(id, `/approval-principles/${enc(principle)}`)),
  terminateSession: (id: string, { archiveOnly = false } = {}) =>
    request('DELETE', session(id, archiveOnly ? '?archive_only=true' : '')),
  sessionFinal: (id: string, signal?: AbortSignal) => get(session(id, '/final'), signal),
  transcript: (id: string, limit = 80, since = '', signal?: AbortSignal) =>
    request('GET', session(id, `/transcript?limit=${limit}${since ? `&since=${enc(since)}` : ''}`), undefined,
      { timeoutMs: 10000, signal }),
  terminalTicket: (id: string, signal?: AbortSignal) =>
    request('GET', session(id, '/terminal-ticket'), undefined, { timeoutMs: 5000, signal }),
};
