function label(labels: Record<string, string>, raw?: string | null): string {
  if (!raw) return '—';
  return Object.prototype.hasOwnProperty.call(labels, raw) ? labels[raw] : `未知（${raw}）`;
}

const decisions = {
  approve_once: '本次批准', approve_session: '本会话批准', deny: '拒绝',
  deny_feedback: '拒绝并反馈', escalate: '转交人工审批',
};
const stages = {
  L0: '硬性限制', L1: '请求与证据核验', L2: '按审批对象分流',
  L3: '原则与边界核验', L4: '确定性放行', legacy: '旧版规则',
};
const lanes = { auto: '规则自动审批', model: '模型评审', parent: '父级审批', deny_suggest: '建议拒绝' };
const subjects = {
  exec: '命令执行', file_write: '文件写入', file_edit: '文件编辑', file_read: '文件读取',
  file_delete: '文件删除', mcp_call: 'MCP 调用', eval: '代码求值', other: '其他',
};
const states = {
  queued: '等待评审', reviewing: '评审中', approving: '正在提交批准', approved: '已作出批准决定',
  escalated: '已转交人工', answered: '已回复', abandoned: '已中止',
};
const executedStates = {
  decided: '已作出决定', sent: '已发送', confirmed: '已确认', unknown: '执行结果未知', abandoned: '已中止',
};
const reasons = {
  approved: '已批准', unclear_intent: '意图不明确', unsafe: '操作不安全',
  prompt_injection: '检测到提示注入', insufficient_evidence: '证据不足',
  ineligible: '不符合评审条件', incomplete_command: '命令不完整',
  missing_approve_once: '缺少本次批准选项', special_prompt: '特殊交互提示',
  high_risk: '高风险操作', unsupported_command: '不支持的命令',
  path_boundary: '超出路径边界', protected_path: '受保护路径',
  quota: '审批额度已用完', loop: '同类请求反复出现', degraded: '审批代理已降级',
  queue_timeout: '等待评审超时', review_timeout: '评审超时', backend_error: '评审服务出错',
  invalid_output: '评审输出无效', low_confidence: '评审置信度不足', stale: '审批请求或权限已变化',
  audit_failure: '审计记录写入失败', screen_changed: '终端提示已变化',
  superseded: '评审已被取代', prefix_cap: '批准选项会持久授权',
  unconfirmed_repeat: '同类审批尚未确认', sandbox_bypass: '请求绕过沙箱',
  outside_root_needs_principle: '根目录之外的操作需要原则', denied_by_principle: '现有原则禁止',
  evidence_screen_only: '仅有终端画面证据', subject_unknown: '无法识别审批对象',
  engine_scratch_write: '写入引擎临时目录', mcp_call: 'MCP 工具调用', eval_code: '代码求值',
  missing_credentials: '缺少评审服务凭据', engine_code_write: '写入引擎代码需要原则',
};
const reviewerStatuses = {
  active: '已生效', native_auto: '引擎自行审批', not_opted_in: '本会话未启用',
  engine_unsupported: '引擎或会话类型不支持', global_disabled: '全局审批代理已关闭',
  engine_disabled: '此引擎的审批代理已关闭', session_inactive: '会话已结束',
  bypass_mode: '会话使用跳过审批模式', missing_credentials: '缺少评审服务凭据',
};

export const decisionLabel = (raw?: string | null) => label(decisions, raw);
export const gateStageLabel = (raw?: string | null) => label(stages, raw);
export const laneLabel = (raw?: string | null) => label(lanes, raw);
export const subjectKindLabel = (raw?: string | null) => label(subjects, raw);
export const reviewStateLabel = (raw?: string | null) => label(states, raw);
export const executedStateLabel = (raw?: string | null) => label(executedStates, raw);
export const reasonCodeLabel = (raw?: string | null) => label(reasons, raw);
export const reviewerStatusLabel = (raw?: string | null) => label(reviewerStatuses, raw);

export function reviewVerdict(decision?: string | null, lane?: string | null) {
  if (decision === 'approve_once' || decision === 'approve_session') return 'approved';
  if (decision === 'deny' || decision === 'deny_feedback') return 'denied';
  if (decision === 'escalate') return 'escalated';
  if (decision === 'auto' || lane === 'auto') return 'passed';
  return undefined;
}
