import type { JSX } from 'preact';
import { useCallback, useEffect, useRef, useState } from 'preact/hooks';
import {
  DEFAULT_POOL_MEMBER, type AccountEngine, type AccountRequest, type AccountState, type EngineAccount,
  type LoadedAccountState, type SettingsPorts,
} from './types';
import './accounts.css';

const ENGINES = ['agy', 'codex'] as const;
const ROUND_ROBIN = 'policy:round_robin';

const names = { agy: 'Antigravity', codex: 'Codex' };
const labels = {
  new: '待登录', ready: '已登录', missing: '登录文件缺失', disabled: '已停用',
  pending: '等待登录', failed: '登录未完成',
};

/** An older Hub sends no pools or policies; every engine reads as empty instead of missing. */
export function loadedAccounts(state: AccountState): LoadedAccountState {
  const per = <T,>(source: Partial<Record<AccountEngine, T>> | undefined, empty: () => T) =>
    Object.fromEntries(ENGINES.map(e => [e, source?.[e] ?? empty()])) as Record<AccountEngine, T>;
  return {
    accounts: state.accounts,
    bindings: per(state.bindings, () => ({})),
    pools: per(state.pools, () => []),
    policies: per(state.policies, () => ({})),
  };
}

/** One pool member as the page shows it, and whether a new session could use it now. */
function poolMember(state: LoadedAccountState, engine: AccountEngine, id: string) {
  if (id === DEFAULT_POOL_MEMBER) return { id, name: '系统默认', usable: true, note: '' };
  const row = state.accounts.find(a => a.id === id && a.engine === engine);
  const usable = row?.status === 'ready';
  return { id, name: row?.name ?? '未知账号', usable, note: usable ? '' : row?.status === 'disabled' ? '已停用' : '不可用' };
}

function poolModels(state: LoadedAccountState, engine: AccountEngine) {
  return Object.keys(state.policies[engine]).filter(model => state.policies[engine][model] === 'round_robin');
}

export function useAccounts(port: SettingsPorts['accounts'], active: boolean) {
  const [state, setState] = useState<LoadedAccountState>();
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const writing = useRef(false);
  const version = useRef(0);
  const apply = useCallback(async (op?: AccountRequest) => {
    if (!port || writing.current) return false;
    const id = ++version.current;
    if (op) {
      writing.current = true;
      setBusy(true);
    }
    try {
      const result = await port(op);
      if (id !== version.current) return false;
      setState(loadedAccounts(result));
      setError('');
      return true;
    } catch (e) {
      if (id === version.current) setError(e instanceof Error ? e.message : '无法读取登录账号。');
      return false;
    } finally {
      if (op) {
        writing.current = false;
        setBusy(false);
      }
    }
  }, [port]);
  useEffect(() => { if (active) void apply(); }, [active, apply]);
  useEffect(() => {
    if (!active || busy || error || !state?.accounts.some(a => a.status === 'pending')) return;
    const timer = window.setTimeout(() => { void apply(); }, 1800);
    return () => window.clearTimeout(timer);
  }, [state, active, apply, busy, error]);
  return { state, busy, error, apply };
}

export type Accounts = ReturnType<typeof useAccounts>;

function NameForm({ engine, row, accounts, close }: {
  engine: AccountEngine; row?: EngineAccount; accounts: Accounts; close: () => void;
}) {
  const [value, setValue] = useState(row?.name ?? '');
  const submit = async (ev: Event) => {
    ev.preventDefault();
    if (!value.trim()) return;
    if (await accounts.apply({ engine, action: row ? 'rename' : 'add', account: row?.id, name: value.trim() })) close();
  };
  return (
    <form class="swb-account-edit" onSubmit={submit} onKeyDown={ev => {
      if (ev.key === 'Escape') { ev.preventDefault(); ev.stopPropagation(); close(); }
    }}>
      <input autoFocus maxLength={48} required aria-label={names[engine] + ' 账号名称'}
        value={value} onInput={ev => setValue(ev.currentTarget.value)} placeholder="账号名称，例如 工作账号" />
      <button type="submit" class="btn btn-sm btn-primary" disabled={!value.trim() || accounts.busy}>
        {row ? '保存' : '添加'}
      </button>
      <button type="button" class="btn btn-sm btn-ghost" disabled={accounts.busy} onClick={close}>取消</button>
    </form>
  );
}

/**
 * The pool's membership box on one account line. Joining needs a ready login; a member that is
 * paused or lost its login stays removable. The box is reset to the confirmed state at once, so a
 * refused change (for example emptying a pool that models still rotate over) never looks applied.
 */
function PoolToggle({ engine, id, name, ready, accounts }: {
  engine: AccountEngine; id: string; name: string; ready: boolean; accounts: Accounts;
}) {
  const { state, busy, apply } = accounts;
  const pool = state?.pools[engine] ?? [];
  const member = pool.includes(id);
  const locked = !member && !ready;
  return <label class="swb-account-pool-toggle" title={locked ? '登录完成并启用后才能加入轮询池' :
    member ? '移出轮询池，新会话不再轮到此账号' : '加入轮询池，使用轮询的模型将轮流使用此账号'}>
    <input type="checkbox" checked={member} disabled={busy || locked} aria-label={name + ' 加入轮询池'}
      onChange={ev => {
        const join = ev.currentTarget.checked;
        ev.currentTarget.checked = member;
        void apply({ engine, action: 'pool', members: join ? [...pool, id] : pool.filter(m => m !== id) });
      }} />
    <span>加入轮询池</span>
  </label>;
}

function PoolBlock({ engine, accounts }: { engine: AccountEngine; accounts: Accounts }) {
  const { state, busy, apply } = accounts;
  if (!state) return null;
  const pool = state.pools[engine];
  const models = poolModels(state, engine);
  if (!pool.length && !models.length) return null;
  const members = pool.map(id => poolMember(state, engine, id));
  const usable = members.filter(m => m.usable).length;
  const move = (index: number, step: number) => {
    const next = [...pool];
    [next[index], next[index + step]] = [next[index + step], next[index]];
    void apply({ engine, action: 'pool', members: next });
  };
  return (
    <div class="swb-account-pool" role="group" aria-label={names[engine] + ' 轮询池'}>
      <div class="swb-account-line">
        <span class="swb-account-name">轮询池</span>
        <span class="swb-card-sub">使用轮询的模型按此顺序轮流分配新会话，停用或不可用的账号自动跳过。</span>
      </div>
      {!usable && <div class="swb-inline-note is-warn" role="status">
        {pool.length ? '轮询池中没有可用账号，' : '轮询池为空，'}使用轮询的模型暂时无法新建会话。
      </div>}
      {!!members.length && <ol class="swb-account-pool-list">
        {members.map((m, index) => <li key={m.id} class={'swb-account-pool-item' + (m.usable ? '' : ' is-paused')}>
          <span class="swb-account-pool-index" aria-hidden="true">{index + 1}</span>
          <span class="swb-account-pool-name">{m.name}</span>
          {m.note && <span class="swb-badge is-warn">{m.note}</span>}
          <span class="swb-card-actions">
            <button type="button" class="btn btn-sm btn-ghost" disabled={busy || index === 0}
              aria-label={'上移 ' + m.name} title="提前轮到" onClick={() => move(index, -1)}>↑</button>
            <button type="button" class="btn btn-sm btn-ghost" disabled={busy || index === members.length - 1}
              aria-label={'下移 ' + m.name} title="推后轮到" onClick={() => move(index, 1)}>↓</button>
          </span>
        </li>)}
      </ol>}
      {!!models.length && <div class="swb-account-bindings">
        <span class="swb-card-sub">使用轮询的模型（清空轮询池前请先取消）</span>
        {models.map(model => <button class="btn btn-sm" type="button" key={model} disabled={busy}
          title={'取消轮询，' + model + ' 将使用系统默认账号'} aria-label={'取消 ' + model + ' 的轮询'}
          onClick={() => { void apply({ action: 'policy', engine, model, policy: '' }); }}>
          {model} <span aria-hidden="true">×</span>
        </button>)}
      </div>}
    </div>
  );
}

function AccountGroup({ engine, accounts }: { engine: AccountEngine; accounts: Accounts }) {
  const { busy, state, apply } = accounts;
  const [editing, setEditing] = useState('');
  const [renew, setRenew] = useState('');
  const rows = state?.accounts.filter(a => a.engine === engine) ?? [];
  const bound = Object.entries(state?.bindings[engine] ?? {});
  const pooled = state?.pools[engine].length ?? 0;
  return (
    <section class="swb-card swb-accounts" aria-label={names[engine]}>
      <header class="swb-card-head">
        <h3 class="swb-card-title">{names[engine]}</h3>
        <span class="swb-meta">
          {rows.filter(r => r.status === 'ready').length} 个已登录 · {bound.length} 个模型已绑定
          {pooled ? ' · 轮询池 ' + pooled + ' 个' : ''}
        </span>
        <div class="swb-card-actions">
          <button class="btn btn-sm" type="button" disabled={busy || !!editing} onClick={() => setEditing('add')}>
            ＋ 添加账号
          </button>
        </div>
      </header>
      {engine === 'agy' && <div class="swb-card-sub swb-agy-info">
        额外账号使用独立的 Windows 用户目录。常用工具沿用系统配置，依赖用户目录的其他工具可能需要另行设置。已验证 agy 1.6.1。
      </div>}
      <div class="swb-account-line">
        <span class="swb-account-name">系统默认</span>
        <span class="swb-card-sub">跟随当前系统登录，适用于未绑定的模型</span>
        <div class="swb-card-actions">
          <PoolToggle engine={engine} id={DEFAULT_POOL_MEMBER} name="系统默认" ready accounts={accounts} />
        </div>
      </div>
      {rows.map(row => {
        const models = bound.filter(([, id]) => id === row.id).map(([model]) => model);
        const paused = row.status === 'disabled';
        const pending = row.status === 'pending';
        const change = (action: AccountRequest['action']) => { void apply({ engine, account: row.id, action }); };
        return (
          <div key={row.id} class="swb-account-entry">
            {editing === row.id
              ? <NameForm engine={engine} row={row} accounts={accounts} close={() => setEditing('')} />
              : <div class="swb-account-line">
                  <span class="swb-account-name">{row.name}</span>
                  <span class={'swb-badge' + (row.status === 'ready' ? ' is-accent' : paused ? '' : ' is-warn')}>
                    {labels[row.status]}
                  </span>
                  <div class="swb-card-actions">
                    <PoolToggle engine={engine} id={row.id} name={row.name} ready={row.status === 'ready'}
                      accounts={accounts} />
                    {row.status === 'ready' &&
                      <button type="button" class="btn btn-sm btn-ghost" disabled={busy}
                        onClick={() => setRenew(renew === row.id ? '' : row.id)}>重新登录</button>}
                    {!paused && row.status !== 'ready' && !pending &&
                      <button type="button" class="btn btn-sm btn-primary" disabled={busy} onClick={() => change('login')}>
                        打开登录终端
                      </button>}
                    <button type="button" class="btn btn-sm btn-ghost" disabled={busy || !!editing}
                      onClick={() => setEditing(row.id)}>重命名</button>
                    <button type="button" class="btn btn-sm btn-ghost" disabled={busy || pending || !!models.length}
                      title={models.length ? '请先解除下方的模型绑定' : paused ? '恢复使用此账号' : '保留本机登录，暂停新建和恢复会话'}
                      onClick={() => change(paused ? 'enable' : 'disable')}>{paused ? '启用' : '停用'}</button>
                  </div>
                </div>}
            {renew === row.id && row.status === 'ready' && <div class="swb-account-renew">
              <span>重新授权将更新此账号的本机登录，绑定不变。要换用另一个身份，请添加新账号。</span>
              <button type="button" class="btn btn-sm btn-primary" disabled={busy}
                onClick={() => { setRenew(''); change('login'); }}>确认重新登录</button>
              <button type="button" class="btn btn-sm" onClick={() => setRenew('')}>取消</button>
            </div>}
            {pending && <div class="swb-card-sub">请在官方授权页核对当前浏览器账号，选对身份后完成登录。此处会自动更新。</div>}
            {!!models.length && <div class="swb-account-bindings">
              <span class="swb-card-sub">停用前请先解绑</span>
              {models.map(model => <button class="btn btn-sm" type="button" key={model} disabled={busy}
                title={'解除绑定，' + model + ' 将使用系统默认账号'} aria-label={'解除 ' + model + ' 的账号绑定'}
                onClick={() => { void apply({ action: 'bind', engine, model, account: '' }); }}>
                {model} <span aria-hidden="true">×</span>
              </button>)}
            </div>}
          </div>
        );
      })}
      {editing === 'add' && <NameForm engine={engine} accounts={accounts} close={() => setEditing('')} />}
      <PoolBlock engine={engine} accounts={accounts} />
    </section>
  );
}

export function AccountsPage({ accounts, models }: { accounts: Accounts; models: () => void }): JSX.Element {
  return <>
    <header class="swb-page-head">
      <h2 class="swb-page-title">登录账号</h2>
      <div class="swb-page-actions">
        <button class="btn btn-sm" type="button" disabled={accounts.busy}
          onClick={() => { void accounts.apply(); }}>刷新状态</button>
        <button class="btn btn-sm btn-primary" type="button" onClick={models}>绑定模型 →</button>
      </div>
    </header>
    <div class="swb-scroll">
      <div class="swb-account-list">
        {accounts.error && <div class="swb-inline-note is-danger" role="alert">{accounts.error}</div>}
        <p class="swb-inline-note">添加账号后，在官方终端完成登录。到「引擎与模型」选择账号，新建会话将使用这个账号。已有会话继续使用原账号。
          把多个账号加入轮询池后，模型可选「轮询」，新会话按顺序轮流使用池中的可用账号。</p>
        {accounts.state && ENGINES.map(engine =>
          <AccountGroup key={engine} engine={engine} accounts={accounts} />)}
        <div class="swb-card-sub">新建或恢复会话时，从系统复制设置和 MCP 配置，覆盖账号目录中的副本。Skills 目录共享。
          登录状态只检查本地记录。停用后保留登录文件，暂停新建和恢复会话。</div>
      </div>
    </div>
  </>;
}

export function AccountSelect({ accounts, engine, model, manage }: {
  accounts: Accounts; engine: AccountEngine; model: string; manage: () => void;
}) {
  const { state, busy, apply } = accounts;
  // A fixed account wins over the model's policy, exactly as new sessions resolve it.
  const fixed = state?.bindings[engine][model] ?? '';
  const rotating = !fixed && state?.policies[engine][model] === 'round_robin';
  const value = fixed || (rotating ? ROUND_ROBIN : '');
  const rows = state?.accounts.filter(a => a.engine === engine && (a.status === 'ready' || a.id === value)) ?? [];
  const usable = state ? state.pools[engine].filter(id => poolMember(state, engine, id).usable).length : 0;
  return <label class="swb-account-field"><span>账号</span><select class="swb-account-select" aria-label={model + ' 的登录账号'} disabled={busy || !state}
    value={value} onChange={ev => {
      const choice = ev.currentTarget.value;
      ev.currentTarget.value = value;
      if (choice === 'manage') manage();
      else if (choice === ROUND_ROBIN) void apply({ engine, model, action: 'policy', policy: 'round_robin' });
      else void apply({ engine, model, action: 'bind', account: choice });
    }}>
    <option value="">{state ? '系统默认' : '读取账号…'}</option>
    {state && <option value={ROUND_ROBIN} disabled={!usable && !rotating}>
      {usable ? '轮询（账号池 · ' + usable + ' 可用）' : rotating ? '轮询（账号池无可用账号）' : '轮询（先配置账号池）'}
    </option>}
    {rows.map(row => <option key={row.id} value={row.id} disabled={row.status !== 'ready'}>
      {row.name}{row.status === 'ready' ? '' : '（不可用）'}
    </option>)}
    <option value="manage">管理账号…</option>
  </select></label>;
}
