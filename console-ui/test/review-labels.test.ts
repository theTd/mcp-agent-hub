import { describe, expect, it } from 'vitest';
import {
  decisionLabel, executedStateLabel, gateStageLabel, laneLabel, reasonCodeLabel, reviewerStatusLabel,
  reviewStateLabel, reviewVerdict, subjectKindLabel,
} from '../src/review-labels';

describe('Chinese review labels', () => {
  it.each([
    [decisionLabel, 'approve_once', '本次批准'],
    [decisionLabel, 'approve_session', '本会话批准'],
    [decisionLabel, 'deny_feedback', '拒绝并反馈'],
    [gateStageLabel, 'L0', '硬性限制'],
    [gateStageLabel, 'L1', '请求与证据核验'],
    [gateStageLabel, 'L2', '按审批对象分流'],
    [gateStageLabel, 'L3', '原则与边界核验'],
    [gateStageLabel, 'L4', '确定性放行'],
    [gateStageLabel, 'legacy', '旧版规则'],
    [laneLabel, 'parent', '父级审批'],
    [subjectKindLabel, 'mcp_call', 'MCP 调用'],
    [reviewStateLabel, 'approved', '已作出批准决定'],
    [executedStateLabel, 'unknown', '执行结果未知'],
  ] as const)('formats %s for %s', (label, raw, expected) => {
    expect(label(raw)).toBe(expected);
    expect(label('toString')).toBe('未知（toString）');
    expect(label('')).toBe('—');
    expect(label(null)).toBe('—');
  });

  it('covers all emitted reason codes', () => {
    const expected = {
      approved: '已批准', unclear_intent: '意图不明确', unsafe: '操作不安全',
      prompt_injection: '检测到提示注入', insufficient_evidence: '证据不足',
      ineligible: '不符合评审条件', incomplete_command: '命令不完整',
      missing_approve_once: '缺少本次批准选项', special_prompt: '特殊交互提示',
      high_risk: '高风险操作', unsupported_command: '不支持的命令', path_boundary: '超出路径边界',
      protected_path: '受保护路径', quota: '审批额度已用完', loop: '同类请求反复出现',
      degraded: '审批代理已降级', queue_timeout: '等待评审超时', review_timeout: '评审超时',
      backend_error: '评审服务出错', invalid_output: '评审输出无效', low_confidence: '评审置信度不足',
      stale: '审批请求或权限已变化', audit_failure: '审计记录写入失败', screen_changed: '终端提示已变化',
      superseded: '评审已被取代', prefix_cap: '批准选项会持久授权', unconfirmed_repeat: '同类审批尚未确认',
      sandbox_bypass: '请求绕过沙箱', outside_root_needs_principle: '根目录之外的操作需要原则',
      denied_by_principle: '现有原则禁止', evidence_screen_only: '仅有终端画面证据',
      subject_unknown: '无法识别审批对象', engine_scratch_write: '写入引擎临时目录',
      mcp_call: 'MCP 工具调用', eval_code: '代码求值', missing_credentials: '缺少评审服务凭据',
      engine_code_write: '写入引擎代码需要原则',
    };
    for (const [code, label] of Object.entries(expected)) expect(reasonCodeLabel(code)).toBe(label);
  });

  it('covers every effective reviewer status', () => {
    const expected = {
      active: '已生效', native_auto: '引擎自行审批', not_opted_in: '本会话未启用',
      engine_unsupported: '引擎或会话类型不支持', global_disabled: '全局审批代理已关闭',
      engine_disabled: '此引擎的审批代理已关闭', session_inactive: '会话已结束',
      bypass_mode: '会话使用跳过审批模式', missing_credentials: '缺少评审服务凭据',
    };
    for (const [code, label] of Object.entries(expected)) expect(reviewerStatusLabel(code)).toBe(label);
  });

  it.each([
    ['approve_once', 'model', 'approved'],
    ['approve_session', 'auto', 'approved'],
    ['deny', 'parent', 'denied'],
    ['deny_feedback', 'parent', 'denied'],
    ['escalate', 'parent', 'escalated'],
    ['auto', null, 'passed'],
    [null, 'auto', 'passed'],
    ['future_decision', null, undefined],
  ] as const)('styles verdict %s in lane %s', (decision, lane, expected) => {
    expect(reviewVerdict(decision, lane)).toBe(expected);
  });
});
