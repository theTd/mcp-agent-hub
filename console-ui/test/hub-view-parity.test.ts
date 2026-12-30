/** The v1 → view mapping restored for parity (Q1–Q3, Q6, Q8). */
import { describe, expect, it } from 'vitest';

// @ts-expect-error A plain ES module shared with the shipped console.
import { toCatalog, toDelivery, toInteraction, toReviewer, toSession } from '../../static/js/hub-view.js';

const reviewer = {
  approval_reviewer: { enabled: true },
  approval_reviewer_status: { requested: true, reason: 'requested' },
};

function backendRow(extra: Record<string, unknown> = {}) {
  return {
    session_id: 's1', status: 'idle', engine: 'codex', agent_type: 'codex-worker', owner: 'owner',
    spawned_by: { session_id: 'parent-1', title: '主任务' },
    git_root: 'W:/repo', worktree_name: 'feat/parity', git_repo_label: 'mcp-agent-hub · feat/parity', git_project_root: 'W:/repo',
    files_changed: ['a.ts', 'b.ts'], conversation_ref: 'conv-1', step_count: 7, current_activity: 'running tests',
    last_output_at_ms: 1_760_000_000_500, effective_model_label: 'GPT-5.2 Codex · high', approval_principle_group: 'grp-1',
    approval_reviewer: { enabled: false }, approval_reviewer_status: { requested: false, reason: 'not_opted_in' },
    undelivered_count: 2, undelivered_since_ms: 1_759_999_000_000,
    created_at_ms: 1_759_000_000_000, updated_at_ms: 1_760_000_000_000,
    ...extra,
  };
}

describe('toSession parity fields (Q1)', () => {
  it('passes every v2 backend field straight through', () => {
    const session = toSession(backendRow());
    expect(session).toMatchObject({
      session_id: 's1',
      status: 'idle',
      process_alive: true,
      turn_open: false,
      effective_model: null,
      effective_model_label: 'GPT-5.2 Codex · high',
      spawned_by: { session_id: 'parent-1', title: '主任务' },
      git_root: 'W:/repo',
      worktree_name: 'feat/parity',
      git_repo_label: 'mcp-agent-hub · feat/parity',
      git_project_root: 'W:/repo',
      files_changed: ['a.ts', 'b.ts'],
      conversation_ref: 'conv-1',
      step_count: 7,
      current_activity: 'running tests',
      last_output_at: 1_760_000_000.5,
      approval_principle_group: 'grp-1',
      approval_reviewer: { enabled: false },
      approval_reviewer_status: { requested: false, reason: 'not_opted_in' },
      undelivered_count: 2,
      undelivered_since: 1_759_999_000,
    });
  });

  it('keeps an empty interactive session active so it opens the composer in followup mode', () => {
    const idle = toSession({ session_id: 'empty', status: 'idle', engine: 'codex', task: '' });
    expect(idle).toMatchObject({ status: 'idle', process_alive: true, turn_open: false, task: '', title: null });
  });

  it('uses spawned_by as given, falls back to the legacy owner only when it is absent', () => {
    expect(toSession(backendRow({ spawned_by: null })).spawned_by).toBeNull();
    expect(toSession(backendRow({ spawned_by: { process: 'hub', pid: 4242 } })).spawned_by).toEqual({ process: 'hub', pid: 4242 });
    const legacy = backendRow({ owner: 'policy' });
    delete (legacy as Record<string, unknown>).spawned_by;
    expect(toSession(legacy).spawned_by).toEqual({ process: '审批代理' });
    const plain = backendRow({ owner: 'owner' });
    delete (plain as Record<string, unknown>).spawned_by;
    expect(toSession(plain).spawned_by).toEqual({ process: 'owner' });
  });

  it('falls back to defaults when the backend omits the new fields', () => {
    const session = toSession({ session_id: 'bare', status: 'running', engine: 'codex', task: '检查' });
    expect(session).toMatchObject({
      files_changed: [], conversation_ref: null, step_count: 0, current_activity: null, last_output_at: null,
      effective_model_label: null, approval_principle_group: null, approval_reviewer: null, approval_reviewer_status: null,
      undelivered_count: 0, undelivered_since: null, git_root: null, worktree_name: null, git_repo_label: null, git_project_root: null,
    });
  });

  it('prefers the row reviewer fields and falls back to the session approval read', () => {
    expect(toSession(backendRow(), { reviewer })).toMatchObject({
      approval_reviewer: { enabled: false },
      approval_reviewer_status: { requested: false, reason: 'not_opted_in' },
    });
    const bare = toSession({ session_id: 'bare', status: 'running', engine: 'codex' }, { reviewer });
    expect(bare).toMatchObject({
      approval_reviewer: { enabled: true },
      approval_reviewer_status: { requested: true, reason: 'requested' },
    });
  });
});

describe('toInteraction and toDelivery parity (Q1, Q8)', () => {
  it('passes active_principles through', () => {
    const principles = [{ id: 'p1', scope: 'group', text: '只读操作可以放行' }];
    const interaction = toInteraction({
      request_id: 'r1', session_id: 's1', tool: 'bash', command: 'rm -rf build', options: ['approve', 'deny'], active_principles: principles,
    }, { waitingOn: 'parent', engine: 'codex' });
    expect(interaction.active_principles).toEqual(principles);
    expect(toInteraction({ request_id: 'r2', session_id: 's1', options: ['approve', 'deny'] }).active_principles).toBeNull();
  });

  it('says when a live interjection was queued instead, and knows account_in_use', () => {
    expect(toDelivery({ state: 'queued', command_id: 'c1', fallback_reason: 'turn_not_running' }, '补充', 10))
      .toMatchObject({ state: 'pending', reason: '已改为排队：turn_not_running' });
    expect(toDelivery({ state: 'failed', command_id: 'c2', error: 'account_in_use' }, '补充', 10))
      .toMatchObject({ state: 'failed', reason: '这个账号还有未归档的活跃会话，请先关闭后再删除' });
    // A receipt error outranks the fallback note.
    expect(toDelivery({ state: 'failed', command_id: 'c3', error: 'terminated', fallback_reason: 'turn_not_running' }, '补充', 10).reason)
      .toBe('已终止');
  });
});

describe('model discovery and friendly labels (Q3)', () => {
  const profiles = [{
    id: 'codex', engine: 'codex', enabled: true, available: true, reason: null,
    model: 'gpt-5.2-codex', models: ['gpt-5.2-codex', 'gpt-5.1-codex-mini'], model_notes: { 'gpt-5.2-codex': '主力' },
    model_details: [
      { id: 'gpt-5.2-codex', label: 'gpt-5.2-codex', display_name: 'GPT-5.2 Codex', thinking_levels: ['low', 'high'], context_window: 272_000 },
      { id: 'gpt-5.1-codex-mini', display_name: 'GPT-5.1 Codex Mini', thinking_levels: ['low', 'medium'] },
    ],
    thinking_levels: ['low', 'medium', 'high'], name: 'Codex', description: null, when_to_use: null, thinking_level: null,
    capabilities: { follow_up: true, interactive: false, bypass: false }, running: 0, queued: 0, limit: 2, editable: true,
    executable: 'codex.exe', cwd: 'W:/dev', home: null, roots: ['W:/extra'], env: { A: '1' }, args: ['--full-auto'],
    bypass_approvals: true, max_concurrency: 3, mcp_servers: { fs: { command: 'fs.exe' } }, models_list: null,
    loopback_proxy: 'http://127.0.0.1:7890',
  }];
  const payload = {
    v: 1, default_cwd: 'W:/work', can_edit_profiles: true, profiles, concurrency: { engines: {} }, load: [],
    routing: { revision: 3, active: '', items: [] },
  };
  const settings = {
    engines: { codex: { enabled: true, default_model: 'gpt-5.2-codex', thinking_levels: ['minimal'], model_notes: { 'gpt-5.1-codex-mini': '轻量' } } },
    profiles: { codex: { editable: true, executable: 'codex.exe', cwd: 'W:/dev', roots: ['W:/extra'], env: { A: '1' }, args: ['--full-auto'], max_concurrency: 3 } },
    accounts: { usage: {} },
    routing: { revision: 3, active: '', items: [] },
  };

  it('maps model_details into engine models with display names, thinking levels and context windows', () => {
    const catalog = toCatalog(payload, settings, []);
    expect(catalog.default_cwd).toBe('W:/work');
    expect(catalog.can_edit_profiles).toBe(true);
    const engine = catalog.engines_catalog.codex;
    expect(engine).toMatchObject({
      name: 'codex', enabled: true, installed: true, default_model: 'gpt-5.2-codex',
      thinking_levels: expect.arrayContaining(['minimal', 'low', 'medium', 'high']),
    });
    expect(engine.models).toEqual([
      {
        id: 'gpt-5.2-codex', label: 'GPT-5.2 Codex', display_name: 'GPT-5.2 Codex', enabled: true, note: '主力',
        thinking_levels: ['low', 'high'], context_window: 272_000,
      },
      {
        id: 'gpt-5.1-codex-mini', label: 'GPT-5.1 Codex Mini', display_name: 'GPT-5.1 Codex Mini', enabled: true, note: '轻量',
        thinking_levels: ['low', 'medium'],
      },
    ]);
  });

  it('keeps every editable profile field for the owner and derives the default cwd', () => {
    const catalog = toCatalog(payload, settings, []);
    expect(catalog.profiles.codex).toMatchObject({
      id: 'codex', engine: 'codex', editable: true, executable: 'codex.exe', cwd: 'W:/dev', home: null,
      roots: ['W:/extra'], env: { A: '1' }, args: ['--full-auto'], bypass_approvals: true, max_concurrency: 3,
      mcp_servers: { fs: { command: 'fs.exe' } }, loopback_proxy: 'http://127.0.0.1:7890',
    });
    const noEnv = toCatalog({ ...payload, default_cwd: undefined, can_edit_profiles: undefined }, null, []);
    expect(noEnv.default_cwd).toBe('');
    expect(noEnv.profiles.codex.editable).toBe(true);
    expect(noEnv.profiles.codex.executable).toBe('codex.exe');
  });
});

describe('toReviewer external backend summary (Q6)', () => {
  it('passes only the masked backend summary and never a secret', () => {
    const reviewer = toReviewer({
      approval: {
        agent: 'review', review: { enabled: true, engines: { codex: true } },
        backend: {
          configured: true, enabled: true, protocol: 'chat_completions', base_url: 'https://api.example.com/v1', model: 'gpt-5.1',
          reasoning_effort: 'high', timeout_sec: 30, max_concurrency: 4, api_key_configured: true,
          api_key: 'sk-secret-value', max_input_chars: 9000,
        },
      },
      profiles: { review: { engine: 'codex', name: '审批评审', model: 'gpt-5.1', capabilities: {} } },
    });
    expect(reviewer.backend).toEqual({
      configured: true, enabled: true, protocol: 'chat_completions', base_url: 'https://api.example.com/v1', model: 'gpt-5.1',
      reasoning_effort: 'high', timeout_sec: 30, max_concurrency: 4, api_key_configured: true,
    });
    expect(JSON.stringify(reviewer)).not.toContain('sk-secret-value');
    expect(JSON.stringify(reviewer)).not.toContain('max_input_chars');
  });

  it('reads an inline review.backend and reports null when no backend is configured', () => {
    const inline = toReviewer({
      approval: { review: { enabled: true, backend: { configured: true, protocol: 'responses', model: 'gpt-5.1' } } }, profiles: {},
    });
    expect(inline.backend).toMatchObject({ configured: true, enabled: true, protocol: 'responses', model: 'gpt-5.1', api_key_configured: false, base_url: null });
    expect(toReviewer({ approval: { review: { enabled: true } }, profiles: {} }).backend).toBeNull();
    expect(toReviewer({ approval: { review: { enabled: true }, backend: null }, profiles: {} }).backend).toBeNull();
  });
});

describe('catalog parity for active failovers and removable profiles (R1)', () => {
  const items = [
    { id: 'main', name: '主路由', description: '', instructions: '', version: 2 },
    { id: 'backup', name: '备用路由', description: '', instructions: '', version: 1 },
  ];

  it('maps settings.routing.failovers from milliseconds to epoch seconds in presets', () => {
    const mapping = toCatalog(
      { profiles: [], routing: { revision: 4, active: 'main', items } },
      { routing: { revision: 4, active: 'main', items, failovers: { main: { id: 'backup', until_ms: 1_760_003_600_500 } } } },
    );
    expect(mapping.presets.failovers).toEqual({ main: { id: 'backup', until: 1_760_003_600.5 } });
    expect(mapping.presets.version).toBe(4);
    expect(mapping.presets.items).toEqual(items);

    const empty = toCatalog({ profiles: [] }, { routing: { revision: 4, active: 'main', items } });
    expect(empty.presets.failovers).toEqual({});
    const malformed = toCatalog({ profiles: [] }, {
      routing: { revision: 4, active: 'main', items, failovers: { broken: { id: 'backup' }, alsoBroken: null } },
    });
    expect(malformed.presets.failovers).toEqual({});
  });

  it('passes removable through from the owner row and leaves it absent on older Hubs', () => {
    const catalog = toCatalog({
      profiles: [
        { id: 'trusted', engine: 'codex', enabled: true, available: true, editable: false, removable: false },
        { id: 'owned', engine: 'codex', enabled: true, available: true, editable: true, removable: true },
        { id: 'legacy', engine: 'codex', enabled: true, available: true, template: 'trusted' },
      ],
    }, null);
    expect(catalog.profiles.trusted.removable).toBe(false);
    expect(catalog.profiles.owned.removable).toBe(true);
    expect(catalog.profiles.legacy).not.toHaveProperty('removable');
  });
});
