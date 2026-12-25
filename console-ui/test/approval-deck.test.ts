import { describe, expect, it } from 'vitest';
import {
  createApprovalState, denyReasonIsUsable, deriveApprovalDeck, normalizeDraftScope, principleFields,
} from '../src/approval-deck';
import { deriveAttentionItems, deriveAttentionQueue } from '../src/fleet-derivations';
import { normalizeSession } from '../src/hub-types';

function session(fields = {}, options = {}) {
  return normalizeSession({
    session_id: 'session', status: 'waiting_parent', process_alive: true,
    pending_interaction: { request_id: 'req', kind: 'approval_request', waiting_on: 'parent', ...fields },
    ...options,
  })!;
}

describe('approval deck model', () => {
  it('uses the server actions and preserves original indices after blank entries', () => {
    const model = deriveApprovalDeck(session({
      options: ['Approve', '', 'Deny it', 'Approve once', 'For this session'],
      option_actions: ['other', 'approve_once', 'deny', 'approve_once', 'approve_session'],
    }))!;
    expect(model.options.map(({ index, action }) => [index, action])).toEqual([
      [1, 'other'], [3, 'deny'], [4, 'approve_once'], [5, 'approve_session'],
    ]);
    expect(model.canApprove).toBe(true);
    expect(model.canDeny).toBe(true);
    expect(deriveApprovalDeck(session({ options: ['Approve once'], option_actions: ['other'] }))!.canApprove).toBe(false);
  });

  it('accepts exact legacy labels and leaves ambiguous offered labels explicit', () => {
    const model = deriveApprovalDeck(session({
      options: ['Never approve once automatically', 'Approve once', 'Do not deny', 'Reject', 'Approve for this session'],
    }))!;
    expect(model.options.map((option) => option.action)).toEqual(['other', 'approve_once', 'other', 'deny', 'approve_session']);
    const unknown = deriveApprovalDeck(session({ options: ['Yes', 'No'] }, { engine: 'unknown' }))!;
    expect(unknown.canApprove).toBe(false);
    expect(unknown.canDeny).toBe(false);
  });

  it.each([
    ['exec|git', 'exec', '当前仓库'],
    ['file_write|project', 'file_write', '仅允许修改'],
    ['file_edit', 'file_edit', '仅允许修改'],
    ['file_delete|outside_workspace', 'file_delete', '仅允许删除'],
    ['file_read|config', 'file_read', '仅允许读取'],
    ['mcp_call|docs', 'mcp', '服务／工具'],
    ['network|example.com', 'network', '服务／工具'],
    ['eval|python', 'other', '此处描述'],
  ])('selects the templates for %s without losing the family key', (raw, family, template) => {
    const model = deriveApprovalDeck(session({ subject_family: raw }))!;
    expect(model.family).toBe(family);
    expect(model.familyKey).toBe(raw);
    expect(model.templates[0]).toContain(template);
  });

  it('limits group scope to grouped sessions and maps all scope flags', () => {
    expect(deriveApprovalDeck(session())!.allowGroup).toBe(false);
    expect(deriveApprovalDeck(session({}, { approval_principle_group: 'group' }))!.allowGroup).toBe(true);
    expect(principleFields(' rule ', 'session', true)).toEqual({
      approval_principle: 'rule', principle_one_off: false, principle_group_scope: false,
    });
    expect(principleFields('rule', 'group', true)).toMatchObject({
      principle_one_off: false, principle_group_scope: true,
    });
    expect(principleFields('rule', 'group', false)).toMatchObject({
      principle_one_off: false, principle_group_scope: false,
    });
    expect(principleFields('rule', 'once', true)).toMatchObject({
      principle_one_off: true, principle_group_scope: false,
    });
    expect(principleFields(' ', 'once', true)).toEqual({});
  });

  it('falls a group-scoped draft back to session scope when the group disappears', () => {
    const state = createApprovalState();
    const draft = state.draft('s', 'req');
    draft.scope = 'group';
    expect(normalizeDraftScope(draft, true).scope).toBe('group');
    expect(normalizeDraftScope(draft, false).scope).toBe('session');
    // The payload follows the normalised draft: no group scope is sent for a session without a group.
    expect(principleFields('rule', draft.scope, false)).toMatchObject({ principle_group_scope: false });

    const kept = state.draft('s', 'req-2');
    kept.scope = 'once';
    expect(normalizeDraftScope(kept, false).scope).toBe('once');
  });

  it('joins the attention queue by session and request and preserves the draft until the request changes', () => {
    const row = session();
    const queue = deriveAttentionQueue(deriveAttentionItems([row]));
    expect(deriveApprovalDeck(row, undefined, queue)).toMatchObject({ queueIndex: 0, queueTotal: 1 });
    expect(deriveApprovalDeck(session({ request_id: 'new' }), undefined, queue)).toMatchObject({ queueIndex: -1, queueTotal: 0 });
    const state = createApprovalState();
    state.draft('session', 'req').principle = 'keep it';
    expect(state.draft('session', 'req').principle).toBe('keep it');
    expect(state.draft('session', 'new').principle).toBe('');
  });

  it('validates deny reasons: rejects empty, single-char and bare fillers, accepts concise real reasons', () => {
    for (const bad of [
      '', '   ', 'x', '.', '?', '不',
      'no', 'No!', 'n', 'nope', 'deny', 'DENIED', 'reject', 'rejected',
      'decline', 'declined', 'cancel', 'stop',
      '拒绝', '拒绝。', '不行!', '不允许', '不同意', '不可以', '不要',
      '不批准', '不通过', '不放行', '禁止', '取消', '算了',
    ]) {
      expect(denyReasonIsUsable(bad), `expected unusable: ${JSON.stringify(bad)}`).toBe(false);
    }
    for (const good of ['不要删', '先别推', '改用只读', 'use rg', '别删', '只读检查即可，不要执行写操作']) {
      expect(denyReasonIsUsable(good), `expected usable: ${JSON.stringify(good)}`).toBe(true);
    }
  });
});
