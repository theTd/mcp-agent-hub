/**
 * Route policy card for the routing settings page.
 *
 * Three scopes share one preset collection: project directory bindings, parent-session bindings and
 * quota failover rules, plus the temporary global override and any failover the Hub has already
 * applied. Every add/delete is its own `policy` action against the collection version, deletions and
 * early restores need an in-place second click, and rejections stay in the panel as an error.
 */
import type { JSX } from 'preact';
import { useEffect, useMemo, useRef, useState } from 'preact/hooks';

import { Icon, errorText } from './SettingsWorkbench';
import './RoutePolicy.css';
import type { PresetAction, PresetState, RoutingPreset, RoutePolicyConfig as PolicyConfig } from './types';

export const ROUTE_POLICY_MIN_MINUTES = 1;
export const ROUTE_POLICY_MAX_MINUTES = 10080;
export const DEFAULT_FALLBACK_MINUTES = 15;

type PolicyAction = Extract<PresetAction, { op: 'policy' | 'temporary' | 'restore' }>;

export interface RoutePolicyProps {
  state: PresetState;
  submit: (action: PresetAction) => Promise<void>;
  disabled: boolean;
}

function hasOwn(record: object, key: string): boolean {
  return Object.prototype.hasOwnProperty.call(record, key);
}

function stringMap(value: unknown): Record<string, string> {
  const out: Record<string, string> = {};
  if (typeof value !== 'object' || value === null || Array.isArray(value)) return out;
  for (const [key, target] of Object.entries(value as Record<string, unknown>)) {
    if (key.trim() && typeof target === 'string' && target.trim()) out[key] = target;
  }
  return out;
}

function validMinutes(value: unknown, fallback: number): number {
  const number = Number(value);
  if (Number.isInteger(number) && number >= ROUTE_POLICY_MIN_MINUTES && number <= ROUTE_POLICY_MAX_MINUTES) {
    return number;
  }
  return fallback;
}

function normalizePolicy(raw: Partial<PolicyConfig> | null | undefined): PolicyConfig {
  return {
    projects: stringMap(raw?.projects),
    sessions: stringMap(raw?.sessions),
    fallbacks: stringMap(raw?.fallbacks),
    fallback_minutes: validMinutes(raw?.fallback_minutes, DEFAULT_FALLBACK_MINUTES),
  };
}

function parseMinutes(raw: string, label: string): { value: number | null; error: string | null } {
  const text = String(raw ?? '').trim();
  if (!/^\d+$/.test(text)) {
    return { value: null, error: `${label}请填写 ${ROUTE_POLICY_MIN_MINUTES}-${ROUTE_POLICY_MAX_MINUTES} 的整数分钟` };
  }
  const value = Number(text);
  if (value < ROUTE_POLICY_MIN_MINUTES || value > ROUTE_POLICY_MAX_MINUTES) {
    return { value: null, error: `${label}必须在 ${ROUTE_POLICY_MIN_MINUTES}-${ROUTE_POLICY_MAX_MINUTES} 分钟之间` };
  }
  return { value, error: null };
}

function isAbsoluteDirectory(path: string): boolean {
  return /^[A-Za-z]:[\\/]/.test(path) || path.startsWith('\\\\') || path.startsWith('/');
}

function pad2(value: number): string {
  return String(value).padStart(2, '0');
}

function formatUntil(untilUnixSec: number): string {
  if (!Number.isFinite(untilUnixSec) || untilUnixSec <= 0) return '—';
  const date = new Date(untilUnixSec * 1000);
  if (Number.isNaN(date.getTime())) return '—';
  return `${date.getFullYear()}-${pad2(date.getMonth() + 1)}-${pad2(date.getDate())} ${pad2(date.getHours())}:${pad2(date.getMinutes())}`;
}

function remainingText(untilUnixSec: number, nowUnixSec: number): string {
  const diff = untilUnixSec - nowUnixSec;
  if (!Number.isFinite(diff) || diff <= 0) return '已到期';
  const minutes = Math.ceil(diff / 60);
  if (minutes < 60) return `剩余 ${minutes} 分钟`;
  const hours = Math.floor(minutes / 60);
  const restMinutes = minutes % 60;
  if (hours < 24) return restMinutes ? `剩余 ${hours} 小时 ${restMinutes} 分` : `剩余 ${hours} 小时`;
  const days = Math.floor(hours / 24);
  const restHours = hours % 24;
  return restHours ? `剩余 ${days} 天 ${restHours} 小时` : `剩余 ${days} 天`;
}

function presetName(items: readonly RoutingPreset[], id: string): string {
  if (!id) return '未设置';
  const item = items.find((entry) => entry.id === id);
  return item ? (item.name || item.id) : `${id}（未知预设）`;
}

function pickPreset(items: readonly RoutingPreset[], preferred: string, exclude = ''): string {
  if (preferred && preferred !== exclude && items.some((item) => item.id === preferred)) return preferred;
  return items.find((item) => item.id !== exclude)?.id ?? '';
}

interface FailoverEntry {
  source: string;
  id: string;
  until: number;
}

export function RoutePolicy({ state, submit, disabled }: RoutePolicyProps): JSX.Element {
  const view = state;
  const items = useMemo(() => (Array.isArray(view.items) ? view.items : []), [view.items]);
  const version = typeof view.version === 'number' ? view.version : 0;
  const policy = normalizePolicy(view.policy);
  const savedMinutes = policy.fallback_minutes;

  const temporary = useMemo(() => {
    const raw = view.temporary;
    if (!raw || typeof raw !== 'object') return null;
    if (typeof raw.id !== 'string' || typeof raw.until !== 'number' || !Number.isFinite(raw.until)) return null;
    return { id: raw.id, until: raw.until };
  }, [view.temporary]);

  const failovers = useMemo<FailoverEntry[]>(() => {
    const raw = view.failovers;
    if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return [];
    const entries: FailoverEntry[] = [];
    for (const [source, entry] of Object.entries(raw)) {
      if (!entry || typeof entry !== 'object') continue;
      if (typeof entry.id !== 'string' || typeof entry.until !== 'number' || !Number.isFinite(entry.until)) continue;
      entries.push({ source, id: entry.id, until: entry.until });
    }
    return entries.sort((a, b) => a.source.localeCompare(b.source));
  }, [view.failovers]);

  const projectEntries = useMemo(
    () => Object.entries(policy.projects).sort(([a], [b]) => a.localeCompare(b)),
    [policy.projects],
  );
  const sessionEntries = useMemo(
    () => Object.entries(policy.sessions).sort(([a], [b]) => a.localeCompare(b)),
    [policy.sessions],
  );
  const fallbackEntries = useMemo(
    () => Object.entries(policy.fallbacks).sort(([a], [b]) => a.localeCompare(b)),
    [policy.fallbacks],
  );

  const [expanded, setExpanded] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [pending, setPending] = useState<string | null>(null);
  const pendingRef = useRef(false);
  const [armed, setArmed] = useState<string | null>(null);
  const armedRef = useRef<string | null>(null);
  const armTimer = useRef<number | undefined>(undefined);

  const activePreset = items.find((item) => item.id === view.active)?.id ?? items[0]?.id ?? '';
  const [tempPreset, setTempPreset] = useState(() => (
    temporary && items.some((item) => item.id === temporary.id) ? temporary.id : activePreset
  ));
  const [tempMinutes, setTempMinutes] = useState('30');
  const [projectDir, setProjectDir] = useState('');
  const [projectTarget, setProjectTarget] = useState(activePreset);
  const [sessionId, setSessionId] = useState('');
  const [sessionTarget, setSessionTarget] = useState(activePreset);
  const [fallbackSource, setFallbackSource] = useState(() => items[0]?.id ?? '');
  const [fallbackTarget, setFallbackTarget] = useState(() => pickPreset(items, '', items[0]?.id ?? ''));
  const [minutesText, setMinutesText] = useState(() => String(savedMinutes));
  const minutesDirtyRef = useRef(false);

  useEffect(() => {
    if (!minutesDirtyRef.current) setMinutesText(String(savedMinutes));
  }, [savedMinutes]);

  useEffect(() => {
    armTimer.current = undefined;
    return () => {
      clearTimeout(armTimer.current);
    };
  }, []);

  // A new collection version means another writer got through; drop any half-armed confirmation.
  useEffect(() => {
    armedRef.current = null;
    setArmed(null);
  }, [version]);

  const locked = disabled || pending !== null;
  const tempPresetValue = pickPreset(items, tempPreset);
  const projectTargetValue = pickPreset(items, projectTarget);
  const sessionTargetValue = pickPreset(items, sessionTarget);
  const fallbackSourceValue = pickPreset(items, fallbackSource);
  const fallbackTargetValue = pickPreset(items, fallbackTarget, fallbackSourceValue);

  const nowSec = Math.floor(Date.now() / 1000);
  const activeFailoverCount = failovers.filter((entry) => entry.until > nowSec).length;
  const activeTemp = temporary && temporary.until > nowSec;

  const run = async (key: string, action: PolicyAction): Promise<boolean> => {
    if (disabled || pendingRef.current) return false;
    pendingRef.current = true;
    setPending(key);
    setError(null);
    try {
      await submit(action);
      return true;
    } catch (failure) {
      setError(errorText(failure));
      return false;
    } finally {
      pendingRef.current = false;
      setPending(null);
    }
  };

  const submitPolicy = (next: PolicyConfig, key: string): Promise<boolean> => (
    run(key, { op: 'policy', version, policy: next })
  );

  const armOrConfirm = (key: string): boolean => {
    if (armedRef.current === key) {
      armedRef.current = null;
      setArmed(null);
      clearTimeout(armTimer.current);
      armTimer.current = undefined;
      return true;
    }
    armedRef.current = key;
    setArmed(key);
    clearTimeout(armTimer.current);
    armTimer.current = setTimeout(() => {
      armedRef.current = null;
      setArmed(null);
      armTimer.current = undefined;
    }, 4000) as unknown as number;
    return false;
  };

  const disarm = (key: string): void => {
    if (armedRef.current !== key) return;
    armedRef.current = null;
    setArmed(null);
    clearTimeout(armTimer.current);
    armTimer.current = undefined;
  };

  const applyTemporary = async (): Promise<void> => {
    if (!tempPresetValue) {
      setError('请先选择目标预设');
      return;
    }
    const parsed = parseMinutes(tempMinutes, '临时覆盖时长');
    if (parsed.error) {
      setError(parsed.error);
      return;
    }
    await run('temporary-set', { op: 'temporary', version, id: tempPresetValue, minutes: parsed.value ?? 0 });
  };

  const restoreTemporary = async (): Promise<void> => {
    if (!armOrConfirm('temporary')) return;
    await run('temporary-restore', { op: 'temporary', version, id: '', minutes: 0 });
  };

  const restoreFailover = async (source: string): Promise<void> => {
    const key = `failover:${source}`;
    if (!armOrConfirm(key)) return;
    await run(`failover-restore:${source}`, { op: 'restore', version, id: source });
  };

  const addFallback = async (): Promise<void> => {
    if (!fallbackSourceValue) {
      setError('请先选择来源预设');
      return;
    }
    if (!fallbackTargetValue) {
      setError('请先选择回退目标预设');
      return;
    }
    if (fallbackSourceValue === fallbackTargetValue) {
      setError('回退目标不能与来源预设相同');
      return;
    }
    if (hasOwn(policy.fallbacks, fallbackSourceValue)) {
      setError('该预设已有回退规则，请先删除原规则');
      return;
    }
    await submitPolicy({
      ...policy,
      fallbacks: { ...policy.fallbacks, [fallbackSourceValue]: fallbackTargetValue },
    }, 'fallback-add');
  };

  const deleteFallback = async (source: string): Promise<void> => {
    const key = `fallback:${source}`;
    if (!armOrConfirm(key)) return;
    const { [source]: _removed, ...rest } = policy.fallbacks;
    await submitPolicy({ ...policy, fallbacks: rest }, `fallback-del:${source}`);
  };

  const saveFallbackMinutes = async (): Promise<void> => {
    const parsed = parseMinutes(minutesText, '回退时长');
    if (parsed.error) {
      setError(parsed.error);
      return;
    }
    const value = parsed.value ?? savedMinutes;
    if (value === savedMinutes) {
      minutesDirtyRef.current = false;
      setMinutesText(String(savedMinutes));
      setError(null);
      return;
    }
    const ok = await submitPolicy({ ...policy, fallback_minutes: value }, 'fallback-minutes');
    if (ok) minutesDirtyRef.current = false;
  };

  const addProject = async (): Promise<void> => {
    const dir = projectDir.trim();
    if (!dir) {
      setError('请填写目录路径');
      return;
    }
    if (!isAbsoluteDirectory(dir)) {
      setError('目录必须是绝对路径，请包含盘符或根目录');
      return;
    }
    if (hasOwn(policy.projects, dir)) {
      setError('该目录已有绑定，请先删除原绑定');
      return;
    }
    if (!projectTargetValue) {
      setError('请先选择目标预设');
      return;
    }
    const ok = await submitPolicy({
      ...policy,
      projects: { ...policy.projects, [dir]: projectTargetValue },
    }, 'project-add');
    if (ok) setProjectDir('');
  };

  const deleteProject = async (dir: string): Promise<void> => {
    const key = `project:${dir}`;
    if (!armOrConfirm(key)) return;
    const { [dir]: _removed, ...rest } = policy.projects;
    await submitPolicy({ ...policy, projects: rest }, `project-del:${dir}`);
  };

  const addSession = async (): Promise<void> => {
    const id = sessionId.trim();
    if (!id) {
      setError('请填写父 Hub 会话 ID');
      return;
    }
    if (/\s/.test(id)) {
      setError('会话 ID 不能包含空白字符');
      return;
    }
    if (hasOwn(policy.sessions, id)) {
      setError('该会话已有绑定，请先删除原绑定');
      return;
    }
    if (!sessionTargetValue) {
      setError('请先选择目标预设');
      return;
    }
    const ok = await submitPolicy({
      ...policy,
      sessions: { ...policy.sessions, [id]: sessionTargetValue },
    }, 'session-add');
    if (ok) setSessionId('');
  };

  const deleteSession = async (id: string): Promise<void> => {
    const key = `session:${id}`;
    if (!armOrConfirm(key)) return;
    const { [id]: _removed, ...rest } = policy.sessions;
    await submitPolicy({ ...policy, sessions: rest }, `session-del:${id}`);
  };

  const summaryParts: string[] = [];
  if (activeTemp) summaryParts.push(`临时覆盖：${presetName(items, temporary.id)}`);
  if (projectEntries.length) summaryParts.push(`目录 ${projectEntries.length}`);
  if (sessionEntries.length) summaryParts.push(`会话 ${sessionEntries.length}`);
  if (activeFailoverCount) summaryParts.push(`自动回退 ${activeFailoverCount}`);
  const summary = summaryParts.length ? summaryParts.join(' · ') : '未配置';

  const presetOptions = items.length
    ? items.map((item) => <option key={item.id} value={item.id}>{item.name || item.id}</option>)
    : [<option key="__none" value="">暂无预设</option>];

  return (
    <section class="swb-card route-policy" aria-label="路由作用域与限额回退">
      <button
        type="button"
        class="route-policy-toggle"
        data-action="toggle-policy"
        aria-expanded={expanded ? 'true' : 'false'}
        aria-controls="route-policy-body"
        onClick={() => setExpanded((value) => !value)}
      >
        <Icon name={expanded ? 'chevron-down' : 'chevron-right'} />
        <span class="route-policy-title">路由作用域与限额回退</span>
        <span class="route-policy-summary">{summary}</span>
      </button>

      {expanded && (
        <div class="route-policy-body" id="route-policy-body">
          {error && (
            <div class="swb-inline-note is-danger route-policy-error" role="alert">
              <Icon name="alert" />
              <span>{error}</span>
            </div>
          )}

          <p class="route-policy-priority">
            优先级：父会话绑定 &gt; 最长目录匹配 &gt; 临时全局覆盖 &gt; 当前生效预设。
            会话与目录同时命中时会话优先；目录按绝对路径前缀匹配，越长越优先。
            临时覆盖只替换全局预设，不会盖过目录或会话绑定。
          </p>

          {/* ------------------------------------------------------------ temporary */}
          <div class="route-policy-section" data-section="temporary">
            <div class="route-policy-section-head">
              <h4 class="route-policy-section-title">临时全局覆盖</h4>
              <span class="swb-meta">时长 {ROUTE_POLICY_MIN_MINUTES}-{ROUTE_POLICY_MAX_MINUTES} 分钟，到期自动恢复</span>
            </div>
            {temporary && (
              <div
                class="route-policy-active"
                data-kind="temporary"
                data-state={activeTemp ? 'active' : 'expired'}
              >
                <span class="route-policy-main">
                  当前临时覆盖：<strong>{presetName(items, temporary.id)}</strong>
                </span>
                <span class="route-policy-expiry swb-meta">
                  到期 {formatUntil(temporary.until)} · {remainingText(temporary.until, nowSec)}
                </span>
                <button
                  type="button"
                  class={armed === 'temporary' ? 'btn btn-sm btn-danger' : 'btn btn-sm btn-danger-text'}
                  data-action="restore-temporary"
                  disabled={locked}
                  onClick={() => { void restoreTemporary(); }}
                  onBlur={() => disarm('temporary')}
                >
                  {armed === 'temporary'
                    ? (activeTemp ? '确认提前恢复?' : '确认清除?')
                    : (activeTemp ? '提前恢复' : '清除覆盖')}
                </button>
              </div>
            )}
            <form
              class="route-policy-form"
              noValidate
              onSubmit={(event) => {
                event.preventDefault();
                void applyTemporary();
              }}
            >
              <label class="route-policy-field">
                <span>覆盖目标</span>
                <select
                  data-action="temp-preset"
                  value={tempPresetValue}
                  disabled={locked || !items.length}
                  onChange={(event) => setTempPreset((event.currentTarget as HTMLSelectElement).value)}
                >
                  {presetOptions}
                </select>
              </label>
              <label class="route-policy-field is-narrow">
                <span>时长（分钟）</span>
                <input
                  type="number"
                  min={ROUTE_POLICY_MIN_MINUTES}
                  max={ROUTE_POLICY_MAX_MINUTES}
                  step="1"
                  data-action="temp-minutes"
                  value={tempMinutes}
                  disabled={locked}
                  onInput={(event) => setTempMinutes((event.currentTarget as HTMLInputElement).value)}
                />
              </label>
              <button
                type="submit"
                class="btn btn-sm btn-primary"
                data-action="apply-temporary"
                disabled={locked || !items.length}
              >
                设为临时覆盖
              </button>
            </form>
          </div>

          {/* ------------------------------------------------------------- failover */}
          <div class="route-policy-section" data-section="failover">
            <div class="route-policy-section-head">
              <h4 class="route-policy-section-title">限额自动回退</h4>
              <span class="swb-meta">仅 quota 时触发</span>
            </div>
            <p class="route-policy-note">
              仅当原生效预设因 quota（额度）耗尽失败时，自动切到回退预设，固定时长到期自动恢复，不重发原请求。
            </p>

            {failovers.length > 0 && (
              <div class="route-policy-list" data-list="failovers">
                {failovers.map((entry) => {
                  const active = entry.until > nowSec;
                  const key = `failover:${entry.source}`;
                  const isArmed = armed === key;
                  return (
                    <div
                      class="route-policy-row"
                      data-kind="failover"
                      data-source={entry.source}
                      key={entry.source}
                    >
                      <span class="route-policy-main">
                        {presetName(items, entry.source)}
                        <span class="route-policy-arrow" aria-hidden="true"> → </span>
                        {presetName(items, entry.id)}
                      </span>
                      <span class="route-policy-expiry swb-meta">
                        到期 {formatUntil(entry.until)} · {remainingText(entry.until, nowSec)}
                      </span>
                      <button
                        type="button"
                        class={isArmed ? 'btn btn-sm btn-danger' : 'btn btn-sm btn-danger-text'}
                        data-action="restore-failover"
                        disabled={locked}
                        onClick={() => { void restoreFailover(entry.source); }}
                        onBlur={() => disarm(key)}
                      >
                        {isArmed
                          ? (active ? '确认提前恢复?' : '确认清除?')
                          : (active ? '提前恢复' : '清除记录')}
                      </button>
                    </div>
                  );
                })}
              </div>
            )}

            <form
              class="route-policy-form"
              noValidate
              onSubmit={(event) => {
                event.preventDefault();
                void addFallback();
              }}
            >
              <label class="route-policy-field">
                <span>来源预设</span>
                <select
                  data-action="fallback-source"
                  value={fallbackSourceValue}
                  disabled={locked || !items.length}
                  onChange={(event) => setFallbackSource((event.currentTarget as HTMLSelectElement).value)}
                >
                  {presetOptions}
                </select>
              </label>
              <label class="route-policy-field">
                <span>回退目标</span>
                <select
                  data-action="fallback-target"
                  value={fallbackTargetValue}
                  disabled={locked || !items.length}
                  onChange={(event) => setFallbackTarget((event.currentTarget as HTMLSelectElement).value)}
                >
                  {items.filter((item) => item.id !== fallbackSourceValue).map((item) => (
                    <option key={item.id} value={item.id}>{item.name || item.id}</option>
                  ))}
                  {items.length <= 1 && <option value="">没有其他预设</option>}
                </select>
              </label>
              <button
                type="submit"
                class="btn btn-sm"
                data-action="add-fallback"
                disabled={locked || !items.length}
              >
                添加回退规则
              </button>
            </form>

            {fallbackEntries.length > 0 ? (
              <div class="route-policy-list" data-list="fallbacks">
                {fallbackEntries.map(([source, target]) => {
                  const key = `fallback:${source}`;
                  const isArmed = armed === key;
                  return (
                    <div class="route-policy-row" data-kind="fallback" data-key={source} key={source}>
                      <span class="route-policy-main">
                        {presetName(items, source)}
                        <span class="route-policy-arrow" aria-hidden="true"> → </span>
                        {presetName(items, target)}
                      </span>
                      <button
                        type="button"
                        class={isArmed ? 'btn btn-sm btn-danger' : 'btn btn-sm btn-danger-text'}
                        data-action="delete-fallback"
                        disabled={locked}
                        onClick={() => { void deleteFallback(source); }}
                        onBlur={() => disarm(key)}
                      >
                        {isArmed ? '确认删除?' : '删除'}
                      </button>
                    </div>
                  );
                })}
              </div>
            ) : (
              <div class="route-policy-empty">还没有自动回退规则。</div>
            )}

            <form
              class="route-policy-form"
              noValidate
              onSubmit={(event) => {
                event.preventDefault();
                void saveFallbackMinutes();
              }}
            >
              <label class="route-policy-field is-narrow">
                <span>回退时长（分钟）</span>
                <input
                  type="number"
                  min={ROUTE_POLICY_MIN_MINUTES}
                  max={ROUTE_POLICY_MAX_MINUTES}
                  step="1"
                  data-action="fallback-minutes"
                  value={minutesText}
                  disabled={locked}
                  onInput={(event) => {
                    minutesDirtyRef.current = true;
                    setMinutesText((event.currentTarget as HTMLInputElement).value);
                  }}
                />
              </label>
              <button
                type="submit"
                class="btn btn-sm"
                data-action="save-fallback-minutes"
                disabled={locked}
              >
                保存回退时长
              </button>
              <span class="swb-meta">当前保存值：{savedMinutes} 分钟</span>
            </form>
          </div>

          {/* -------------------------------------------------------- project scope */}
          <div class="route-policy-section" data-section="projects">
            <div class="route-policy-section-head">
              <h4 class="route-policy-section-title">目录绑定</h4>
              <span class="swb-meta">绝对目录 → 目标预设 · 最长匹配</span>
            </div>
            <p class="route-policy-note">
              按派发工作目录匹配。读取路由指南时也请传入相同的 cwd；多个目录命中时取最长路径。
            </p>
            <form
              class="route-policy-form"
              noValidate
              onSubmit={(event) => {
                event.preventDefault();
                void addProject();
              }}
            >
              <label class="route-policy-field">
                <span>绝对目录</span>
                <input
                  type="text"
                  data-action="project-dir"
                  placeholder="输入项目根目录的完整路径"
                  value={projectDir}
                  disabled={locked}
                  onInput={(event) => setProjectDir((event.currentTarget as HTMLInputElement).value)}
                />
              </label>
              <label class="route-policy-field is-narrow">
                <span>目标预设</span>
                <select
                  data-action="project-preset"
                  value={projectTargetValue}
                  disabled={locked || !items.length}
                  onChange={(event) => setProjectTarget((event.currentTarget as HTMLSelectElement).value)}
                >
                  {presetOptions}
                </select>
              </label>
              <button
                type="submit"
                class="btn btn-sm"
                data-action="add-project"
                disabled={locked || !items.length}
              >
                添加目录绑定
              </button>
            </form>
            {projectEntries.length > 0 ? (
              <div class="route-policy-list" data-list="projects">
                {projectEntries.map(([dir, target]) => {
                  const key = `project:${dir}`;
                  const isArmed = armed === key;
                  return (
                    <div class="route-policy-row" data-kind="project" data-key={dir} key={dir}>
                      <span class="route-policy-main swb-mono">{dir}</span>
                      <span class="route-policy-target">
                        <span class="route-policy-arrow" aria-hidden="true">→ </span>
                        {presetName(items, target)}
                      </span>
                      <button
                        type="button"
                        class={isArmed ? 'btn btn-sm btn-danger' : 'btn btn-sm btn-danger-text'}
                        data-action="delete-project"
                        disabled={locked}
                        onClick={() => { void deleteProject(dir); }}
                        onBlur={() => disarm(key)}
                      >
                        {isArmed ? '确认删除?' : '删除'}
                      </button>
                    </div>
                  );
                })}
              </div>
            ) : (
              <div class="route-policy-empty">还没有目录绑定。</div>
            )}
          </div>

          {/* -------------------------------------------------------- session scope */}
          <div class="route-policy-section" data-section="sessions">
            <div class="route-policy-section-head">
              <h4 class="route-policy-section-title">会话绑定</h4>
              <span class="swb-meta">父 Hub 会话 → 目标预设 · 优先于目录</span>
            </div>
            <p class="route-policy-note">
              按父 Hub 会话 ID 绑定；同时命中目录绑定时，会话绑定优先。
            </p>
            <form
              class="route-policy-form"
              noValidate
              onSubmit={(event) => {
                event.preventDefault();
                void addSession();
              }}
            >
              <label class="route-policy-field">
                <span>父 Hub 会话 ID</span>
                <input
                  type="text"
                  data-action="session-id"
                  placeholder="例如 sess-1234"
                  value={sessionId}
                  disabled={locked}
                  onInput={(event) => setSessionId((event.currentTarget as HTMLInputElement).value)}
                />
              </label>
              <label class="route-policy-field is-narrow">
                <span>目标预设</span>
                <select
                  data-action="session-preset"
                  value={sessionTargetValue}
                  disabled={locked || !items.length}
                  onChange={(event) => setSessionTarget((event.currentTarget as HTMLSelectElement).value)}
                >
                  {presetOptions}
                </select>
              </label>
              <button
                type="submit"
                class="btn btn-sm"
                data-action="add-session"
                disabled={locked || !items.length}
              >
                添加会话绑定
              </button>
            </form>
            {sessionEntries.length > 0 ? (
              <div class="route-policy-list" data-list="sessions">
                {sessionEntries.map(([id, target]) => {
                  const key = `session:${id}`;
                  const isArmed = armed === key;
                  return (
                    <div class="route-policy-row" data-kind="session" data-key={id} key={id}>
                      <span class="route-policy-main swb-mono">{id}</span>
                      <span class="route-policy-target">
                        <span class="route-policy-arrow" aria-hidden="true">→ </span>
                        {presetName(items, target)}
                      </span>
                      <button
                        type="button"
                        class={isArmed ? 'btn btn-sm btn-danger' : 'btn btn-sm btn-danger-text'}
                        data-action="delete-session"
                        disabled={locked}
                        onClick={() => { void deleteSession(id); }}
                        onBlur={() => disarm(key)}
                      >
                        {isArmed ? '确认删除?' : '删除'}
                      </button>
                    </div>
                  );
                })}
              </div>
            ) : (
              <div class="route-policy-empty">还没有会话绑定。</div>
            )}
          </div>
        </div>
      )}
    </section>
  );
}
