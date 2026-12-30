import { describe, expect, it } from 'vitest';

import {
  COMPLETED_GROUP_KEY,
  deriveAttentionItem,
  deriveAttentionItems,
  deriveAttentionQueue,
  deriveFleetSections,
  engineCode,
  engineLabel,
  flattenFleetOrder,
  formatAge,
  formatDuration,
  isGroupCollapsed,
  QUEUED_GROUP_KEY,
  sessionLabel,
  statusLabel,
  statusTone,
} from '../src/fleet-derivations';
import type {
  ConsolePendingInteraction,
  HubSession,
} from '../src/hub-types';
import { normalizeSessionsSnapshot } from '../src/hub-types';

let counter = 0;

function pending(patch: Partial<ConsolePendingInteraction> = {}): ConsolePendingInteraction {
  return {
    request_id: 'req-1',
    session_id: 's-1',
    engine: 'codex',
    kind: 'approval_request',
    title: 'Approve command',
    summary: 'rm -rf build',
    prompt: '',
    source: 'codex',
    created_at: 1_000,
    waiting_on: 'parent',
    can_respond: true,
    options: ['1', '2'],
    option_actions: ['approve_once', 'deny'],
    escalated_by_reviewer: false,
    escalation_reason: null,
    gate_stage: null,
    gate_detail: null,
    subject_kind: null,
    subject_family: null,
    subject_summary: null,
    principle_required: false,
    active_principles: { count: 0, items: [] },
    review: null,
    ...patch,
  };
}

function session(patch: Partial<HubSession> = {}): HubSession {
  const id = patch.session_id ?? `s-${(counter += 1)}`;
  return {
    session_id: id,
    title: null,
    task: null,
    engine: 'codex',
    agent_type: null,
    profile_id: null,
    model: null,
    effective_model: null,
    effective_model_label: null,
    effective_thinking_level: null,
    cwd: 'E:\\repo',
    status: 'running',
    end_reason: null,
    process_alive: true,
    turn_open: false,
    current_activity: null,
    step_count: 0,
    created_at: 1_000,
    updated_at: 1_000,
    last_output_at: 1_000,
    ended_at: null,
    pending_interaction: null,
    ...patch,
  };
}

describe('engineCode / engineLabel', () => {
  it('maps every shipped engine to two letters', () => {
    expect(engineCode('codex')).toBe('cx');
    expect(engineCode('claude')).toBe('cl');
    expect(engineCode('doubao')).toBe('db');
    expect(engineCode('agy')).toBe('ag');
    expect(engineCode('omp')).toBe('om');
    expect(engineCode('kimi')).toBe('km');
    expect(engineCode('pwsh')).toBe('ps');
  });

  it('normalises case, trims, and keeps unknown engines readable', () => {
    expect(engineCode(' Claude ')).toBe('cl');
    expect(engineCode('gemini')).toBe('ge');
    expect(engineCode('')).toBe('');
    expect(engineCode(null)).toBe('');
    expect(engineCode(undefined)).toBe('');
  });

  it('labels known engines in their own words and unknown ones by id', () => {
    expect(engineLabel('codex')).toBe('Codex');
    expect(engineLabel('doubao')).toBe('豆包');
    expect(engineLabel('pwsh')).toBe('PowerShell');
    expect(engineLabel('gemini')).toBe('gemini');
    expect(engineLabel('')).toBe('未知引擎');
  });
});

describe('formatDuration / formatAge', () => {
  it('walks seconds, minutes, hours-with-minutes, days', () => {
    expect(formatDuration(0)).toBe('0s');
    expect(formatDuration(45)).toBe('45s');
    expect(formatDuration(59)).toBe('59s');
    expect(formatDuration(60)).toBe('1m');
    expect(formatDuration(3599)).toBe('59m');
    expect(formatDuration(3600)).toBe('1h00');
    expect(formatDuration(3840)).toBe('1h04');
    expect(formatDuration(86_400)).toBe('1d');
    expect(formatDuration(86_400 * 30)).toBe('30d');
  });

  it('treats missing or negative input as zero', () => {
    expect(formatDuration(null)).toBe('0s');
    expect(formatDuration(undefined)).toBe('0s');
    expect(formatDuration(-5)).toBe('0s');
    expect(formatDuration(Number.NaN)).toBe('0s');
  });

  it('switches to weeks for age, but never for duration', () => {
    expect(formatAge(45)).toBe('45s');
    expect(formatAge(300)).toBe('5m');
    expect(formatAge(3840)).toBe('1h04');
    expect(formatAge(86_400 * 3)).toBe('3d');
    expect(formatAge(86_400 * 6)).toBe('6d');
    expect(formatAge(86_400 * 7)).toBe('1w');
    expect(formatAge(86_400 * 14)).toBe('2w');
    expect(formatDuration(86_400 * 14)).toBe('14d');
  });
});

describe('sessionLabel / statusLabel / statusTone', () => {
  it('prefers the title, then the first task line, then the id', () => {
    expect(sessionLabel(session({ session_id: 'abc', title: 'Build the wall' }))).toBe('Build the wall');
    expect(sessionLabel(session({ session_id: 'abc', task: '\n\n  fix the bug  \nmore' }))).toBe('fix the bug');
    expect(sessionLabel(session({ session_id: 'abcdefghijklmnop' }))).toBe('abcdefghijkl');
  });

  it('clips a long task line instead of wrapping the row', () => {
    const task = 'x'.repeat(90);
    const label = sessionLabel(session({ task }));
    expect(label.endsWith('…')).toBe(true);
    expect(label.length).toBe(60);
  });

  it('names every status the hub emits', () => {
    expect(statusLabel('waiting_parent')).toBe('等待主 Agent');
    expect(statusLabel('idle')).toBe('待命');
    expect(statusLabel('crashed')).toBe('异常退出');
    expect(statusLabel('queued')).toBe('排队中');
    expect(statusLabel('unknown')).toBe('unknown');
    expect(statusLabel('')).toBe('未知');
  });

  it('collapses statuses into the four shared tones', () => {
    expect(statusTone('running')).toBe('run');
    expect(statusTone('resumed')).toBe('run');
    expect(statusTone('waiting_parent')).toBe('warning');
    expect(statusTone('interrupted')).toBe('warning');
    expect(statusTone('crashed')).toBe('danger');
    expect(statusTone('failed')).toBe('danger');
    expect(statusTone('completed')).toBe('done');
    expect(statusTone('exited')).toBe('done');
    expect(statusTone('queued')).toBe('muted');
    expect(statusTone(null)).toBe('muted');
  });
});

describe('deriveAttentionItem', () => {
  it('puts an escalated parent-owned approval at the top tier', () => {
    const item = deriveAttentionItem(session({
      session_id: 'esc',
      pending_interaction: pending({ escalated_by_reviewer: true, review: {
        summary: 'reviewer suggests deny',
        suggestion: 'deny',
        decision: 'deny',
        reason_code: 'dangerous',
      } }),
    }));
    expect(item?.tier).toBe('escalated');
    expect(item?.escalated).toBe(true);
    expect(item?.requestId).toBe('req-1');
    expect(item?.label).toBe('原则建议');
    expect(item?.ask).toBe('rm -rf build');
    expect(item?.timestamp).toBe(1_000);
  });

  it('keeps a reviewer-owned request out of the parent queue', () => {
    const item = deriveAttentionItem(session({
      pending_interaction: pending({ waiting_on: 'reviewer', can_respond: true }),
    }));
    expect(item).toBeNull();
  });

  it('never escalates a reviewer-owned request, and still reports the row for its own reasons', () => {
    // Reviewer-owned work is not the user's to answer, even when the reviewer flagged it.
    expect(deriveAttentionItem(session({
      session_id: 'rev',
      pending_interaction: pending({
        waiting_on: 'reviewer',
        escalated_by_reviewer: true,
        review: { summary: 'needs a look', suggestion: 'deny', decision: 'deny', reason_code: 'scope' },
      }),
    }))).toBeNull();

    // The same row still reaches the queue for an outcome the user does own: nothing was delivered.
    expect(deriveAttentionItem(session({
      session_id: 'rev-undelivered',
      pending_interaction: pending({ waiting_on: 'reviewer' }),
      undelivered_count: 1,
      final_response_preview: 'ready',
    }))?.tier).toBe('undelivered');

    // …or because the process died under it.
    expect(deriveAttentionItem(session({
      session_id: 'rev-crashed',
      status: 'crashed',
      process_alive: false,
      pending_interaction: pending({ waiting_on: 'reviewer' }),
    }))?.tier).toBe('error');
  });

  it('ranks plain approvals and questions below an escalation', () => {
    const approval = deriveAttentionItem(session({ pending_interaction: pending() }));
    const question = deriveAttentionItem(session({ pending_interaction: pending({ kind: 'question' }) }));
    expect(approval?.tier).toBe('approval');
    expect(question?.tier).toBe('question');
    expect(question?.label).toBe('待回复');
  });

  it('answers a legacy payload with no waiting_on when can_respond says yes', () => {
    const item = deriveAttentionItem(session({
      pending_interaction: pending({ waiting_on: null, can_respond: true }),
    }));
    expect(item?.tier).toBe('approval');
    expect(item?.canRespond).toBe(true);
  });

  it('does not answer a legacy payload that never claimed can_respond', () => {
    const item = deriveAttentionItem(session({
      pending_interaction: pending({ waiting_on: null, can_respond: false }),
    }));
    expect(item).toBeNull();
  });

  it('surfaces undelivered output and dates it from its onset', () => {
    const item = deriveAttentionItem(session({
      undelivered_count: 2,
      undelivered_since: 2_000,
      final_response_preview: 'done, but not delivered',
    }));
    expect(item?.tier).toBe('undelivered');
    expect(item?.timestamp).toBe(2_000);
    expect(item?.requestId).toBeNull();
    expect(item?.ask).toBe('done, but not delivered');
  });

  it('falls back to creation time when the onset is unknown', () => {
    const item = deriveAttentionItem(session({ undelivered_count: 1, last_output_at: 3_000 }));
    expect(item?.tier).toBe('undelivered');
    expect(item?.timestamp).toBe(1_000);
  });

  it('reports a crash, and dates it from the end time', () => {
    const item = deriveAttentionItem(session({
      status: 'crashed',
      process_alive: false,
      end_reason: 'crashed',
      ended_at: 4_000,
    }));
    expect(item?.tier).toBe('error');
    expect(item?.timestamp).toBe(4_000);
    expect(item?.ask).toBe('crashed');
  });

  it('reports a failed turn on a session that is still alive', () => {
    const item = deriveAttentionItem(session({
      status: 'running',
      last_turn_outcome: 'error',
      last_turn_error_at: 5_000,
      last_turn_error: { kind: 'rate_limit', message: 'quota exhausted' },
    }));
    expect(item?.tier).toBe('error');
    expect(item?.timestamp).toBe(5_000);
    expect(item?.ask).toBe('quota exhausted');
  });

  it('treats a plain abort as a person\'s own choice, not attention', () => {
    expect(deriveAttentionItem(session({ status: 'completed', end_reason: 'aborted' }))).toBeNull();
  });

  it('never lets one session appear twice', () => {
    const duplicated = session({
      session_id: 'dup',
      pending_interaction: pending(),
    });
    const items = deriveAttentionItems([duplicated, duplicated]);
    expect(items).toHaveLength(1);
  });
});

describe('closed sessions never stay in 需要处理', () => {
  /** The `/api/sessions` shape `hub-store.applyEnvelope` folds into `snapshot.sessions`. */
  function envelope(live: Array<Record<string, unknown>>, persisted: Array<Record<string, unknown>>) {
    return normalizeSessionsSnapshot({ sessions: live, persisted_sessions: persisted });
  }

  const failedTurn = {
    last_turn_outcome: 'error',
    last_turn_error: { kind: 'network', message: 'socket hang up' },
  };

  it('drops a persisted terminated row whose last turn failed', () => {
    const snapshot = envelope([], [{
      session_id: 'old-terminated',
      engine: 'codex',
      status: 'terminated',
      process_alive: false,
      ended_at: 4_000,
      ...failedTurn,
    }]);

    const [row] = snapshot.persisted_sessions;
    expect(row?.archived).toBe(true);
    expect(deriveAttentionItem(row!)).toBeNull();

    const sections = deriveFleetSections([...snapshot.sessions, ...snapshot.persisted_sessions]);
    expect(sections.attention).toEqual([]);
    expect(sections.counts.attention).toBe(0);
    expect(sections.wallSections.some((section) => section.kind === 'attention')).toBe(false);
  });

  it('drops a persisted crashed row that the archive already holds', () => {
    const snapshot = envelope([], [{
      session_id: 'old-crashed',
      engine: 'claude',
      status: 'crashed',
      end_reason: 'crashed',
      process_alive: false,
      ended_at: 4_000,
      last_turn_outcome: 'error',
    }]);

    const [row] = snapshot.persisted_sessions;
    expect(row?.archived).toBe(true);
    expect(deriveAttentionItem(row!)).toBeNull();
    expect(deriveFleetSections(snapshot.persisted_sessions).attention).toEqual([]);
  });

  it('drops a live terminated or exited row that carries an older error', () => {
    expect(deriveAttentionItem(session({
      session_id: 'live-terminated',
      status: 'terminated',
      end_reason: 'terminated',
      ended_at: 4_000,
      ...failedTurn,
    }))).toBeNull();

    expect(deriveAttentionItem(session({
      session_id: 'live-exited',
      status: 'exited',
      end_reason: 'user_closed',
      ended_at: 4_000,
      last_turn_outcome: 'error',
    }))).toBeNull();

    // The same row still refuses a stale request and stale undelivered output, not just the crash.
    expect(deriveAttentionItem(session({
      session_id: 'live-terminated-pending',
      status: 'terminated',
      ended_at: 4_000,
      pending_interaction: pending(),
      undelivered_count: 2,
    }))).toBeNull();
  });

  it('keeps a live crashed row in 需要处理 until it is archived', () => {
    const live = session({
      session_id: 'live-crash',
      status: 'crashed',
      end_reason: 'crashed',
      process_alive: false,
      ended_at: 4_000,
      last_turn_outcome: 'error',
    });

    expect(deriveAttentionItem(live)?.tier).toBe('error');
    const before = deriveFleetSections([live]);
    expect(before.counts.attention).toBe(1);
    expect(before.attention[0]?.sessionId).toBe('live-crash');

    // Once the hub has archived it, the same row is history and leaves the pinned zone.
    const archived = envelope([], [{ ...live, archived_at: 5_000 }]).persisted_sessions;
    expect(archived[0]?.archived).toBe(true);
    expect(deriveAttentionItem(archived[0]!)).toBeNull();
    expect(deriveFleetSections(archived).counts.attention).toBe(0);
  });

  it('keeps a live completed row with a failed turn in 需要处理', () => {
    const [live] = envelope([
      { session_id: 'live-completed', engine: 'codex', status: 'completed', ended_at: null, ...failedTurn },
    ], []).sessions;
    expect(live?.archived).toBe(false);
    expect(deriveAttentionItem(live!)?.tier).toBe('error');
  });

  it('leaves live sessions unarchived even when the envelope also lists them as persisted', () => {
    const snapshot = envelope(
      [{ session_id: 'both', engine: 'codex', status: 'running' }],
      [{ session_id: 'both', engine: 'codex', status: 'terminated', ended_at: 4_000 }],
    );
    expect(snapshot.sessions.map((row) => row.session_id)).toEqual(['both']);
    expect(snapshot.sessions[0]?.archived).toBe(false);
    expect(snapshot.persisted_sessions).toEqual([]);
  });

  it('reads archived_at 0 as "not reported" and a real stamp as archived', () => {
    const snapshot = envelope([
      { session_id: 'no-stamp', status: 'running', archived_at: 0 },
      { session_id: 'stamped', status: 'running', archived_at: 1_500 },
      { session_id: 'flag', status: 'running', archived: true },
    ], []);
    expect(snapshot.sessions.map((row) => row.archived)).toEqual([false, true, true]);
  });
});

describe('deriveAttentionItems ordering', () => {
  it('sorts by tier, then oldest request first, then session id', () => {
    const items = deriveAttentionItems([
      session({ session_id: 'b-approval-new', pending_interaction: pending({ created_at: 300 }) }),
      session({ session_id: 'a-approval-old', pending_interaction: pending({ created_at: 200 }) }),
      session({ session_id: 'q', pending_interaction: pending({ kind: 'question', created_at: 100 }) }),
      session({ session_id: 'esc', pending_interaction: pending({ escalated_by_reviewer: true, created_at: 900 }) }),
      session({ session_id: 'err', status: 'crashed', ended_at: 50 }),
      session({ session_id: 'und', undelivered_count: 1, undelivered_since: 20 }),
    ]);
    expect(items.map((item) => item.sessionId)).toEqual([
      'esc',
      'a-approval-old',
      'b-approval-new',
      'q',
      'und',
      'err',
    ]);
  });

  it('puts rows with no timestamp after dated ones in the same tier', () => {
    const items = deriveAttentionItems([
      session({ session_id: 'no-date', status: 'crashed', ended_at: null, created_at: null }),
      session({ session_id: 'dated', status: 'crashed', ended_at: 10, created_at: null }),
    ]);
    expect(items.map((item) => item.sessionId)).toEqual(['dated', 'no-date']);
  });

  it('keeps only answerable request tiers in the parent queue', () => {
    const sessions = [
      session({ session_id: 'esc', pending_interaction: pending({ escalated_by_reviewer: true }) }),
      session({ session_id: 'app', pending_interaction: pending() }),
      session({ session_id: 'q', pending_interaction: pending({ kind: 'question' }) }),
      session({ session_id: 'und', undelivered_count: 1 }),
      session({ session_id: 'err', status: 'crashed' }),
    ];
    const queue = deriveAttentionQueue(deriveAttentionItems(sessions));
    expect(queue.map((item) => item.sessionId)).toEqual(['esc', 'app', 'q']);
    expect(queue.every((item) => item.requestId !== null)).toBe(true);
  });
});

describe('deriveFleetSections grouping', () => {
  const repo = {
    git_root: 'E:\\misc\\mcp-agent-hub',
    git_repo_label: 'mcp-agent-hub',
    worktree_name: 'feat-uiux-wave1',
  };

  it('merges nested and sibling worktrees with the main checkout', () => {
    const main = { git_repo_label: 'repo', git_project_root: 'E:\\repo' };
    const { activeGroups } = deriveFleetSections([
      session({ ...main, session_id: 'main', git_root: 'E:\\repo' }),
      session({ ...main, session_id: 'a', git_root: 'E:/repo/.worktrees/feat-a', worktree_name: 'feat-a' }),
      session({ ...main, session_id: 'b', git_project_root: ' e:/repo/', git_root: 'E:/_repo-wt-b', worktree_name: '_repo-wt-b' }),
    ]);
    expect(activeGroups).toMatchObject([{ key: 'git:e:/repo', label: 'repo', count: 3 }]);
  });

  it('adds parent names only to distinct projects sharing a label', () => {
    const { activeGroups } = deriveFleetSections([
      session({ session_id: 'a', git_project_root: 'E:\\work\\app', git_repo_label: 'app' }),
      session({ session_id: 'b', git_project_root: 'D:/personal/app/', git_repo_label: 'app' }),
      session({ session_id: 'c', git_project_root: 'D:/personal/trek' }),
    ]);
    expect(activeGroups.map(group => group.label).sort()).toEqual(['app (personal)', 'app (work)', 'trek']);
  });

  it('uses the shared repo label on older hubs', () => {
    const { activeGroups } = deriveFleetSections([
      session({ ...repo, session_id: 'main', worktree_name: null }),
      session({ ...repo, session_id: 'linked', git_root: 'E:/other' }),
    ]);
    expect(activeGroups).toMatchObject([{ key: 'repo:mcp-agent-hub', label: 'mcp-agent-hub', count: 2 }]);
  });

  it('normalizes non-git folders and preserves filesystem roots', () => {
    const { activeGroups } = deriveFleetSections(['E:\\Work\\App', 'e:/work/app/', 'C:/', '/'].map(
      (cwd, i) => session({ session_id: String(i), cwd }),
    ));
    expect(activeGroups.map(group => group.key).sort()).toEqual(['path:/', 'path:c:/', 'path:e:/work/app']);
  });

  it('falls back to the folder name, then to 未分组', () => {
    const byFolder = deriveFleetSections([session({ cwd: 'E:\\misc\\mcp-agent-hub' })]);
    expect(byFolder.activeGroups[0]?.label).toBe('mcp-agent-hub');

    const orphan = deriveFleetSections([session({ cwd: null })]);
    expect(orphan.activeGroups[0]?.key).toBe('__other__');
    expect(orphan.activeGroups[0]?.label).toBe('未分组');
  });

  it('groups by parent session, by external process, and by console launch', () => {
    const sections = deriveFleetSections([
      session({ session_id: 'c1', spawned_by: { session_id: 'p1', title: 'Parent A' } }),
      session({ session_id: 'c2', spawned_by: { process: 'node', pid: 42 } }),
      session({ session_id: 'c3', spawned_by: { process: 'node', pid: null } }),
      session({ session_id: 'c4', spawned_by: null }),
    ], { groupBy: 'parent' });

    const labels = sections.activeGroups.map((group) => group.label).sort();
    expect(labels).toEqual(['Parent A', 'node', 'node (42)', '控制台直接启动'].sort());
    const keys = sections.activeGroups.map((group) => group.key);
    expect(keys).toContain('p1');
    expect(keys).toContain('proc:node:42');
    expect(keys).toContain('__root__');
  });

  it('groups by engine using display names', () => {
    const sections = deriveFleetSections([
      session({ session_id: 'e1', engine: 'codex' }),
      session({ session_id: 'e2', engine: 'doubao' }),
      session({ session_id: 'e3', engine: 'gemini' }),
    ], { groupBy: 'engine' });
    const labels = sections.activeGroups.map((group) => group.label).sort();
    expect(labels).toEqual(['Codex', 'gemini', '豆包'].sort());
  });

  it('buckets by status with 等待处理 first and 启动中 last', () => {
    const sections = deriveFleetSections([
      session({ session_id: 'run', status: 'running' }),
      session({ session_id: 'start', status: 'starting' }),
      session({ session_id: 'wait', pending_interaction: pending() }),
    ], { groupBy: 'status' });
    expect(sections.activeGroups.map((group) => group.label)).toEqual(['等待处理', '运行中', '启动中']);
    expect(sections.activeGroups.map((group) => group.count)).toEqual([1, 1, 1]);
  });

  it('collapses everything into one group for groupBy none', () => {
    const sections = deriveFleetSections([
      session({ session_id: 'x1', engine: 'codex' }),
      session({ session_id: 'x2', engine: 'claude' }),
    ], { groupBy: 'none' });
    expect(sections.activeGroups).toHaveLength(1);
    expect(sections.activeGroups[0]?.key).toBe('__all__');
    expect(sections.activeGroups[0]?.label).toBe('全部会话');
    expect(sections.activeGroups[0]?.count).toBe(2);
  });

  it('keeps project sections and cards in place when only output timestamps change', () => {
    const sessions = [
      session({ session_id: 'old', cwd: '/a', created_at: 10, last_output_at: 11 }),
      session({ session_id: 'mid', cwd: '/a', created_at: 20, last_output_at: 21 }),
      session({ session_id: 'new', cwd: '/b', created_at: 30, last_output_at: 31 }),
    ];
    const refreshed = sessions.map((item) =>
      item.session_id === 'old' ? { ...item, last_output_at: 40 } : item,
    );
    for (const snapshot of [sessions, refreshed]) {
      const order = deriveFleetSections(snapshot).activeGroups.map((group) =>
        group.sessions.map((item) => item.session_id),
      );
      expect(order).toEqual([['new'], ['mid', 'old']]);
    }
  });

  it('orders completed rows by end, archive or creation time despite later output', () => {
    const { sessions } = normalizeSessionsSnapshot({
      sessions: [
        session({ session_id: 'created', status: 'exited', created_at: 10, last_output_at: 90 }),
        session({ session_id: 'archived', status: 'exited', archived_at: 20, created_at: 5 }),
        session({ session_id: 'ended', status: 'exited', ended_at: 30, archived_at: 1 }),
      ],
    });
    expect(deriveFleetSections(sessions).completed.map((item) => item.session_id))
      .toEqual(['ended', 'archived', 'created']);
  });

  it('sorts rows newest creation first inside a group', () => {
    const sections = deriveFleetSections([
      session({ session_id: 'old', created_at: 10 }),
      session({ session_id: 'new', created_at: 30 }),
      session({ session_id: 'mid', created_at: 20 }),
    ], { groupBy: 'none' });
    expect(sections.activeGroups[0]?.sessions.map((row) => row.session_id)).toEqual(['new', 'mid', 'old']);
  });

  it('puts the group with the newest session first', () => {
    const sections = deriveFleetSections([
      session({ session_id: 'a', cwd: 'E:\\a', created_at: 10 }),
      session({ session_id: 'b', cwd: 'E:\\b', created_at: 99 }),
    ]);
    expect(sections.activeGroups.map((group) => group.label)).toEqual(['b', 'a']);
  });
});

describe('deriveFleetSections search and buckets', () => {
  it('finds both the model label and the original ID', () => {
    const rows = [session({ effective_model: 'person-v4', effective_model_label: 'DeepSeek V4.1 Flash' })];
    for (const query of ['deepseek V4.1', 'person-v4']) {
      expect(deriveFleetSections(rows, { query }).filteredCount).toBe(1);
    }
  });

  it('matches title, task, id, engine, cwd, worktree and spawner', () => {
    const rows = [
      session({ session_id: 's-alpha', title: 'Refactor the ship gate', cwd: 'E:\\one' }),
      session({ session_id: 's-beta', task: 'inspect transcript feed', engine: 'claude', cwd: 'E:\\two' }),
      session({
        session_id: 's-gamma',
        engine: 'codex',
        cwd: 'E:\\three',
        git_repo_label: 'mcp-agent-hub',
        git_project_root: 'E:/canonical/project',
        worktree_name: 'feat-uiux-wave1',
        spawned_by: { process: 'node', pid: 7 },
      }),
    ];

    expect(deriveFleetSections(rows, { query: 'ship gate' }).filteredCount).toBe(1);
    expect(deriveFleetSections(rows, { query: 'TRANSCRIPT' }).filteredCount).toBe(1);
    expect(deriveFleetSections(rows, { query: 's-gamma' }).filteredCount).toBe(1);
    expect(deriveFleetSections(rows, { query: 'claude' }).filteredCount).toBe(1);
    expect(deriveFleetSections(rows, { query: 'E:\\three' }).filteredCount).toBe(1);
    expect(deriveFleetSections(rows, { query: 'canonical' }).filteredCount).toBe(1);
    expect(deriveFleetSections(rows, { query: 'feat-uiux-wave1' }).filteredCount).toBe(1);
    expect(deriveFleetSections(rows, { query: 'node (7)' }).filteredCount).toBe(1);
    expect(deriveFleetSections(rows, { query: 'nothing here' }).filteredCount).toBe(0);
  });

  it('never filters the pinned attention zone', () => {
    const sections = deriveFleetSections([
      session({ session_id: 'esc', title: 'zzz', pending_interaction: pending({ escalated_by_reviewer: true }) }),
      session({ session_id: 'plain', title: 'other' }),
    ], { query: 'other' });
    expect(sections.attention.map((item) => item.sessionId)).toEqual(['esc']);
    expect(sections.filteredCount).toBe(1);
  });

  it('partitions queued, active and completed, and counts them', () => {
    const sections = deriveFleetSections([
      session({ session_id: 'q1', status: 'queued', queue: {
        position: 2,
        ahead: 1,
        engine: 'codex',
        group: 'default',
        engine_limit: 3,
        engine_active: 1,
        engine_queued: 2,
        group_limit: null,
        group_active: 1,
        group_queued: 2,
        queued_at: 20,
      } }),
      session({ session_id: 'q2', status: 'queued', queue: {
        position: 1,
        ahead: 0,
        engine: 'codex',
        group: 'default',
        engine_limit: 3,
        engine_active: 1,
        engine_queued: 2,
        group_limit: null,
        group_active: 1,
        group_queued: 2,
        queued_at: 10,
      } }),
      session({ session_id: 'a1', status: 'running' }),
      session({ session_id: 'a2', status: 'waiting_parent' }),
      session({ session_id: 'c1', status: 'completed', process_alive: false }),
      session({ session_id: 'c2', status: 'crashed', process_alive: false }),
    ]);

    expect(sections.queued.map((row) => row.session_id)).toEqual(['q2', 'q1']);
    expect(sections.activeCount).toBe(2);
    expect(sections.completed.map((row) => row.session_id)).toEqual(['c1', 'c2']);
    expect(sections.counts).toEqual({ all: 6, attention: 1, active: 2, queued: 2, completed: 2 });
  });

  it('treats an interrupted session as active and resumable', () => {
    const sections = deriveFleetSections([session({ session_id: 'i1', status: 'interrupted' })]);
    expect(sections.activeCount).toBe(1);
    expect(sections.completed).toHaveLength(0);
  });

  it('starts the completed bucket collapsed and opens it on an explicit false', () => {
    const rows = [session({ session_id: 'c1', status: 'completed' })];
    expect(deriveFleetSections(rows).completedCollapsed).toBe(true);
    expect(deriveFleetSections(rows, { collapsedGroups: {} }).completedCollapsed).toBe(true);
    expect(deriveFleetSections(rows, { collapsedGroups: { __completed__: false } }).completedCollapsed).toBe(false);
    expect(deriveFleetSections(rows, { collapsedGroups: { __completed__: true } }).completedCollapsed).toBe(true);
  });

  it('exposes the completed bucket as a group the rail can render', () => {
    const sections = deriveFleetSections([
      session({ session_id: 'c1', status: 'completed' }),
      session({ session_id: 'c2', status: 'exited' }),
    ]);
    expect(sections.completedGroup.key).toBe('__completed__');
    expect(sections.completedGroup.label).toBe('已完成');
    expect(sections.completedGroup.defaultCollapsed).toBe(true);
    expect(sections.completedGroup.count).toBe(2);
  });

  it('shares one collapsed default between the rail and the store toggle', () => {
    expect(isGroupCollapsed({}, QUEUED_GROUP_KEY)).toBe(true);
    expect(isGroupCollapsed({}, COMPLETED_GROUP_KEY)).toBe(true);
    expect(isGroupCollapsed({}, 'E:\\repo')).toBe(false);
    expect(isGroupCollapsed({ [QUEUED_GROUP_KEY]: false }, QUEUED_GROUP_KEY)).toBe(false);
    expect(isGroupCollapsed({ 'E:\\repo': true }, 'E:\\repo')).toBe(true);
    expect(isGroupCollapsed(null, COMPLETED_GROUP_KEY)).toBe(true);
  });
});

describe('deriveFleetSections wall sections', () => {
  it('pins attention first and never repeats a session below', () => {
    const sections = deriveFleetSections([
      session({ session_id: 'esc', pending_interaction: pending({ escalated_by_reviewer: true }), cwd: 'E:\\a' }),
      session({ session_id: 'same-group', cwd: 'E:\\a' }),
      session({ session_id: 'queued', status: 'queued' }),
      session({ session_id: 'done', status: 'completed' }),
    ]);

    expect(sections.wallSections[0]?.key).toBe('__attention__');
    expect(sections.wallSections[0]?.kind).toBe('attention');
    expect(sections.wallSections[0]?.sessions.map((row) => row.session_id)).toEqual(['esc']);

    const flat = sections.wallSections.flatMap((section) => section.sessions.map((row) => row.session_id));
    expect(flat).toEqual([...new Set(flat)]);
    expect(flat).toContain('same-group');
    expect(flat).toContain('queued');
    expect(flat).toContain('done');
    expect(sections.wallSections[sections.wallSections.length - 1]?.kind).toBe('completed');
  });

  it('carries the tier map into every section so a card can draw its callout', () => {
    const sections = deriveFleetSections([
      session({ session_id: 'app', pending_interaction: pending() }),
      session({ session_id: 'plain', cwd: 'E:\\b' }),
    ]);
    const active = sections.wallSections.find((section) => section.kind === 'active');
    expect(active?.attention.app?.tier).toBe('approval');
    expect(active?.sessions.map((row) => row.session_id)).toEqual(['plain']);
  });

  it('omits empty sections entirely', () => {
    const sections = deriveFleetSections([session({ session_id: 'only', status: 'running' })]);
    expect(sections.wallSections.map((section) => section.kind)).toEqual(['active']);
  });
});

describe('flattenFleetOrder', () => {
  it('follows the visual order without repeats', () => {
    const sections = deriveFleetSections([
      session({ session_id: 'esc', pending_interaction: pending({ escalated_by_reviewer: true }), created_at: 50 }),
      session({ session_id: 'live-new', created_at: 40 }),
      session({ session_id: 'live-old', created_at: 30 }),
      session({ session_id: 'queued', status: 'queued' }),
      session({ session_id: 'done', status: 'completed' }),
    ]);
    expect(flattenFleetOrder(sections)).toEqual(['esc', 'live-new', 'live-old', 'queued', 'done']);
  });

  it('is empty for an empty snapshot', () => {
    expect(flattenFleetOrder(deriveFleetSections([]))).toEqual([]);
  });
});
