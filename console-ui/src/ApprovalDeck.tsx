import { useEffect, useLayoutEffect, useRef, useState } from 'preact/hooks';
import { morph } from './feedback';
import { interactionKey, normalizeDraftScope, principleFields } from './approval-deck';
import type {
  ApprovalApi, ApprovalDeckModel, ApprovalState, ConsolePrincipleRow, HumanResponse, PrincipleScope, SettledResponse,
} from './approval-deck';
import type { HubSession } from './hub-types';
import { gateStageLabel, reasonCodeLabel } from './review-labels';

interface ApprovalDeckProps {
  model: ApprovalDeckModel;
  session: HubSession;
  api: ApprovalApi;
  state: ApprovalState;
  refresh(): void;
  accept(result: SettledResponse): void;
  step(direction: -1 | 1): void;
  ownsRequest(): boolean;
}

const SCOPES = [
  ['session', '本会话'], ['group', '本组'], ['once', '仅这一次'],
] as const;

/** A click that outlived the card it was rendered for says so, instead of doing nothing. */
const STALE_REQUEST = '请求已切换，请在新卡片上处理';

function message(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

function httpStatus(error: unknown): number | undefined {
  return (error as { status?: number } | null)?.status;
}

export function ApprovalDeck({ model, session, api, state, refresh, accept, step, ownsRequest }: ApprovalDeckProps) {
  const { request, approval, canRespond } = model;
  const id = session.session_id;
  const key = interactionKey(id, request.request_id);
  const draft = normalizeDraftScope(state.draft(id, key, request.evidence), model.allowGroup);
  const [, setRevision] = useState(0);
  const repaint = () => setRevision((revision) => revision + 1);
  const [collapsed, setCollapsed] = useState(false);
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [principles, setPrinciples] = useState<ConsolePrincipleRow[] | null>(null);
  const [listError, setListError] = useState('');
  const [revokeError, setRevokeError] = useState('');
  const [armed, setArmed] = useState<string | null>(null);
  const [revoking, setRevoking] = useState(false);
  const revokeLock = useRef(false);
  const principleInput = useRef<HTMLInputElement>(null);
  const feedbackInput = useRef<HTMLTextAreaElement>(null);
  const principlesPanel = useRef<HTMLDetailsElement>(null);
  const focusNext = useRef<'principle' | 'feedback'>();
  useLayoutEffect(() => {
    if (collapsed || !focusNext.current) return;
    const input = focusNext.current === 'principle' ? principleInput : feedbackInput;
    if (!input.current) return;
    input.current.focus();
    if (focusNext.current === 'feedback') {
      const target = input.current.closest('form') ?? input.current;
      if (typeof target.scrollIntoView === 'function') target.scrollIntoView({ block: 'nearest' });
    }
    focusNext.current = undefined;
  });

  // The list opens at the bottom of a scrollable card: bring the freshly loaded principles (and their
  // 撤销 buttons) into view instead of leaving them below the fold.
  useEffect(() => {
    if (!drawerOpen) return;
    const panel = principlesPanel.current;
    if (panel && typeof panel.scrollIntoView === 'function') panel.scrollIntoView({ block: 'nearest' });
  }, [drawerOpen, principles, listError]);

  function focusPrinciple() {
    focusNext.current = 'principle';
    setCollapsed(false);
    repaint();
  }

  function showFeedback(denying = false) {
    draft.denying = denying;
    draft.feedbackOpen = true;
    draft.error = '';
    focusNext.current = 'feedback';
    setCollapsed(false);
    repaint();
  }

  // A denial has to say why.
  const plain = request.plain_answers === true;

  function submitDeny(trigger: Element) {
    const value = draft.feedback.trim();
    if (plain && (!value || (!approval && !(draft.feedbackOpen && draft.denying)))) {
      showFeedback(true);
      return;
    }
    void submit(
      value ? { decision: 'deny', deny_reason: value, ...fields() } : { decision: 'deny', ...fields() },
      trigger,
    );
  }

  /** Render-time permission and click-time permission are not the same thing; re-ask on click. */
  function canSubmit(): boolean {
    return canRespond && !draft.busy && ownsRequest() && !state.answered.has(key);
  }

  async function submit(fields: Omit<HumanResponse, 'request_id'>, trigger: Element) {
    if (!canSubmit()) {
      // Already sending: the morph owns that click, nothing to explain.
      if (draft.busy) return;
      draft.error = STALE_REQUEST;
      repaint();
      return;
    }
    draft.busy = true;
    draft.error = '';
    repaint();
    const clearMorph = morph(trigger, { state: 'pending', text: '发送中…' });
    try {
      const receipt = await api.respondInteraction(id, { request_id: request.request_id, ...fields });
      if (receipt.accepted === false) throw new Error('回复未送达');
      state.answered.add(key);
      if (receipt.response?.principle_recorded) invalidatePrinciples();
      const action = receipt.response?.approval_action || '';
      const denied = action.startsWith('deny') || fields.decision === 'deny'
        || model.options.some((option) => option.index === fields.option_index && option.action.startsWith('deny'));
      const persisted = action === 'approve_session'
        || model.options.some((option) => option.index === fields.option_index && option.action === 'approve_session');
      const approved = fields.decision === 'approve' || action.startsWith('approve')
        || model.options.some((option) => option.index === fields.option_index && option.action === 'approve_once');
      const hasDenyReason = Boolean(fields.deny_reason?.trim() || fields.custom_input?.trim());
      const label = denied
        ? (receipt.response?.response_state === 'unconfirmed'
          ? '✗ 已拒绝 · 等待终端确认'
          : hasDenyReason && !plain ? '✗ 已拒绝并发送原因' : '✗ 已拒绝')
        : receipt.response?.principle_recorded ? '✓ 已批准并记原则'
        : approved && receipt.response?.response_state === 'unconfirmed' ? '✓ 已批准 · 等待终端确认'
        : persisted ? '✓ 已批准本会话' : approved ? '✓ 已批准一次' : '✓ 已回复';
      const time = new Date().toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit' });
      accept({ key, id, text: label + ' · ' + time, queueIndex: model.queueIndex,
        principleRecorded: Boolean(receipt.response?.principle_recorded) });
      refresh();
    } catch (error) {
      draft.error = message(error);
      if (httpStatus(error) === 400 || httpStatus(error) === 404) refresh();
    } finally {
      draft.busy = false;
      clearMorph();
      repaint();
    }
  }

  const group = session.approval_principle_group || null;
  const invalidatePrinciples = () => state.principles.invalidate(id, group);
  useLayoutEffect(() => {
    if (collapsed || !drawerOpen) return;
    return state.principles.subscribe(id, group, (id, signal) => api.listApprovalPrinciples(id, signal),
      ({ rows, error }) => { setPrinciples(rows); setListError(error); });
  }, [collapsed, drawerOpen, group, id, api, state]);

  async function revoke(principleId: string) {
    if (revokeLock.current) return;
    if (armed !== principleId) {
      setArmed(principleId);
      return;
    }
    revokeLock.current = true;
    setRevoking(true);
    setRevokeError('');
    try {
      await api.revokeApprovalPrinciple(id, principleId);
      invalidatePrinciples();
    } catch (error) {
      if (httpStatus(error) === 404) {
        invalidatePrinciples();
        refresh();
      }
      setRevokeError(message(error));
    } finally {
      setArmed(null);
      revokeLock.current = false;
      setRevoking(false);
    }
  }

  const escalated = request.escalated_by_reviewer;
  const wait = request.waiting_on === 'confirmation' ? '等待终端确认'
    : request.waiting_on === 'reviewer' ? '审批代理评审中 · 可接管'
    : canRespond ? '等待回复' : '等待处理';
  const icon = escalated ? 'shield-alert' : approval ? 'shield' : 'help-circle';
  const gate = [request.gate_stage && gateStageLabel(request.gate_stage), request.gate_detail].filter(Boolean).join(' · ');
  const scope = model.family.startsWith('file_') ? model.familyKey.split('|')[1] : '';
  const outside = ['outside', 'outside_workspace', 'system', 'protected', 'extra_root', 'engine_private'].includes(scope);
  const inside = scope === 'workspace';
  const fields = () => principleFields(draft.principle, draft.scope, model.allowGroup);
  const insert = (template: string) => {
    draft.principle = template;
    focusPrinciple();
  };

  return (
    <section class="approval-deck" aria-label="待回复" aria-busy={draft.busy} data-escalated={escalated}
      data-collapsed={collapsed}>
      <header class="ad-head">
        <svg class="icon" aria-hidden="true"><use href={'#i-' + icon} /></svg>
        <strong class="ad-title" tabIndex={-1}>{escalated ? '审批升级' : approval ? '需要审批' : '需要回答'}</strong>
        <span class="ad-wait">{wait}</span>
        <button type="button" class="btn btn-ghost btn-sm ad-collapse" aria-expanded={!collapsed}
          onClick={() => setCollapsed(!collapsed)}>{collapsed ? '展开' : '收起'}</button>
      </header>
      {!collapsed && (
        <div class="ad-content">
          {(request.subject_summary || model.familyKey || escalated || request.review?.summary) && (
            <dl class="ad-grid">
              {model.familyKey && <><dt>操作</dt><dd class="ad-chips">
                {model.family === 'file_delete' && <span data-tone="danger">删除</span>}
                {outside && <span data-tone="warning">工作区外</span>}
                {!outside && inside && <span>工作区内</span>}
                <code>{model.familyKey}</code>
              </dd></>}
              {request.subject_summary && <><dt>详情</dt><dd><pre class="ad-cmd">{request.subject_summary}</pre></dd></>}
              {request.facts?.map((fact) => <><dt>{fact.label}</dt><dd><pre class="ad-cmd">{fact.value}</pre></dd></>)}
              {escalated && <><dt>为何升级</dt><dd>{reasonCodeLabel(request.escalation_reason)}
                {gate && <div class="ad-gate">{gate}</div>}
              </dd></>}
              {request.review?.summary && <><dt>摘要</dt><dd>
                <span class="ad-caveat">模型生成，请以原始命令为准{request.review.suggestion === 'deny' ? ' · 建议拒绝' : ''}</span>
                <div>{request.review.summary}</div>
              </dd></>}
            </dl>
          )}
          {(request.prompt || request.summary || request.title) && (
            <details class="ad-raw" open={!request.subject_summary && !model.familyKey ? true : undefined}>
              <summary>原始提示</summary>
              <div class="ad-raw-body tx-md">{request.prompt || request.summary || request.title}</div>
            </details>
          )}
          {canRespond && approval && (
            <div class="ad-principle">
              <label for="adPrinciple">审批原则（{plain && request.principle_required ? '必填' : '可选'}）</label>
              {request.principle_required && !plain && <span class="ad-hint">建议填写原则</span>}
              <div class="ad-principle-row">
                <input id="adPrinciple" class="ad-principle-input" ref={principleInput} value={draft.principle}
                  onInput={(ev) => { draft.principle = ev.currentTarget.value; repaint(); }} />
                <div class="segmented seg-xs" role="radiogroup" aria-label="原则范围">
                  {SCOPES.map(([scope, label]) => (
                    <button type="button" role="radio" key={scope} aria-checked={draft.scope === scope}
                      disabled={scope === 'group' && !model.allowGroup}
                      title={scope === 'group' && !model.allowGroup ? '当前会话没有审批原则分组，不能选「本组」' : undefined}
                      onClick={() => { draft.scope = scope as PrincipleScope; repaint(); }}>{label}</button>
                  ))}
                </div>
              </div>
              <div class="ad-templates">
                {model.templates.map((template) => <button type="button" class="btn btn-ghost btn-sm"
                  key={template} title={template} onClick={() => insert(template)}>{template}</button>)}
                <details><summary>更多 ▾</summary><div class="ad-template-menu">
                  {model.templates.map((template) => <button type="button" class="btn btn-ghost btn-sm"
                    key={template} onClick={() => insert(template)}>{template}</button>)}
                </div></details>
              </div>
            </div>
          )}
          {canRespond && request.notice && <p class="ad-notice">{request.notice}</p>}
          {canRespond && (
            <div class="ad-actions">
              {approval && model.canApprove && (
                <>
                  <button type="button" class="btn btn-primary ad-approve" aria-keyshortcuts="A S"
                    onClick={(ev) => void submit({ decision: 'approve', ...fields() }, ev.currentTarget)}>
                    <span>批准一次</span>
                  </button>
                  <button type="button" tabIndex={-1} hidden data-ad-shortcut="a"
                    onClick={(ev) => void submit({ decision: 'approve' },
                      ev.currentTarget.parentElement?.querySelector('.ad-approve') ?? ev.currentTarget)}>批准一次</button>
                  <button type="button" class="ad-shortcut" tabIndex={-1} data-ad-shortcut="s" hidden
                    onClick={(ev) => {
                      if (!draft.principle.trim()) focusPrinciple();
                      else void submit({ decision: 'approve', ...fields() },
                        ev.currentTarget.parentElement?.querySelector('.ad-approve') ?? ev.currentTarget);
                    }}>批准并记录原则</button>
                </>
              )}
              {(approval || plain) && model.canDeny && (
                <>
                  <button type="button" class="btn ad-deny" data-ad-shortcut="r"
                    onClick={(ev) => submitDeny(ev.currentTarget)}><span>拒绝</span></button>
                  {approval && <button type="button" class="btn btn-ghost ad-deny-with-reason" data-ad-shortcut="c"
                    aria-expanded={draft.feedbackOpen} hidden={plain}
                    onClick={() => showFeedback(true)}><span>拒绝并填原因</span></button>}
                </>
              )}
              {model.options.filter((option) => option.action !== 'approve_once' && option.action !== 'deny'
                && option.action !== 'deny_feedback').map((option) => (
                <button type="button" class="btn ad-option" key={option.index} data-ad-choice={option.index}
                  disabled={plain && approval && option.action !== 'approve_session'}
                  title={!plain || !approval ? undefined : option.action === 'approve_session'
                    ? '本次批准，并在这个会话里不再询问同类请求' : '当前 Hub 接口不能选择这一项'}
                  onClick={(ev) => void submit(
                    { option_index: option.index, ...(approval && option.action === 'approve_session' ? fields() : {}) },
                    ev.currentTarget,
                  )}><span>{plain && option.action === 'approve_session' ? '批准本会话' : option.label}</span></button>
              ))}
              {!approval && request.free_answer !== false && <button type="button" class="btn btn-ghost" data-ad-shortcut="c"
                onClick={() => showFeedback()}>自定义回复</button>}
              {approval && <button type="button" hidden data-ad-shortcut="p" onClick={focusPrinciple}>填写原则</button>}
              {draft.feedbackOpen && (approval || draft.denying ? (
                <form class="ad-feedback ad-deny-panel" noValidate onSubmit={(ev) => {
                  ev.preventDefault();
                  const button = ev.currentTarget.querySelector<HTMLButtonElement>('button[type="submit"]');
                  if (button) submitDeny(button);
                }}>
                  <div class="ad-deny-head">
                    <label for="adDenyReason">拒绝原因（{plain ? '必填' : '选填'}）</label>
                    <span class="ad-deny-hint">{plain ? '原因会写入审批记录' : '填写后会在拒绝时自动发给代理继续处理，避免停工'}</span>
                  </div>
                  <textarea id="adDenyReason" class="ad-deny-input" ref={feedbackInput}
                    placeholder={plain ? '说明为什么拒绝（Ctrl+Enter 确认）'
                      : '可选：说明为什么拒绝以及希望代理改做什么…（留空则直接拒绝，Ctrl+Enter 发送）'}
                    value={draft.feedback}
                    onInput={(ev) => {
                      draft.feedback = ev.currentTarget.value;
                      if (draft.error) draft.error = '';
                      repaint();
                    }}
                    onKeyDown={(ev) => {
                      if (!ev.defaultPrevented && (ev.ctrlKey || ev.metaKey) && !ev.altKey && ev.key === 'Enter') {
                        ev.preventDefault();
                        ev.currentTarget.form?.requestSubmit();
                      }
                    }} />
                  <div class="ad-deny-actions">
                    <button type="button" class="btn btn-ghost ad-deny-cancel" onClick={() => {
                      draft.feedbackOpen = false;
                      draft.error = '';
                      repaint();
                    }}>取消</button>
                    <button type="submit" class="btn btn-danger ad-deny-submit" disabled={plain && !draft.feedback.trim()}>
                      <span>{plain ? '确认拒绝' : draft.feedback.trim() ? '确认拒绝并发送' : '直接拒绝'}</span>
                    </button>
                  </div>
                </form>
              ) : (
                <form class="ad-feedback" onSubmit={(ev) => {
                  ev.preventDefault();
                  const value = draft.feedback.trim();
                  const button = ev.currentTarget.querySelector('button');
                  if (value && button) void submit({ custom_input: value }, button);
                }}>
                  <textarea ref={feedbackInput} aria-label="自定义回复" value={draft.feedback}
                    onInput={(ev) => { draft.feedback = ev.currentTarget.value; repaint(); }} />
                  <button type="submit" class="btn"><span>发送回复</span></button>
                </form>
              ))}
            </div>
          )}
          {draft.error && <div class="ad-error" role="alert">{draft.error}</div>}
          <footer class="ad-foot">
            {model.queueTotal > 1 && <div class="ad-stepper">
              <button type="button" class="btn btn-ghost btn-sm" onClick={() => step(-1)}>← 上一条</button>
              <span>{model.queueIndex + 1} / {model.queueTotal}</span>
              <button type="button" class="btn btn-ghost btn-sm" onClick={() => step(1)}>下一条 →</button>
            </div>}
            {approval && <details class="ad-principles" ref={principlesPanel} open={drawerOpen} onToggle={(ev) => {
              const open = ev.currentTarget.open;
              setDrawerOpen(open);
            }}>
              <summary>已有原则 {principles?.length ?? model.principleCount} 条</summary>
              {listError && <div class="ad-error" role="alert">{listError}</div>}
              {revokeError && <div class="ad-error" role="alert">{revokeError}</div>}
              {!listError && !principles && <div role="status">正在读取原则…</div>}
              {principles && !principles.length && <div>暂无原则</div>}
              {principles?.map((row) => (
                <div class="ad-principle-entry" key={row.principle_id}>
                  <span class="ad-verdict" data-decision={row.decision}>{row.decision === 'permit' ? '允许' : '禁止'}</span>
                  <span>{row.text}</span>
                  <small>{row.one_off ? '仅这一次' : row.group_shared || row.scope === 'group' ? '本组' : '本会话'}</small>
                  <button class="btn btn-ghost btn-sm" type="button" disabled={revoking}
                    onClick={() => void revoke(row.principle_id)}>{armed === row.principle_id ? '确认撤销' : '撤销'}</button>
                </div>
              ))}
            </details>}
          </footer>
        </div>
      )}
    </section>
  );
}
