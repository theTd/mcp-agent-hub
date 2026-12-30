// The console's one client for the Rust Hub's v1 interface (docs/rust-runtime.md, 阶段 3A 共享接口).
//
// Every request goes through `authorized`: same origin, Bearer in a header, no redirects. The token
// lives in this module's memory only. Everything that changes the Hub is a command with a stable id,
// so a lost answer is looked up instead of being sent twice.
import {
  archiveEntries, closeAction, codeText, groupOf, isAlive, isShell, liveEntries, needsWait, scopeText, toAccounts,
  toApprovals, toCatalog, toDelivery, toFeed, toInteraction, toReviewer, toSession,
} from './hub-view.js';

const PAGE = 200;
const MAX_ROWS = 5000;
const MAX_EVENTS = 1000;
const RECENT = 50; // the archived rows that the session list itself shows
const REQUEST_MS = 10_000;
const COMMAND_MS = 30_000;
const WATCH_SEC = 25;
const CLOSE_MS = 10_000;

// ------------------------------------------------------------------------------- transport

let token = '';
let expiredToken = ''; // an injected token the Hub turned down: it belongs to a Hub that is gone

/** The desktop shell injects its runtime only on this page's own local origin; check it anyway. */
function injectedToken() {
  const runtime = globalThis.__HUB_RUNTIME__;
  if (runtime?.v !== 1 || typeof runtime.token !== 'string') return '';
  try {
    return new URL(runtime.base_url).origin === location.origin ? runtime.token : '';
  } catch {
    return '';
  }
}

export function setHubToken(value) {
  token = String(value ?? '').trim();
  dispatch = null; // whether pauses may be read depends on who asks
  dispatchAt = 0;
}

function hubError(message, fields) {
  return Object.assign(new Error(message), fields);
}

/**
 * The desktop shell gives each run of the Hub its own token, so a window that outlived a restart is
 * refused for good: only loading the page again brings it the new one.
 */
function unauthorized(message) {
  return expiredToken && expiredToken === injectedToken()
    ? hubError('Hub 已经重启，这个窗口的连接已失效', { status: 401, code: 'window_expired', data: null })
    : hubError(message, { status: 401, code: 'unauthorized', data: null });
}

/** True for the failures only a new token can fix. */
export function needsHubToken(error) {
  return error?.status === 401;
}

function currentToken() {
  const injected = injectedToken();
  return token ||= injected === expiredToken ? '' : injected;
}

/** Without a token nothing is sent at all. */
async function authorized(path, init = {}, bearer = currentToken()) {
  const url = new URL(path, location.origin);
  if (url.origin !== location.origin || !url.pathname.startsWith('/api/')) throw new Error('只允许访问本机 Hub');
  if (!bearer) throw unauthorized('需要访问凭据');
  return fetch(url.pathname + url.search, {
    ...init, headers: { ...init.headers, Authorization: `Bearer ${bearer}` },
    cache: 'no-store', credentials: 'omit', redirect: 'error',
  });
}

async function hubFetch(path, init) {
  const bearer = currentToken();
  const res = await authorized(path, init, bearer);
  if (res.status === 401) {
    if (token === bearer) token = '';
    if (bearer === injectedToken()) expiredToken = bearer;
    throw unauthorized('访问凭据无效');
  }
  return res;
}

/**
 * The paths that the desktop shell answers in its own window; everywhere else they are the Hub's
 * 404. Whether the token is still good is for the Hub's own answers to say, so a 401 keeps it.
 */
export async function desktopFetch(path, init) {
  if (!/^\/api\/hub\/(desktop-update\/[a-z-]+|ui-theme)$/.test(path)) throw new Error('不是桌面接口');
  return authorized(path, init);
}

async function request(method, path, body, { timeoutMs = REQUEST_MS, signal, via = hubFetch, nullable = false } = {}) {
  const timeout = AbortSignal.timeout(timeoutMs);
  const init = { method, headers: { Accept: 'application/json' }, signal: signal ? AbortSignal.any([signal, timeout]) : timeout };
  if (body !== undefined) {
    init.headers['Content-Type'] = 'application/json';
    init.body = JSON.stringify(body);
  }
  const res = await via(path, init).catch((error) => {
    // The browser words its own network failure in English; the cause stays with the error.
    throw error instanceof TypeError ? Object.assign(new Error('连不上 Hub', { cause: error }), { name: error.name }) : error;
  });
  let data;
  try { data = await res.json(); } catch { /* reported below */ }
  if (!res.ok) {
    const code = data?.code ?? data?.error;
    const known = codeText(code);
    const message = (known !== code && known) || data?.message || code || `${res.status} ${res.statusText}`;
    throw hubError(message, { status: res.status, code, data: { ...data, message }, retryable: data?.retryable === true });
  }
  if (nullable && data === null) return null;
  if (!data || typeof data !== 'object') throw hubError('Hub 返回了无法识别的内容', { status: res.status });
  return data;
}

const enc = encodeURIComponent;
const get = (path, options) => request('GET', path, undefined, options);

// -------------------------------------------------------------------------------- commands

/** Ids of commands without a definite answer, keyed by their content: repeating one reuses its id. */
const undecided = new Map();

const definitive = (error) => error.status >= 400 && error.status < 500 && error.status !== 401;

async function receiptFor(body, options) {
  try {
    return await request('POST', '/api/commands', body, options);
  } catch (error) {
    // A gateway that lost the Hub says no more than a broken connection. `hub_unverified` does: nothing was sent.
    if (error.status && (error.status !== 502 || error.code === 'hub_unverified')) throw error;
    // The connection broke, so the command may have landed. Its receipt knows; only a Hub that
    // never saw this id gets it again, and the id keeps even that from running twice.
    try {
      return await get(`/api/commands/${enc(body.command_id)}`, options);
    } catch (lookup) {
      if (needsHubToken(lookup)) {
        throw hubError('没有收到 Hub 的回执，结果未知。请重新连接后先核对会话，再决定是否重发。', { status: 0, code: 'unconfirmed' });
      }
      if (lookup.status !== 404) throw hubError(lookup.message);
      return request('POST', '/api/commands', body, options);
    }
  }
}

async function command(action, target, payload) {
  const content = JSON.stringify([action, target, payload]);
  const id = undecided.get(content) ?? `web-${crypto.randomUUID()}`;
  undecided.set(content, id);
  let receipt;
  try {
    receipt = await receiptFor(
      { v: 1, command_id: id, action, ...(target ? { target } : {}), payload }, { timeoutMs: COMMAND_MS });
  } catch (error) {
    if (definitive(error)) undecided.delete(content);
    if (error.status || error.code === 'unconfirmed') throw error;
    throw hubError('没有收到 Hub 的回执，结果未知。再次提交同样的内容会沿用原命令，不会重复执行。',
      { status: 0, code: 'unconfirmed' });
  }
  undecided.delete(content);
  if (receipt.state === 'failed') {
    const message = codeText(receipt.error) || '命令执行失败';
    throw hubError(message, { status: 409, code: receipt.error ?? 'failed', data: { error: 'failed', message }, receipt });
  }
  return receipt;
}

/** Read a receipt again until it leaves `state`, which only says that the Hub has begun. */
async function settle(receipt, state, limitMs) {
  const end = Date.now() + limitMs;
  let current = receipt;
  while (current.state === state && Date.now() < end) {
    await new Promise((resolve) => { setTimeout(resolve, 250); });
    try { current = await get(`/api/commands/${enc(receipt.command_id)}`); } catch { /* still under way as far as we know */ }
  }
  return current;
}

/** A feature this interface does not have. It says so instead of pretending to work. */
function unsupported(feature) {
  return () => Promise.reject(hubError(`当前 Hub 接口不支持${feature}`, { status: 501, code: 'unsupported' }));
}

// ------------------------------------------------------------------------------- live state

let rows = new Map();
let seq = null;
const waits = new Map(); // session id → { revision, interaction }
const requests = new Map(); // request id → { request, seenAt }
const messages = new Map(); // session id → [{ receipt, text, at }]
const reviewers = new Map(); // session id → its reviewer switch, once its approval settings were read
const progress = new Map(); // session id → the Hub events of a session that is still open
const PAUSES_MS = 10_000;
let dispatch = null; // the last `/api/dispatch-pauses`, `false` once this Hub or token has none
let dispatchAt = 0;

function remember(row) {
  rows.set(row.session_id, { ...rows.get(row.session_id), ...row });
}

function page(query, signal) {
  return get(`/api/sessions?${new URLSearchParams(query)}`, { signal });
}

function interactionOf(row, wait) {
  if (wait.state === 'ask') {
    const [asked] = wait.requests ?? [];
    if (!asked) return null;
    const seenAt = requests.get(asked.request_id)?.seenAt ?? Date.now() / 1000;
    requests.set(asked.request_id, { request: asked, seenAt });
    return toInteraction(asked, { seenAt, engine: row.engine });
  }
  if (wait.state === 'unconfirmed') {
    const known = requests.get(wait.request_id);
    return toInteraction(known?.request ?? { request_id: wait.request_id, session_id: row.session_id },
      { waitingOn: 'confirmation', seenAt: known?.seenAt ?? Date.now() / 1000, engine: row.engine });
  }
  return null;
}

async function refreshWait(row) {
  const known = waits.get(row.session_id);
  if (known && known.revision === row.revision && known.instance === row.session_instance) return;
  let wait = row;
  if (needsWait(row)) {
    try {
      wait = await get(`/api/wait/${enc(row.wait_handle)}?timeout=0`);
    } catch (error) {
      if (needsHubToken(error)) throw error;
      return; // Keep what was known; the unchanged revision makes the next poll ask again.
    }
  } else if (Array.isArray(row.requests)) {
    wait = { ...row, state: row.state ?? (row.requests.length ? 'ask' : 'waiting') };
  }
  waits.set(row.session_id, {
    revision: wait.revision ?? row.revision, instance: row.session_instance, interaction: interactionOf(row, wait),
  });
}

/** Messages the Hub accepted for later: ask for their receipts until each has an outcome. */
async function refreshMessages(id) {
  await Promise.all((messages.get(id) ?? []).map(async (entry) => {
    if (!['pending', 'unconfirmed'].includes(toDelivery(entry.receipt).state)) return;
    try { entry.receipt = await get(`/api/commands/${enc(entry.receipt.command_id)}`); } catch { /* next poll */ }
  }));
}

/** Who may take a session over and what is paused, or `null` where that is not on offer. */
async function dispatchPauses({ signal } = {}) {
  if (dispatch === false) return null;
  try {
    const { actor = null, clients = [], pauses } = await get('/api/dispatch-pauses', { signal });
    dispatch = { actor, clients, pauses: pauses.map((pause) => ({ ...pause, label: scopeText(pause) })) };
    dispatchAt = Date.now();
  } catch (error) {
    if (error.status !== 404 && error.status !== 403) throw error;
    dispatch = false;
    return null;
  }
  return dispatch;
}

/** A pause raises no session event, so the list looks for one now and then. */
async function refreshPauses() {
  if (dispatch === false || Date.now() - dispatchAt < PAUSES_MS) return;
  try { await dispatchPauses(); } catch { /* the list itself reports an outage */ }
}

async function pauseDispatch({ scope_kind, scope_id }, paused, revision) {
  await command(paused ? 'pause_dispatch' : 'resume_dispatch', { scope_kind, scope_id }, { expected_revision: revision });
  return dispatchPauses();
}

const interactionFor = (id) => (rows.get(id)?.archived ? null : waits.get(id)?.interaction ?? null);

function session(id) {
  const row = rows.get(id);
  return row && toSession(row, {
    interaction: interactionFor(id), reviewer: reviewers.get(id), pauses: dispatch?.pauses,
    deliveries: (messages.get(id) ?? []).map(({ receipt, text, at }) => toDelivery(receipt, text, at)),
  });
}

/** Every open session, however many there are. */
async function openSessions() {
  const found = [];
  let first = null;
  for (let offset = 0; offset < MAX_ROWS; offset += PAGE) {
    const data = await page({ archived: false, limit: PAGE, offset });
    first ??= data;
    found.push(...data.sessions);
    if (data.sessions.length < PAGE) break;
  }
  return {
    seq: first.seq, live: found,
    recent_events: first.recent_events ?? [], default_cwd: first.default_cwd ?? '',
    doubao_dispatch_degraded: first.doubao_dispatch_degraded ?? null, restart_result: first.restart_result ?? null,
  };
}

async function listSessions() {
  const [open, archive] = await Promise.all([openSessions(), page({ archived: true, limit: RECENT }), refreshPauses()]);
  const { live } = open;
  // A session that closed between the two answers is in both. The archive is final.
  rows = new Map([...live, ...archive.sessions].map((row) => [row.session_id, row]));
  seq = open.seq;
  await Promise.all(live.flatMap((row) => [refreshWait(row), refreshMessages(row.session_id)]));
  for (const kept of [waits, progress]) for (const id of kept.keys()) if (rows.get(id)?.archived !== false) kept.delete(id);
  const asked = new Set([...waits.values()].map((wait) => wait.interaction?.request_id));
  for (const id of requests.keys()) if (!asked.has(id)) requests.delete(id);
  return {
    global_seq: seq ?? 0,
    sessions: live.filter((row) => !rows.get(row.session_id).archived).map((row) => session(row.session_id)),
    persisted_sessions: archive.sessions.map((row) => toSession(row)),
    archive_total: archive.total,
    hub_port: Number(location.port) || null,
    recent_events: open.recent_events,
    default_cwd: open.default_cwd,
    doubao_dispatch_degraded: open.doubao_dispatch_degraded,
    restart_result: open.restart_result,
  };
}

/**
 * Wakes the console on the next event instead of the next poll. Returns the stop function. A hidden
 * page does not hurry: the slow poll serves it, and coming back reads the list at once.
 */
export function watchSessions(onChange) {
  const controller = new AbortController();
  const { signal } = controller;
  const pause = (ms) => new Promise((resolve) => { setTimeout(resolve, ms); });
  const shown = () => new Promise((resolve) => { document.addEventListener('visibilitychange', resolve, { once: true }); });
  void (async () => {
    let seen = null;
    let failures = 0;
    while (!signal.aborted) {
      if (document.hidden) { await shown(); continue; }
      seen ??= seq;
      if (seen === null) { await pause(1000); continue; }
      try {
        const data = await get(`/api/sessions?limit=1&after=${seen}&timeout=${WATCH_SEC}`,
          { signal, timeoutMs: (WATCH_SEC + 10) * 1000 });
        if (signal.aborted) return;
        failures = 0;
        const changed = Number.isFinite(data.seq) && data.seq !== seen;
        if (changed) {
          seen = data.seq;
          onChange();
        }
        await pause(changed ? 200 : 50);
      } catch {
        // The regular poll reports the outage; this only stops hurrying it.
        await pause(Math.min(60_000, 5000 * 2 ** failures));
        failures += 1;
      }
    }
  })();
  return () => controller.abort();
}

// --------------------------------------------------------------------------------- history

async function listArchive({ limit = 50, offset = 0, q = '' } = {}, { signal } = {}) {
  const text = q.trim();
  const { sessions, total } = await page({ archived: true, limit, offset, ...(text ? { q: text } : {}) }, signal);
  return { sessions: sessions.map((row) => toSession(row)), total };
}

const records = new Map(); // a record only changes by going on, so one read serves every view of it

async function archive(id, signal) {
  if (records.get(id)?.revision < rows.get(id)?.revision) records.delete(id);
  if (!records.has(id)) {
    const record = await get(`/api/archive/${enc(id)}`, { signal });
    if (records.size >= 20) records.delete(records.keys().next().value);
    records.set(id, record);
  }
  return records.get(id);
}

async function archiveRecord(id, signal) {
  if (rows.get(id)?.archived === false) return session(id);
  const record = await archive(id, signal);
  const events = record.events ?? [];
  const at = (event) => (Number.isFinite(event?.at_ms) ? event.at_ms / 1000 : null);
  const row = toSession(record);
  return {
    ...row,
    created_at: row.created_at ?? at(events[0]),
    ended_at: row.ended_at ?? at(events.findLast((event) => event.kind === 'turn_ended') ?? events.at(-1)),
  };
}

/** What the Hub recorded of an open session. Each call reads only what was added since. */
async function eventsOf(id, signal) {
  for (;;) {
    const known = progress.get(id) ?? [];
    const { events } = await get(
      `/api/sessions/${enc(id)}/events?after=${known.at(-1)?.seq ?? 0}&limit=${MAX_EVENTS}`, { signal });
    if (events.length) progress.set(id, [...known, ...events]);
    if (events.length < MAX_EVENTS) return progress.get(id) ?? [];
  }
}

let feedSupported = null; // `false` only if an older/mock Hub lacks `/api/sessions/{id}/feed`

function splitSince(since, deliveriesKey) {
  if (!since || since[0] !== '[') return '';
  try {
    const [serverVersion, prevDeliveries] = JSON.parse(since);
    return typeof serverVersion === 'string' && prevDeliveries === deliveriesKey ? serverVersion : '';
  } catch {
    return '';
  }
}

async function transcript(id, limit = 80, since = '', signal) {
  const row = rows.get(id);
  const live = Boolean(row) && !row.archived;
  const deliveries = live ? session(id).steer_deliveries : [];
  const deliveriesKey = JSON.stringify(deliveries.map((item) => [item.submit_id, item.state]));

  if (feedSupported !== false) {
    const serverSince = splitSince(since, deliveriesKey);
    const qs = new URLSearchParams({ limit: String(limit), ...(serverSince ? { since: serverSince } : {}) });
    try {
      const data = await get(`/api/sessions/${enc(id)}/feed?${qs}`, { signal });
      feedSupported = true;
      const version = JSON.stringify([data.version ?? '', deliveriesKey]);
      if (data.unchanged) return { unchanged: true, version };
      if (data.pending_request?.request_id) {
        const rid = data.pending_request.request_id;
        const seenAt = requests.get(rid)?.seenAt ?? Date.now() / 1000;
        requests.set(rid, { request: data.pending_request, seenAt });
      }
      return {
        version,
        ...toFeed(data, {
          deliveries,
          seenAtFor: (req, fallback) => {
            const rid = req?.request_id;
            const known = rid ? requests.get(rid)?.seenAt : undefined;
            if (known !== undefined) return known;
            const at = fallback || Date.now() / 1000;
            if (rid) requests.set(rid, { request: req, seenAt: at });
            return at;
          },
        }),
      };
    } catch (error) {
      if (feedSupported === null && error.status === 404 && !error.code) {
        feedSupported = false;
      } else {
        throw error;
      }
    }
  }

  const record = live ? row : await archive(id, signal);
  const events = live ? await eventsOf(id, signal) : record.events;
  const interaction = live ? interactionFor(id) : null;
  const version = JSON.stringify([record.session_instance, record.revision, events?.at(-1)?.seq, interaction?.request_id,
    interaction?.waiting_on, deliveries.map((item) => item.state)]);
  if (since === version) return { unchanged: true, version };
  const entries = live ? liveEntries(row, interaction, events) : archiveEntries(record);
  return {
    version,
    status: live && isShell(row) ? 'idle' : toSession(record, { interaction }).status,
    pending_interaction: interaction,
    context_window: record.context_window ?? null,
    entries: entries.slice(-limit),
    hidden_count: Math.max(0, entries.length - limit),
    has_more: entries.length > limit,
    limit,
    steer_deliveries: deliveries,
  };
}

/** `plain` text has lost its control sequences on purpose and must not be read as a terminal stream. */
async function archiveScrollback(id, signal) {
  const row = rows.get(id);
  if (row && !row.archived) return { text: (await get(`/api/sessions/${enc(id)}/screen`, { signal })).screen ?? '' };
  const { terminal, terminal_text: old } = await archive(id, signal);
  if (typeof terminal?.text === 'string') return { text: terminal.text, plain: true, truncated: terminal.truncated === true };
  if (typeof old === 'string') return { text: old };
  if (terminal === null) return { text: '', plain: true };
  throw hubError('当前 Hub 接口不提供这个会话的终端历史', { status: 501, code: 'unsupported' });
}

// ------------------------------------------------------------------------------- operations

async function terminateSession(id, { archiveOnly = false } = {}) {
  const row = rows.get(id);
  const action = archiveOnly ? 'collect_and_terminate' : row ? closeAction(row) : 'terminate_subagent';
  if (!action) return { ok: true };
  // Stopping the process takes a moment, and the row stays open until the receipt says `closed`.
  const receipt = await settle(await command(action, { session_id: id }, {}), 'closing', CLOSE_MS);
  return { ok: true, state: receipt.state };
}

/** The revision that the page last showed. The Hub refuses the change when it has moved on. */
const shownRevision = (id) => ({ expected_revision: (rows.get(id) ?? records.get(id))?.revision });

const releaseControl = (id) => command('release_control', { session_id: id }, shownRevision(id));
const handOff = (id, owner) => command('handoff', { session_id: id }, { ...shownRevision(id), owner });

async function deleteArchive(id) {
  await command('delete_archive', { session_id: id }, { expected_revision: (records.get(id) ?? rows.get(id))?.revision });
  for (const kept of [records, rows, messages, reviewers]) kept.delete(id);
}

async function clearSessionDraft(id) {
  const { state } = await command('clear_session_draft', { session_id: id }, shownRevision(id));
  return { ok: state === 'cleared', ...(state === 'cleared' ? {} : { code: 'clear_unconfirmed' }) };
}

async function sendMessage(id, text, options = {}) {
  const row = rows.get(id);
  const alive = Boolean(row && isAlive(row));
  // A running turn takes a live interjection; anything else queues the text for the next turn.
  const intent = options?.intent ?? (row?.status === 'running' ? 'interject' : 'queue');
  const receipt = await command(alive ? 'send_to_subagent' : 'resume_subagent', { session_id: id }, alive ? { text, intent } : { text });
  const entry = { receipt, text, at: Date.now() / 1000 };
  messages.set(id, [...(messages.get(id) ?? []), entry].slice(-10));
  return { ok: true, steer_delivery: toDelivery(receipt, text, entry.at) };
}

/** One line of plain text: the Hub refuses control characters, line breaks included. */
const oneLine = (value) => String(value ?? '').replace(/\s+/g, ' ').trim();

async function respondInteraction(id, body) {
  const known = requests.get(body.request_id)?.request;
  const picked = body.option_index ? toInteraction(known ?? {}).options[body.option_index - 1] : null;
  const decision = body.decision ?? picked ?? (body.custom_input ? 'answer' : null);
  if (!decision) throw hubError('这个选项已不在当前请求里，请按新内容处理', { status: 409, code: 'stale' });
  const receipt = await command('respond_to_subagent', { session_id: id, request_id: body.request_id }, {
    decision,
    ...(decision === 'deny' ? { deny_reason: oneLine(body.deny_reason ?? body.custom_input) } : {}),
    ...(decision === 'answer' ? { text: body.custom_input.trim() } : {}),
    ...(body.approval_principle ? { approval_principle: oneLine(body.approval_principle) } : {}),
    ...(body.principle_one_off ? { principle_one_off: true } : {}),
    ...(body.principle_group_scope === true ? { principle_group_scope: true } : {}),
  });
  waits.delete(id); // The card has moved on: read it again rather than trusting the old revision.
  if (receipt.delivery === 'failed') throw hubError('终端没有接受这次答复，请按当前请求重新处理', { status: 409, code: 'failed' });
  return {
    accepted: true,
    response: { approval_action: ['approve', 'approve_session', 'deny'].includes(decision) ? decision : 'answer',
      response_state: receipt.delivery ?? receipt.state },
  };
}

// ------------------------------------------------------------------------------- approvals

const approvalReads = new Map(); // session id → the read under way, shared by every view of it

async function readApprovals(id) {
  const known = rows.get(id) ?? await archive(id).catch(() => null);
  // The old Hub's reviews came with its record. Its principles hold for nothing any more.
  if (known?.read_only) return { principles: [], reviews: (await archive(id)).records?.approval_reviews ?? [] };
  const read = toApprovals({ ...await get(`/api/sessions/${enc(id)}/approvals`), engine: known?.engine });
  reviewers.set(id, read.reviewer);
  return read;
}

function approvals(id) {
  if (!approvalReads.has(id)) approvalReads.set(id, readApprovals(id).finally(() => approvalReads.delete(id)));
  return approvalReads.get(id);
}

async function configureApprovals(id, change) {
  await command('configure_approvals', { session_id: id }, change);
  approvalReads.delete(id); // A read that began earlier shows the old settings.
  return approvals(id);
}

/** v1 takes the rules only as a whole list. A fresh one keeps a use that was just spent from coming back. */
async function removeApprovalRule(id, ruleId) {
  const { settings } = await readApprovals(id);
  return configureApprovals(id, { rules: settings.rules.filter((rule) => rule.rule_id !== ruleId) });
}

// ---------------------------------------------------------------------------------- launch

function capacityOf(profile, model, { concurrency = {}, load = [] }) {
  const { engine } = profile;
  const group = model ? groupOf(model) : null;
  const used = (name) => load.find((item) => item.engine === engine && item.group === name) ?? { running: 0, queued: 0 };
  const shared = concurrency.engines?.[engine] ?? concurrency.default ?? null;
  const ownLimit = profile.limit ?? null;
  // A profile may have a lower limit of its own. Whichever is reached first is the one to name.
  const own = ownLimit !== null && (shared === null || (ownLimit < shared && profile.running >= ownLimit));
  const limit = own ? ownLimit : shared;
  const active = own ? profile.running : used(null).running;
  const cap = concurrency.model_groups?.[engine]?.[group] ?? null;
  const members = used(group).running;
  return {
    engine, engine_limit: limit, engine_active: active, engine_queued: used(null).queued,
    ...(cap === null ? { group: null } : { group, group_limit: cap, group_active: members }),
    at_capacity: (limit !== null && active >= limit) || (cap !== null && members >= cap),
    queue_depth: load.reduce((sum, item) => sum + (item.group ? 0 : item.queued), 0), max_queue: concurrency.max_queue ?? 0,
  };
}

async function launchFacts({ profile_id: id, model }, signal) {
  const facts = await get('/api/profiles', { signal });
  const profile = facts.profiles?.find((item) => item.id === id);
  if (!profile) throw hubError('找不到这个 Profile', { status: 404, code: 'unknown', data: { message: '找不到这个 Profile' } });
  return { profile, capacity: capacityOf(profile, model || profile.model, facts) };
}

const filled = (value) => (value && typeof value === 'object' ? Object.keys(value).length > 0 : Boolean(value));

function refuseLaunch(message) {
  throw hubError(message, { status: 400, code: 'unsupported', data: { message } });
}

/** `70%`, `200000` or `200k`, as the form lets it be written. */
function compaction(text) {
  const [, number, unit = ''] = /^(\d+)([%k]?)$/i.exec(text) ?? refuseLaunch('自动压缩阈值格式不对');
  return unit === '%' ? { unit: 'percent', value: Number(number) } : { unit: 'tokens', value: Number(number) * (unit ? 1000 : 1) };
}

/** `KEY=VALUE` lines as the Hub's spawn payload spells them: an object of strings. */
function envMap(value) {
  const out = {};
  // The launcher sends raw `KEY=VALUE` lines; direct callers may hand over an object.
  if (value && typeof value === 'object' && !Array.isArray(value)) {
    for (const [key, raw] of Object.entries(value)) {
      if (String(key).trim() && raw !== undefined && raw !== null) out[String(key).trim()] = String(raw);
    }
    return out;
  }
  for (const line of String(value ?? '').split(/\r?\n/)) {
    const trimmed = line.trim();
    if (!trimmed) continue;
    const at = trimmed.indexOf('=');
    if (at <= 0) continue;
    out[trimmed.slice(0, at).trim()] = trimmed.slice(at + 1);
  }
  return out;
}

function launchPayload(body) {
  const { notes, max_auto_approvals: max, enabled } = body.approval_reviewer ?? {};
  const env = envMap(body.env);
  const payload = {
    agent_type: body.profile_id, leaf_worker: false, task: body.task ?? '',
    ...(typeof enabled === 'boolean' ? { approval_reviewer: enabled } : {}),
  };
  const optional = {
    title: body.title, cwd: body.cwd, model: body.model, thinking_level: body.thinking_level, approval_mode: body.approval_mode,
    env: Object.keys(env).length ? env : null, extra_args: body.extra_args,
    mcp_servers: body.mcp_servers, disabled_mcp_servers: body.disabled_mcp_servers,
    strict_mcp_config: body.strict_mcp_config === true ? true : null, extra_roots: body.extra_roots,
    auto_approve_once_prefixes: body.auto_approve_once_prefixes,
    approval_reviewer_notes: filled(notes) ? String(notes).trim() : null,
    approval_reviewer_max_auto_approvals: typeof max === 'number' && Number.isInteger(max) ? max : null,
    compaction_threshold: body.compaction_threshold && compaction(body.compaction_threshold),
  };
  for (const [key, value] of Object.entries(optional)) {
    if (value === null || value === undefined) continue;
    if (typeof value === 'string' ? value === '' : Array.isArray(value) ? value.length === 0
      : typeof value === 'object' ? Object.keys(value).length === 0 : false) continue;
    payload[key] = value;
  }
  return payload;
}

async function createSession({ queue_if_full: queueIfFull = false, ...body }) {
  const payload = launchPayload(body);
  const { profile, capacity } = await launchFacts(body);
  // v1 queues a launch by itself when the engine is full. The person is asked first, as before.
  if (capacity.at_capacity && !queueIfFull) {
    const message = '引擎并发已满';
    throw hubError(message, { status: 409, code: 'capacity_full', data: { error: 'capacity_full', message, capacity } });
  }
  const receipt = await command('spawn_subagent', null, payload);
  const row = {
    ...receipt, engine: receipt.engine ?? profile.engine, model: receipt.model ?? body.model ?? profile.model,
    title: body.title, task: body.task ?? '', status: receipt.state === 'queued' ? 'queued' : receipt.status ?? 'starting',
  };
  remember(row);
  return { session: session(row.session_id) };
}

function resolvedApprovalMode(profile, asked) {
  if (profile.capabilities?.interactive) return null;
  if (asked === 'bypass' || (!asked && profile.capabilities?.bypass)) return 'bypass';
  if ((!asked || asked === 'auto') && ['claude', 'codex'].includes(profile.engine)) return 'auto';
  return 'ask';
}

async function launchPreview(body, signal) {
  const { profile, capacity } = await launchFacts(body, signal);
  if (profile.available === false) return { ok: false, error: `这个 Profile 当前不可用：${codeText(profile.reason) || '原因未知'}` };
  try { launchPayload(body); } catch (error) { return { ok: false, error: error.message }; }
  return {
    ok: true, cwd: body.cwd, model: body.model || profile.model || null, thinking_level: body.thinking_level,
    approval_mode: resolvedApprovalMode(profile, body.approval_mode), approval_source: body.approval_mode ? 'session' : 'profile', concurrency: capacity,
    mcp_servers: body.mcp_servers, disabled_mcp_servers: body.disabled_mcp_servers, strict_mcp_config: body.strict_mcp_config,
  };
}

// -------------------------------------------------------------------------------- settings

let catalog = null;

const readSettings = async () => (await get('/api/settings')).settings;

/** Only the owner may read the settings. Another client sees the profiles without them. */
const ownerOnly = (read) => read.catch((error) => {
  if (error.code !== 'owner_only') throw error;
  return null;
});

async function listProfiles() {
  const [profiles, settings] = await Promise.all([get('/api/profiles'), ownerOnly(readSettings())]);
  catalog = profiles;
  return toCatalog(profiles, settings, [...rows.values()]);
}

const configure = (payload) => command('configure', null, payload);

async function change(payload) {
  await configure(payload);
  return listProfiles();
}

/** Objects are merged by field on the Hub, so what `next` leaves out has to be sent as `null`. */
const replacing = (old, next) => ({ ...Object.fromEntries(Object.keys(old ?? {}).map((key) => [key, null])), ...next });

/** Every field the owner may edit on a profile; a recipe that omits one leaves it to the Hub. */
const PROFILE_FIELDS = [
  'executable', 'cwd', 'home', 'roots', 'env', 'args', 'bypass_approvals', 'max_concurrency',
  'mcp_servers', 'models', 'loopback_proxy',
];
const comparable = (value) => (value === undefined || value === '' ? null : value);
const sameValue = (a, b) => JSON.stringify(comparable(a)) === JSON.stringify(comparable(b));

/** Sends what was edited. An empty model or level falls back to the configuration file. */
async function saveProfile(recipe, { createOnly } = {}) {
  const { id, template } = recipe;
  const known = catalog?.profiles.find((profile) => profile.id === id) ?? {};
  const next = {
    enabled: recipe.enabled !== false, name: recipe.name ?? '', description: recipe.description ?? '',
    when_to_use: recipe.when_to_use ?? '', model: recipe.default_model || null, thinking_level: recipe.default_thinking_level || null,
  };
  for (const field of PROFILE_FIELDS) if (recipe[field] !== undefined) next[field] = recipe[field];
  if (createOnly) {
    const filledIn = Object.entries(next).filter(([, value]) => value !== null && value !== '');
    const created = {
      id, ...(template ? { template } : {}), ...(template ? {} : { engine: recipe.engine }),
      ...Object.fromEntries(filledIn),
    };
    const data = await change({ create_profile: created });
    return { ...data, profile: data.profiles[id] };
  }
  const edited = Object.entries(next).filter(([key, value]) => !sameValue(value, known[key]));
  const data = edited.length ? await change({ profiles: { [id]: Object.fromEntries(edited) } }) : await listProfiles();
  return { ...data, profile: data.profiles[id] };
}

const without = (list, gone) => (list ?? []).filter((item) => !gone.includes(item));
const joined = (list, more) => [...new Set([...(list ?? []), ...more])];

async function editEngine(engine, edit) {
  const { engines } = await readSettings();
  return change({ engines: { [engine]: edit(engines?.[engine] ?? {}) } });
}

/** A model whose group is off is offered only when it is named in `enabled_models`. */
function toggleModels(engine, models, enabled) {
  return editEngine(engine, ({ disabled_models: off, enabled_models: kept, disabled_model_groups: groups }) => {
    const grouped = models.filter((model) => groups?.includes(groupOf(model)));
    return enabled
      ? { disabled_models: without(off, models), enabled_models: joined(kept, grouped) }
      : { disabled_models: joined(off, models), enabled_models: without(kept, models) };
  });
}

/** The switch of a group overrules what was set for its models before. */
function toggleGroup(engine, group, enabled) {
  return editEngine(engine, ({ disabled_models: off, enabled_models: kept, disabled_model_groups: groups }) => {
    const others = (list) => (list ?? []).filter((model) => groupOf(model) !== group);
    return {
      disabled_models: others(off), enabled_models: others(kept),
      disabled_model_groups: enabled ? without(groups, [group]) : joined(groups, [group]),
    };
  });
}

function setEngineConcurrency(engine, { max_concurrency: limit, model_group_limits: groups }) {
  const next = replacing(catalog?.concurrency?.model_groups?.[engine], groups);
  return change({ concurrency: {
    engines: { [engine]: limit },
    ...(Object.keys(next).length ? { model_groups: { [engine]: next } } : {}),
  } });
}

// -------------------------------------------------------------------------------- accounts

const refused = (message) => hubError(message, { status: 409, code: 'conflict' });

function accountChange({ action, engine, account, name, model, policy, member, members, weight }, now) {
  const of = (part, value) => ({ [part]: { [engine]: value } });
  switch (action) {
    case 'rename': return { accounts: { [account]: { name } } };
    case 'enable': case 'disable': return { accounts: { [account]: { enabled: action === 'enable' } } };
    case 'add': return { add: { engine, name } };
    case 'clear_cooldown': return { clear_cooldown: { engine, member } };
    // A model has one fixed login or takes from the pool, never both.
    case 'bind': return { ...of('bindings', { [model]: account || null }), ...of('policies', { [model]: null }) };
    case 'policy': return { ...of('policies', { [model]: policy || null }), ...of('bindings', { [model]: null }) };
    case 'weight': return of('weights', { [member]: weight });
    case 'delete': return { delete: { engine, account } };
    case 'pool': {
      if (!members.length && Object.keys(now.policies?.[engine] ?? {}).length) throw refused('还有模型在使用账号池，请先取消');
      const left = without(Object.keys(now.weights?.[engine] ?? {}), members);
      return { ...of('pools', members), ...(left.length ? of('weights', Object.fromEntries(left.map((id) => [id, null]))) : {}) };
    }
    default: return null;
  }
}

async function engineAccounts(op) {
  let { accounts } = await readSettings();
  if (op) {
    const edit = accountChange(op, accounts);
    if (!edit) return unsupported('这个账号操作')();
    await configure({ accounts: edit });
    ({ accounts } = await readSettings());
  }
  return toAccounts(accounts, [...rows.values()]);
}

// --------------------------------------------------------------------------------- routing

/** `change` of the presets, or an error when they are no longer the ones that the page showed. */
function routingChange(action, { routing: now, idle_timeout_minutes: idle }, { instructions, minutes }) {
  const items = now.items ?? [];
  const current = action.op === 'save'
    ? (items.find((item) => item.id === action.id)?.version ?? 0) === action.expected && (!action.activate || action.revision === now.revision)
      && (minutes === action.expected_timeout || idle === action.expected_timeout)
    : action.version === now.revision;
  if (!current) throw hubError(codeText('revision_conflict'), { status: 409, code: 'revision_conflict' });
  switch (action.op) {
    case 'save': {
      const { name, description } = action;
      if (items.some((item) => item.id !== action.id && item.name === name)) throw refused(`已有名为「${name}」的预设`);
      const id = action.id || crypto.randomUUID().replaceAll('-', '');
      const saved = { id, name, description, instructions, version: action.expected + 1 };
      return {
        items: action.id ? items.map((item) => (item.id === id ? saved : item)) : [...items, saved],
        ...(action.activate || !now.active ? { active: id } : {}),
      };
    }
    case 'activate': return { active: action.id };
    case 'restore': return { restore_fallback: true, ...(action.id ? { restore_id: action.id } : {}) };
    case 'delete': return { items: items.filter((item) => item.id !== action.id) };
    case 'order': return { items: action.ids.map((id) => items.find((item) => item.id === id)) };
    case 'temporary': return { temporary: action.id ? { id: action.id, minutes: action.minutes } : null };
    case 'policy': return { policy: {
      projects: replacing(now.policy?.projects, action.policy.projects),
      fallbacks: replacing(now.policy?.fallbacks, action.policy.fallbacks),
      fallback_minutes: action.policy.fallback_minutes,
    } };
    default: return null;
  }
}

async function saveRoutingGuide({ preset_action: action, global_routing_instructions: instructions, subagent_idle_timeout_minutes: minutes }) {
  const settings = await readSettings();
  const edit = routingChange(action, settings, { instructions, minutes });
  if (!edit) return unsupported('提前恢复备用路由')();
  return change({
    routing: { revision: settings.routing.revision, ...edit },
    ...(action.op === 'save' && minutes !== action.expected_timeout ? { idle_timeout_minutes: minutes } : {}),
  });
}

// -------------------------------------------------------------------------------- reviewer

const getApprovalReviewerConfig = async () => {
  const settings = await ownerOnly(readSettings());
  return settings && toReviewer(settings);
};

async function saveApprovalReviewerConfig({ agent, ...review }) {
  await configure({ approval: { agent: agent || null, review } });
  return getApprovalReviewerConfig();
}

/** Probes the configured external review backend; `{ok, latency_ms, mode, protocol, model, error_code, detail}`. */
async function testApprovalReviewerConfig() {
  return request('POST', '/api/approval-reviewer/probe', {}, { timeoutMs: 60_000 });
}

/** Re-scans the engines' model catalogs, then reads the profiles again. */
async function rescanProfiles() {
  let fresh;
  try {
    fresh = await request('POST', '/api/profiles/rescan', {}, { timeoutMs: 60_000 });
  } catch (error) {
    if (error.status !== 404 && error.status !== 405) throw error;
    fresh = await get('/api/profiles?refresh=1', { timeoutMs: 60_000 });
  }
  const settings = await ownerOnly(readSettings());
  catalog = fresh;
  return toCatalog(fresh, settings, [...rows.values()]);
}

/** Marks a restart result as seen; the Hub answers 204 without a body. */
async function ackRestartResult(restartId) {
  const res = await hubFetch('/api/hub/restart-result/ack', {
    method: 'POST', headers: { Accept: 'application/json', 'Content-Type': 'application/json' },
    body: JSON.stringify({ restart_id: restartId }),
  });
  if (!res.ok) {
    let data = null;
    try { data = await res.json(); } catch { /* no body */ }
    const code = data?.code ?? data?.error ?? null;
    throw hubError(codeText(code) || `${res.status} ${res.statusText}`, { status: res.status, code, data });
  }
  return { ok: true };
}

// --------------------------------------------------------------------------- routing critic

/** `null` where the Hub has no routing review, or keeps it from this client. */
const getRoutingCriticConfig = () => get('/api/routing-critic').catch((error) => {
  if (error.status !== 404 && error.status !== 403) throw error;
  return null;
});

async function saveRoutingCriticConfig({ enabled }) {
  await request('PUT', '/api/routing-critic', { enabled });
  return getRoutingCriticConfig();
}

/** The recent routing-critic verdicts of the last week, as the audit log reads them. */
async function getRoutingCriticRecent({ limit = 50, windowHours = 168 } = {}) {
  const qs = new URLSearchParams({ limit: String(limit), window_hours: String(windowHours) });
  return request('GET', `/api/routing-critic/recent?${qs}`, undefined, { timeoutMs: COMMAND_MS });
}

/** A read that not every Hub has. A bare 404 is a missing feature, one with a code a missing session. */
const optional = (path, signal) => request('GET', path, undefined, { signal, nullable: true }).catch((error) => {
  if (error.status !== 404 || error.code) throw error;
  throw hubError('当前 Hub 还没有提供这项查询', { status: 404, code: 'unsupported' });
});

/** What the settings and launch forms must lock, and why. Kept beside the calls it describes. */
export const consoleLimits = {
  settings: {
    routing: { note: '只有 Hub 所有者可以查看和修改路由总则。' },
    reviewer: { note: '只有 Hub 所有者可以查看和修改审批代理。' },
    mcp: { note: '这个端点需要访问凭据。下面的配置从环境变量 HUB_TOKEN 读取它，页面不会显示凭据。' },
  },
};

export function errorText(error) {
  return String(error?.message || error || '');
}

export const hubApi = {
  listSessions, listArchive, archiveRecord, archiveScrollback, transcript,
  sessionFinal: async (id, signal) => {
    const row = rows.get(id);
    return { final_response: (row && !row.archived ? row : await archive(id, signal)).final_response ?? '' };
  },
  getSessionDetail: async (id, signal) => session(id) ?? archiveRecord(id, signal),
  terminateSession, sendMessage,
  resumeSession: sendMessage,
  respondInteraction, createSession, launchPreview,
  // The ticket names a loopback socket of this Hub's terminal core. Anything else is not opened.
  terminalTicket: async (id, signal) => {
    const ticket = await request('POST', `/api/sessions/${enc(id)}/terminal-ticket`, {}, { timeoutMs: 5000, signal });
    const { protocol, hostname } = new URL(ticket.url);
    if (protocol !== 'ws:' || !['127.0.0.1', 'localhost', '[::1]'].includes(hostname)) throw new Error('终端地址不在本机');
    return ticket;
  },

  listProfiles, saveProfile, rescanProfiles, setEngineConcurrency,
  toggleEngine: (engine, enabled) => change({ engines: { [engine]: { enabled } } }),
  toggleEngineModel: (engine, model, enabled) => toggleModels(engine, [model], enabled),
  toggleEngineModelsBatch: toggleModels,
  toggleEngineModelGroup: toggleGroup,
  setModelNote: (engine, model, note) => change({ engines: { [engine]: { model_notes: { [model]: note.trim() || null } } } }),
  saveGlobalConcurrency: (concurrency) => change({ concurrency }),
  engineAccounts, saveRoutingGuide, getApprovalReviewerConfig, saveApprovalReviewerConfig,
  testApprovalReviewerConfig, ackRestartResult,
  routingStatus: async (signal) => {
    const { routing } = await get('/api/profiles', { signal });
    return { version: routing?.revision ?? 0, id: routing?.id ?? '', source: routing?.source ?? '' };
  },

  listApprovalPrinciples: approvals,
  revokeApprovalPrinciple: (id, principleId) => configureApprovals(id, { revoke_principles: [principleId] }),
  getSessionApprovalReviews: approvals,
  configureSessionApprovals: configureApprovals,
  removeSessionApprovalRule: removeApprovalRule,
  setSessionApprovalReviewer: async (id, { enabled }) => (await configureApprovals(id, { approval_reviewer: enabled })).reviewer,
  deleteArchive, clearSessionDraft, dispatchPauses, pauseDispatch, releaseControl, handOff,
  gitStatus: (id, signal) => optional(`/api/sessions/${enc(id)}/git`, signal),
  routingReview: (id, turnId, signal) => optional(
    `/api/sessions/${enc(id)}/routing-review${turnId ? `?turn_id=${enc(turnId)}` : ''}`, signal),
  deleteProfile: (id) => change({ remove_profile: id }),
  getRoutingCriticConfig, saveRoutingCriticConfig, getRoutingCriticRecent,
  testRoutingCriticConfig: () => request('POST', '/api/routing-critic/probe', undefined, { timeoutMs: COMMAND_MS }),
  requestDesktopApp: (body) => request('POST', '/api/hub/desktop-update/app-request', body, { via: desktopFetch }),

  mcpEndpointUrl: () => `${location.origin}/mcp`,
};
