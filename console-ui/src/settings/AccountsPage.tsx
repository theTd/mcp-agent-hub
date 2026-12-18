import type { JSX } from 'preact';
import { useCallback, useEffect, useRef, useState } from 'preact/hooks';
import type { AccountEngine, AccountRequest, AccountState, EngineAccount, SettingsPorts } from './types';
import './accounts.css';

const names = { agy: 'Antigravity', codex: 'Codex' };
const labels = {
  new: '待登录', ready: '已登录', missing: '登录文件缺失', disabled: '已停用',
  pending: '等待登录', failed: '登录未完成',
};

export function useAccounts(port: SettingsPorts['accounts'], active: boolean) {
  const [state, setState] = useState<AccountState>();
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
      setState(result);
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

function AccountGroup({ engine, accounts }: { engine: AccountEngine; accounts: Accounts }) {
  const { busy, state, apply } = accounts;
  const [editing, setEditing] = useState('');
  const [renew, setRenew] = useState('');
  const rows = state?.accounts.filter(a => a.engine === engine) ?? [];
  const bound = Object.entries(state?.bindings[engine] ?? {});
  return (
    <section class="swb-card swb-accounts" aria-label={names[engine]}>
      <header class="swb-card-head">
        <h3 class="swb-card-title">{names[engine]}</h3>
        <span class="swb-meta">{rows.filter(r => r.status === 'ready').length} 个已登录 · {bound.length} 个模型已绑定</span>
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
        <p class="swb-inline-note">添加账号后，在官方终端完成登录。到「引擎与模型」选择账号，新建会话将使用这个账号。已有会话继续使用原账号。</p>
        {accounts.state && (['agy', 'codex'] as const).map(engine =>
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
  const value = state?.bindings[engine][model] ?? '';
  const rows = state?.accounts.filter(a => a.engine === engine && (a.status === 'ready' || a.id === value)) ?? [];
  return <label class="swb-account-field"><span>账号</span><select class="swb-account-select" aria-label={model + ' 的登录账号'} disabled={busy || !state}
    value={value} onChange={ev => {
      const account = ev.currentTarget.value;
      ev.currentTarget.value = value;
      if (account === 'manage') manage();
      else void apply({ engine, model, action: 'bind', account });
    }}>
    <option value="">{state ? '系统默认' : '读取账号…'}</option>
    {rows.map(row => <option key={row.id} value={row.id} disabled={row.status !== 'ready'}>
      {row.name}{row.status === 'ready' ? '' : '（不可用）'}
    </option>)}
    <option value="manage">管理账号…</option>
  </select></label>;
}
