/** The shipped client (`static/js/hub-api.js`) against an in-memory Hub that enforces the v1 rules. */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
// @ts-expect-error A plain ES module shared with the render check.
import { createV1Hub, demoRequest } from './v1-hub.mjs';

const ORIGIN = window.location.origin;
let hub: ReturnType<typeof createV1Hub>;
let api: Record<string, any>;
let client: Record<string, any>;

async function load(options = {}) {
  hub = createV1Hub(options);
  vi.stubGlobal('fetch', vi.fn(hub.fetch));
  vi.resetModules();
  // @ts-expect-error Production adapters are browser ES modules.
  client = await import('../../static/js/hub-api.js');
  api = client.hubApi;
  client.setHubToken('test-token');
}

const commands = () => hub.calls.filter((call: any) => call.method === 'POST' && call.path === '/api/commands');
const last = () => commands().at(-1).body;

beforeEach(() => load());
afterEach(() => {
  vi.unstubAllGlobals();
  delete (window as any).__HUB_RUNTIME__;
});

describe('credentials', () => {
  it('sends nothing without a token, and only a Bearer header with one', async () => {
    client.setHubToken('');
    await expect(api.listSessions()).rejects.toMatchObject({ status: 401 });
    expect(fetch).not.toHaveBeenCalled();
    client.setHubToken('test-token');
    await api.listSessions();
    const [url, init] = vi.mocked(fetch).mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toBe('/api/sessions?archived=false&limit=200&offset=0');
    expect(init).toMatchObject({ redirect: 'error', credentials: 'omit', headers: { Authorization: 'Bearer test-token' } });
    expect(JSON.stringify([{ ...localStorage }, { ...sessionStorage }, document.cookie])).not.toContain('test-token');
  });

  it('takes the injected runtime only for this exact origin and version', async () => {
    const inject = (runtime: unknown) => { (window as any).__HUB_RUNTIME__ = runtime; };
    client.setHubToken('');
    for (const runtime of [{ v: 1, base_url: 'http://evil.example', token: 'test-token' }, { v: 2, base_url: ORIGIN, token: 'test-token' }]) {
      inject(runtime);
      await expect(api.listSessions()).rejects.toMatchObject({ status: 401 });
    }
    expect(fetch).not.toHaveBeenCalled();
    inject({ v: 1, base_url: ORIGIN, token: 'test-token' });
    await expect(api.listSessions()).resolves.toMatchObject({ sessions: [] });
  });

  it('drops a refused token instead of repeating it', async () => {
    client.setHubToken('wrong');
    await expect(api.listSessions()).rejects.toMatchObject({ status: 401, message: '访问凭据无效' });
    vi.mocked(fetch).mockClear();
    await expect(api.listSessions()).rejects.toMatchObject({ status: 401, message: '需要访问凭据' });
    expect(fetch).not.toHaveBeenCalled();
  });
});

describe('what the page says about a failure', () => {
  it('puts engine codes and an outage in words', async () => {
    const { endText, toSession } = await import('../../static/js/hub-view.js' as string);
    expect(endText('engine_error')).toBe('引擎报告错误');
    expect(endText('quota_exhausted: Antigravity reached its quota limit')).toBe('额度已用完：Antigravity reached its quota limit');
    expect(endText('odd_code: detail')).toBe('odd_code: detail');
    expect(endText(null)).toBeNull();
    expect(toSession({ session_id: 'a', status: 'failed', error: 'terminated' }).status).toBe('terminated');
    expect(toSession({ session_id: 'a', status: 'failed', error: 'engine_exited' }).status).toBe('failed');
    vi.mocked(fetch).mockImplementationOnce(() => Promise.reject(new TypeError('Failed to fetch')));
    await expect(api.listSessions()).rejects.toMatchObject({ name: 'TypeError', message: '连不上 Hub' });
  });
});

describe('a window that outlived its Hub', () => {
  const inject = (token: string) => { (window as any).__HUB_RUNTIME__ = { v: 1, base_url: ORIGIN, token }; };
  const page = (status: number, body: unknown) => () => Promise.resolve(new Response(JSON.stringify(body), { status }));

  it('stops sending its token, and works again with the one of the new Hub', async () => {
    client.setHubToken('');
    inject('old-window');
    const expired = { status: 401, code: 'window_expired', message: 'Hub 已经重启，这个窗口的连接已失效' };
    await expect(api.listSessions()).rejects.toMatchObject(expired);
    vi.mocked(fetch).mockClear();
    await expect(api.listSessions()).rejects.toMatchObject(expired);
    await expect(client.desktopFetch('/api/hub/ui-theme')).rejects.toMatchObject(expired);
    expect(fetch).not.toHaveBeenCalled();
    inject('test-token');
    await expect(api.listSessions()).resolves.toMatchObject({ sessions: [] });
  });

  it('knows a request that was not sent from one whose outcome is lost', async () => {
    await load({ sessions: [{ session_id: 'a' }] });
    await api.listSessions();
    const real = vi.mocked(fetch).getMockImplementation()!;
    vi.mocked(fetch).mockClear().mockImplementationOnce(page(502, { code: 'hub_unverified' }));
    await expect(api.sendMessage('a', '一')).rejects.toMatchObject({ status: 502, message: '没有连到本机的 Hub，请求没有发出' });
    expect(fetch).toHaveBeenCalledTimes(1);

    // The Hub runs the command, the gateway loses the answer: the receipt is looked up, nothing runs twice.
    vi.mocked(fetch).mockImplementationOnce(async (...args) => { await real(...args); return page(502, {})(); });
    await expect(api.sendMessage('a', '二')).resolves.toMatchObject({ ok: true });
    expect(commands()).toHaveLength(1);

    // The Hub is replaced before the receipt can be read: neither success nor failure is claimed.
    vi.mocked(fetch).mockImplementationOnce(() => Promise.reject(new TypeError('Failed to fetch')))
      .mockImplementationOnce(page(401, { code: 'unauthorized' }));
    await expect(api.sendMessage('a', '三')).rejects.toMatchObject({ status: 0, code: 'unconfirmed' });
    expect(commands()).toHaveLength(1);
  });
});

describe('the desktop shell', () => {
  const answer = (status: number, body: unknown = {}, headers = {}) => vi.mocked(fetch)
    .mockResolvedValueOnce(new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json', ...headers } }));

  it('is asked only at its own paths, with the token in the header alone', async () => {
    for (const path of ['/api/sessions', 'http://evil.example/api/hub/ui-theme', '//evil.example/api/hub/ui-theme',
      '/api/hub/desktop-update/../../sessions', '/api/hub/ui-theme?next=1']) {
      await expect(client.desktopFetch(path)).rejects.toThrow();
    }
    expect(fetch).not.toHaveBeenCalled();
    answer(200);
    await client.desktopFetch('/api/hub/ui-theme', { credentials: 'include', redirect: 'follow', headers: { Accept: 'application/json' } });
    expect(vi.mocked(fetch).mock.calls).toEqual([['/api/hub/ui-theme', { cache: 'no-store', credentials: 'omit', redirect: 'error',
      headers: { Accept: 'application/json', Authorization: 'Bearer test-token' } }]]);
  });

  it('sends nothing without a token, and does not judge the token', async () => {
    client.setHubToken('');
    await expect(client.desktopFetch('/api/hub/ui-theme')).rejects.toMatchObject({ status: 401 });
    expect(fetch).not.toHaveBeenCalled();
    client.setHubToken('test-token');
    answer(401);
    expect((await client.desktopFetch('/api/hub/ui-theme')).status).toBe(401);
    await expect(api.listSessions()).resolves.toMatchObject({ sessions: [] });
  });

  it('takes the app requests, and a browser is told that they are missing', async () => {
    answer(202, { request_id: 'r1' });
    await expect(api.requestDesktopApp({ action: 'open_logs' })).resolves.toEqual({ request_id: 'r1' });
    const [url, init] = vi.mocked(fetch).mock.calls[0] as unknown as [string, RequestInit];
    expect([url, init.method, init.body]).toEqual(['/api/hub/desktop-update/app-request', 'POST', '{"action":"open_logs"}']);
    await expect(api.requestDesktopApp({ action: 'open_logs' })).rejects.toMatchObject({ status: 404 });
  });
});

describe('sessions', () => {
  it('maps states and reads an open request once per revision', async () => {
    await load({ sessions: [
      { session_id: 'ask', task: '检查\n第二行', requests: [demoRequest('ask', 'r1')] },
      { session_id: 'sent', requests: [], unconfirmed: { command_id: 'x', request_id: 'r9' } },
      { session_id: 'wait', status: 'queued', queue: { ticket: 'q', position: 2 } },
      { session_id: 'idle', status: 'done', final_response: '完成' },
      { session_id: 'gone', status: 'failed', error: 'engine_exited', exit_code: 3 },
      { session_id: 'old', status: 'done', archived: true, read_only: true },
    ] });
    const waits = () => hub.calls.filter((call: any) => call.path.startsWith('/api/wait/')).length;
    const data = await api.listSessions();
    const by = Object.fromEntries(data.sessions.map((row: any) => [row.session_id, row]));
    expect(by.ask).toMatchObject({ status: 'waiting_parent', title: '检查', process_alive: true, pending_interaction: {
      request_id: 'r1', can_respond: true, option_actions: ['approve_once', 'deny_feedback'], plain_answers: true } });
    expect(by.sent).toMatchObject({ status: 'running', pending_interaction: { waiting_on: 'confirmation', can_respond: false } });
    expect(by.wait).toMatchObject({ status: 'queued', process_alive: false, queue: { position: 2, ahead: 1 } });
    expect(by.idle).toMatchObject({ status: 'completed', process_alive: true, turn_open: false });
    expect(by.gone).toMatchObject({ status: 'failed', end_reason: '引擎意外退出', process_alive: false });
    expect(data.persisted_sessions).toMatchObject([{ session_id: 'old', resumable: false, resume_block_reason: '旧版历史，只读' }]);
    expect(waits()).toBe(2);
    await api.listSessions();
    expect(waits()).toBe(2);
    hub.set('ask', { requests: [demoRequest('ask', 'r2')] });
    expect((await api.listSessions()).sessions[0].pending_interaction.request_id).toBe('r2');
    expect(waits()).toBe(3);
  });

  it('wakes on the next event without polling for it', async () => {
    await load({ sessions: [{ session_id: 'a' }] });
    await api.listSessions();
    const changed = vi.fn();
    const stop = client.watchSessions(changed);
    await vi.waitFor(() => expect(hub.calls.some((call: any) => call.search.includes('after='))).toBe(true));
    expect(changed).not.toHaveBeenCalled();
    hub.set('a', { status: 'done' });
    await vi.waitFor(() => expect(changed).toHaveBeenCalledTimes(1));
    stop();
  });

  it('pages and searches the whole archive, not only the first page', async () => {
    await load({ sessions: Array.from({ length: 450 }, (_, i) => ({ session_id: `s${i}`, status: 'done', archived: true, task: `任务 ${i}` })) });
    expect(await api.listSessions()).toMatchObject({ sessions: [] });
    expect(await api.listArchive({ limit: 50, offset: 400 })).toMatchObject({ total: 450, sessions: { length: 50 } });
    expect(await api.listArchive({ q: '任务 449' })).toMatchObject({ total: 1, sessions: [{ session_id: 's449' }] });
  });
});

describe('commands', () => {
  it('looks a lost answer up instead of running the command twice', async () => {
    await load({ sessions: [{ session_id: 'a', status: 'done' }] });
    await api.listSessions();
    hub.loseNextAnswer = true;
    await expect(api.sendMessage('a', '继续')).resolves.toMatchObject({ ok: true, steer_delivery: { state: 'acknowledged' } });
    expect(commands()).toHaveLength(1);
    expect(hub.calls.at(-1).path).toBe(`/api/commands/${last().command_id}`);
  });

  it('keeps the id while the outcome is unknown, and takes a new one after an outcome', async () => {
    await load({ sessions: [{ session_id: 'a', status: 'done' }] });
    await api.listSessions();
    hub.offline = true;
    await expect(api.sendMessage('a', '继续')).rejects.toThrow('结果未知');
    const tried = JSON.parse((vi.mocked(fetch).mock.calls.at(-2) as any)[1].body).command_id;
    hub.offline = false;
    await api.sendMessage('a', '继续');
    expect(last().command_id).toBe(tried);
    await api.sendMessage('a', '继续');
    expect(last().command_id).not.toBe(tried);
  });

  it('uses the action each state needs to stop or file a session', async () => {
    await load({ sessions: [{ session_id: 'q', status: 'queued', queue: { ticket: 'q', position: 1 } }, { session_id: 'r' }, { session_id: 'd', status: 'done' }] });
    await api.listSessions();
    await api.terminateSession('q');
    await api.terminateSession('r');
    await api.terminateSession('d');
    expect(commands().map((call: any) => call.body.action)).toEqual(['cancel_queue', 'terminate_subagent', 'collect_and_terminate']);
  });

  it('will not file a session that is running again', async () => {
    await load({ sessions: [{ session_id: 'r' }] });
    await api.listSessions();
    await expect(api.terminateSession('r', { archiveOnly: true })).rejects.toMatchObject({ status: 409, message: '会话仍在运行' });
  });

  it('follows a queued message to its outcome', async () => {
    await load({ sessions: [{ session_id: 'a' }] });
    await api.listSessions();
    expect((await api.sendMessage('a', '再查一遍')).steer_delivery).toMatchObject({ state: 'pending', reason: '排到本轮之后' });
    hub.receipt(last().command_id).state = 'cancelled';
    expect((await api.listSessions()).sessions[0].steer_deliveries).toMatchObject([{ state: 'failed', text: '再查一遍' }]);
  });
});

describe('answers', () => {
  beforeEach(async () => {
    await load({ sessions: [{ session_id: 'a', requests: [demoRequest('a', 'r1')] }] });
    await api.listSessions();
  });

  it('approves, and carries only the fields the interface has', async () => {
    await expect(api.respondInteraction('a', { request_id: 'r1', decision: 'approve', approval_principle: '只读操作', principle_one_off: false }))
      .resolves.toMatchObject({ response: { approval_action: 'approve', response_state: 'confirmed' } });
    expect(last()).toMatchObject({ target: { session_id: 'a', request_id: 'r1' }, payload: { decision: 'approve', approval_principle: '只读操作' } });
    expect((await api.listSessions()).sessions[0]).toMatchObject({ status: 'running', pending_interaction: null });
  });

  it('puts a denial on one line and explains a missing reason', async () => {
    await expect(api.respondInteraction('a', { request_id: 'r1', decision: 'deny' })).rejects.toMatchObject({ message: '请写明具体的拒绝原因' });
    await api.respondInteraction('a', { request_id: 'r1', decision: 'deny', deny_reason: '不要执行\n改为只读检查' });
    expect(last().payload).toEqual({ decision: 'deny', deny_reason: '不要执行 改为只读检查' });
  });

  it('reports a request that changed or a terminal that refused', async () => {
    await expect(api.respondInteraction('a', { request_id: 'r0', decision: 'approve' })).rejects.toThrow('内容已更新');
    vi.mocked(fetch).mockImplementationOnce(async () => new Response(JSON.stringify({ v: 1, state: 'accepted', delivery: 'failed' })));
    await expect(api.respondInteraction('a', { request_id: 'r1', decision: 'approve' })).rejects.toThrow('终端没有接受');
  });
});

describe('launch and settings', () => {
  it('does not call a running session with waiting messages queued', async () => {
    await load({ sessions: [{ session_id: 'a', queue: { ticket: 4, messages: 2, position: 1 } }] });
    expect((await api.listSessions()).sessions[0]).toMatchObject({ status: 'running', process_alive: true, queue: null });
  });

  it('starts the owner\'s shell without a task and refuses what v1 has no field for', async () => {
    const shell = { profile_id: 'pwsh', task: '' };
    const { session } = await api.createSession(shell);
    expect(session).toMatchObject({ engine: 'pwsh' });
    expect(await api.transcript(session.session_id)).toMatchObject({ status: 'idle', entries: [{ text: '这是 PowerShell 会话，请在「终端」里操作。' }] });
    await expect(api.createSession({ ...shell, approval_mode: 'bypass' })).rejects.toThrow('不允许绕过审批');
  });

  it('asks before queueing behind a full engine', async () => {
    await load({ sessions: [{ session_id: 'a' }, { session_id: 'b' }] });
    const body = { profile_id: 'omp', task: '检查', cwd: null, model: null, title: null, env: {}, extra_args: [] };
    await expect(api.createSession({ ...body, queue_if_full: false })).rejects.toMatchObject({ data: { error: 'capacity_full', capacity: { engine_active: 2, engine_limit: 2 } } });
    expect(commands()).toHaveLength(0);
    await expect(api.createSession({ ...body, queue_if_full: true })).resolves.toMatchObject({ session: { status: 'queued', queue: { position: 1 } } });
    expect(last().payload).toEqual({ agent_type: 'omp', leaf_worker: false, task: '检查' });
  });

  it('carries env, extra args, stdio MCP and reviewer tuning instead of dropping them', async () => {
    const caps = { follow_up: true, resume: true, interrupt: true, interactive: false, bypass: false };
    await load({ profiles: [
      { id: 'omp', engine: 'omp', enabled: true, available: true, reason: null, model: 'demo/one', models: ['demo/one'],
        name: null, description: null, when_to_use: null, thinking_level: null, capabilities: caps },
      { id: 'cc', engine: 'claude', enabled: true, available: true, reason: null, model: 'claude/sonnet', models: ['claude/sonnet'],
        name: null, description: null, when_to_use: null, thinking_level: null, capabilities: caps },
    ] });
    await api.createSession({
      profile_id: 'cc', task: '检查', env: 'A=1\nB=two=2', extra_args: ['--flag', 'value'],
      mcp_servers: { fs: { command: 'fs.exe', args: ['--root', 'W:/demo'] } },
      approval_reviewer: { enabled: true, notes: '只看高风险操作', max_auto_approvals: 3 },
    });
    expect(last().payload).toEqual({
      agent_type: 'cc', leaf_worker: false, task: '检查', env: { A: '1', B: 'two=2' }, extra_args: ['--flag', 'value'],
      mcp_servers: { fs: { command: 'fs.exe', args: ['--root', 'W:/demo'] } }, approval_reviewer: true,
      approval_reviewer_notes: '只看高风险操作', approval_reviewer_max_auto_approvals: 3,
    });
  });

  it('carries an env object and a reviewer opt-out the same way', async () => {
    await api.createSession({ profile_id: 'omp', task: '检查', env: { A: '1' }, approval_reviewer: { enabled: false } });
    expect(last().payload).toEqual({ agent_type: 'omp', leaf_worker: false, task: '检查', env: { A: '1' }, approval_reviewer: false });
  });

  it('sends the title', async () => {
    const { session } = await api.createSession({ profile_id: 'omp', task: '检查', title: '夜间检查' });
    expect(last().payload).toMatchObject({ title: '夜间检查' });
    expect(session.title).toBe('夜间检查');
  });

  it('names the model group that is full', async () => {
    await load({ sessions: [{ session_id: 'a' }], concurrency: { default: 4, max_queue: 9, engines: {}, model_groups: { omp: { demo: 1 } } } });
    await expect(api.createSession({ profile_id: 'omp', task: '检查' })).rejects.toMatchObject({ data: {
      capacity: { engine_active: 1, engine_limit: 4, group: 'demo', group_active: 1, group_limit: 1 } } });
  });

  it('treats null concurrency.default as unlimited in launch preview', async () => {
    await load({ sessions: [{ session_id: 'a' }], concurrency: { default: null, max_queue: 9, engines: {}, model_groups: {} } });
    const preview = await api.launchPreview({ profile_id: 'omp', task: '检查', cwd: 'E:/work' });
    expect(preview).toMatchObject({ ok: true, concurrency: { engine: 'omp', engine_limit: null, at_capacity: false } });
  });

  it('preserves explicit approval_reviewer boolean while omitting null', async () => {
    await load({ sessions: [], concurrency: { default: null, max_queue: 9, engines: {}, model_groups: {} } });
    await api.createSession({ profile_id: 'omp', task: '默认继承', approval_reviewer: null });
    expect('approval_reviewer' in last().payload).toBe(false);
    await api.createSession({ profile_id: 'omp', task: '显式关闭', approval_reviewer: { enabled: false } });
    expect(last().payload.approval_reviewer).toBe(false);
    await api.createSession({ profile_id: 'omp', task: '显式开启', approval_reviewer: { enabled: true } });
    expect(last().payload.approval_reviewer).toBe(true);
  });

  it('resolves effective approval_mode in launch preview across native-auto, ask, and bypass profiles', async () => {
    const can = (extra = {}) => ({ follow_up: true, resume: true, interrupt: true, interactive: false, bypass: false, ...extra });
    await load({
      sessions: [],
      profiles: [
        { id: 'cx', engine: 'codex', enabled: true, available: true, reason: null, model: 'gpt/one', models: ['gpt/one'], capabilities: can() },
        { id: 'cx-byp', engine: 'codex', enabled: true, available: true, reason: null, model: 'gpt/one', models: ['gpt/one'], capabilities: can({ bypass: true }) },
        { id: 'omp', engine: 'omp', enabled: true, available: true, reason: null, model: 'demo/one', models: ['demo/one'], capabilities: can() },
        { id: 'pwsh', engine: 'pwsh', enabled: true, available: true, reason: null, model: null, models: [], capabilities: can({ resume: false, interactive: true }) },
      ],
    });
    expect(await api.launchPreview({ profile_id: 'cx', cwd: 'E:/work' })).toMatchObject({ ok: true, approval_mode: 'auto', approval_source: 'profile' });
    expect(await api.launchPreview({ profile_id: 'cx', cwd: 'E:/work', approval_mode: 'ask' })).toMatchObject({ ok: true, approval_mode: 'ask', approval_source: 'session' });
    expect(await api.launchPreview({ profile_id: 'cx-byp', cwd: 'E:/work' })).toMatchObject({ ok: true, approval_mode: 'bypass', approval_source: 'profile' });
    expect(await api.launchPreview({ profile_id: 'omp', cwd: 'E:/work' })).toMatchObject({ ok: true, approval_mode: 'ask', approval_source: 'profile' });
    expect(await api.launchPreview({ profile_id: 'omp', cwd: 'E:/work', approval_mode: 'auto' })).toMatchObject({ ok: true, approval_mode: 'ask', approval_source: 'session' });
    expect(await api.launchPreview({ profile_id: 'pwsh', cwd: 'E:/work' })).toMatchObject({ ok: true, approval_mode: null });
  });

  it('writes switches and limits, and reads back what the Hub kept', async () => {
    await api.listProfiles();
    expect((await api.toggleEngine('omp', false)).engines_catalog.omp.enabled).toBe(false);
    expect(last().payload).toEqual({ engines: { omp: { enabled: false } } });
    await api.toggleEngine('omp', true);
    const { profile } = await api.saveProfile({ id: 'omp', enabled: true, name: '检查员', default_model: 'demo/two', description: null });
    expect(profile).toMatchObject({ id: 'omp', enabled: true, name: '检查员', default_model: 'demo/two' });
    expect(last().payload).toEqual({ profiles: { omp: { name: '检查员', model: 'demo/two' } } });
    const usage = (await api.setEngineConcurrency('omp', { max_concurrency: 3, model_group_limits: { demo: 2 } })).concurrency.usage.omp;
    expect(usage).toMatchObject({ limit: 3, groups: { demo: { limit: 2 } } });
    await api.setEngineConcurrency('omp', { max_concurrency: 3, model_group_limits: {} });
    expect(hub.concurrency.model_groups.omp).toEqual({});
  });

});

describe('who is in charge, and what may start', () => {
  const session = async () => (await api.listSessions()).sessions.find((item: any) => item.session_id === 'a');
  const pauses = (state: any) => state.pauses.map(({ scope_id, paused, scope_revision }: any) => [scope_id, paused, scope_revision]);

  it('pauses a scope at the revision it was shown at, and says which sessions that holds back', async () => {
    await load({ sessions: [{ session_id: 'a', engine: 'codex', agent_type: 'codex' }, { session_id: 'b' }] });
    await api.listSessions();
    expect(await api.dispatchPauses()).toMatchObject({ actor: 'owner', clients: ['owner', 'agent-b'], pauses: [] });
    expect(pauses(await api.pauseDispatch({ scope_kind: 'scope', scope_id: 'engine:codex' }, true, 0))).toEqual([['engine:codex', true, 1]]);
    expect(last()).toMatchObject({ action: 'pause_dispatch', target: { scope_kind: 'scope', scope_id: 'engine:codex' }, payload: { expected_revision: 0 } });
    await api.pauseDispatch({ scope_kind: 'task', scope_id: 't-a' }, true, 0);
    const { sessions } = await api.listSessions();
    expect(sessions.map((item: any) => item.paused_by)).toEqual([['引擎 codex', '本任务'], []]);
    // Somebody else moved it: the old revision must not win.
    await expect(api.pauseDispatch({ scope_kind: 'scope', scope_id: 'engine:codex' }, false, 0)).rejects.toMatchObject({ code: 'stale' });
    expect(pauses(await api.pauseDispatch({ scope_kind: 'scope', scope_id: 'engine:codex' }, false, 1))[0]).toEqual(['engine:codex', false, 2]);
  });

  it('gives up control and takes it back at the revision on screen', async () => {
    await load({ sessions: [{ session_id: 'a', engine: 'codex' }] });
    expect(await session()).toMatchObject({ owner: 'owner', needs_takeover: false });
    await api.releaseControl('a');
    expect(last()).toMatchObject({ action: 'release_control', target: { session_id: 'a' }, payload: { expected_revision: 1 } });
    expect(await session()).toMatchObject({ owner: null, needs_takeover: true });
    await api.handOff('a', 'agent-b');
    expect(last().payload).toEqual({ expected_revision: 2, owner: 'agent-b' });
    expect(await session()).toMatchObject({ owner: 'agent-b', needs_takeover: false });
    hub.set('a', {});
    await expect(api.releaseControl('a')).rejects.toMatchObject({ code: 'stale' });
  });

  it('deletes a finished record once, and never repeats it after a lost answer', async () => {
    await load({ sessions: [{ session_id: 'a', status: 'done' }] });
    await api.listSessions();
    await api.terminateSession('a', { archiveOnly: true });
    await api.listSessions();
    await api.archiveRecord('a');
    const before = commands().length;
    hub.loseNextAnswer = true;
    await api.deleteArchive('a');
    expect(commands()).toHaveLength(before + 1);
    expect(last()).toMatchObject({ action: 'delete_archive', target: { session_id: 'a' } });
    await expect(api.archiveRecord('a')).rejects.toMatchObject({ code: 'unknown' });
  });

  it('counts a draft as cleared only when the Hub has checked', async () => {
    await load({ sessions: [{ session_id: 'a', engine: 'codex', can_clear_draft: true }, { session_id: 'b' }] });
    expect(await session()).toMatchObject({ can_clear_draft: true });
    expect(await api.clearSessionDraft('a')).toEqual({ ok: true });
    await expect(api.clearSessionDraft('b')).rejects.toMatchObject({ code: 'stale' });
    hub.set('a', { can_clear_draft: true });
    await api.listSessions();
    const answer = hub.fetch;
    vi.stubGlobal('fetch', async (path: string, init: any) => (init?.method === 'POST'
      ? new Response(JSON.stringify({ v: 1, command_id: 'x', state: 'unconfirmed' })) : answer(path, init)));
    expect(await api.clearSessionDraft('a')).toEqual({ ok: false, code: 'clear_unconfirmed' });
  });
});

describe('the modules a Hub may not have yet', () => {
  it('says so once, and asks no further', async () => {
    await load({ wired: false, sessions: [{ session_id: 'a' }] });
    const { sessions } = await api.listSessions();
    expect(sessions[0]).toMatchObject({ needs_takeover: undefined, can_clear_draft: false, paused_by: [] });
    expect(await api.dispatchPauses()).toBeNull();
    const reads = () => hub.calls.filter((call: any) => call.path === '/api/dispatch-pauses').length;
    const asked = reads();
    await api.listSessions();
    await api.dispatchPauses();
    expect(reads()).toBe(asked);
    expect(await api.getRoutingCriticConfig()).toBeNull();
    await expect(api.gitStatus('a')).rejects.toMatchObject({ code: 'unsupported', message: '当前 Hub 还没有提供这项查询' });
    await expect(api.routingReview('a', 'u-a')).rejects.toMatchObject({ code: 'unsupported' });
    expect(await api.engineAccounts()).toMatchObject({ manageable: false });
  });

  it('reads the critic, a turn’s review and the working tree', async () => {
    await load({ sessions: [{ session_id: 'a' }], reviews: { 'u-a': { status: 'complete', verdict: 'MATCH' } },
      git: { a: { ok: true, branch: 'main', status: 'changed', changed_files: [{ path: 'src/a.ts', status: ' M' }], truncated: false } } });
    expect(await api.getRoutingCriticConfig()).toMatchObject({ configured: true, enabled: true, model: 'demo-critic' });
    expect(await api.saveRoutingCriticConfig({ enabled: false, model: 'other', base_url: 'http://evil.example' })).toMatchObject({ enabled: false, model: 'demo-critic' });
    expect(hub.calls.find((call: any) => call.method === 'PUT').body).toEqual({ enabled: false });
    hub.probe = { ok: false, reason_code: 'auth_error' };
    expect(await api.testRoutingCriticConfig()).toEqual({ ok: false, reason_code: 'auth_error' });
    expect(await api.routingReview('a', 'u-a')).toMatchObject({ verdict: 'MATCH' });
    expect(await api.routingReview('a', 'u-0')).toBeNull();
    expect(await api.gitStatus('a')).toMatchObject({ branch: 'main' });
    await expect(api.gitStatus('gone')).rejects.toMatchObject({ code: 'unknown' });
  });
});

describe('the owner\'s settings', () => {
  const engine = async () => (await api.listProfiles()).engines_catalog.omp;
  const enabled = async () => Object.fromEntries((await engine()).models.map((model: any) => [model.id, model.enabled]));

  it('switches models, whole groups and single models of a group that is off', async () => {
    await api.toggleEngineModel('omp', 'demo/two', false);
    expect(await enabled()).toEqual({ 'demo/one': true, 'demo/two': false });
    await api.toggleEngineModelGroup('omp', 'demo', false);
    expect(hub.settings.engines.omp).toMatchObject({ disabled_models: [], disabled_model_groups: ['demo'] });
    await api.toggleEngineModelsBatch('omp', ['demo/two'], true);
    expect(await enabled()).toEqual({ 'demo/one': false, 'demo/two': true });
    await api.toggleEngineModelGroup('omp', 'demo', true);
    expect(await enabled()).toEqual({ 'demo/one': true, 'demo/two': true });
    await api.setModelNote('omp', 'demo/one', '便宜');
    expect((await engine()).models[0]).toMatchObject({ note: '便宜' });
    await api.setModelNote('omp', 'demo/one', '');
    expect(hub.settings.engines.omp.model_notes).toEqual({});
  });

  it('makes a profile from a template and deletes only such a one', async () => {
    expect((await api.listProfiles()).can_derive_profiles).toBe(true);
    const { profile } = await api.saveProfile({ id: 'quick', template: 'omp', name: '快速', enabled: true, default_model: '' }, { createOnly: true });
    expect(last().payload).toEqual({ create_profile: { id: 'quick', template: 'omp', name: '快速', enabled: true } });
    expect(profile).toMatchObject({ engine: 'omp', template: 'omp', name: '快速' });
    await expect(api.saveProfile({ id: 'quick', template: 'omp' }, { createOnly: true })).rejects.toMatchObject({ code: 'profile_exists' });
    await expect(api.deleteProfile('omp')).rejects.toMatchObject({ code: 'profile_not_derived' });
    expect((await api.deleteProfile('quick')).profiles.quick).toBeUndefined();
    await expect(api.saveProfile({ id: 'quick', template: 'omp' }, { createOnly: true })).rejects.toMatchObject({ code: 'profile_exists' });
  });

  it('shows another client the profiles and refuses it the rest', async () => {
    await load({ owner: false, settings: { engines: { omp: { enabled: false } } } });
    const data = await api.listProfiles();
    expect(data.engines_catalog.omp).toMatchObject({ enabled: false });
    expect(data.profiles.omp).toMatchObject({ enabled: true });
    expect(data.presets).toBeUndefined();
    expect(await api.getApprovalReviewerConfig()).toBeNull();
    await expect(api.engineAccounts()).rejects.toThrow('只有 Hub 所有者');
  });

  it('binds, pools and renames logins and shows which one rests', async () => {
    const until = Date.now() + 60_000;
    await load({
      sessions: [{ session_id: 'a', engine: 'codex', account: 'work' }, { session_id: 'b', engine: 'codex', status: 'done', account: 'work' }],
      settings: { accounts: { accounts: { work: { engine: 'codex', name: '工作', enabled: true, state: 'ready' }, old: { engine: 'agy', name: '', enabled: true, state: 'home_undeclared' } },
        resting: [{ engine: 'codex', account: null, model: 'm', until_ms: until }] } } });
    await api.listSessions();
    const first = await api.engineAccounts();
    expect(first.accounts).toEqual([{ id: 'work', engine: 'codex', name: '工作', status: 'ready' }, { id: 'old', engine: 'agy', name: 'old', status: 'undeclared' }]);
    expect(first.usage.codex).toEqual({ work: { inflight: 1, cooldown_until: null }, default: { inflight: 0, cooldown_until: until / 1000 } });
    const op = (fields: object) => api.engineAccounts({ engine: 'codex', ...fields });
    await op({ action: 'pool', members: ['default', 'work'] });
    await op({ action: 'weight', member: 'work', weight: 5 });
    await op({ action: 'bind', model: 'm', account: 'work' });
    expect(await op({ action: 'policy', model: 'm', policy: 'round_robin' })).toMatchObject({
      pools: { codex: ['default', 'work'] }, weights: { codex: { work: 5 } }, bindings: { codex: {} }, policies: { codex: { m: 'round_robin' } } });
    await expect(op({ action: 'pool', members: [] })).rejects.toThrow('还有模型在使用账号池');
    expect((await op({ action: 'pool', members: ['default'] })).weights.codex).toEqual({});
    expect((await op({ action: 'disable', account: 'work' })).accounts[0]).toMatchObject({ status: 'disabled' });
    expect((await op({ action: 'clear_cooldown', member: 'default' })).usage.codex.default).toBeUndefined();
    const added = (await op({ action: 'add', name: '新号' })).accounts.at(-1);
    expect(added).toMatchObject({ name: '新号', engine: 'codex', status: 'new', managed: true });
    await expect(op({ action: 'login' })).rejects.toMatchObject({ code: 'unsupported' });
  });

  it('keeps presets, their order and policy, and refuses an edit of what has moved on', async () => {
    const save = (fields: object, text = '总则') => api.saveRoutingGuide({ global_routing_instructions: text, subagent_idle_timeout_minutes: 0,
      preset_action: { op: 'save', id: '', name: '日常', description: '', expected: 0, activate: false, revision: 0, expected_timeout: 0, ...fields } });
    const { presets, routing_guide_markdown: guide } = await save({});
    const [day] = presets.items;
    expect(presets).toMatchObject({ active: day.id, effective: { id: day.id, source: 'global' } });
    expect([day.version, guide]).toEqual([1, '总则']);
    const night = (await save({ name: '夜间' })).presets.items[1];
    await expect(save({ name: '夜间' })).rejects.toThrow('已有名为「夜间」的预设');
    const act = async (fields: object) => (await api.saveRoutingGuide({ preset_action: { version: hub.settings.routing.revision, ...fields } })).presets;
    expect(await act({ op: 'temporary', id: night.id, minutes: 5 })).toMatchObject({ temporary: { id: night.id }, effective: { source: 'temporary' } });
    expect(await act({ op: 'temporary', id: '', minutes: 0 })).toMatchObject({ temporary: null });
    await act({ op: 'policy', policy: { projects: { 'W:/a': night.id }, fallbacks: {}, fallback_minutes: 30 } });
    await expect(act({ op: 'delete', id: night.id })).rejects.toThrow('还在使用中');
    expect((await act({ op: 'policy', policy: { projects: {}, fallbacks: {}, fallback_minutes: 30 } })).policy).toEqual({ projects: {}, fallbacks: {}, fallback_minutes: 30 });
    expect((await act({ op: 'order', ids: [night.id, day.id] })).items[0].name).toBe('夜间');
    expect(await act({ op: 'activate', id: night.id })).toMatchObject({ active: night.id, previous: day.id });
    expect(await api.routingStatus()).toEqual({ version: hub.settings.routing.revision, id: night.id, source: 'global' });
    await expect(act({ op: 'activate', id: day.id, version: 1 })).rejects.toMatchObject({ code: 'revision_conflict' });
    await expect(save({ id: day.id, expected: 7 })).rejects.toMatchObject({ code: 'revision_conflict' });
    expect((await save({ id: day.id, name: '白天', expected: 1 }, '新总则')).presets.items[1]).toMatchObject({ name: '白天', version: 2, instructions: '新总则' });
    await act({ op: 'delete', id: day.id });
    await act({ op: 'restore', id: day.id });
    expect(last().payload.routing).toMatchObject({ restore_fallback: true, restore_id: day.id });
  });

  it('chooses the profile that reviews', async () => {
    const first = await api.getApprovalReviewerConfig();
    expect(first).toMatchObject({ config: { enabled: false, agent: '', engines: { omp: true } }, agents: [{ id: 'omp' }] });
    const { config } = await api.saveApprovalReviewerConfig({ enabled: true, agent: 'omp', engines: { omp: false }, min_confidence: 0.9 });
    expect(config).toMatchObject({ enabled: true, agent: 'omp', engines: { omp: false }, min_confidence: 0.9, gate_mode: 'layered' });
    expect(last().payload).toEqual({ approval: { agent: 'omp', review: { enabled: true, engines: { omp: false }, min_confidence: 0.9 } } });
  });
});

describe('the lists', () => {
  it('reads every open session and one page of the archive with its total', async () => {
    const filed = Array.from({ length: 60 }, (_, index) => ({ session_id: `old-${index}`, archived: true, status: 'done', task: `任务 ${index}` }));
    await load({ sessions: [...filed, { session_id: 'a', title: '标题', task: '内容', cwd: 'W:/repo', thinking_level: 'high', owner: 'cli',
      created_at_ms: 1_790_000_000_000, route: { id: 'p', name: '日常', source: 'global', revision: 3 } }] });
    const data = await api.listSessions();
    expect(data).toMatchObject({ archive_total: 60, sessions: [{ session_id: 'a', title: '标题', cwd: 'W:/repo', effective_thinking_level: 'high',
      created_at: 1_790_000_000, spawned_by: { process: 'cli' }, routing_preset: { name: '日常' } }] });
    expect(data.persisted_sessions).toHaveLength(50);
    expect(await api.listArchive({ limit: 5, offset: 58 })).toMatchObject({ total: 60, sessions: [{ session_id: 'old-58' }, { session_id: 'old-59' }] });
    expect(await api.listArchive({ q: ' 任务 59 ' })).toMatchObject({ total: 1, sessions: [{ session_id: 'old-59' }] });
  });
});

describe('starts and closes that take a while', () => {
  it('shows a slow start as starting, and never sends it again', async () => {
    hub.slow = true;
    const { session } = await api.createSession({ profile_id: 'omp', task: '检查' });
    expect(session).toMatchObject({ status: 'starting' });
    expect((await api.listSessions()).sessions[0]).toMatchObject({ status: 'starting' });
    expect(commands()).toHaveLength(1);
  });

  it('reports a close only when the receipt does', async () => {
    await load({ sessions: [{ session_id: 'a' }] });
    await api.listSessions();
    hub.slow = true;
    await expect(api.terminateSession('a')).resolves.toMatchObject({ state: 'closed' });
    expect((await api.listSessions()).sessions).toEqual([]);
    expect(commands()).toHaveLength(1);
  });
});

describe('launch options', () => {
  const codex = { id: 'cx', engine: 'codex', enabled: true, available: true, model: 'm', models: ['m'], capabilities: {} };
  const claude = { ...codex, id: 'cc', engine: 'claude' };
  beforeEach(() => load({ profiles: [codex, claude, { ...codex, id: 'omp', engine: 'omp' }] }));

  it('sends what the engine takes, in the shape v1 expects', async () => {
    const mcp = { docs: { url: 'https://example.com/mcp', headers: { 'X-Demo': '1' } } };
    await api.createSession({ profile_id: 'cx', task: '检查', compaction_threshold: '200k', mcp_servers: mcp,
      disabled_mcp_servers: ['old'], strict_mcp_config: false, extra_roots: ['W:/demo'], auto_approve_once_prefixes: [],
      approval_reviewer: { enabled: true } });
    expect(last().payload).toEqual({ agent_type: 'cx', leaf_worker: false, task: '检查', mcp_servers: mcp, disabled_mcp_servers: ['old'],
      extra_roots: ['W:/demo'], approval_reviewer: true, compaction_threshold: { unit: 'tokens', value: 200000 } });
    await api.createSession({ profile_id: 'cc', task: '检查', compaction_threshold: '70%', strict_mcp_config: true });
    expect(last().payload).toMatchObject({ compaction_threshold: { unit: 'percent', value: 70 }, strict_mcp_config: true });
  });

  it('says why an option is refused, already in the preview', async () => {
    await expect(api.createSession({ profile_id: 'omp', task: '检查', extra_roots: ['W:/demo'] })).rejects.toThrow('不支持其中一项启动设置');
    const local = { profile_id: 'cc', task: '检查', mcp_servers: { fs: { command: 'fs.exe' } } };
    // A local (stdio) MCP server is part of the restored launch contract, so the preview accepts it.
    expect(await api.launchPreview(local)).toMatchObject({ ok: true, mcp_servers: { fs: { command: 'fs.exe' } } });
  });
});

describe('approval settings', () => {
  const at = 1_790_000_000_000;
  const approvals = {
    approval_mode: 'ask', approval_reviewer: false, gate_mode: null, rules: [], approve_once_prefixes: [],
    principles: [{ principle_id: 'p1', decision: 'permit', text: '只读检查', scope: 'session', session_id: 'a' }],
    audit: [{ decision_id: 'd1', state: 'confirmed', source: 'answer', reason: 'answered', decision: 'deny', deny_reason: '不推送',
      subject: { kind: 'exec', family: 'exec|git', summary: 'git push' }, risk_tags: ['high_risk'], at_ms: at }],
  };

  it('reads the principles and decisions with one request', async () => {
    await load({ sessions: [{ session_id: 'a', approvals }] });
    await api.listSessions();
    const [{ principles }, { reviews }] = await Promise.all([api.listApprovalPrinciples('a'), api.getSessionApprovalReviews('a')]);
    expect(hub.calls.filter((call: any) => call.path.endsWith('/approvals'))).toHaveLength(1);
    expect(principles).toMatchObject([{ principle_id: 'p1', group_shared: false }]);
    expect(reviews).toMatchObject([{ review_id: 'd1', created_at: at / 1000, decision: 'deny', executed_state: 'confirmed', lane: 'parent',
      subject_kind: 'exec', summary: 'git push\n拒绝原因：不推送', gate_detail: '风险标记：high_risk' }]);
  });

  it('changes the reviewer, prefixes and principles of one session and shows what the Hub kept', async () => {
    await load({ sessions: [{ session_id: 'a', approvals: structuredClone(approvals) }] });
    await api.listSessions();
    expect(await api.setSessionApprovalReviewer('a', { enabled: true })).toMatchObject({ approval_reviewer: { enabled: true } });
    expect((await api.listSessions()).sessions[0]).toMatchObject({ approval_reviewer_status: { requested: true, reason: 'requested' } });
    const prefix = 'C:/Program Files/Git/cmd/git.exe status';
    expect((await api.configureSessionApprovals('a', { auto_approve_once_prefixes: [prefix] })).settings.prefixes).toEqual([prefix]);
    await expect(api.configureSessionApprovals('a', { auto_approve_once_prefixes: ['git status'] })).rejects.toMatchObject({ status: 400 });
    const rule = (id: string, remaining: number) => ({ rule_id: id, effect: 'approve', tool: [], argv: [['pwd']], path_glob: '', remaining, expires_at_ms: null });
    await api.configureSessionApprovals('a', { rules: [rule('one', 1), rule('two', 1)] });
    hub.approvals('a').rules[0].remaining = 0; // Spent since the page last read it.
    expect((await api.removeSessionApprovalRule('a', 'two')).settings.rules).toEqual([rule('one', 0)]);
    await api.revokeApprovalPrinciple('a', 'p1');
    expect(last()).toMatchObject({ action: 'configure_approvals', target: { session_id: 'a' }, payload: { revoke_principles: ['p1'] } });
    expect((await api.listApprovalPrinciples('a')).principles).toEqual([]);
  });

  it('takes the reviews of an imported session from its record', async () => {
    const old = { session_id: 'legacy_1', archived: true, read_only: true, status: 'done' };
    await load({ sessions: [old], archives: { legacy_1: { ...old, v: 1, events: [], records: { approval_reviews: [{ review_id: 'x' }] } } } });
    await api.listSessions();
    expect(await api.getSessionApprovalReviews('legacy_1')).toEqual({ principles: [], reviews: [{ review_id: 'x' }] });
  });

  it('passes on what the policy found, and when it was asked', async () => {
    await load({ sessions: [{ session_id: 'a', requests: [demoRequest('a', 'r1', { at_ms: at, advice: {
      action: 'ask', reason: 'high_risk', stage: 'L0', detail: 'git push', suggestion: 'deny' } }),
    ] }, { session_id: 'b', requests: [demoRequest('b', 'r2', { advice: { action: 'ask', reason: 'disabled' } })] }] });
    const [a, b] = (await api.listSessions()).sessions.map((row: any) => row.pending_interaction);
    expect(a).toMatchObject({ created_at: at / 1000, escalated_by_reviewer: true, escalation_reason: 'high_risk', gate_detail: 'git push', review: { suggestion: 'deny' } });
    expect(b.escalated_by_reviewer).toBeUndefined();
  });
});

describe('questions', () => {
  const ask = (options: string[], questions: unknown[]) => load({ sessions: [{ session_id: 'a', requests: [
    demoRequest('a', 'r1', { tool: 'request_user_input', command: '选哪个？', options, details: { questions } })] }] });
  const one = { id: 'q', question: '选哪个？', options: [{ label: 'Alpha', description: '第一项' }] };

  it('answers with an offered label, free text or a reasoned denial', async () => {
    for (const [body, payload] of [
      [{ option_index: 1 }, { decision: 'Alpha' }],
      [{ custom_input: ' 都不要 ' }, { decision: 'answer', text: '都不要' }],
      [{ decision: 'deny', deny_reason: '先不决定' }, { decision: 'deny', deny_reason: '先不决定' }],
    ]) {
      await ask(['Alpha', 'answer', 'deny'], [one]);
      expect((await api.listSessions()).sessions[0].pending_interaction).toMatchObject({
        kind: 'question', options: ['Alpha', 'deny'], option_actions: ['other', 'deny_feedback'], free_answer: true,
        prompt: '选哪个？\n- Alpha：第一项' });
      await expect(api.respondInteraction('a', { request_id: 'r1', ...body })).resolves.toMatchObject({ accepted: true });
      expect(last().payload).toEqual(payload);
    }
  });

  it('says how to answer several questions at once', async () => {
    await ask(['answer', 'deny'], [one, { question: '何时？' }]);
    expect((await api.listSessions()).sessions[0].pending_interaction.notice).toContain('{"q":"答复","何时？":"答复"}');
  });

  it('shows what an approval grants beyond its command', async () => {
    await load({ sessions: [{ session_id: 'a', requests: [demoRequest('a', 'r1', { command: 'ls', details: {
      cwd: 'W:/demo', grant_root: 'W:/out', arguments: { command: 'ls', env: { A: '1' } } } })] }] });
    expect((await api.listSessions()).sessions[0].pending_interaction).toMatchObject({ kind: 'approval_request', facts: [
      { label: '工作目录', value: 'W:/demo' }, { label: '授权写入目录', value: 'W:/out' }, { label: '其他参数', value: '{"env":{"A":"1"}}' }] });
  });
});

describe('records', () => {
  const event = (seq: number, kind: string, payload = {}) => ({ seq, revision: seq, kind, at_ms: 1_790_000_000_000 + seq * 1000, payload });

  it('rebuilds an archived record from its events', async () => {
    const request = demoRequest('old', 'r1');
    await load({ archives: { old: { v: 1, session_id: 'old', agent_type: 'omp', engine: 'omp', status: 'done', archived: true, revision: 9, task: '运行一次', final_response: 'HUB_DENIED', events: [
      event(1, 'spawn_accepted'), event(2, 'started', { pid: 1 }), event(3, 'approval_requested', request),
      event(4, 'answer_claimed', { ...request, claim: { decision: 'deny', deny_reason: '不执行这条命令' } }),
      event(5, 'approval_resolved', { request_id: 'r1', approved: false }), event(6, 'turn_ended', { status: 'done' }),
      event(7, 'feedback_started', { text: '不执行这条命令' }), event(8, 'archived'),
    ] } } });
    const data = await api.transcript('old');
    expect(data.entries.map((entry: any) => entry.kind)).toEqual(['task', 'interaction', 'notice', 'final']);
    expect(data.entries[2].text).toBe('拒绝并反馈：不执行这条命令');
    expect(data.entries[1]).toMatchObject({ pending: false, resolution: { text: '已拒绝：不执行这条命令' } });
    expect(await api.transcript('old', 80, data.version)).toEqual({ unchanged: true, version: data.version });
    expect(await api.archiveRecord('old')).toMatchObject({ created_at: 1_790_000_001, ended_at: 1_790_000_006, resumable: false });
    await expect(api.archiveScrollback('old')).rejects.toThrow('不提供这个会话的终端历史');
  });

  it('keeps every turn of a session that was asked again', async () => {
    await load({ archives: { two: { v: 1, session_id: 'two', status: 'done', archived: true, final_response: '第二次', events: [
      event(1, 'turn_ended', { final_response: '第一次' }), event(2, 'message_queued'), event(3, 'turn_started', { text: '再来' }),
      event(4, 'answer_claimed', { request_id: 'gone' }), event(5, 'turn_ended', { final_response: '第二次' }),
    ] } } });
    const entries = (await api.transcript('two')).entries;
    expect(entries.map((entry: any) => [entry.kind, entry.text])).toEqual([
      ['final', '第一次'], ['parent', '再来'], ['final', '第二次'],
    ]);
  });

  it('shows the terminal text an imported record carries', async () => {
    await load({ archives: { legacy_1: { v: 1, session_id: 'legacy_1', status: 'done', archived: true, read_only: true, terminal_text: '旧终端', events: [event(1, 'assistant_message', { text: '旧回复' })] } } });
    expect(await api.archiveScrollback('legacy_1')).toEqual({ text: '旧终端' });
    expect((await api.transcript('legacy_1')).entries).toMatchObject([{ kind: 'notice', text: '回复：旧回复' }]);
    expect(await api.archiveRecord('legacy_1')).toMatchObject({ resumable: false, resume_block_reason: '旧版历史，只读' });
  });

  it('marks the cleaned terminal text of a Hub record as plain text', async () => {
    const record = { v: 1, status: 'done', archived: true, events: [] };
    await load({ archives: {
      a: { ...record, session_id: 'a', terminal: { text: '第一行\n第二行', rev: 3, truncated: true } }, b: { ...record, session_id: 'b', terminal: null },
    } });
    expect(await api.archiveScrollback('a')).toEqual({ text: '第一行\n第二行', plain: true, truncated: true });
    expect(await api.archiveScrollback('b')).toEqual({ text: '', plain: true });
  });

  it('lists what an open session has been through, reading only what is new and filtering internal noise', async () => {
    const request = demoRequest('a', 'r1');
    const events = [event(1, 'started'), event(2, 'insights'), event(3, 'approval_requested', request),
      event(4, 'approval_published', { request_id: 'r1' }),
      event(5, 'answer_claimed', { ...request, claim: { decision: 'approve' } }),
      event(6, 'approval_resolved', { request_id: 'r1', approved: true }),
      event(7, 'resume_accepted', { command_id: 'web-9', text: '继续上次的工作' })];
    await load({ sessions: [{ session_id: 'a', task: '检查', events, requests: [demoRequest('a', 'r2')] }] });
    await api.listSessions();
    const first = await api.transcript('a');
    expect(first.entries.map((entry: any) => [entry.kind, entry.pending ?? null])).toEqual([
      ['task', null], ['interaction', false], ['parent', null], ['interaction', true]]);
    expect(first.entries[1]).toMatchObject({ resolution: { text: '已批准' } });
    expect(first.entries[2]).toMatchObject({ origin: 'console', text: '继续上次的工作' });
    expect(await api.transcript('a', 80, first.version)).toMatchObject({ unchanged: true });
    hub.set('a', { events: [...events, event(8, 'approval_requested', demoRequest('a', 'r2')), event(9, 'turn_ended', { error: 'engine_exited' })],
      status: 'failed', error: 'engine_exited', error_detail: 'HTTP 500 upstream' });
    await api.listSessions();
    const { entries } = await api.transcript('a', 80, first.version);
    expect(entries.map((entry: any) => entry.id)).toEqual(['task', 'r1', 'e7', 'r2', 'e9']);
    expect(entries[4].text).toBe('引擎意外退出：HTTP 500 upstream');
    expect(hub.calls.filter((call: any) => call.path.endsWith('/events')).at(-1).search).toBe('?after=7&limit=1000');
  });

  it('uses /api/sessions/{id}/feed for live structured tools, thinking, context_window and atomic approvals', async () => {
    const pending = demoRequest('a', 'r-live');
    let rev = 1;
    await load({
      sessions: [{ session_id: 'a', engine: 'codex', task: '检查' }],
      feeds: (id: string, query: URLSearchParams) => {
        if (id !== 'a') return null;
        const version = `f1:v${rev}`;
        if (query.get('since') === version) return { v: 1, session_id: 'a', unchanged: true, version };
        return {
          v: 1, session_id: 'a', engine: 'codex', status: 'running', archived: false, version,
          context_window: { used_tokens: 42_000, window_tokens: 258_400, source: 'token_count' },
          pending_request: rev === 2 ? pending : null,
          pending_waiting_on: rev === 2 ? 'parent' : null,
          entries: [
            { id: 'task', kind: 'task', text: '检查', timestamp: 10 },
            { id: 'i1:think:1', kind: 'thinking', text: '先看改动', timestamp: 11 },
            {
              id: 'i2:tool:c1', kind: 'tool', timestamp: 12,
              tool: {
                name: 'edit_file', title: 'src/a.rs', status: 'ok', input: '{"path":"src/a.rs"}', output: 'ok',
                diff: { kind: 'edit', before: 'old', after: 'new' }, files_changed: ['src/a.rs'], duration_ms: 120,
              },
            },
            ...(rev === 2 ? [{ id: 'r-live', kind: 'interaction', timestamp: 13, pending: true, waiting_on: 'parent', request: pending }] : []),
          ],
          hidden_count: 0, has_more: false, limit: Number(query.get('limit') ?? 80),
        };
      },
    });
    await api.listSessions();
    const first = await api.transcript('a');
    expect(first.context_window).toEqual({ used_tokens: 42_000, window_tokens: 258_400, source: 'token_count' });
    expect(first.entries.map((entry: any) => entry.kind)).toEqual(['task', 'thinking', 'tool']);
    expect(first.entries[2].tool).toMatchObject({ name: 'edit_file', status: 'ok', files_changed: ['src/a.rs'] });
    expect(await api.transcript('a', 80, first.version)).toEqual({ unchanged: true, version: first.version });

    // Even before listSessions() refreshes, /feed brings the live pending card in sync immediately.
    rev = 2;
    const second = await api.transcript('a', 80, first.version);
    expect(second.status).toBe('waiting_parent');
    expect(second.pending_interaction).toMatchObject({ request_id: 'r-live', waiting_on: 'parent' });
    expect(second.entries.at(-1)).toMatchObject({ kind: 'interaction', pending: true, interaction: { request_id: 'r-live' } });
    expect(hub.calls.some((call: any) => call.path === '/api/sessions/a/events')).toBe(false);
  });

  it('keeps the live record in step with the list and never opens a terminal elsewhere', async () => {
    await load({ sessions: [{ session_id: 'a', task: '检查', requests: [demoRequest('a', 'r1')] }], terminalUrl: () => 'ws://evil.example/t' });
    await api.listSessions();
    expect(await api.transcript('a')).toMatchObject({ status: 'waiting_parent', pending_interaction: { request_id: 'r1' } });
    await expect(api.terminalTicket('a')).rejects.toThrow('不在本机');
  });
});

describe('v2 parity restoration', () => {
  it('passes the session envelope through listSessions and keeps idle rows active', async () => {
    const recent = [{ id: 'ev1', kind: 'notice', text: 'Hub 已重启' }];
    const restart = { restart_id: 'rs-1', outcome: 'restarted' };
    await load({
      recent_events: recent, default_cwd: 'W:/work', doubao_dispatch_degraded: { reason: 'no_token' }, restart_result: restart,
      sessions: [{ session_id: 'empty', status: 'idle', engine: 'codex', task: '' }],
    });
    const data = await api.listSessions();
    expect(data).toMatchObject({
      recent_events: recent, default_cwd: 'W:/work', doubao_dispatch_degraded: { reason: 'no_token' }, restart_result: restart,
    });
    expect(data.sessions[0]).toMatchObject({ session_id: 'empty', status: 'idle', process_alive: true, turn_open: false });
  });

  it('sends a live interjection only to a running turn, and queues otherwise', async () => {
    await load({ sessions: [{ session_id: 'r' }] });
    await api.listSessions();
    await api.sendMessage('r', '插一句');
    expect(last()).toMatchObject({ action: 'send_to_subagent', target: { session_id: 'r' }, payload: { text: '插一句', intent: 'interject' } });
    await api.sendMessage('r', '等会再说', { intent: 'queue' });
    expect(last().payload).toEqual({ text: '等会再说', intent: 'queue' });
    hub.set('r', { status: 'idle' });
    await api.listSessions();
    await api.sendMessage('r', '下一轮再做');
    expect(last().payload).toEqual({ text: '下一轮再做', intent: 'queue' });
  });

  it('forwards the group scope flag when applying a principle to the whole group', async () => {
    await load({ sessions: [{ session_id: 'a', requests: [demoRequest('a', 'r1')] }] });
    await api.listSessions();
    await api.respondInteraction('a', { request_id: 'r1', decision: 'approve', approval_principle: '本组只读可以放行', principle_group_scope: true });
    expect(last().payload).toEqual({ decision: 'approve', approval_principle: '本组只读可以放行', principle_group_scope: true });
  });

  it('starts any profile with an empty task', async () => {
    await load();
    await expect(api.createSession({ profile_id: 'omp', task: '' })).resolves.toMatchObject({ session: { agent_type: 'omp' } });
    expect(last().payload).toEqual({ agent_type: 'omp', leaf_worker: false, task: '' });
  });

  it('deletes a managed account through the accounts channel', async () => {
    const id = 'acc0000000000000001';
    await load({ settings: { accounts: {
      accounts: { [id]: { engine: 'codex', name: '工作账号', enabled: true, state: 'ready', managed: true } },
      bindings: { codex: {}, agy: {} }, pools: { codex: [], agy: [] }, policies: {}, weights: {},
    } } });
    expect((await api.engineAccounts()).accounts.map((row: any) => row.id)).toContain(id);
    await api.engineAccounts({ engine: 'codex', account: id, action: 'delete' });
    expect(last()).toMatchObject({ action: 'configure', payload: { accounts: { delete: { engine: 'codex', account: id } } } });
    expect((await api.engineAccounts()).accounts.map((row: any) => row.id)).not.toContain(id);
  });

  it('acknowledges a restart result with an empty 204 body', async () => {
    await load();
    await expect(api.ackRestartResult('rs-1')).resolves.toEqual({ ok: true });
    expect(hub.acked).toEqual([{ restart_id: 'rs-1' }]);
    expect(hub.calls.find((call: any) => call.path === '/api/hub/restart-result/ack')).toMatchObject({ method: 'POST' });
    await load({ owner: false });
    await expect(api.ackRestartResult('rs-2')).rejects.toMatchObject({ status: 403 });
  });

  it('rescans profiles through POST /api/profiles/rescan and falls back to the refresh read', async () => {
    await load({ default_cwd: 'W:/work' });
    const catalog = await api.rescanProfiles();
    expect(hub.calls.some((call: any) => call.method === 'POST' && call.path === '/api/profiles/rescan')).toBe(true);
    expect(catalog).toMatchObject({ default_cwd: 'W:/work', profiles: { omp: { engine: 'omp' } }, engines_catalog: { omp: { enabled: true } } });

    vi.mocked(fetch).mockImplementationOnce(async () => new Response(JSON.stringify({ v: 1, error: 'unknown', code: 'unknown' }), { status: 404 }));
    const fallback = await api.rescanProfiles();
    const urls = vi.mocked(fetch).mock.calls.map(([url]) => String(url));
    expect(urls).toContain('/api/profiles?refresh=1');
    expect(fallback.profiles.omp).toBeTruthy();
  });

  it('reads the recent routing-critic audit log with the query the page asks for', async () => {
    const recent = {
      v: 1, window_hours: 48, limit: 20, total: 1,
      summary: { total: 1, pass: 1, warning: 0, high_risk: 0, overridden: 0, error: 0, block_rate: 0, override_rate: 0 },
      items: [{
        review_id: 'rv1', session_id: 's1', turn_id: 't1', created_at: 1_760_000_000, verdict: 'PASS', agent_type: 'codex',
        model: 'gpt-5.1', thinking_level: 'high', overridden: false, override_reason: null, summary: '没问题', reasons: [], latency_ms: 120, error_code: null,
      }],
    };
    await load({ routingRecent: recent });
    await expect(api.getRoutingCriticRecent({ limit: 20, windowHours: 48 })).resolves.toEqual(recent);
    expect(hub.calls.find((call: any) => call.path === '/api/routing-critic/recent')).toMatchObject({ search: '?limit=20&window_hours=48' });
  });

  it('probes the external approval reviewer backend with an empty body', async () => {
    const probe = { ok: false, latency_ms: 1200, mode: 'external_api', protocol: 'responses', model: 'gpt-5.1', error_code: 'http_401', detail: 'invalid api key' };
    await load({ reviewerProbe: probe });
    await expect(api.testApprovalReviewerConfig()).resolves.toEqual(probe);
    expect(hub.calls.find((call: any) => call.path === '/api/approval-reviewer/probe')).toMatchObject({ method: 'POST', body: {} });
  });

  it('saves every editable profile field the owner changed, and creates without a template', async () => {
    const caps = { follow_up: true, resume: true, interrupt: true, interactive: false, bypass: false };
    await load({ profiles: [{
      id: 'mine', engine: 'codex', enabled: true, available: true, reason: null, model: 'gpt-5.2-codex', models: ['gpt-5.2-codex'],
      model_notes: {}, name: '我的代理', description: null, when_to_use: null, thinking_level: null, capabilities: caps, editable: true,
      executable: 'codex.exe', cwd: 'W:/a', home: null, roots: ['W:/r'], env: { X: '1' }, args: ['--x'], bypass_approvals: true,
      max_concurrency: 3, mcp_servers: {}, loopback_proxy: null,
    }] });
    const catalog = await api.listProfiles();
    expect(catalog.profiles.mine).toMatchObject({
      editable: true, executable: 'codex.exe', cwd: 'W:/a', roots: ['W:/r'], env: { X: '1' }, args: ['--x'],
      bypass_approvals: true, max_concurrency: 3,
    });
    await api.saveProfile({ ...catalog.profiles.mine, name: '改名', env: { X: '2', Y: '3' }, args: ['--y'], max_concurrency: 4 });
    expect(last()).toMatchObject({ payload: { profiles: { mine: { name: '改名', env: { X: '2', Y: '3' }, args: ['--y'], max_concurrency: 4 } } } });

    await api.saveProfile({
      id: 'fresh', engine: 'codex', name: '新代理', enabled: true, default_model: '', default_thinking_level: '', description: null,
      when_to_use: null, executable: 'codex.exe', cwd: 'W:/fresh', env: { K: 'V' }, args: ['--x'], bypass_approvals: true,
      max_concurrency: 2, roots: ['W:/r'], models: ['gpt-5.2-codex'], mcp_servers: { fs: { command: 'fs.exe' } },
      loopback_proxy: 'http://127.0.0.1:7890',
    }, { createOnly: true });
    expect(last().payload).toEqual({
      create_profile: {
        id: 'fresh', engine: 'codex', name: '新代理', enabled: true, executable: 'codex.exe', cwd: 'W:/fresh', env: { K: 'V' },
        args: ['--x'], bypass_approvals: true, max_concurrency: 2, roots: ['W:/r'], models: ['gpt-5.2-codex'],
        mcp_servers: { fs: { command: 'fs.exe' } }, loopback_proxy: 'http://127.0.0.1:7890',
      },
    });
  });
});
