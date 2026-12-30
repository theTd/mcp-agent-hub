/**
 * An in-memory Hub that speaks the frozen v1 interface (docs/rust-runtime.md) with synthetic data.
 * It checks what the real one checks: the Bearer token, unknown fields, repeated command ids and
 * the rules for answering a request. Tests call `fetch`; anything else can serve it over HTTP.
 */
const PAYLOAD_FIELDS = {
  spawn_subagent: ['agent_type', 'leaf_worker', 'title', 'task', 'approval_mode', 'approval_reviewer', 'cwd', 'model', 'thinking_level',
    'auto_approve_once_prefixes', 'mcp_servers', 'disabled_mcp_servers', 'strict_mcp_config', 'extra_roots', 'compaction_threshold',
    'env', 'extra_args', 'approval_reviewer_notes', 'approval_reviewer_max_auto_approvals'],
  send_to_subagent: ['text', 'intent'], resume_subagent: ['text'],
  cancel_queue: [], interrupt_subagent: [], collect_and_terminate: [], terminate_subagent: [],
  respond_to_subagent: ['decision', 'deny_reason', 'approval_principle', 'text', 'principle_one_off', 'principle_group_scope'],
  configure_approvals: ['approval_reviewer', 'gate_mode', 'rules', 'auto_approve_once_prefixes', 'revoke_principles'],
  configure: ['profiles', 'create_profile', 'remove_profile', 'concurrency', 'approval', 'engines', 'accounts', 'routing', 'idle_timeout_minutes'],
};
/** The actions and reads that a Hub gets with its later modules. `wired: false` answers as one without them. */
const LATER_FIELDS = {
  pause_dispatch: ['expected_revision'], resume_dispatch: ['expected_revision'], release_control: ['expected_revision'],
  handoff: ['expected_revision', 'owner'], delete_archive: ['expected_revision'], clear_session_draft: ['expected_revision'],
};
const PROFILE_FIELDS = ['enabled', 'model', 'thinking_level', 'name', 'description', 'when_to_use',
  'executable', 'cwd', 'home', 'roots', 'env', 'args', 'bypass_approvals', 'max_concurrency', 'mcp_servers', 'models', 'loopback_proxy'];

/** What only some engines take, and the unit of a compaction threshold. */
const ENGINE_FIELDS = {
  claude: { mcp_servers: true, strict_mcp_config: true, disabled_mcp_servers: true, extra_roots: true, compaction_threshold: 'percent' },
  codex: { mcp_servers: true, disabled_mcp_servers: true, extra_roots: true, compaction_threshold: 'tokens' },
  doubao: { mcp_servers: true, strict_mcp_config: true },
};
const PARTIAL = Object.keys(ENGINE_FIELDS.claude);

class Refusal extends Error {
  constructor(status, code) { super(code); this.status = status; this.code = code; }
}
const refuse = (status, code) => { throw new Refusal(status, code); };
/** A 204 with no body: the restart-result acknowledgement. */
const NO_CONTENT = Symbol('no_content');

const can = (fields) => ({ follow_up: true, resume: true, interrupt: true, interactive: false, bypass: false, ...fields });

/** The Hub's merge: objects by field, `null` removes a member, anything else replaces. */
function merge(base, change) {
  const next = { ...base };
  for (const [key, value] of Object.entries(change)) {
    if (value === null) delete next[key];
    else next[key] = typeof value === 'object' && !Array.isArray(value) ? merge(next[key], value) : value;
  }
  return next;
}

const groupOf = (model) => model.split('/')[0];

export function createV1Hub({ token = 'test-token', sessions = [], archives = {}, feeds = null, profiles, concurrency, terminalUrl,
  settings = {}, owner = true, wired = true, clients = ['owner', 'agent-b'], pauses = [], critic, reviews = {}, git = {},
  recent_events = [], default_cwd = '', doubao_dispatch_degraded = null, restart_result = null, routingRecent, reviewerProbe } = {}) {
  let seq = 1;
  let made = 0;
  const used = new Set(); // ids of profiles made here
  const waiters = new Set();
  const receipts = new Map(); // command id → { content, receipt }
  const calls = [];
  const rows = new Map();
  const hub = {
    token, calls, rows, archives, reviews, git,
    recent_events, default_cwd, doubao_dispatch_degraded, restart_result,
    reviewerProbe: reviewerProbe ?? { ok: true, latency_ms: 5, mode: 'external_api', protocol: 'chat_completions', model: 'demo', error_code: null, detail: null },
    routingRecent: routingRecent ?? {
      v: 1, window_hours: 168, limit: 50, total: 0,
      summary: { total: 0, pass: 0, warning: 0, high_risk: 0, overridden: 0, error: 0, block_rate: 0, override_rate: 0 }, items: [],
    },
    acked: [],
    /** The dispatch scopes that were ever paused, and the routing review of the trusted file. */
    pauses: pauses.map((pause) => ({ scope_kind: 'scope', paused: true, scope_revision: 1, ...pause })),
    critic: critic ?? { configured: true, enabled: true, model: 'demo-critic', protocol: 'chat_completions', reasoning_effort: null,
      timeout_sec: 8, max_concurrency: 2, max_input_chars: 24_000, max_output_tokens: 2048, has_key: true },
    probe: { ok: true },
    concurrency: concurrency ?? { default: 4, max_queue: 100, queue_timeout_sec: 0, engines: { omp: 2 }, model_groups: {} },
    profiles: profiles ?? [
      { id: 'omp', engine: 'omp', enabled: true, available: true, reason: null, model: 'demo/one', models: ['demo/one', 'demo/two'],
        name: null, description: null, when_to_use: null, thinking_level: null, capabilities: can() },
      { id: 'pwsh', engine: 'pwsh', enabled: true, available: true, reason: null, model: null, models: [], capabilities: can({ resume: false, interactive: true }) },
    ],
    /** What `configure` changes beside the profiles and limits, in the shape of `/api/settings`. */
    settings: {
      approval: {}, engines: {}, idle_timeout_minutes: 0, ...settings,
      accounts: { accounts: {}, bindings: {}, pools: {}, policies: {}, weights: {}, cooldown_minutes: 60, resting: [],
        ...(wired ? { usage: {} } : {}), ...settings.accounts },
      routing: { revision: 1, active: null, previous: null, items: [], policy: { projects: {}, fallbacks: {}, fallback_minutes: 60 }, temporary: null, ...settings.routing },
    },
    /** Hooks for a test: `offline` breaks every connection, `loseNextAnswer` runs the command first. */
    offline: false,
    loseNextAnswer: false,
    /** Starts and closes answer `starting` and `closing` first; the next look at the receipt finds them over. */
    slow: false,
    receipt: (id) => receipts.get(id)?.receipt,
    set(id, fields) {
      const row = rows.get(id);
      rows.set(id, { ...row, ...fields, revision: (row?.revision ?? 0) + 1 });
      seq += 1;
      for (const wake of waiters) wake();
    },
    approvals: (id) => settingsOf(rows.get(id)),
    add(row) {
      const id = row.session_id;
      rows.set(id, {
        task_id: `t-${id}`, session_instance: `i-${id}`, turn_id: `u-${id}`, wait_handle: `w-${id}`, agent_type: 'omp',
        engine: 'omp', model: 'demo/one', status: 'running', revision: 1, input_count: 0, archived: false, final_response: null,
        created_at_ms: Date.now() - 90_000, updated_at_ms: Date.now(), ended_at_ms: null, cwd: 'W:/demo', title: null, owner: 'owner', account: null,
        error: null, read_only: false, resumable: false, exit_code: null, queue: null, task: '', requests: [],
        ...(wired ? { needs_takeover: false } : {}), ...row,
      });
    },
  };
  sessions.forEach(hub.add);

  // What the interface shows of a session: open requests are only on `/api/wait`.
  const view = ({ requests, unconfirmed, approvals, events, ...row }) => row;

  function wait(row) {
    const state = row.status === 'done' || row.status === 'failed' ? row.status
      : row.unconfirmed ? 'unconfirmed' : row.requests.length ? 'ask' : 'waiting';
    return {
      v: 1, ...view(row), state, ...(state === 'done' ? { outcome: 'answered' } : state === 'failed' ? { outcome: 'error' } : {}),
      ...(state === 'ask' ? { requests: row.requests } : {}),
      ...(state === 'unconfirmed' ? row.unconfirmed : {}),
    };
  }

  function archiveRow(id) {
    hub.set(id, { archived: true, requests: [], unconfirmed: null, queue: null, exit_code: rows.get(id).exit_code ?? 0 });
    const row = rows.get(id);
    archives[id] ??= { ...view(row), v: 1, events: [
      ...(row.events ?? []), { seq: seq + 1, revision: 1, kind: 'spawn_accepted', at_ms: Date.now(), payload: {} },
      { seq: seq + 2, revision: 2, kind: 'archived', at_ms: Date.now(), payload: {} },
    ] };
  }

  function answer(row, target, { decision, deny_reason: reason, approval_principle: principle, text }) {
    const request = row.requests.find((item) => item.request_id === target.request_id) ?? refuse(409, 'stale');
    if ((decision === 'answer') !== (text !== undefined) || !request.options.includes(decision)) refuse(400, 'invalid');
    if (decision === 'deny') {
      if (!/[\p{L}\p{N}].*[\p{L}\p{N}]/u.test(reason ?? '') || /[\p{Cc}]/u.test(reason) || /^(拒绝|取消|不行|no|deny)$/i.test(reason)) {
        refuse(403, 'deny_reason_required');
      }
    } else if (reason !== undefined) refuse(400, 'invalid');
    else if (request.incomplete_command) refuse(403, 'incomplete_command_cannot_approve');
    else if (request.principle_required && !principle) refuse(403, 'principle_required');
    hub.set(row.session_id, { requests: row.requests.filter((item) => item !== request), input_count: row.input_count + 1 });
    return { state: 'confirmed', delivery: 'confirmed', request_id: request.request_id };
  }

  const settingsOf = (row) => row.approvals ??= {
    approval_mode: 'ask', approval_reviewer: false, gate_mode: null, rules: [], approve_once_prefixes: [], principles: [], audit: [] };

  function configureApprovals(row, { revoke_principles: revoked = [], auto_approve_once_prefixes: prefixes, ...rest }) {
    if (row.engine === 'pwsh') refuse(409, 'unsupported');
    const set = settingsOf(row);
    if (revoked.some((id) => !set.principles.some((item) => item.principle_id === id))) refuse(409, 'stale');
    if (prefixes?.some((prefix) => !/^[A-Z]:[\\/]/i.test(prefix))) refuse(400, 'invalid');
    Object.assign(set, rest, prefixes && { approve_once_prefixes: prefixes });
    set.principles = set.principles.filter((item) => !revoked.includes(item.principle_id));
    hub.set(row.session_id, {});
    return { ...view(row), state: 'accepted' };
  }

  /** Answer `state` now and do the rest when somebody asks for the receipt again. */
  function later(state, finish) {
    return hub.slow ? { state, finish } : finish();
  }

  /** The guides after an edit of the current revision, or a refusal. */
  function reroute(now, { revision, temporary, ...change }) {
    if (revision !== now.revision) refuse(409, 'revision_conflict');
    const next = merge(now, change);
    if ((change.active ?? now.active) !== now.active) Object.assign(next, { previous: now.active, temporary: null });
    if (temporary !== undefined) next.temporary = temporary && { id: temporary.id, until_ms: Date.now() + temporary.minutes * 60_000 };
    const ids = next.items.map((item) => item.id);
    if (Boolean(next.active) !== ids.length > 0) refuse(400, 'invalid');
    const used = [next.active, next.temporary?.id, ...Object.values(next.policy.projects), ...Object.entries(next.policy.fallbacks).flat()];
    if (used.some((id) => id && !ids.includes(id))) refuse(409, 'preset_in_use');
    return { ...next, revision: revision + 1 };
  }

  /** Make a profile from a trusted one, or delete one that was made so. Its id is never used again. */
  function derive(created, removed) {
    if (!wired) refuse(400, 'invalid');
    if (removed) {
      const at = hub.profiles.findIndex((item) => item.id === removed && item.template);
      if (at < 0) refuse(409, 'profile_not_derived');
      if ([...rows.values()].some((row) => row.agent_type === removed && !row.archived)) refuse(409, 'profile_in_use');
      hub.profiles.splice(at, 1);
      return { state: 'accepted' };
    }
    const { id, template, ...fields } = created;
    if (!/^[\w.:-]{1,95}$/.test(id ?? '') || Object.keys(fields).some((key) => ![...PROFILE_FIELDS, 'engine'].includes(key))) refuse(400, 'invalid');
    if (used.has(id) || hub.profiles.some((item) => item.id === id)) refuse(409, 'profile_exists');
    if (template === undefined) {
      // A profile written from scratch for an engine: it needs the engine, executable and cwd.
      if (!['omp', 'pwsh', 'claude', 'codex', 'doubao'].includes(fields.engine) || !fields.executable || !fields.cwd) refuse(400, 'invalid');
      used.add(id);
      hub.profiles.push({ ...fields, id, ...(fields.engine === 'omp' || fields.engine === 'pwsh' ? {} : {}), template: undefined });
      return { state: 'accepted' };
    }
    const source = hub.profiles.find((item) => item.id === template && item.enabled && !item.template) ?? refuse(400, 'profile_template_invalid');
    used.add(id);
    hub.profiles.push({ ...source, ...fields, id, template });
    return { state: 'accepted' };
  }

  function configure({ profiles: changed = {}, create_profile: created, remove_profile: removed, concurrency: limits = {}, routing, accounts, ...rest }) {
    if (created || removed) return derive(created, removed);
    for (const [id, change] of Object.entries(changed)) {
      if (Object.keys(change).some((key) => !PROFILE_FIELDS.includes(key))) refuse(400, 'invalid');
      Object.assign(hub.profiles.find((item) => item.id === id) ?? refuse(400, 'invalid'), change);
    }
    hub.concurrency = { model_groups: {}, ...merge(hub.concurrency, limits) };
    const { accounts: logins = {}, add, delete: dropped, clear_cooldown: rested, ...shared } = accounts ?? {};
    if ((add || rested || dropped) && !wired) refuse(400, 'invalid');
    if (dropped) {
      const login = hub.settings.accounts.accounts[dropped.account] ?? refuse(404, 'invalid');
      if (!login.managed || login.engine !== dropped.engine) refuse(400, 'invalid');
      if (Object.values(hub.settings.accounts.bindings?.[dropped.engine] ?? {}).includes(dropped.account)) refuse(409, 'account_bound');
      delete hub.settings.accounts.accounts[dropped.account];
      hub.settings.accounts.pools[dropped.engine] = (hub.settings.accounts.pools?.[dropped.engine] ?? []).filter((id) => id !== dropped.account);
    }
    if (add) {
      if (Object.keys(add).some((key) => !['engine', 'name'].includes(key)) || !['codex', 'agy'].includes(add.engine)) refuse(400, 'invalid');
      made += 1;
      hub.settings.accounts.accounts[`login-${made}`] = { engine: add.engine, name: add.name, enabled: true, state: 'login_required', managed: true };
    }
    if (rested) {
      hub.settings.accounts.resting = hub.settings.accounts.resting.filter((rest) => rest.engine !== rested.engine || (rest.account ?? 'default') !== rested.member);
    }
    for (const [id, change] of Object.entries(logins)) {
      const login = hub.settings.accounts.accounts[id] ?? refuse(400, 'invalid');
      Object.assign(login, change);
      if ('enabled' in change) login.state = change.enabled ? 'ready' : 'disabled';
    }
    if (routing) hub.settings.routing = reroute(hub.settings.routing, routing);
    hub.settings = merge(hub.settings, { ...rest, accounts: shared });
    return { state: 'accepted', routing_revision: hub.settings.routing.revision };
  }

  const offers = (engine, model) => {
    const { disabled_models: off = [], enabled_models: kept = [], disabled_model_groups: groups = [] } = hub.settings.engines[engine] ?? {};
    return !off.includes(model) && (!groups.includes(groupOf(model)) || kept.includes(model));
  };

  function effective() {
    const { active, items, revision, temporary } = hub.settings.routing;
    const guide = items.find((item) => item.id === (temporary?.id ?? active));
    return guide ? { id: guide.id, name: guide.name, instructions: guide.instructions, revision, until_ms: temporary?.until_ms ?? null,
      source: temporary ? 'temporary' : 'global' } : null;
  }

  const load = () => [...new Set(hub.profiles.map((profile) => profile.engine))].flatMap((engine) => {
    const open = [...rows.values()].filter((row) => row.engine === engine && !row.archived && ['running', 'queued'].includes(row.status));
    const count = (group, limit) => {
      const own = open.filter((row) => !group || (row.model && groupOf(row.model) === group));
      return { engine, group, running: own.filter((row) => row.status === 'running').length, queued: own.filter((row) => row.status === 'queued').length, limit };
    };
    const groups = new Set(open.flatMap((row) => (row.model ? [groupOf(row.model)] : [])));
    return open.length ? [count(null, limit(engine)), ...[...groups].map((group) => count(group, hub.concurrency.model_groups[engine]?.[group] ?? null))] : [];
  });

  function setPause({ scope_kind: kind, scope_id: id } = {}, paused, revision) {
    if (!owner) refuse(403, 'owner_only');
    if (kind === 'task' ? ![...rows.values()].some((row) => row.task_id === id) : !/^(all|(actor|engine|profile):.+)$/.test(id ?? '')) refuse(400, 'invalid');
    let pause = hub.pauses.find((item) => item.scope_kind === kind && item.scope_id === id);
    if ((pause?.scope_revision ?? 0) !== revision) refuse(409, 'stale');
    if (!pause) hub.pauses.push(pause = { scope_kind: kind, scope_id: id, scope_revision: 0 });
    Object.assign(pause, { paused, scope_revision: revision + 1 });
    return { state: 'accepted', ...pause };
  }

  /** What the owner may do to who controls a session, and to a record that is over. */
  function control(action, row, { expected_revision: revision, owner: next }) {
    if (row.read_only) refuse(409, 'read_only');
    if (row.revision !== revision) refuse(409, 'stale');
    const id = row.session_id;
    if (action === 'delete_archive') {
      if (!row.archived) refuse(409, 'still_running');
      rows.delete(id);
      delete archives[id];
      seq += 1;
      for (const wake of waiters) wake();
      return { state: 'deleted' };
    }
    if (row.archived) refuse(409, 'already_archived');
    if (action === 'clear_session_draft') {
      if (!row.can_clear_draft) refuse(409, 'stale');
      hub.set(id, { can_clear_draft: false });
      return { session_id: id, state: 'cleared' };
    }
    if (row.owner === 'policy' || (action === 'handoff' && (row.engine === 'pwsh' || !clients.includes(next)))) refuse(400, 'invalid');
    hub.set(id, action === 'handoff' ? { owner: next, needs_takeover: false } : { owner: '', needs_takeover: true });
    return { ...view(rows.get(id)), state: 'accepted' };
  }

  function run(action, target, payload) {
    if (action === 'pause_dispatch' || action === 'resume_dispatch') return setPause(target, action === 'pause_dispatch', payload.expected_revision);
    if (action === 'configure') {
      if (!owner) refuse(403, 'owner_only');
      return configure(payload);
    }
    if (action === 'spawn_subagent') {
      const profile = hub.profiles.find((item) => item.id === payload.agent_type) ?? refuse(400, 'invalid');
      if (typeof payload.leaf_worker !== 'boolean' || typeof payload.task !== 'string') refuse(400, 'invalid');
      const takes = ENGINE_FIELDS[profile.engine] ?? {};
      if (PARTIAL.some((key) => key in payload && !takes[key])
        || (payload.compaction_threshold && payload.compaction_threshold.unit !== takes.compaction_threshold)) refuse(400, 'setting_unsupported');
      if (Object.values(payload.mcp_servers ?? {}).some((server) => !server || typeof server !== 'object'
        || (!server.url && !server.command) || (server.url && server.command))) refuse(400, 'invalid');
      if (payload.env !== undefined && (payload.env === null || typeof payload.env !== 'object' || Array.isArray(payload.env))) refuse(400, 'invalid');
      if (!profile.enabled) refuse(409, 'profile_disabled');
      if (hub.settings.engines[profile.engine]?.enabled === false) refuse(409, 'engine_disabled');
      if (payload.cwd === 'X:/outside') refuse(400, 'cwd_not_allowed');
      if (payload.approval_mode === 'bypass' && !profile.capabilities.bypass) refuse(403, 'bypass_not_allowed');
      made += 1;
      const id = `new-${made}`;
      const full = running(profile.engine) >= limit(profile.engine);
      hub.add({
        session_id: id, agent_type: profile.id, engine: profile.engine, title: payload.title ?? null, task: payload.task, model: payload.model ?? profile.model,
        ...(full ? { status: 'queued', queue: { ticket: made, position: 1 } } : {}),
      });
      hub.set(id, {});
      const resolvedMode = payload.approval_mode === 'bypass' || (!payload.approval_mode && profile.capabilities?.bypass)
        ? 'bypass'
        : (!payload.approval_mode || payload.approval_mode === 'auto') && ['claude', 'codex'].includes(profile.engine)
          ? 'auto'
          : 'ask';
      Object.assign(settingsOf(rows.get(id)), {
        approval_mode: resolvedMode, approval_reviewer: payload.approval_reviewer ?? false,
        approve_once_prefixes: payload.auto_approve_once_prefixes ?? [] });
      if (full) return { ...view(rows.get(id)), state: 'queued' };
      if (hub.slow) hub.set(id, { status: 'starting' });
      return { ...view(rows.get(id)), ...later('starting', () => {
        hub.set(id, { status: 'running' });
        return { ...view(rows.get(id)), state: 'accepted' };
      }) };
    }
    const row = rows.get(target?.session_id) ?? refuse(404, 'unknown');
    if (LATER_FIELDS[action]) return control(action, row, payload);
    if (row.archived && action !== 'resume_subagent') refuse(409, 'already_archived');
    const binding = { session_id: row.session_id };
    if (action === 'configure_approvals') return configureApprovals(row, payload);
    if (action === 'respond_to_subagent') return { ...binding, ...answer(row, target, payload) };
    if (action === 'send_to_subagent' || action === 'resume_subagent') {
      if (typeof payload.text !== 'string' || !payload.text.trim()) refuse(400, 'invalid');
      if (row.read_only || (row.archived && !row.resumable)) refuse(409, 'not_resumable');
      if (row.status === 'running') return { ...binding, state: 'queued' };
      hub.set(row.session_id, { status: 'running', archived: false, exit_code: null, final_response: null });
      return { ...binding, state: 'accepted' };
    }
    if (action === 'cancel_queue') {
      if (row.status !== 'queued') refuse(409, 'not_queued');
      hub.set(row.session_id, { status: 'failed', error: 'cancelled' });
      archiveRow(row.session_id);
      return { ...binding, state: 'cancelled' };
    }
    if (action === 'collect_and_terminate' && row.status !== 'done' && row.status !== 'failed') refuse(409, 'still_running');
    return { ...binding, ...later('closing', () => {
      if (row.status === 'running') hub.set(row.session_id, { status: 'failed', error: 'terminated' });
      archiveRow(row.session_id);
      return { ...binding, state: 'closed' };
    }) };
  }

  const running = (engine) => [...rows.values()].filter((row) => row.engine === engine && row.status === 'running' && !row.archived).length;
  const limit = (engine) => hub.concurrency.engines[engine] ?? hub.concurrency.default;

  function command(body) {
    const allowed = PAYLOAD_FIELDS[body.action] ?? (wired ? LATER_FIELDS[body.action] : undefined);
    if (body.v !== 1 || !/^[\w.:-]{1,128}$/.test(body.command_id ?? '') || !allowed) refuse(400, 'invalid');
    if (Object.keys(body).some((key) => !['v', 'command_id', 'action', 'target', 'payload'].includes(key))) refuse(400, 'invalid');
    if (Object.keys(body.payload ?? {}).some((key) => !allowed.includes(key))) refuse(400, 'invalid');
    const content = JSON.stringify([body.action, body.target, body.payload]);
    const known = receipts.get(body.command_id);
    if (known) return known.content === content ? known.receipt : refuse(409, 'key_reuse');
    const { finish, ...done } = run(body.action, body.target, body.payload);
    const receipt = { v: 1, command_id: body.command_id, ...done };
    receipts.set(body.command_id, { content, receipt, finish });
    return receipt;
  }

  async function sessionsPage(query, signal) {
    const after = query.get('after');
    if (after !== null && Number(after) >= seq) {
      await new Promise((resolve) => {
        const done = () => { waiters.delete(done); clearTimeout(timer); resolve(); };
        const timer = setTimeout(done, Number(query.get('timeout') ?? 0) * 1000);
        waiters.add(done);
        signal?.addEventListener('abort', done, { once: true });
      });
    }
    const archived = query.get('archived');
    const q = query.get('q')?.toLowerCase();
    const all = [...rows.values()].filter((row) => (archived === null || String(row.archived) === archived)
      && (!q || `${row.title ?? ''}\n${row.task ?? ''}`.toLowerCase().includes(q))).sort((a, b) => Number(a.archived) - Number(b.archived));
    const offset = Number(query.get('offset') ?? 0);
    return { v: 1, seq, total: all.length, sessions: all.slice(offset, offset + Number(query.get('limit') ?? 200)).map(view),
      recent_events: hub.recent_events, default_cwd: hub.default_cwd,
      doubao_dispatch_degraded: hub.doubao_dispatch_degraded, restart_result: hub.restart_result };
  }

  /** The owner's reads that come with the later modules. `undefined`: none of them. */
  function module(method, kind, id, extra, query, body) {
    if (kind === 'routing-critic' || kind === 'dispatch-pauses') {
      if (!owner) refuse(403, 'owner_only');
      if (kind === 'dispatch-pauses') return { v: 1, actor: 'owner', clients, pauses: hub.pauses };
      if (method === 'GET' && id === 'recent') return hub.routingRecent;
      if (method === 'POST' && id === 'probe') return hub.probe;
      if (method === 'PUT') {
        if (Object.keys(body).join() !== 'enabled' || !hub.critic.configured) refuse(400, 'invalid');
        hub.critic.enabled = body.enabled;
      }
      return hub.critic;
    }
    if (kind === 'approval-reviewer' && id === 'probe' && method === 'POST') {
      if (!owner) refuse(403, 'owner_only');
      return hub.reviewerProbe;
    }
    if (kind !== 'sessions' || !['git', 'routing-review'].includes(extra)) return undefined;
    if (!rows.has(id)) refuse(404, 'unknown');
    if (extra === 'git') return git[id] ?? { ok: false, status: 'unknown', changed_files: null };
    return reviews[query.get('turn_id')] ?? null;
  }

  async function route(method, url, body, signal) {
    const [, api, kind, id, extra] = url.pathname.split('/').map(decodeURIComponent);
    if (api !== 'api') refuse(404, 'unknown');
    if (wired) {
      const found = module(method, kind, id, extra, url.searchParams, body);
      if (found !== undefined) return found;
    }
    if (method === 'POST' && kind === 'commands' && !id) return command(body);
    if (method === 'GET' && kind === 'commands') {
      const known = receipts.get(id) ?? refuse(404, 'unknown');
      if (known.finish) Object.assign(known, { receipt: { v: 1, command_id: id, ...known.finish() }, finish: null });
      return known.receipt;
    }
    if (method === 'GET' && kind === 'sessions' && extra === 'approvals') {
      const row = rows.get(id);
      return row && !row.read_only ? { v: 1, session_id: id, agent_type: row.agent_type, ...settingsOf(row) } : refuse(404, 'unknown');
    }
    if (method === 'GET' && kind === 'sessions' && !id) return sessionsPage(url.searchParams, signal);
    if (method === 'GET' && kind === 'sessions' && extra === 'events') {
      const row = rows.get(id) ?? refuse(404, 'unknown');
      return { v: 1, events: (row.events ?? []).filter((event) => event.seq > Number(url.searchParams.get('after') ?? 0)) };
    }
    if (method === 'GET' && kind === 'sessions' && extra === 'feed' && feeds) {
      const value = typeof feeds === 'function' ? feeds(id, url.searchParams) : feeds[id];
      return value ?? refuse(404, 'unknown');
    }
    if (method === 'GET' && kind === 'settings') {
      if (!owner) refuse(403, 'owner_only');
      return { v: 1, not_applied: [], load: load(), settings: { ...hub.settings, concurrency: hub.concurrency,
        profiles: Object.fromEntries(hub.profiles.map(({ id: name, engine, model, models, enabled, template }) => [name, { engine, model, models, enabled, ...(template ? { template } : {}) }])) } };
    }
    const profilesView = () => ({ v: 1, default_cwd: hub.default_cwd, concurrency: hub.concurrency, load: load(), routing: effective(), profiles: hub.profiles.map(({ template, ...profile }) => ({
      ...profile, models: profile.models.filter((model) => offers(profile.engine, model)),
      ...(hub.settings.engines[profile.engine]?.enabled === false ? { available: false, reason: 'engine_disabled' } : {}), running: running(profile.engine), queued: [...rows.values()].filter((row) => row.agent_type === profile.id && row.status === 'queued').length,
      limit: limit(profile.engine),
    })) });
    if (method === 'POST' && kind === 'profiles' && id === 'rescan') {
      if (!owner) refuse(403, 'owner_only');
      return profilesView();
    }
    if (method === 'GET' && kind === 'profiles') return profilesView();
    if (method === 'POST' && kind === 'hub' && id === 'restart-result' && extra === 'ack') {
      if (!owner) refuse(403, 'owner_only');
      hub.acked.push(body);
      return NO_CONTENT;
    }
    if (method === 'GET' && kind === 'wait') {
      return wait([...rows.values()].find((row) => row.wait_handle === id) ?? refuse(404, 'unknown'));
    }
    if (method === 'GET' && kind === 'archive') return archives[id] ?? refuse(404, 'unknown');
    if (method === 'GET' && kind === 'sessions' && extra === 'screen') return { session_id: id, screen: 'demo screen', screen_rev: 1 };
    if (method === 'POST' && kind === 'sessions' && extra === 'terminal-ticket') {
      const row = rows.get(id);
      if (!row || row.archived || row.status === 'queued') refuse(404, 'unknown');
      return { url: terminalUrl?.(id) ?? `ws://127.0.0.1:9/ws/${id}`, session_instance: row.session_instance, expires_at: 0, input: row.engine === 'pwsh' };
    }
    return refuse(404, null); // no such path, which is not the same as no such session
  }

  hub.handle = async (method, path, { authorization, body, signal } = {}) => {
    const url = new URL(path, 'http://127.0.0.1');
    calls.push({ method, path: url.pathname, search: url.search, body });
    try {
      if (authorization !== `Bearer ${hub.token}`) refuse(401, 'unauthorized');
      const value = await route(method, url, body, signal);
      return value === NO_CONTENT ? { status: 204, body: null } : { status: 200, body: value };
    } catch (error) {
      if (!(error instanceof Refusal)) throw error;
      if (!error.code) return { status: error.status, body: {} };
      return { status: error.status, body: { v: 1, code: error.code, error: error.code, message: error.code, retryable: error.status === 503 } };
    }
  };

  hub.fetch = async (path, init = {}) => {
    if (hub.offline) throw new TypeError('Failed to fetch');
    const { status, body } = await hub.handle(init.method ?? 'GET', path, {
      authorization: init.headers?.Authorization, body: init.body ? JSON.parse(init.body) : undefined, signal: init.signal,
    });
    if (init.signal?.aborted) throw init.signal.reason;
    if (hub.loseNextAnswer && init.method === 'POST') {
      hub.loseNextAnswer = false;
      throw new TypeError('Failed to fetch');
    }
    if (status === 204) return new Response(null, { status });
    return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });
  };
  return hub;
}

export function demoRequest(session_id, request_id, fields = {}) {
  return {
    request_id, session_id, call_id: `c-${request_id}`, native_session: 'n', native_pid: 1, root_pid: 1, command: 'echo HUB_OK',
    tool: 'bash', option_digest: 'd', incomplete_command: false, principle_required: false, options: fields.incomplete_command ? ['deny'] : ['approve', 'deny'], claim: null, ...fields,
  };
}
