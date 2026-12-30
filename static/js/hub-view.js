// Pure mapping from the Hub v1 interface (docs/rust-runtime.md) to the shapes the console renders.
// Nothing here fetches or remembers: a value the interface does not report stays absent.

const ERROR_TEXT = {
  account_bound: '还有模型绑定着这个账号，请先解绑',
  account_conflict: '这个账号正被其他设置使用，请先解除绑定或移出账号池',
  account_engine_missing: '受信配置里没有这个引擎的 Profile，不能添加账号',
  account_engine_unsupported: '这个引擎不支持独立账号',
  account_exists: '这个引擎已有同名账号',
  account_home_too_long: '数据目录的路径太长，Codex 账号无法使用',
  account_home_unsafe: '账号目录不符合安全要求，不能使用',
  account_in_use: '这个账号还有未归档的活跃会话，请先关闭后再删除',
  account_not_managed: '这个账号的目录写在受信配置里，不由 Hub 管理',
  account_root_missing: '数据目录不可用，不能添加账号',
  account_unavailable: '绑定的登录账号当前不可用',
  accounts_exhausted: '账号池里没有可用账号',
  already_archived: '会话已归档',
  already_resolved: '这个请求已有答复',
  answer_required: '请先处理未决审批',
  busy: '还有未结束的轮次',
  bypass_not_allowed: '这个 Profile 不允许绕过审批',
  cwd_missing: '工作目录不存在',
  cwd_not_allowed: '工作目录不存在，或不在这个 Profile 允许的范围内',
  critic_not_configured: '受信配置里还没有设置路由审查',
  data_in_use: '数据目录正被另一个 Hub 使用',
  deny_reason_required: '请写明具体的拒绝原因',
  dispatch_paused: '派发已暂停，恢复后才能开始新的一轮',
  desktop_unavailable: '桌面应用没有连上，无法执行',
  engine_disabled: '这个引擎已停用',
  engine_record_unavailable: '暂时读不到引擎的会话记录，请稍后再试',
  engine_unavailable: '这个 Hub 不带该引擎',
  executable_missing: '找不到引擎程序',
  forbidden: '没有权限执行这个操作',
  home_missing: '引擎的账号目录不存在',
  import_incomplete: '旧数据还没有导入完成',
  incomplete_command_cannot_approve: '命令没有完整显示，只能带原因拒绝',
  invalid: '请求内容不被 Hub 接受',
  invalid_account_name: '账号名称不可用：最多 48 个字，不能是「系统默认」这类保留名称',
  invalid_routing_override: '保留理由不符合要求',
  key_reuse: '同一命令号对应了不同内容',
  model_disabled: '这个模型已停用',
  model_not_allowed: '这个 Profile 不允许使用该模型',
  not_queued: '会话不在排队',
  not_resumable: '没有可续接的引擎会话',
  not_running: '会话没有在运行',
  owner_only: '只有 Hub 所有者可以这样做',
  payload_too_large: '内容过长',
  preset_in_use: '这个预设还在使用中，请先改用其他预设',
  principle_required: '这个请求需要填写审批原则',
  hub_not_ready: 'Hub 还没有就绪，请稍后再试',
  hub_unverified: '没有连到本机的 Hub，请求没有发出',
  profile_changed: '这个 Profile 已在其他窗口更新，请刷新后重试',
  profile_disabled: '这个 Profile 已停用',
  profile_exists: '这个 ID 已被使用，或属于已删除的 Profile，不能重复使用',
  profile_in_use: '这个 Profile 还有未归档的会话，或正用于审批评审，不能删除',
  profile_not_derived: '受信配置里的 Profile 不能删除，可以停用',
  profile_template_conflict: '这个 Profile 与受信配置里的模板冲突',
  profile_template_invalid: '所选模板不可用，请选择一个启用的原始 Profile',
  queue_full: '排队已满',
  restart_unsupervised: 'Hub 未由桌面应用监督启动，不能自动重启',
  read_only: '旧版历史只读，不能修改',
  revision_conflict: '路由设置已在其他窗口更新，请刷新后重试。',
  routing_audit_rejected: '路由审查没有放行这次派发',
  session_queued: '会话还在排队',
  session_starting: '会话正在启动',
  setting_unsupported: '这个引擎不支持其中一项启动设置',
  stale: '内容已更新，请按最新状态处理',
  still_running: '会话仍在运行',
  transition_pending: '会话正在切换状态，请稍后再试',
  unauthorized: '访问凭据无效',
  unknown_account: '找不到这个账号',
  unavailable: 'Hub 暂时繁忙，请稍后再试',
  unknown: '找不到这条记录',
  unsupported: '这个引擎不支持该操作',
  unsupported_database: '数据来自不兼容的 Hub 版本',
};

const END_TEXT = {
  cancelled: '已取消',
  codex_daemon_lost: '与 Codex 后台服务的连接已断开',
  codex_remote_denied: 'Codex 拒绝了远程连接',
  codex_thread_lost: 'Codex 会话已丢失',
  engine_error: '引擎报告错误',
  engine_exited: '引擎意外退出',
  follow_up_failed: '后续消息没有送达引擎',
  follow_up_not_accepted: '引擎没有接受后续消息',
  follow_up_unconfirmed: '无法确认引擎是否收到后续消息',
  interrupted: '已中断',
  invalid_engine_record: '引擎记录损坏',
  launch_failed: '启动失败',
  login_required: '引擎需要重新登录',
  queue_timeout: '排队超时',
  quota_exhausted: '额度已用完',
  terminated: '已终止',
  usageLimitExceeded: '额度已用完',
};

/** The Hub's machine code as a sentence. An unknown code is shown as it is. */
export function codeText(code) {
  return ERROR_TEXT[code] ?? END_TEXT[code] ?? String(code || '');
}

/** An engine may add its own words: `quota_exhausted: …`. */
export function endText(code) {
  if (!code) return null;
  const [, kind, words] = /^(\w+): (.+)$/s.exec(code) ?? [];
  return END_TEXT[kind] ? `${END_TEXT[kind]}：${words}` : END_TEXT[code] ?? codeText(code);
}

/** Why the session failed, with the engine's own words or the Hub's cause when there are any. */
function failureText({ error, error_detail: detail }) {
  return error ? endText(error) + (detail && detail !== error ? `：${codeText(detail)}` : '') : null;
}

const settled = (row) => row.status === 'done' || row.status === 'failed';

/** A process that still owns a terminal: it can be messaged, watched and stopped. */
export function isAlive(row) {
  return !row.archived && row.status !== 'queued' && row.status !== 'starting' && (row.exit_code ?? null) === null;
}

/** `state` needs `/api/wait` only where the list cannot already answer it. */
export function needsWait(row) {
  if (row.archived || Array.isArray(row.requests)) return false;
  if (row.state === 'ask' || row.state === 'unconfirmed') return true;
  return row.state === undefined && row.status === 'running';
}

function optionAction(option, request) {
  if (/^approve(?:_once|_session)?$/i.test(option)) {
    return request.incomplete_command ? 'other' : option === 'approve_session' ? option : 'approve_once';
  }
  return /^deny/i.test(option) ? 'deny_feedback' : 'other';
}

const list = (value) => (Array.isArray(value) ? value : []);
const shown = (value) => (typeof value === 'string' ? value : JSON.stringify(value));

/** What the engine adds to the command. Permission it asks for beyond the command must be in view. */
function factsOf({ details, command, options }) {
  const { arguments: args, ...known } = details ?? {};
  const { command: own, ...others } = args && typeof args === 'object' ? args : {};
  return [
    ['理由', known.reason], ['说明', known.description], ['工作目录', known.cwd], ['文件', known.path],
    ['授权写入目录', known.grant_root], ['网络访问', known.network], ['额外权限', known.additional_permissions],
    ['绕过沙箱', known.bypass_sandbox === true ? '是' : null], ['后台常驻', known.daemon === true ? '是' : null],
    ['其他参数', own !== undefined && own === command && Object.keys(others).length ? others : null],
    ['本会话批准的范围', list(options).includes('approve_session') ? known.session_scope ?? '引擎没有说明' : null],
  ].flatMap(([label, value]) => (value === null || value === undefined || value === '' ? [] : [{ label, value: shown(value) }]));
}

function questionText(questions) {
  return questions.map((item, index) => [
    `${questions.length > 1 ? `${index + 1}. ` : ''}${item.question ?? ''}`,
    ...list(item.options).map((option) => `- ${option.label ?? option}${option.description ? `：${option.description}` : ''}`),
  ].join('\n')).join('\n\n');
}

function noticeOf(request, options, questions) {
  if (request.incomplete_command) return '命令没有完整显示，不能批准。可以查看终端，或带原因拒绝。';
  if (options.length && options.every((option) => option === 'deny')) return '这个请求只能带原因拒绝。可以查看终端了解详情。';
  if (questions.length < 2 || !options.includes('answer')) return null;
  const blank = Object.fromEntries(questions.map((item) => [item.id ?? item.question, '答复']));
  return `有 ${questions.length} 个问题。请在自定义回复里按这个格式逐个作答：${JSON.stringify(blank)}`;
}

/** What the policy found before it left the request to a person. `disabled` means it never looked. */
function adviceOf(advice) {
  if (!advice?.reason || ['disabled', 'native_auto'].includes(advice.reason)) return {};
  return {
    escalated_by_reviewer: true,
    escalation_reason: advice.reason,
    gate_stage: advice.stage ?? null,
    gate_detail: advice.detail ?? null,
    review: advice.summary || advice.suggestion
      ? { summary: advice.summary || '策略建议拒绝这个请求。', suggestion: advice.suggestion === 'deny' ? 'deny' : null } : null,
  };
}

const APPROVAL_OPTIONS = ['approve', 'deny', 'approve_session'];

/** One open request as the approval deck's card. `seenAt` is when this page first saw it. */
export function toInteraction(request, { waitingOn = 'parent', seenAt = 0, engine = '' } = {}) {
  const command = String(request.command ?? '');
  const offered = list(request.options).map(String);
  // Any other option is the engine's own question. Free text has its own field.
  const question = offered.some((option) => !APPROVAL_OPTIONS.includes(option));
  const options = offered.filter((option) => option !== 'answer');
  const questions = list(request.details?.questions ?? request.details?.arguments?.questions);
  const prompt = questions.length ? questionText(questions) : command;
  return {
    request_id: request.request_id,
    session_id: request.session_id,
    engine,
    kind: question ? 'question' : 'approval_request',
    title: question ? '需要回答' : request.tool ? `使用 ${request.tool}` : '需要审批',
    summary: prompt,
    prompt,
    created_at: seconds(request.at_ms || null) ?? seenAt,
    waiting_on: waitingOn,
    can_respond: waitingOn === 'parent',
    options,
    option_actions: options.map((option) => optionAction(option, request)),
    subject_kind: question ? null : request.tool ?? null,
    subject_family: question ? null : ['bash', 'exec_command'].includes(request.tool) ? 'exec' : request.tool ?? null,
    subject_summary: prompt,
    facts: factsOf(request),
    // What the answer is about. When it changes, nothing written for the old content may be sent.
    evidence: JSON.stringify([command, offered, request.details ?? null, request.incomplete_command === true,
      request.principle_required === true, request.option_digest ?? null]),
    principle_required: request.principle_required === true,
    active_principles: request.active_principles ?? null,
    ...adviceOf(request.advice),
    plain_answers: true,
    free_answer: offered.includes('answer'),
    notice: noticeOf(request, offered, questions),
  };
}

const seconds = (ms) => (Number.isFinite(ms) ? ms / 1000 : null);

const SCOPE_TEXT = { engine: '引擎', profile: 'Profile', actor: '客户端' };

/** A dispatch pause in words. */
export function scopeText({ scope_kind: kind, scope_id: id }) {
  if (kind === 'task') return `任务 ${id}`;
  const [, part, name] = /^(\w+):(.+)$/.exec(id) ?? [];
  return part ? `${SCOPE_TEXT[part] ?? part} ${name}` : '全部派发';
}

/** The pauses in force that hold this session's next turn. */
function pausesOf(row, pauses) {
  const scopes = ['all', `actor:${row.owner}`, `engine:${row.engine}`, `profile:${row.agent_type}`];
  return pauses.filter(({ paused, scope_kind: kind, scope_id: id }) => paused
    && (kind === 'task' ? id === row.task_id : scopes.includes(id)))
    .map((pause) => (pause.scope_kind === 'task' ? '本任务' : scopeText(pause)));
}

/** One v1 session row as the row the shared store normalizes. */
export function toSession(row, { interaction = null, deliveries = [], reviewer, pauses = [] } = {}) {
  const alive = isAlive(row);
  // The Hub files a session that a person ended under `failed`; here it is not a failure.
  const status = row.status === 'done' ? 'completed'
    : row.status === 'failed' && row.error === 'terminated' ? 'terminated'
    : row.status === 'running' && interaction?.waiting_on === 'parent' ? 'waiting_parent' : row.status;
  const firstLine = String(row.task ?? '').trim().split('\n', 1)[0];
  // An interactive session with no task keeps the `idle` state: it is alive, but no turn is open.
  const idle = row.status === 'idle';
  // Before v2 the Hub only named the owner; a row without `spawned_by` keeps that reading.
  const spawnedBy = row.spawned_by !== undefined
    ? row.spawned_by
    : row.owner ? { process: row.owner === 'policy' ? '审批代理' : row.owner } : null;
  return {
    session_id: row.session_id,
    title: row.title || firstLine || null,
    task: row.task ?? null,
    last_task: row.task ?? null,
    task_first_line: firstLine || null,
    engine: row.engine ?? '',
    agent_type: row.agent_type ?? null,
    profile_id: row.agent_type ?? null,
    profile_name: row.agent_type ?? null,
    model: row.model ?? null,
    effective_model: row.model ?? null,
    cwd: row.cwd ?? null,
    status,
    end_reason: endText(row.error),
    last_turn_error: row.error ? { kind: row.error, message: failureText(row), retryable: false } : null,
    exit_code: row.exit_code ?? null,
    process_alive: alive || idle,
    turn_open: row.status === 'running',
    turn_id: row.turn_id ?? null,
    task_id: row.task_id ?? null,
    revision: row.revision ?? null,
    // Absent on a Hub that cannot hand sessions over or delete them.
    needs_takeover: row.needs_takeover,
    can_clear_draft: row.can_clear_draft === true,
    paused_by: row.archived ? [] : pausesOf(row, pauses),
    context_window: row.context_window ?? null,
    effective_thinking_level: row.thinking_level ?? null,
    effective_model_label: row.effective_model_label ?? null,
    routing_preset: row.route ?? null,
    owner: row.owner || null,
    // Who started it: another session (`{session_id, title}`), a process (`{process, pid}`), or nobody.
    spawned_by: spawnedBy,
    git_root: row.git_root ?? null,
    worktree_name: row.worktree_name ?? null,
    git_repo_label: row.git_repo_label ?? null,
    git_project_root: row.git_project_root ?? null,
    files_changed: Array.isArray(row.files_changed) ? row.files_changed : [],
    conversation_ref: row.conversation_ref ?? null,
    step_count: Number(row.step_count ?? 0),
    current_activity: row.current_activity ?? null,
    last_output_at: seconds(row.last_output_at_ms ?? null),
    approval_principle_group: row.approval_principle_group ?? null,
    approval_reviewer: row.approval_reviewer ?? reviewer?.approval_reviewer ?? null,
    approval_reviewer_status: row.approval_reviewer_status ?? reviewer?.approval_reviewer_status ?? null,
    undelivered_count: Number(row.undelivered_count ?? 0),
    undelivered_since: seconds(row.undelivered_since_ms ?? null),
    account: row.account ?? null,
    created_at: row.created_at ?? seconds(row.created_at_ms),
    updated_at: seconds(row.updated_at_ms),
    ended_at: row.ended_at ?? seconds(row.ended_at_ms),
    // A running session has a queue too: the messages that wait for its turn to end.
    queue: row.queue && row.status === 'queued' ? { ...row.queue, ahead: Math.max(0, (row.queue.position ?? 1) - 1) } : null,
    pending_interaction: interaction,
    final_response_preview: row.final_response ? String(row.final_response).slice(0, 400) : null,
    has_final_response: Boolean(row.final_response),
    steer_deliveries: deliveries,
    resumable: row.read_only ? false : row.resumable === true,
    resume_block_reason: row.read_only ? '旧版历史，只读' : row.resumable ? null : '没有可续接的引擎会话',
    archived: row.archived === true,
    read_only: row.read_only === true,
  };
}

/** What stopping or filing this row means in v1; `null` when nothing is left to do. */
export function closeAction(row) {
  if (row.archived) return null;
  if (row.status === 'queued') return 'cancel_queue';
  return settled(row) ? 'collect_and_terminate' : 'terminate_subagent';
}

const DELIVERY = {
  queued: ['pending', '排到本轮之后'],
  starting: ['pending', '会话正在启动'],
  accepted: ['acknowledged', null],
  confirmed: ['acknowledged', null],
  failed: ['failed', '没有送达'],
  cancelled: ['failed', '已取消'],
};

/** A message receipt. Only a refused or cancelled one may be sent again. */
export function toDelivery(receipt, text, at) {
  const [state, reason] = DELIVERY[receipt.state] ?? ['unconfirmed', null];
  // A live interjection the engine could not take is queued instead; the receipt says why.
  const fallback = receipt.fallback_reason ? `已改为排队：${codeText(receipt.fallback_reason)}` : null;
  return {
    submit_id: receipt.command_id, state, at, text,
    reason: receipt.error ? codeText(receipt.error) : fallback ?? reason,
    retryable: state === 'failed',
  };
}

// -------------------------------------------------------------------------------- approvals

const LANE = { answer: 'parent', reviewer: 'model', rule: 'auto', prefix: 'auto', gate: 'auto' };

/** `/api/sessions/{id}/approvals`: the principles and decisions as the inspector lists them. */
export function toApprovals(data) {
  const { approval_reviewer: enabled = false, approval_mode: mode, engine } = data;
  const reason = !enabled ? 'not_opted_in' : mode === 'bypass' ? 'bypass_mode'
    : ['claude', 'codex'].includes(engine) && mode !== 'ask' ? 'native_auto' : 'requested';
  return {
    reviewer: { approval_reviewer: { enabled }, approval_reviewer_status: { requested: enabled, reason } },
    settings: { gate_mode: data.gate_mode ?? null, prefixes: list(data.approve_once_prefixes), rules: list(data.rules) },
    principles: list(data.principles).map((row) => ({
      ...row, group_shared: row.scope === 'group', group_name: row.group ?? null, created_at: seconds(row.created_at_ms),
    })),
    reviews: list(data.audit).map((row) => ({
      review_id: row.decision_id, created_at: seconds(row.at_ms), state: row.state,
      decision: { approve: 'approve_once' }[row.decision] ?? row.decision ?? null,
      executed_state: row.state, gate_stage: row.stage, lane: LANE[row.source] ?? row.lane,
      subject_kind: row.subject?.kind, subject_family: row.subject?.family, reason_code: row.reason,
      summary: [row.subject?.summary, row.summary, row.deny_reason && `拒绝原因：${row.deny_reason}`].filter(Boolean).join('\n'),
      gate_detail: list(row.risk_tags).length ? `风险标记：${row.risk_tags.join('、')}` : null,
    })),
  };
}

// ------------------------------------------------------------------------------- transcript

const notice = (id, text, timestamp, tone = 'info') => ({ id, kind: 'notice', text, timestamp, tone });

function decisionText(claim, approved = claim?.decision !== 'deny') {
  if (claim?.decision === 'answer') return `已回复：${claim.text ?? ''}`;
  if (claim?.decision === 'approve_session') return '已批准，本会话内的同类请求不再询问';
  if (claim?.decision && !['approve', 'deny'].includes(claim.decision)) return `已选择：${claim.decision}`;
  if (!approved) return claim?.deny_reason ? `已拒绝：${claim.deny_reason}` : '已拒绝';
  return claim?.approval_principle ? `已批准，原则：${claim.approval_principle}` : '已批准';
}

/** Bookkeeping that the record's header and its other rows already tell. */
const QUIET = new Set([
  'spawn_accepted', 'started', 'dequeued', 'message_queued', 'engine_input', 'queue_ended', 'close_requested', 'archived',
  'insights', 'approval_published', 'feedback_observed', 'approvals_configured', 'engine_notice',
]);
const EVENT_TEXT = {
  spawn_queued: '引擎已满，进入排队', resume_accepted: '会话已恢复', resume_queued: '恢复请求进入排队',
  turn_started: '后续消息', feedback_started: '拒绝并反馈', message_dropped: '排队的后续消息没有送达',
  needs_takeover: '控制者已解除，等待接管', handoff: '已移交给新的控制者', queue_cancelled: '排队已取消',
  // Kinds of the imported history.
  approval_request: '请求审批', user_message: '用户消息', assistant_message: '回复', tool_result: '工具结果',
  turn_completed: '轮次结束', turn_aborted: '轮次中止',
};

/** The structured record of a session, rebuilt from its Hub events. */
export function archiveEntries(record) {
  const entries = [];
  const cards = new Map();
  let startedAt = null;
  let endedAt = null;
  for (const event of record.events ?? []) {
    const at = Number.isFinite(event.at_ms) ? event.at_ms / 1000 : null;
    const payload = event.payload ?? {};
    const id = `e${event.seq}`;
    startedAt ??= at;
    if (event.kind === 'approval_requested') {
      const card = {
        id: payload.request_id ?? id, kind: 'interaction', timestamp: at, pending: false,
        interaction: toInteraction(payload, { seenAt: at ?? 0, engine: record.engine ?? '' }),
      };
      cards.set(payload.request_id, card);
      entries.push(card);
    } else if (event.kind === 'answer_claimed') {
      const card = cards.get(payload.request_id);
      if (card) {
        card.claim = payload.claim;
        card.resolution = { by: 'auto', text: `${decisionText(payload.claim)}（引擎未确认）`, timestamp: at };
      }
    } else if (event.kind === 'approval_resolved') {
      const card = cards.get(payload.request_id);
      if (card) card.resolution = { by: 'auto', text: decisionText(card.claim, payload.approved), timestamp: at };
    } else if (event.kind === 'request_superseded') {
      const card = cards.get(payload.request_id);
      if (card) card.resolution = { by: 'auto', text: '请求已更新，未答复', timestamp: at };
    } else if (event.kind === 'input_refused') {
      const card = cards.get(payload.request_id);
      if (card) card.resolution = null;
      entries.push(notice(id, '答复没有送达终端', at, 'warn'));
    } else if (['turn_started', 'resume_accepted', 'resume_queued'].includes(event.kind)
      && typeof payload.text === 'string' && payload.text.trim()) {
      const origin = String(payload.command_id ?? '').startsWith('web-') ? 'console' : 'parent';
      entries.push({ id, kind: 'parent', origin, text: payload.text, timestamp: at });
    } else if (event.kind === 'turn_ended') {
      endedAt = at;
      if (payload.error) entries.push(notice(id, endText(payload.error), at, 'error'));
      if (payload.final_response) entries.push({ id, kind: 'final', text: payload.final_response, timestamp: at });
    } else if (event.kind === 'input_claimed') {
      entries.push(notice(id, payload.action === 'interrupt_subagent' ? '已请求中断' : '已向终端发送输入', at));
    } else if (event.kind === 'input_ended') {
      if (payload.sent === false) entries.push(notice(id, '输入没有送达终端', at, 'warn'));
    } else if (event.kind === 'launch_failed') {
      entries.push(notice(id, `启动失败${payload.reason ? `：${payload.reason}` : ''}`, at, 'error'));
    } else if (event.kind === 'exit') {
      entries.push(notice(id, `进程已退出，退出码 ${payload.code ?? '未知'}`, at));
    } else if (event.kind === 'recovered') {
      entries.push(notice(id, '服务重启后按原始记录核对，没有重发输入', at));
    } else if (!QUIET.has(event.kind)) {
      const text = [payload.text, payload.content, payload.message].find((value) => typeof value === 'string' && value.trim());
      const label = EVENT_TEXT[event.kind] ?? event.kind;
      entries.push(notice(id, text ? `${label}：${text}` : label, at));
    }
  }
  if (record.task) entries.unshift({ id: 'task', kind: 'task', text: record.task, timestamp: startedAt });
  if (record.final_response && !entries.some((entry) => entry.kind === 'final' && entry.text === record.final_response)) {
    entries.push({ id: 'final', kind: 'final', text: record.final_response, timestamp: endedAt });
  }
  if (record.error_detail && record.error) {
    const said = entries.findLast((entry) => entry.text === endText(record.error));
    if (said) said.text = failureText(record);
    else entries.push(notice('error', failureText(record), endedAt, 'error'));
  }
  return entries;
}

/** The owner's own shell has no turns, so it is never at work or waiting for one to end. */
export const isShell = (row) => row.engine === 'pwsh';

/** A session that is not archived yet: its Hub events, then what waits for an answer now. */
export function liveEntries(row, interaction, events = []) {
  const entries = archiveEntries({ ...row, events });
  if (isShell(row) && row.status !== 'queued' && row.status !== 'starting') {
    entries.splice(row.task ? 1 : 0, 0, notice('steps', '这是 PowerShell 会话，请在「终端」里操作。', null));
  }
  if (interaction) {
    const card = {
      id: interaction.request_id, kind: 'interaction', timestamp: interaction.created_at,
      pending: interaction.waiting_on === 'parent', interaction,
    };
    const at = entries.findIndex((entry) => entry.id === card.id);
    entries.splice(at < 0 ? entries.length : at, at < 0 ? 0 : 1, card);
  }
  const error = failureText(row);
  if (error && !entries.some((entry) => entry.text === error)) entries.push(notice('error', error, null, 'error'));
  return entries;
}

function feedResolution(entry) {
  const ts = entry.resolution_ts ?? entry.timestamp ?? null;
  if (entry.resolution_state === 'claimed') {
    return { by: 'auto', text: `${decisionText(entry.claim)}（引擎未确认）`, timestamp: ts };
  }
  if (entry.resolution_state === 'resolved') {
    return { by: 'auto', text: decisionText(entry.claim, entry.approved), timestamp: ts };
  }
  if (entry.resolution_state === 'superseded') {
    return { by: 'auto', text: '请求已更新，未答复', timestamp: ts };
  }
  return entry.resolution ?? null;
}

/** Map `GET /api/sessions/{id}/feed` into the shape `transcript-view.js` and `Workspace.tsx` consume. */
export function toFeed(data, { deliveries = [], seenAtFor = (_req, fallback) => fallback ?? Date.now() / 1000 } = {}) {
  const engine = data.engine ?? '';
  const interaction = data.pending_request
    ? toInteraction(data.pending_request, {
      waitingOn: data.pending_waiting_on ?? 'parent',
      seenAt: seenAtFor(data.pending_request),
      engine,
    })
    : null;
  const entries = list(data.entries).map((entry) => {
    if (entry.kind === 'interaction' && entry.request) {
      const resolution = feedResolution(entry);
      return {
        id: entry.id,
        kind: 'interaction',
        timestamp: entry.timestamp ?? null,
        pending: Boolean(entry.pending),
        interaction: toInteraction(entry.request, {
          waitingOn: entry.waiting_on ?? 'parent',
          seenAt: seenAtFor(entry.request, entry.timestamp ?? 0),
          engine,
        }),
        ...(resolution ? { resolution } : {}),
      };
    }
    if (entry.kind === 'notice' && entry.end_code) {
      return {
        id: entry.id,
        kind: 'notice',
        tone: entry.tone || 'error',
        text: failureText({ error: entry.end_code, error_detail: entry.error_detail }),
        timestamp: entry.timestamp ?? null,
      };
    }
    return entry;
  });
  const live = !data.archived;
  return {
    status: live && isShell(data) ? 'idle' : toSession(data, { interaction }).status,
    pending_interaction: interaction,
    context_window: data.context_window ?? null,
    entries,
    hidden_count: data.hidden_count ?? 0,
    has_more: Boolean(data.has_more),
    limit: data.limit,
    steer_deliveries: deliveries,
  };
}

// --------------------------------------------------------------------------------- settings

/** The part before `/`, which v1 switches as a whole; a plain name is a group of its own. */
export const groupOf = (model) => model.split('/', 1)[0];

/** Whether this engine offers the model, by the Hub's own rule. */
function offers({ disabled_models: off, enabled_models: kept, disabled_model_groups: groups }, model) {
  return !list(off).includes(model) && (!list(groups).includes(groupOf(model)) || list(kept).includes(model));
}

/** Profile fields the owner may edit here; a derived or projected profile carries none of them. */
const PROFILE_EDIT_FIELDS = [
  'executable', 'cwd', 'home', 'roots', 'env', 'args', 'bypass_approvals', 'max_concurrency',
  'mcp_servers', 'models', 'loopback_proxy',
];

/**
 * `template` names the profile that this one was made from; the trusted file's own have none.
 * The owner (`editable`) also gets every field the settings form may change back to the Hub.
 */
function toRecipe(profile, full = null) {
  const editable = profile.editable === true || full?.editable === true;
  const source = editable ? { ...full, ...profile } : profile;
  // The Hub decides whether the owner may delete this row (`removable`); older Hubs omit it.
  const removable = typeof profile.removable === 'boolean' ? profile.removable
    : typeof full?.removable === 'boolean' ? full.removable : undefined;
  const recipe = {
    id: profile.id, name: profile.name ?? null, engine: profile.engine, enabled: profile.enabled !== false,
    description: profile.description ?? null, when_to_use: profile.when_to_use ?? null,
    default_model: profile.model ?? null, default_thinking_level: profile.thinking_level ?? null,
    interactive: profile.capabilities?.interactive === true,
    bypass_approvals: typeof source.bypass_approvals === 'boolean' ? source.bypass_approvals : profile.capabilities?.bypass === true,
    unavailable: profile.available === false ? codeText(profile.reason) || '原因未知' : null,
    template: full?.template ?? profile.template ?? null,
    editable,
    ...(removable !== undefined ? { removable } : {}),
  };
  if (editable) for (const field of PROFILE_EDIT_FIELDS) recipe[field] = source[field] ?? null;
  return recipe;
}

/** One engine: its profiles, and for the owner every model with its label, switch and note. */
function toEngine(engine, profiles, settings) {
  const set = settings?.engines?.[engine] ?? {};
  const notes = Object.assign({}, ...profiles.map((profile) => profile.model_notes), set.model_notes);
  // Discovery names each model and lists the thinking levels it accepts; profiles of one engine
  // share it, so the engine catalog is the union of what its profiles reported.
  const details = new Map();
  const levels = new Set(list(set.thinking_levels));
  for (const profile of profiles) {
    for (const level of list(profile.thinking_levels)) levels.add(level);
    for (const detail of list(profile.model_details)) {
      if (!detail || !detail.id) continue;
      const id = String(detail.id);
      // A model's friendly label: the discovery label when it says more than the id, else its display name.
      const label = detail.label && detail.label !== id ? detail.label : (detail.display_name ?? detail.label ?? null);
      const known = details.get(id);
      if (known) {
        known.thinking_levels = [...new Set([...known.thinking_levels, ...list(detail.thinking_levels)])];
        known.label ??= label;
        known.display_name ??= detail.display_name ?? detail.label ?? null;
        known.context_window ??= detail.context_window ?? null;
      } else {
        details.set(id, {
          id,
          label,
          display_name: detail.display_name ?? detail.label ?? null,
          thinking_levels: list(detail.thinking_levels).filter(Boolean),
          context_window: detail.context_window ?? null,
        });
      }
    }
  }
  const known = [
    ...profiles.flatMap(({ id, model, models }) => [model, ...list(settings?.profiles?.[id]?.models), ...list(models)]),
    ...details.keys(),
  ];
  const models = [...new Set(known.filter(Boolean))].map((id) => {
    const detail = details.get(id);
    const thinking = detail?.thinking_levels ?? [];
    return {
      id,
      label: detail?.label ?? null,
      display_name: detail?.display_name ?? null,
      enabled: offers(set, id),
      note: notes[id] ?? null,
      thinking_levels: thinking.length ? [...new Set(thinking)] : null,
      ...(detail?.context_window != null ? { context_window: detail.context_window } : {}),
    };
  });
  const thinking = [...new Set([...models.flatMap((model) => model.thinking_levels ?? []), ...levels])];
  return {
    name: engine,
    enabled: set.enabled !== false && (Boolean(settings) || profiles.some((profile) => profile.enabled !== false && profile.reason !== 'engine_disabled')),
    installed: profiles.some((profile) => profile.available !== false || !['engine_unavailable', 'executable_missing'].includes(profile.reason)),
    default_model: profiles[0].model ?? null,
    models,
    thinking_levels: thinking,
    disabled_model_groups: list(set.disabled_model_groups),
  };
}

function toUsage(engine, load, { engines = {}, default: shared = null, model_groups: caps = {} }) {
  const total = load.find((item) => item.engine === engine && !item.group);
  const groups = Object.fromEntries(Object.entries(caps[engine] ?? {}).map(([name, limit]) => [name, { limit }]));
  for (const { engine: owner, group, running, queued, limit } of load) {
    if (owner === engine && group) groups[group] = { limit: limit ?? null, active: running, queued };
  }
  return { limit: engines[engine] ?? shared, active: total?.running ?? 0, queued: total?.queued ?? 0, groups };
}

/** The presets of the owner's settings, and the one that a launch without a project gets now. */
function toPresets(routing, effective) {
  const items = list(routing.items);
  // Active quota failovers arrive in milliseconds; the route panel reads epoch seconds.
  const failovers = {};
  if (routing.failovers && typeof routing.failovers === 'object' && !Array.isArray(routing.failovers)) {
    for (const [source, entry] of Object.entries(routing.failovers)) {
      if (!entry || typeof entry !== 'object' || typeof entry.id !== 'string') continue;
      const until = seconds(entry.until_ms);
      if (until === null) continue;
      failovers[source] = { id: entry.id, until };
    }
  }
  return {
    items, active: routing.active ?? '', version: routing.revision, revision: routing.revision,
    previous: items.some((item) => item.id === routing.previous) ? routing.previous : null,
    policy: { projects: {}, fallbacks: {}, fallback_minutes: 0, ...routing.policy },
    temporary: routing.temporary ? { id: routing.temporary.id, until: seconds(routing.temporary.until_ms) } : null,
    failovers,
    ...(effective ? { effective: { id: effective.id, name: effective.name, source: effective.source, revision: effective.revision } } : {}),
  };
}

/** `/api/profiles`, the owner's `/api/settings` and the queued rows, as the settings and launch forms read them. */
export function toCatalog({ profiles = [], concurrency = {}, load = [], routing, default_cwd: cwd = '', can_edit_profiles: canEdit = false }, settings, rows = []) {
  const engines = Map.groupBy(profiles, (profile) => profile.engine);
  const usage = Object.fromEntries([...engines.keys()].map((engine) => [engine, toUsage(engine, load, concurrency)]));
  const queued = rows.filter((row) => row.status === 'queued').map((row) => ({
    session_id: row.session_id, title: row.title || row.task || null, profile_name: row.agent_type ?? null,
    engine: row.engine ?? null, position: row.queue?.position ?? null, queued_at: seconds(row.created_at_ms),
  }));
  const active = settings?.routing?.items?.find((item) => item.id === settings.routing.active);
  const recipes = profiles.map((profile) => [profile.id, toRecipe(profile, settings?.profiles?.[profile.id] ?? null)]);
  return {
    default_cwd: cwd ?? '',
    profiles: Object.fromEntries(recipes),
    can_derive_profiles: managesAccounts(settings?.accounts),
    can_edit_profiles: canEdit === true || recipes.some(([, recipe]) => recipe.editable) || managesAccounts(settings?.accounts),
    engines_catalog: Object.fromEntries([...engines].map(([engine, own]) => [engine, toEngine(engine, own, settings)])),
    concurrency: {
      config: { ...concurrency, queue_timeout_sec: concurrency.queue_timeout_sec || null }, usage, queued,
      queue_depth: Object.values(usage).reduce((total, item) => total + item.queued, 0),
    },
    routing_guide_markdown: routing?.instructions ?? '',
    ...(settings ? {
      presets: toPresets(settings.routing, routing),
      global_routing_instructions: active?.instructions ?? '',
      subagent_idle_timeout_minutes: settings.idle_timeout_minutes ?? 0,
    } : {}),
  };
}

const ACCOUNT_STATE = { home_undeclared: 'undeclared', home_missing: 'missing', home_unsafe: 'unsafe', login_required: 'new' };

/** The Hub that reports usage is the one that can add logins and make profiles. */
function managesAccounts(accounts) {
  return typeof accounts?.usage === 'object' && accounts.usage !== null;
}

/** The logins of the owner's settings, with the open work, the rests and what the engines reported. */
export function toAccounts({ accounts = {}, resting = [], usage: reported, ...shared }, rows = []) {
  const usage = {};
  const of = (engine, id) => (usage[engine] ??= {})[id ?? 'default'] ??= { inflight: 0, cooldown_until: null };
  for (const row of rows) if (!row.archived && !settled(row)) of(row.engine, row.account).inflight += 1;
  for (const rest of resting) {
    const member = of(rest.engine, rest.account);
    member.cooldown_until = Math.max(member.cooldown_until ?? 0, seconds(rest.until_ms));
  }
  for (const [engine, members] of Object.entries(reported ?? {})) {
    for (const [id, { at_ms: at, primary_resets_at_ms: primary, secondary_resets_at_ms: secondary, ...read }] of Object.entries(members)) {
      Object.assign(of(engine, id), read, {
        observed_at: seconds(at), primary_resets_at: seconds(primary), secondary_resets_at: seconds(secondary) });
    }
  }
  return {
    ...shared, usage, manageable: managesAccounts({ usage: reported }),
    accounts: Object.entries(accounts).map(([id, { engine, name, state, managed }]) => ({
      id, engine, name: name || id, status: ACCOUNT_STATE[state] ?? state, ...(managed ? { managed } : {}) })),
  };
}

/** The external review backend's masked summary; secrets never leave the trusted file. */
const REVIEW_BACKEND_FIELDS = [
  'configured', 'enabled', 'protocol', 'base_url', 'model', 'reasoning_effort', 'timeout_sec',
  'max_concurrency', 'api_key_configured',
];

function toReviewBackend(raw) {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null;
  const backend = Object.fromEntries(REVIEW_BACKEND_FIELDS.map((field) => [field, raw[field] ?? null]));
  backend.configured = raw.configured === true;
  backend.enabled = raw.enabled !== false;
  backend.api_key_configured = raw.api_key_configured === true;
  return backend;
}

/** `approval` of the owner's settings. An engine the review does not name may be reviewed. */
export function toReviewer({ approval = {}, profiles = {} }) {
  const { backend: inline, ...rest } = approval.review ?? {};
  const review = rest;
  const agents = Object.entries(profiles).filter(([, profile]) => !isShell(profile));
  const engines = [...new Set(Object.values(profiles).map((profile) => profile.engine))];
  return {
    config: {
      review_timeout_sec: 45, queue_wait_sec: 20, max_inflight_total: 4, max_auto_approvals_per_session: 30,
      min_confidence: 0.8, gate_mode: 'layered', require_parent_principle: true, max_low_risk_auto_per_session: 120,
      ...review, enabled: review.enabled === true, agent: approval.agent ?? '',
      engines: Object.fromEntries(engines.map((engine) => [engine, review.engines?.[engine] !== false])),
    },
    backend: toReviewBackend(approval.backend ?? inline),
    engines_meta: engines.map((engine) => ({ engine, supported: !isShell({ engine }), reason: '这个引擎没有审批入口' })),
    agents: agents.map(([id, profile]) => ({ id, name: profile.name || id, model: profile.model ?? null })),
  };
}
