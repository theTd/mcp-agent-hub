import type { ActivePrincipleSet, ApprovalPrincipleRow, AttentionItem, HubSession, OptionAction } from './hub-types';
import { createPrinciplesCache } from './principles-cache';

export const SETTLE_HOLD_MS = 900;
export type PrincipleScope = 'session' | 'group' | 'once';

export interface HumanResponse {
  request_id: string;
  decision?: 'approve' | 'deny';
  option_index?: number;
  custom_input?: string;
  deny_reason?: string;
  approval_principle?: string;
  principle_one_off?: boolean;
  principle_group_scope?: boolean;
}

export interface ResponseReceipt {
  accepted?: boolean;
  response?: {
    principle_recorded?: boolean;
    approval_action?: string;
    response_state?: string;
    deny_reason_delivery?: string;
  };
}

const DENY_REASON_FILLERS = new Set([
  'no', 'n', 'nope', 'deny', 'denied', 'reject', 'rejected',
  'decline', 'declined', 'cancel', 'stop',
  '拒绝', '不行', '不允许', '不同意', '不可以', '不要',
  '不批准', '不通过', '不放行', '禁止', '取消', '算了',
]);

/** Mirrors backend `deny_reason_is_usable`: normalized alnum/CJK length >= 2 and not a bare filler. */
export function denyReasonIsUsable(text: string): boolean {
  const raw = String(text ?? '').trim();
  if (!raw) return false;
  let key = '';
  for (const ch of raw.toLowerCase()) {
    const code = ch.charCodeAt(0);
    if ((code >= 0x4e00 && code <= 0x9fff) || /[\p{L}\p{N}]/u.test(ch)) {
      key += ch;
    }
  }
  if (key.length < 2) return false;
  return !DENY_REASON_FILLERS.has(key);
}

export interface ApprovalApi {
  respondInteraction(id: string, body: HumanResponse): Promise<ResponseReceipt>;
  listApprovalPrinciples(id: string, signal?: AbortSignal): Promise<{ principles: ConsolePrincipleRow[] }>;
  revokeApprovalPrinciple(id: string, principleId: string): Promise<unknown>;
}

export type ConsolePrincipleRow = ApprovalPrincipleRow & {
  group_shared?: boolean;
  group_name?: string | null;
  one_off?: boolean;
};

const LEGACY_ACTIONS = new Map<string, OptionAction>([
  ['approve once', 'approve_once'], ['allow once', 'approve_once'], ['yes, proceed', 'approve_once'],
  ['批准一次', 'approve_once'], ['允许一次', 'approve_once'],
  ['approve for this session', 'approve_session'], ['allow for this session', 'approve_session'],
  ['deny', 'deny'], ['reject', 'deny'], ['拒绝', 'deny'],
  ['deny with feedback', 'deny_feedback'], ['reject with feedback', 'deny_feedback'], ['拒绝并反馈', 'deny_feedback'],
]);

const WRITE_TEMPLATES = [
  '仅允许修改【文件或目录】内与【任务】直接相关的内容。',
  '仅允许在【输出目录】创建此次生成物。覆盖已有文件须另行确认。',
];
const NETWORK_TEMPLATES = [
  '仅允许通过【服务／工具】查询【数据范围】。',
  '仅允许访问【域名】读取【资源】。上传数据和其他域名须另行确认。',
];
const OTHER_TEMPLATES = [
  '仅允许执行此处描述的【操作】，范围限于【对象】。',
  '仅允许在【条件】成立时执行【操作】。扩大范围须另行确认。',
];
const TEMPLATES = new Map([
  ['exec', [
    '仅允许在当前仓库运行【命令】来检查【目标】。',
    '仅允许在当前工作树执行【构建或测试命令】。推送和修改系统配置须另行确认。',
  ]],
  ['file_write', WRITE_TEMPLATES],
  ['file_edit', WRITE_TEMPLATES],
  ['file_delete', [
    '仅允许删除本任务生成的【临时文件】。',
    '仅允许清理【缓存目录】中的可重建产物。其他删除须另行确认。',
  ]],
  ['file_read', [
    '仅允许读取【路径】下用于排查【问题】的文件。',
    '仅允许读取本仓库内的【文档或配置】。凭据和个人目录须另行确认。',
  ]],
  ['mcp', NETWORK_TEMPLATES],
  ['network', NETWORK_TEMPLATES],
  ['other', OTHER_TEMPLATES],
]);

export function deriveApprovalDeck(
  session: HubSession,
  activePrinciples: ActivePrincipleSet | undefined = session.pending_interaction?.active_principles,
  attentionQueue: readonly AttentionItem[] = [],
) {
  const request = session.pending_interaction;
  if (!request) return null;
  const approval = request.kind === 'approval_request';
  const options = request.options.flatMap((label, index) => {
    if (!label.trim()) return [];
    const optionAction = request.option_actions === null
      ? LEGACY_ACTIONS.get(label.trim().toLowerCase()) : request.option_actions[index];
    return [{ label, index: index + 1, action: approval ? optionAction ?? 'other' : 'other' }];
  });
  const familyKey = request.subject_family || request.subject_kind || '';
  const prefix = familyKey.split('|')[0];
  const family = prefix === 'mcp_call' ? 'mcp' : TEMPLATES.has(prefix) ? prefix : 'other';
  const queueIndex = attentionQueue.findIndex((item) => item.sessionId === session.session_id
    && item.requestId === request.request_id);
  return {
    request, approval, options, family, familyKey,
    templates: TEMPLATES.get(family) ?? OTHER_TEMPLATES,
    allowGroup: Boolean(session.approval_principle_group?.trim()),
    canRespond: request.can_respond && request.waiting_on !== 'confirmation',
    canApprove: options.some((option) => option.action === 'approve_once'),
    canDeny: options.some((option) => option.action === 'deny' || option.action === 'deny_feedback'),
    principleCount: activePrinciples?.count ?? 0,
    queueIndex,
    queueTotal: queueIndex < 0 ? 0 : attentionQueue.length,
  };
}

export type ApprovalDeckModel = NonNullable<ReturnType<typeof deriveApprovalDeck>>;

export function principleFields(text: string, scope: PrincipleScope, allowGroup: boolean) {
  const principle = text.trim();
  if (!principle) return {};
  return {
    approval_principle: principle,
    principle_one_off: scope === 'once',
    principle_group_scope: scope === 'group' && allowGroup,
  };
}

/**
 * `本组` only exists while the session still has a principle group. A draft that chose `group` and
 * then lost the group falls back to `session`, so the checked radio and the payload agree.
 */
export function normalizeDraftScope(draft: DeckDraft, allowGroup: boolean): DeckDraft {
  if (!allowGroup && draft.scope === 'group') draft.scope = 'session';
  return draft;
}

export function interactionKey(id: string, requestId: string): string {
  return JSON.stringify([id, requestId]);
}

export interface DeckDraft {
  principle: string;
  scope: PrincipleScope;
  feedback: string;
  feedbackOpen: boolean;
  busy: boolean;
  error: string;
}

export interface SettledResponse {
  key: string;
  id: string;
  text: string;
  queueIndex: number;
  principleRecorded: boolean;
}

export function createApprovalState() {
  const drafts = new Map<string, { key: string; draft: DeckDraft }>();
  return {
    draft(id: string, key: string): DeckDraft {
      const saved = drafts.get(id);
      if (saved?.key === key) return saved.draft;
      const draft: DeckDraft = {
        principle: '', scope: 'session', feedback: '', feedbackOpen: false, busy: false, error: '',
      };
      drafts.set(id, { key, draft });
      return draft;
    },
    clearDraft(id: string) { drafts.delete(id); },
    answered: new Set<string>(),
    principles: createPrinciplesCache(),
  };
}

export type ApprovalState = ReturnType<typeof createApprovalState>;
