import { useRef, useState } from 'preact/hooks';
import { useDispatch } from './dispatch-pauses';
import type { DispatchApi } from './dispatch-pauses';
import type { HubSession } from './hub-types';

export interface SessionControlApi extends Partial<DispatchApi> {
  releaseControl?(id: string): Promise<unknown>;
  handOff?(id: string, owner: string): Promise<unknown>;
}

/** Who is in charge of a session, and whether its task may start new turns. */
export function SessionControl({ session, api }: { session: HubSession; api: SessionControlApi }) {
  const { session_id: id, owner, task_id: task } = session;
  const dispatch = useDispatch(api, true);
  // A confirmation is for the controller that was on screen when it was given.
  const controller = `${id} ${owner} ${session.needs_takeover}`;
  const [armedFor, setArmedFor] = useState('');
  const armed = armedFor === controller;
  const [client, setClient] = useState('');
  const [busy, setBusy] = useState('');
  const [error, setError] = useState('');
  const [done, setDone] = useState('');
  const lock = useRef(false);

  async function run(name: string, change: () => Promise<unknown>, result: string) {
    if (lock.current) return;
    lock.current = true;
    setBusy(name);
    setError('');
    setDone('');
    try {
      await change();
      setDone(result);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : String(reason));
    } finally {
      lock.current = false;
      setArmedFor('');
      setBusy('');
    }
  }

  const { actor, clients = [] } = dispatch.state ?? {};
  // The Hub's own reviews belong to it, and a PowerShell session cannot change hands.
  const movable = owner !== 'policy' && session.engine !== 'pwsh';
  const others = clients.filter((name) => name !== owner && name !== actor);
  const chosen = others.includes(client) ? client : '';
  const scope = task ? { scope_kind: 'task' as const, scope_id: task } : null;
  const paused = Boolean(scope && dispatch.find(scope)?.paused);
  const working = Boolean(busy || dispatch.busy);

  return <div class="insp-control">
    <dl>
      <dt>控制者</dt><dd>{session.needs_takeover ? '无人，等待接管' : owner || '—'}</dd>
      <dt>派发</dt><dd>{session.paused_by?.length ? `已暂停（${session.paused_by.join('、')}）` : '正常'}</dd>
    </dl>
    <div class="insp-control-actions">
      {movable && api.handOff && actor && actor !== owner && <button type="button" class="btn btn-sm" disabled={working}
        onClick={() => void run('take', () => api.handOff!(id, actor), '已由你接管')}>
        {busy === 'take' ? '接管中…' : '由我接管'}</button>}
      {movable && api.releaseControl && !session.needs_takeover && <button type="button" class="btn btn-sm"
        disabled={working} onClick={() => {
          if (armed) void run('release', () => api.releaseControl!(id), '已解除控制，等待接管');
          else setArmedFor(controller);
        }}>{busy === 'release' ? '解除中…' : armed ? '确认解除控制' : '解除控制'}</button>}
      {armed && <button type="button" class="btn btn-ghost btn-sm" onClick={() => setArmedFor('')}>取消</button>}
      {scope && dispatch.state && <button type="button" class="btn btn-sm" disabled={working}
        onClick={() => void dispatch.set(scope, !paused)}>{paused ? '恢复本任务派发' : '暂停本任务派发'}</button>}
    </div>
    {armed && <p class="insp-muted">解除后原控制者不能再发消息或审批，直到有人接管。会话不会停止。</p>}
    {movable && api.handOff && others.length > 0 && <form class="insp-control-actions" onSubmit={(event) => {
      event.preventDefault();
      if (chosen) void run('hand', () => api.handOff!(id, chosen), `已移交给 ${chosen}`);
    }}>
      <select class="insp-control-client" aria-label="移交给" value={chosen} disabled={working}
        onChange={(event) => setClient(event.currentTarget.value)}>
        <option value="">移交给…</option>
        {others.map((name) => <option key={name} value={name}>{name}</option>)}
      </select>
      <button type="submit" class="btn btn-sm" disabled={working || !chosen}>{busy === 'hand' ? '移交中…' : '移交'}</button>
    </form>}
    {done && <p class="insp-muted" role="status">{done}</p>}
    {(error || dispatch.error) && <p class="insp-inline-error" role="alert">{error || dispatch.error}</p>}
  </div>;
}
