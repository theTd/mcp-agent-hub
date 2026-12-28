/**
 * Page 3 — `concurrency`.
 *
 * Two scopes of the same policy: a global ceiling (one number, plus the queue depth) and a per-engine
 * ceiling with per-model-group overrides. Usage is read-only telemetry next to the editable limits so
 * a person can see "12 / 16" while deciding whether 16 is still right.
 *
 * The page edits a draft; nothing is applied until 保存. While a draft is dirty the 5 s usage refresh
 * pauses, because refreshing would otherwise reset the numbers under the person's hands.
 */
import type { JSX } from 'preact';
import { useEffect, useMemo, useRef, useState } from 'preact/hooks';

import { DispatchPauses } from './DispatchPauses';
import { Card, Field, Foot, FormError, Icon, errorText, useFlash } from './SettingsWorkbench';
import {
  CONCURRENCY_MAX,
  DEFAULT_MAX_QUEUE,
  capGroups,
  collectModelGroups,
  engineName,
  formatLimit,
  formatWaitAge,
  parseLimitInput,
  parseQueueInput,
  usagePercent,
  usageTone,
  type ConcurrencyConfig,
  type ConcurrencyDocument,
  type EngineInfo,
  type EngineConcurrencyUpdate,
  type SettingsPageProps,
} from './types';

export interface ConcurrencyPageData {
  concurrency: ConcurrencyDocument;
  engines: Record<string, EngineInfo>;
  engineIds: string[];
}

export interface ConcurrencyPageProps extends SettingsPageProps<ConcurrencyPageData> {
  errorMessage: string | null;
}

interface EngineDraft {
  limitText: string;
  groups: Record<string, string>;
}

interface Draft {
  defaultText: string;
  maxQueueText: string;
  engines: Record<string, EngineDraft>;
}

interface DraftErrors {
  default?: string;
  maxQueue?: string;
  engines: Record<string, string>;
  groups: Record<string, string>;
}

function emptyErrors(): DraftErrors {
  return { engines: {}, groups: {} };
}

function buildDraft(config: ConcurrencyConfig | null | undefined, engineIds: readonly string[]): Draft {
  const engines: Record<string, EngineDraft> = {};
  for (const engine of engineIds) {
    const limit = config?.engines?.[engine];
    const groups: Record<string, string> = {};
    for (const [group, value] of Object.entries(config?.model_groups?.[engine] ?? {})) {
      groups[group] = formatLimit(value);
    }
    engines[engine] = { limitText: formatLimit(limit), groups };
  }
  return {
    defaultText: formatLimit(config?.default),
    maxQueueText: String(config?.max_queue ?? DEFAULT_MAX_QUEUE),
    engines,
  };
}

function canonical(draft: Draft): string {
  const engines: Record<string, unknown> = {};
  for (const [engine, value] of Object.entries(draft.engines)) {
    engines[engine] = engineCanonical(value);
  }
  return JSON.stringify({ default: draft.defaultText.trim(), queue: draft.maxQueueText.trim(), engines });
}

function engineCanonical(value: EngineDraft | undefined): string {
  if (!value) return JSON.stringify({ limit: '', groups: {} });
  return JSON.stringify({
    limit: value.limitText.trim(),
    groups: Object.fromEntries(
      Object.entries(value.groups).map(([group, text]) => [group, text.trim()]).filter(([, text]) => text !== ''),
    ),
  });
}

function limitOr(text: string, unset: string): string {
  return text.trim() ? text.trim() : unset;
}

export function ConcurrencyPage({
  data, loading, error, onRetry, active, ports, bridge, errorMessage,
}: ConcurrencyPageProps): JSX.Element {
  const limitNote = ports.limits?.concurrency?.note;
  const unset = limitNote ? '配置文件的值' : '不限';
  const dataRef = useRef(data);
  dataRef.current = data;

  const engineIds = useMemo(() => {
    const known = new Set<string>([...data.engineIds, ...Object.keys(data.concurrency.config?.engines ?? {})]);
    return [...known];
  }, [data.engineIds, data.concurrency.config]);

  const seed = useMemo(() => buildDraft(data.concurrency.config, engineIds), [data.concurrency.config, engineIds]);

  const [draft, setDraft] = useState<Draft>(seed);
  const draftRef = useRef(draft);
  draftRef.current = draft;

  /**
   * The last committed view of each section. A write commits *only its own* section here, so a later
   * engine failing cannot un-commit an earlier one and 还原 never rolls back work already saved.
   */
  const [confirmed, setConfirmed] = useState<Draft>(seed);
  const confirmedRef = useRef(confirmed);
  confirmedRef.current = confirmed;
  const baseline = useMemo(() => canonical(confirmed), [confirmed]);

  const [errors, setErrors] = useState<DraftErrors>(emptyErrors);
  const [formError, setFormError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [saved, flashSaved] = useFlash();
  const [unsavedCount, setUnsavedCount] = useState<number | null>(null);
  const [rowSaved, setRowSaved] = useState<Record<string, boolean>>({});
  const rowTimers = useRef<Record<string, number>>({});
  const dirtyRef = useRef(false);

  const saveRef = useRef<() => Promise<boolean>>(() => Promise.resolve(false));
  const revertRef = useRef<() => void>(() => undefined);
  const refreshing = useRef(false);
  const seededData = useRef(data);
  const seededDiscard = useRef(bridge.discardSignal);
  const seedForced = useRef(false);

  useEffect(() => {
    const discarded = bridge.discardSignal !== seededDiscard.current;
    if (seededData.current === data && !discarded) return;
    seededData.current = data;
    seededDiscard.current = bridge.discardSignal;
    const forced = seedForced.current;
    seedForced.current = false;
    // `usage` and `queued` come straight from `data` and always re-render; only the *inputs* are
    // held back while dirty, so a poll can never overwrite a cap that is halfway typed.
    if (!discarded && !forced && dirtyRef.current) return;
    const next = buildDraft(dataRef.current.concurrency.config, engineIds);
    setDraft(next);
    setConfirmed(next);
    setErrors(emptyErrors());
    setFormError(null);
    setUnsavedCount(null);
    bridge.clearError();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [data, bridge.discardSignal]);

  const dirty = canonical(draft) !== baseline;
  dirtyRef.current = dirty;

  useEffect(() => {
    bridge.setDirty(dirty);
  }, [bridge, dirty]);

  useEffect(() => {
    bridge.registerSave(() => saveRef.current());
    bridge.registerRevert(() => revertRef.current());
    return () => {
      bridge.registerSave(null);
      bridge.registerRevert(null);
    };
  }, [bridge]);

  useEffect(() => () => {
    for (const timer of Object.values(rowTimers.current)) clearTimeout(timer);
    rowTimers.current = {};
  }, []);

  // Usage refresh: only while this page is visible and the draft is untouched.
  useEffect(() => {
    if (!active) return undefined;
    const timer = setInterval(() => {
      if (dirtyRef.current || refreshing.current) return;
      refreshing.current = true;
      void bridge.refresh().finally(() => { refreshing.current = false; });
    }, 5000);
    return () => clearInterval(timer);
  }, [active, bridge]);

  const flashRow = (engine: string): void => {
    setRowSaved((prev) => ({ ...prev, [engine]: true }));
    clearTimeout(rowTimers.current[engine]);
    rowTimers.current[engine] = setTimeout(() => {
      delete rowTimers.current[engine];
      setRowSaved((prev) => {
        const next = { ...prev };
        delete next[engine];
        return next;
      });
    }, 1500) as unknown as number;
  };

  const patch = (mutate: (current: Draft) => Draft): void => {
    setDraft((current) => mutate(current));
    setFormError(null);
    setUnsavedCount(null);
    // A keystroke after a save outranks the refresh that save asked for.
    seedForced.current = false;
    bridge.clearError();
  };

  const setEngineLimit = (engine: string, text: string): void => {
    patch((current) => ({
      ...current,
      engines: { ...current.engines, [engine]: { ...current.engines[engine], limitText: text } },
    }));
  };

  const setGroupLimit = (engine: string, group: string, text: string): void => {
    patch((current) => ({
      ...current,
      engines: {
        ...current.engines,
        [engine]: {
          ...current.engines[engine],
          groups: { ...current.engines[engine]?.groups, [group]: text },
        },
      },
    }));
  };

  const save = async (): Promise<boolean> => {
    if (saving) return false;
    const current = draftRef.current;
    const known = confirmedRef.current;
    const nextErrors = emptyErrors();
    const defaultParse = parseLimitInput(current.defaultText);
    if (defaultParse.error) nextErrors.default = defaultParse.error;
    const queueParse = parseQueueInput(current.maxQueueText);
    if (queueParse.error) nextErrors.maxQueue = queueParse.error;

    const enginePayloads = new Map<string, EngineConcurrencyUpdate>();
    for (const [engine, value] of Object.entries(current.engines)) {
      const limit = parseLimitInput(value.limitText);
      if (limit.error) nextErrors.engines[engine] = limit.error;
      const groups: Record<string, number> = {};
      for (const [group, text] of Object.entries(value.groups)) {
        // The switchless "其他模型" bucket has no group name: it can neither render nor be submitted.
        if (!group.trim()) continue;
        const parsed = parseLimitInput(text);
        if (parsed.error) nextErrors.groups[`${engine}/${group}`] = parsed.error;
        else if (parsed.value !== null) groups[group] = parsed.value;
      }
      enginePayloads.set(engine, { max_concurrency: limit.value, model_group_limits: groups });
    }

    setErrors(nextErrors);
    const invalid = nextErrors.default || nextErrors.maxQueue
      || Object.keys(nextErrors.engines).length || Object.keys(nextErrors.groups).length;
    if (invalid || queueParse.value === null) {
      setFormError('请先修正标红的上限');
      bridge.fail('请先修正标红的上限');
      return false;
    }

    // Only the sections that actually moved are written: an engine-only edit never re-sends the
    // global ceiling, and a clean engine is never touched.
    const globalChanged = current.defaultText.trim() !== known.defaultText.trim()
      || current.maxQueueText.trim() !== known.maxQueueText.trim();
    const changed = [...enginePayloads.keys()].filter((engine) => (
      engineCanonical(known.engines[engine]) !== engineCanonical(current.engines[engine])
    ));
    const total = changed.length + (globalChanged ? 1 : 0);

    setSaving(true);
    setUnsavedCount(null);
    bridge.clearError();

    let done = 0;
    let failure: unknown = null;
    const commitGlobal = (): void => {
      const next: Draft = {
        ...confirmedRef.current,
        defaultText: current.defaultText,
        maxQueueText: current.maxQueueText,
      };
      confirmedRef.current = next;
      setConfirmed(next);
    };
    const commitEngine = (engine: string): void => {
      const next: Draft = {
        ...confirmedRef.current,
        engines: {
          ...confirmedRef.current.engines,
          [engine]: { limitText: current.engines[engine].limitText, groups: { ...current.engines[engine].groups } },
        },
      };
      confirmedRef.current = next;
      setConfirmed(next);
      flashRow(engine);
    };

    try {
      if (globalChanged) {
        try {
          await ports.saveGlobalConcurrency({ default: defaultParse.value, max_queue: queueParse.value });
          done += 1;
          commitGlobal();
          flashRow('global');
        } catch (error) {
          failure = error;
        }
      }
      if (!failure) {
        for (const engine of changed) {
          const payload = enginePayloads.get(engine);
          if (!payload) continue;
          try {
            await ports.saveEngineConcurrency(engine, payload);
            done += 1;
            commitEngine(engine);
          } catch (error) {
            failure = error;
            break;
          }
        }
      }
    } finally {
      setSaving(false);
    }

    if (failure) {
      const message = errorText(failure);
      setFormError(message);
      // The committed sections already advanced the baseline; what is left stays dirty and the Save
      // button says so instead of looking clean.
      setUnsavedCount(Math.max(1, total - done));
      bridge.fail(message);
      return false;
    }

    setErrors(emptyErrors());
    setFormError(null);
    setUnsavedCount(null);
    flashSaved();
    bridge.announce(`并发设置已保存：全局 ${limitOr(current.defaultText, unset)}，排队上限 ${queueParse.value}`);
    seedForced.current = true;
    await bridge.refresh();
    return true;
  };
  saveRef.current = save;

  const revert = (): void => {
    // Back to the last *committed* values, not to a possibly stale snapshot: sections already saved
    // in this sitting stay saved.
    setDraft(confirmedRef.current);
    setErrors(emptyErrors());
    setFormError(null);
    setUnsavedCount(null);
    bridge.clearError();
  };
  revertRef.current = revert;

  const usage = data.concurrency.usage ?? {};
  const queued = data.concurrency.queued ?? [];
  const queueDepth = data.concurrency.queue_depth ?? queued.length;
  const globalLimit = data.concurrency.config?.default ?? null;
  const queueCap = data.concurrency.config?.max_queue ?? DEFAULT_MAX_QUEUE;
  const timeoutSec = data.concurrency.config?.queue_timeout_sec ?? null;
  const activeTotal = Object.values(usage).reduce((sum, entry) => sum + Number(entry?.active ?? 0), 0);
  const now = Date.now();

  return (
    <>
      <header class="swb-page-head">
        <h2 class="swb-page-title">并发与排队</h2>
        <span class="swb-meta">
          运行中 {activeTotal} · 排队 {queueDepth}/{queueCap}
          {dirty ? ' · 编辑中，暂停自动刷新' : ' · 每 5 秒刷新'}
        </span>
        <div class="swb-page-actions">
          {loading && <span class="spinner spinner-12" aria-label="正在刷新" />}
          <button type="button" class="btn btn-sm" disabled={loading} onClick={() => { void bridge.refresh(); }}>
            <Icon name="refresh" />
            刷新
          </button>
        </div>
      </header>

      <div class="swb-scroll">
        {limitNote && <p class="swb-inline-note">{limitNote}</p>}
        {error && !data.concurrency.config && (
          <div class="swb-load-error" role="alert">
            <Icon name="alert" />
            <span class="swb-load-error-text">{error}</span>
            <button type="button" class="btn btn-sm" onClick={onRetry}>
              <Icon name="refresh" />
              重试
            </button>
          </div>
        )}

        <DispatchPauses ports={ports} bridge={bridge} active={active} engines={data.engines} engineIds={engineIds} />

        <Card title="全局" sub="默认上限作用于没有单独设置上限的引擎；排队上限决定第几个派发开始等待。"
          actions={rowSaved.global && <span class="swb-row-saved" role="status"><Icon name="check" /> 已保存</span>}>
          <div class="form-grid">
            <Field
              label="默认同时运行上限"
              code="default"
              error={errors.default}
              hint={`留空表示${unset}，最大 ${CONCURRENCY_MAX}。`}
            >
              <input
                type="number"
                min="1"
                max={CONCURRENCY_MAX}
                step="1"
                value={draft.defaultText}
                placeholder={unset}
                onInput={(event) => patch((current) => ({
                  ...current,
                  defaultText: (event.currentTarget as HTMLInputElement).value,
                }))}
              />
            </Field>
            <Field
              label="排队上限"
              code="max_queue"
              error={errors.maxQueue}
              hint="0 表示不排队：达到上限的派发直接失败。"
            >
              <input
                type="number"
                min="0"
                max="1000"
                step="1"
                value={draft.maxQueueText}
                onInput={(event) => patch((current) => ({
                  ...current,
                  maxQueueText: (event.currentTarget as HTMLInputElement).value,
                }))}
              />
            </Field>
          </div>
          <div class="swb-row swb-nums">
            <span class="swb-meta">当前全局上限</span>
            <code>{globalLimit ?? '不限'}</code>
            <span class="swb-meta">运行中</span>
            <code>{activeTotal}</code>
            <span class="swb-meta">排队</span>
            <code>{queueDepth}</code>
            <span class="swb-meta">队列等待上限</span>
            <code>{timeoutSec != null ? `${timeoutSec} 秒` : '不限'}</code>
          </div>
        </Card>

        {engineIds.map((engine) => {
          const info = data.engines[engine];
          const draftEngine = draft.engines[engine] ?? { limitText: '', groups: {} };
          const engineUsage = usage[engine];
          const engineLimit = engineUsage?.limit ?? data.concurrency.config?.engines?.[engine] ?? null;
          const percent = usagePercent(Number(engineUsage?.active ?? 0), engineLimit);
          const tone = usageTone(Number(engineUsage?.active ?? 0), engineLimit);
          // Only real named groups own a cap; the switchless "其他模型" bucket never becomes a key.
          const groups = capGroups(collectModelGroups(info, [...(info?.models ?? [])]));
          const configuredGroups = new Set(Object.keys(draftEngine.groups).filter((group) => group.trim()));
          const extraGroups = [...configuredGroups].filter(
            (group) => !groups.some((entry) => entry.name === group),
          );
          return (
            <section class="swb-engine" id={`engine-${engine}`} data-engine={engine} key={engine}>
              <header class="swb-engine-head">
                <div class="swb-engine-title">
                  <span class="swb-engine-name">{engineName(engine, data.engines)}</span>
                  <code class="swb-mono">{engine}</code>
                </div>
                <span class="swb-spacer" />
                <span class="swb-meta">
                  {Number(engineUsage?.active ?? 0)} / {engineLimit ?? globalLimit ?? '不限'} 运行中
                  {Number(engineUsage?.queued ?? 0) > 0 && ` · ${engineUsage?.queued} 排队`}
                </span>
                {percent !== null && <span class="swb-meta">{percent}%</span>}
                {rowSaved[engine] && (
                  <span class="swb-row-saved" role="status">
                    <Icon name="check" className="icon-xs" />
                    已保存
                  </span>
                )}
                <span class="cc-bar" data-tone={tone} aria-hidden="true">
                  <span class="cc-bar-fill" style={{ width: `${percent ?? 0}%` }} />
                </span>
              </header>

              <div class="swb-engine-body">
                <div class="swb-row">
                  <Field
                    label="本引擎上限"
                    code="max_concurrency"
                    error={errors.engines[engine]}
                    hint="留空 = 跟随全局上限。"
                  >
                    <input
                      type="number"
                      min="1"
                      max={CONCURRENCY_MAX}
                      step="1"
                      value={draftEngine.limitText}
                      placeholder="跟随全局"
                      onInput={(event) => setEngineLimit(engine, (event.currentTarget as HTMLInputElement).value)}
                    />
                  </Field>
                </div>

                {(groups.length > 0 || extraGroups.length > 0) && (
                  <div class="swb-groups">
                    <span class="swb-adv-title">模型组上限</span>
                    {groups.map((group) => {
                      const configured = draftEngine.groups[group.name] ?? '';
                      const groupUsage = engineUsage?.groups?.[group.name];
                      return (
                        <div class="swb-row swb-group-row" key={group.name}>
                          <span class="swb-group-name">{group.label}</span>
                          <span class="swb-meta">
                            {groupUsage && groupUsage.active === undefined ? '运行数未提供' : `${Number(groupUsage?.active ?? 0)} 运行中`}
                            {groupUsage?.limit ? ` / ${groupUsage.limit}` : ''}
                          </span>
                          <span class="swb-spacer" />
                          <input
                            type="number"
                            class="swb-narrow"
                            min="1"
                            max={CONCURRENCY_MAX}
                            step="1"
                            aria-label={`${group.label} 的上限`}
                            placeholder="跟随引擎"
                            value={configured}
                            onInput={(event) => setGroupLimit(engine, group.name, (event.currentTarget as HTMLInputElement).value)}
                          />
                          {errors.groups[`${engine}/${group.name}`] && (
                            <span class="field-error" role="alert">{errors.groups[`${engine}/${group.name}`]}</span>
                          )}
                        </div>
                      );
                    })}
                    {extraGroups.map((group) => (
                      <div class="swb-row swb-group-row" key={group}>
                        <span class="swb-group-name">{group}</span>
                        <span class="swb-meta">目录里已没有这个组</span>
                        <span class="swb-spacer" />
                        <input
                          type="number"
                          class="swb-narrow"
                          min="1"
                          max={CONCURRENCY_MAX}
                          step="1"
                          aria-label={`${group} 的上限`}
                          placeholder="清除"
                          value={draftEngine.groups[group] ?? ''}
                          onInput={(event) => setGroupLimit(engine, group, (event.currentTarget as HTMLInputElement).value)}
                        />
                        {errors.groups[`${engine}/${group}`] && (
                          <span class="field-error" role="alert">{errors.groups[`${engine}/${group}`]}</span>
                        )}
                      </div>
                    ))}
                  </div>
                )}
              </div>
            </section>
          );
        })}

        <Card title="队列" sub={`最多 ${queueCap} 个派发排队；${timeoutSec != null ? `超过 ${timeoutSec} 秒仍未启动时会被取消。` : '等待时间不限。'}`}>
          {queued.length === 0 ? (
            <div class="list-empty">队列是空的：现在的派发都能立即启动。</div>
          ) : (
            <div class="swb-tool-list">
              {[...queued].sort((a, b) => Number(a.position ?? 0) - Number(b.position ?? 0)).map((entry) => (
                <div class="swb-queue-row" key={entry.session_id}>
                  <span class="swb-queue-position">#{entry.position ?? '—'}</span>
                  <span class="swb-queue-title">{entry.title || entry.session_id}</span>
                  <span class="swb-meta">{entry.profile_name || '—'}</span>
                  <span class="swb-meta">
                    {entry.engine || '—'}{entry.group ? ` / ${entry.group}` : ''}
                  </span>
                  <span class="swb-spacer" />
                  <span class="swb-meta">等待 {formatWaitAge(entry.queued_at, now)}</span>
                  <span class="swb-badge">{entry.status || '排队中'}</span>
                </div>
              ))}
            </div>
          )}
        </Card>
      </div>

      {(errorMessage || formError) && <FormError message={errorMessage || formError} />}

      <Foot
        dirty={dirty}
        saving={saving}
        saved={saved}
        unsavedCount={unsavedCount}
        hint="保存后立即生效：下一次派发就按新上限计数"
        onSave={() => { void save(); }}
        onRevert={revert}
      />
    </>
  );
}
