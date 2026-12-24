import type { JSX } from 'preact';
import { useCallback, useEffect, useRef, useState } from 'preact/hooks';
import {
  DEFAULT_ACCOUNT_WEIGHT, DEFAULT_POOL_MEMBER, MAX_ACCOUNT_WEIGHT, clearCooldownRequest, weightRequest,
  type AccountEngine, type AccountRequest, type AccountRoutingPolicy, type AccountState, type AccountUsageSummary,
  type EngineAccount, type LoadedAccountState, type SettingsPorts,
} from './types';
import './accounts.css';

const ENGINES = ['agy', 'codex'] as const;
const ROUND_ROBIN = 'policy:round_robin';
const WEIGHTED_RANDOM = 'policy:weighted_random';
const USAGE_BALANCED = 'policy:usage_balanced';
const policyNames: Record<AccountRoutingPolicy, string> = {
  round_robin: '轮询', weighted_random: '权重随机', usage_balanced: '用量均衡',
};

const names = { agy: 'Antigravity', codex: 'Codex' };
const labels = {
  new: '待登录', ready: '已登录', missing: '登录文件缺失', disabled: '已停用',
  pending: '等待登录', failed: '登录未完成',
};

/**
 * An older Hub sends no pools, policies, weights or usage; every engine reads as empty instead of
 * missing, and a pool member without a weight reads as the default weight.
 */
export function loadedAccounts(state: AccountState): LoadedAccountState {
  const per = <T,>(source: Partial<Record<AccountEngine, T>> | undefined, empty: () => T) =>
    Object.fromEntries(ENGINES.map(e => [e, source?.[e] ?? empty()])) as Record<AccountEngine, T>;
  const pools = per(state.pools, () => []);
  const weights = Object.fromEntries(ENGINES.map(e => [e, Object.fromEntries(
    pools[e].map(m => [m, state.weights?.[e]?.[m] ?? DEFAULT_ACCOUNT_WEIGHT]))])) as Record<AccountEngine, Record<string, number>>;
  return {
    accounts: state.accounts,
    bindings: per(state.bindings, () => ({})),
    pools,
    policies: per(state.policies, () => ({})),
    weights,
    usage: per(state.usage, () => ({})),
  };
}

/** Local `HH:MM`, or `MM-DD HH:MM` when the time is 20 hours or more away, as the Hub's errors write it. */
export function clockTime(epochSec: number, now = Date.now()): string {
  const at = new Date(epochSec * 1000);
  const two = (n: number) => String(n).padStart(2, '0');
  const time = two(at.getHours()) + ':' + two(at.getMinutes());
  return epochSec * 1000 - now >= 20 * 3600 * 1000 ? two(at.getMonth() + 1) + '-' + two(at.getDate()) + ' ' + time : time;
}

/** A token count as `0`, `850`, `1.2k`, `42k` or `1.5M`. */
export function compactTokens(n: number): string {
  const one = (v: number) => v.toFixed(1).replace(/\.0$/, '');
  if (n < 1000) return String(Math.max(0, Math.round(n)));
  if (n < 999_950) return one(n / 1000) + 'k';
  return one(n / 1_000_000) + 'M';
}

/**
 * One pool member as the page shows it: whether its login works (`usable`), and whether a used-up
 * quota keeps the pool away from it for now (`cooling`). The Hub only reports cooldowns still running.
 */
function poolMember(state: LoadedAccountState, engine: AccountEngine, id: string) {
  const weight = state.weights[engine][id] ?? DEFAULT_ACCOUNT_WEIGHT;
  const usage: AccountUsageSummary | undefined = state.usage[engine][id];
  const until = usage?.cooldown_until ?? null;
  const cooling = until !== null;
  if (id === DEFAULT_POOL_MEMBER) return { id, name: '系统默认', usable: true, note: '', weight, usage, cooling, until };
  const row = state.accounts.find(a => a.id === id && a.engine === engine);
  const usable = row?.status === 'ready';
  return { id, name: row?.name ?? '未知账号', usable, weight, usage, cooling, until,
    note: usable ? '' : row?.status === 'disabled' ? '已停用' : '不可用' };
}

/**
 * Pool members with a working login (`ready`, and `weightedReady` of them with weight > 0), those a
 * new session can take now that cooling members sit out (`usable`, `weighted`), and the earliest time
 * a cooling member recovers (`recovers`, plus `weightedRecovers` for positive-weight members).
 */
function poolCounts(state: LoadedAccountState, engine: AccountEngine) {
  const ready = state.pools[engine].map(id => poolMember(state, engine, id)).filter(m => m.usable);
  const usable = ready.filter(m => !m.cooling);
  const recover = ready.flatMap(m => m.until === null ? [] : [m.until]);
  const weightedRecover = ready.flatMap(m => m.weight > 0 && m.until !== null ? [m.until] : []);
  return {
    ready: ready.length, weightedReady: ready.filter(m => m.weight > 0).length,
    usable: usable.length, weighted: usable.filter(m => m.weight > 0).length,
    recovers: recover.length ? Math.min(...recover) : null,
    weightedRecovers: weightedRecover.length ? Math.min(...weightedRecover) : null,
  };
}

/** Models with a pool policy, with the policy each one uses. */
function poolModels(state: LoadedAccountState, engine: AccountEngine) {
  return Object.entries(state.policies[engine])
    .filter((entry): entry is [string, AccountRoutingPolicy] => entry[1] in policyNames);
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
 * A pool member's weight for weighted random. The draft commits on blur or Enter; a value that is not
 * an integer 0..100, or one the Hub refuses, snaps back to the confirmed weight (the page shows the error).
 */
function WeightInput({ engine, id, name, weight, accounts }: {
  engine: AccountEngine; id: string; name: string; weight: number; accounts: Accounts;
}) {
  const { busy, apply } = accounts;
  const [draft, setDraft] = useState(String(weight));
  const saving = useRef(false);
  useEffect(() => { setDraft(String(weight)); }, [weight]);
  // Read and reset the field itself: a blur or Enter right after typing can run before the draft
  // re-renders, and a draft batched back to its rendered value would not repaint the field.
  const reset = (field: HTMLInputElement) => { field.value = String(weight); setDraft(String(weight)); };
  const commit = async (field: HTMLInputElement) => {
    const text = field.value.trim();
    if (saving.current || text === String(weight)) return;
    const next = Number(text);
    if (!/^\d{1,3}$/.test(text) || next > MAX_ACCOUNT_WEIGHT) { reset(field); return; }
    // "01" or "001" is the confirmed weight written differently: show it plainly, send nothing.
    if (next === weight) { reset(field); return; }
    saving.current = true;
    try {
      if (!await apply(weightRequest(engine, id, next))) reset(field);
    } finally {
      saving.current = false;
    }
  };
  return <label class="swb-account-pool-weight" title="权重随机按权重比例抽取，0 表示不参与抽取；轮询不受影响">
    <span>权重</span>
    <input type="number" min={0} max={MAX_ACCOUNT_WEIGHT} step={1} inputMode="numeric" disabled={busy}
      aria-label={name + ' 的权重'} value={draft}
      onInput={ev => setDraft(ev.currentTarget.value)}
      onBlur={ev => { void commit(ev.currentTarget); }}
      onKeyDown={ev => {
        if (ev.key === 'Enter') { ev.preventDefault(); void commit(ev.currentTarget); }
        else if (ev.key === 'Escape' && ev.currentTarget.value !== String(weight)) {
          ev.preventDefault(); ev.stopPropagation(); reset(ev.currentTarget);
        }
      }} />
  </label>;
}

const windowNames = { primary: '5 小时窗口', secondary: '7 天窗口' } as const;

/**
 * A pool member's recent usage, read-only: Codex shows its rate-limit windows (`5h 18% · 7d 6%`),
 * Antigravity the tokens it used in the last 5 hours. A stale reading is dimmed: usage balancing
 * falls back to round robin until it is fresh again.
 */
function UsageTelemetry({ engine, usage }: { engine: AccountEngine; usage?: AccountUsageSummary }) {
  if (!usage) return null;
  const num = (v: unknown): v is number => typeof v === 'number' && Number.isFinite(v);
  const pct = (v: unknown) => num(v) ? Math.round(v) + '%' : '—';
  const stale = usage.fresh ? '' : '读数' + (usage.stale_reason === 'no_data' || usage.stale_reason === 'no_rate_limits'
    ? '缺失' : '已过期') + '，用量均衡将按轮询分配';
  let text = '';
  let title = '';
  if (engine === 'codex' || num(usage.primary_used_pct) || num(usage.secondary_used_pct)) {
    if (!num(usage.primary_used_pct) && !num(usage.secondary_used_pct)) return null;
    text = '5h ' + pct(usage.primary_used_pct) + ' · 7d ' + pct(usage.secondary_used_pct);
    title = (['primary', 'secondary'] as const).flatMap(w => {
      const resets = usage[`${w}_resets_at`];
      return num(resets) ? [windowNames[w] + ' ' + clockTime(resets) + ' 重置'] : [];
    }).join('；');
  } else {
    const tokens = num(usage.window_tokens) ? usage.window_tokens : 0;
    const sessions = num(usage.window_sessions) ? usage.window_sessions : 0;
    if (!tokens && !num(usage.observed_at)) return null;
    text = '5h ' + compactTokens(tokens) + ' tokens';
    title = '最近 5 小时 ' + sessions + ' 个会话共用 ' + tokens.toLocaleString('en-US') + ' tokens';
  }
  return <span class={'swb-account-usage' + (usage.fresh ? '' : ' is-stale')}
    title={[title, stale].filter(Boolean).join('；') || undefined}>{text}</span>;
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
  return <label class="swb-account-pool-toggle" title={locked ? '登录完成并启用后才能加入账号池' :
    member ? '移出账号池，新会话不再分配到此账号' : '加入账号池，使用账号池的模型可分配到此账号'}>
    <input type="checkbox" checked={member} disabled={busy || locked} aria-label={name + ' 加入账号池'}
      onChange={ev => {
        const join = ev.currentTarget.checked;
        ev.currentTarget.checked = member;
        void apply({ engine, action: 'pool', members: join ? [...pool, id] : pool.filter(m => m !== id) });
      }} />
    <span>加入账号池</span>
  </label>;
}

function PoolBlock({ engine, accounts }: { engine: AccountEngine; accounts: Accounts }) {
  const { state, busy, apply } = accounts;
  if (!state) return null;
  const pool = state.pools[engine];
  const models = poolModels(state, engine);
  if (!pool.length && !models.length) return null;
  const members = pool.map(id => poolMember(state, engine, id));
  const { ready, weightedReady, usable, weighted, recovers, weightedRecovers } = poolCounts(state, engine);
  const drawing = models.some(([, policy]) => policy === 'weighted_random');
  const move = (index: number, step: number) => {
    const next = [...pool];
    [next[index], next[index + step]] = [next[index + step], next[index]];
    void apply({ engine, action: 'pool', members: next });
  };
  return (
    <div class="swb-account-pool" role="group" aria-label={names[engine] + ' 账号池'}>
      <div class="swb-account-line">
        <span class="swb-account-name">账号池</span>
        <span class="swb-card-sub">轮询按此顺序轮流分配新会话；权重随机按权重比例抽取，权重 0 不参与抽取；用量均衡优先分配近期用量最低的账号，读数缺失或过期时按轮询分配。停用、不可用或额度用尽冷却中的账号自动跳过。</span>
      </div>
      {!ready && <div class="swb-inline-note is-warn" role="status">
        {pool.length ? '账号池中没有可用账号，' : '账号池为空，'}使用账号池的模型暂时无法新建会话。
      </div>}
      {!!ready && !usable && !!models.length && <div class="swb-inline-note is-warn" role="status">
        账号池中的可用账号均因额度用尽处于冷却中{recovers !== null ? '，最早 ' + clockTime(recovers) + ' 恢复' : ''}，使用账号池的模型暂时无法新建会话。可稍后重试，或点「解除冷却」。
      </div>}
      {!!usable && drawing && !weighted && <div class="swb-inline-note is-warn" role="status">
        {weightedReady > 0
          ? '账号池中权重大于 0 的可用账号均因额度用尽处于冷却中'
            + (weightedRecovers !== null ? '，最早 ' + clockTime(weightedRecovers) + ' 恢复' : '')
            + '，使用权重随机的模型暂时无法新建会话。可稍后重试，或点「解除冷却」。'
          : '账号池中没有权重大于 0 的可用账号，使用权重随机的模型暂时无法新建会话。'}
      </div>}
      {!!members.length && <ol class="swb-account-pool-list">
        {members.map((m, index) => <li key={m.id} class={'swb-account-pool-item' + (m.usable ? '' : ' is-paused')}>
          <span class="swb-account-pool-index" aria-hidden="true">{index + 1}</span>
          <span class="swb-account-pool-name">{m.name}</span>
          {m.note && <span class="swb-badge is-warn">{m.note}</span>}
          <UsageTelemetry engine={engine} usage={m.usage} />
          {!!m.usage?.inflight && <span class="swb-account-usage" title="正在运行、启动或排队的会话">
            在途 {m.usage.inflight}
          </span>}
          {m.until !== null && <>
            <span class="swb-badge is-warn swb-account-cooldown"
              title={'额度用尽，' + clockTime(m.until) + ' 前账号池不再分配到此账号；已有会话不受影响'}>
              冷却至 {clockTime(m.until)}
            </span>
            <button type="button" class="btn btn-sm btn-ghost swb-account-cooldown-clear" disabled={busy}
              aria-label={'解除 ' + m.name + ' 的冷却'} title="立即恢复分配到此账号"
              onClick={() => { void apply(clearCooldownRequest(engine, m.id)); }}>解除冷却</button>
          </>}
          <WeightInput engine={engine} id={m.id} name={m.name} weight={m.weight} accounts={accounts} />
          <span class="swb-card-actions">
            <button type="button" class="btn btn-sm btn-ghost" disabled={busy || index === 0}
              aria-label={'上移 ' + m.name} title="提前轮到" onClick={() => move(index, -1)}>↑</button>
            <button type="button" class="btn btn-sm btn-ghost" disabled={busy || index === members.length - 1}
              aria-label={'下移 ' + m.name} title="推后轮到" onClick={() => move(index, 1)}>↓</button>
          </span>
        </li>)}
      </ol>}
      {!!models.length && <div class="swb-account-bindings">
        <span class="swb-card-sub">使用账号池的模型（清空账号池前请先取消）</span>
        {models.map(([model, policy]) => <button class="btn btn-sm" type="button" key={model} disabled={busy}
          title={'取消' + policyNames[policy] + '，' + model + ' 将使用系统默认账号'}
          aria-label={'取消 ' + model + ' 的' + policyNames[policy]}
          onClick={() => { void apply({ action: 'policy', engine, model, policy: '' }); }}>
          {model} · {policyNames[policy]} <span aria-hidden="true">×</span>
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
          {pooled ? ' · 账号池 ' + pooled + ' 个' : ''}
        </span>
        <div class="swb-card-actions">
          <button class="btn btn-sm" type="button" disabled={busy || !!editing} onClick={() => setEditing('add')}>
            ＋ 添加账号
          </button>
        </div>
      </header>
      {engine === 'agy' && <div class="swb-card-sub swb-agy-info">
        额外账号使用独立的 Windows 用户目录。常用工具沿用系统配置，依赖用户目录的其他工具可能需要另行设置。agy 更新后会自动验证独立凭据隔离能力。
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
          把多个账号加入账号池后，模型可选「轮询」（按顺序轮流使用池中的可用账号）、「权重随机」（按各账号的权重比例抽取）或「用量均衡」（优先使用近期用量最低的账号）。
          额度用尽的账号会冷却到额度恢复，期间账号池跳过它，已有会话不会改用其他账号。</p>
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
  const policy = fixed ? undefined : state?.policies[engine][model];
  const rotating = policy === 'round_robin';
  const drawing = policy === 'weighted_random';
  const balancing = policy === 'usage_balanced';
  const value = fixed || (rotating ? ROUND_ROBIN : drawing ? WEIGHTED_RANDOM : balancing ? USAGE_BALANCED : '');
  const rows = state?.accounts.filter(a => a.engine === engine && (a.status === 'ready' || a.id === value)) ?? [];
  const { ready, weightedReady, usable, weighted } = state ? poolCounts(state, engine)
    : { ready: 0, weightedReady: 0, usable: 0, weighted: 0 };
  const pooled = state?.pools[engine].length ?? 0;
  // A pool whose ready members all cool down can still be chosen: it serves again once one recovers.
  const label = (name: string, count: number, current: boolean) => count ? name + '（账号池 · ' + count + ' 可用）'
    : ready ? name + '（账号池冷却中）' : name + (current ? '（账号池无可用账号）' : '（先配置账号池）');
  return <label class="swb-account-field"><span>账号</span><select class="swb-account-select" aria-label={model + ' 的登录账号'} disabled={busy || !state}
    value={value} onChange={ev => {
      const choice = ev.currentTarget.value;
      ev.currentTarget.value = value;
      if (choice === 'manage') manage();
      else if (choice === ROUND_ROBIN) void apply({ engine, model, action: 'policy', policy: 'round_robin' });
      else if (choice === WEIGHTED_RANDOM) void apply({ engine, model, action: 'policy', policy: 'weighted_random' });
      else if (choice === USAGE_BALANCED) void apply({ engine, model, action: 'policy', policy: 'usage_balanced' });
      else void apply({ engine, model, action: 'bind', account: choice });
    }}>
    <option value="">{state ? '系统默认' : '读取账号…'}</option>
    {state && <option value={ROUND_ROBIN} disabled={!ready && !rotating}>
      {label('轮询', usable, rotating)}
    </option>}
    {state && <option value={WEIGHTED_RANDOM} disabled={!weightedReady && !drawing}>
      {weighted ? '权重随机（账号池 · ' + weighted + ' 可用）' : weightedReady ? '权重随机（账号池冷却中）'
        : pooled ? '权重随机（无可用正权重）' : '权重随机（先配置账号池）'}
    </option>}
    {state && <option value={USAGE_BALANCED} disabled={!ready && !balancing}>
      {label('用量均衡', usable, balancing)}
    </option>}
    {rows.map(row => <option key={row.id} value={row.id} disabled={row.status !== 'ready'}>
      {row.name}{row.status === 'ready' ? '' : '（不可用）'}
    </option>)}
    <option value="manage">管理账号…</option>
  </select></label>;
}
