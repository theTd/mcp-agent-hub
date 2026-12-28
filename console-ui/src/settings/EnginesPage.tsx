/**
 * Page 2 — `engines`.
 *
 * The catalog, grouped: installed engines expanded, engines discovery did not find collapsed to one
 * line. Every switch here is *immediate* (no Save button) — the console has always behaved that way,
 * and a pending settings page would make a half-applied catalog look broken.
 *
 * Three rules keep that safe: toggles are optimistic per key and **serialized per engine**, so a fast
 * double-click can never land out of order; every write carries an intent token, so a stale failure
 * never overwrites a newer queued intent; and a failure restores the **server-confirmed** values
 * (per model, so a mixed group comes back mixed) instead of flattening the row to one boolean.
 *
 * Aggregator engines (OMP, Kimi, …) carry a vendor-prefixed model id per upstream, so their groups
 * fold: the legacy `engine-catalog.js` default opens small active groups and folds disabled or >30
 * model dumps, a manual fold survives every refresh, and a per-engine filter unfolds its matches
 * only for as long as the query is live. Toggling a group's switch is a catalog decision and never
 * touches the fold, and folding never touches the switch — the two live in separate controls.
 */
import type { JSX } from 'preact';
import { AccountSelect, type Accounts } from './AccountsPage';
import { useEffect, useMemo, useRef, useState } from 'preact/hooks';

import { Card, Icon, Switch, errorText } from './SettingsWorkbench';
import {
  ENGINE_ORDER,
  collectModelGroups,
  discoveredModelIds,
  engineModels,
  engineName,
  extractModelGroup,
  fallbackModel,
  profileIdsUsingAnyDefault,
  sortEngineIds,
  type EngineInfo,
  type EngineModel,
  type ModelGroupView,
  type ProfileRecipe,
  type SettingsPageProps,
  type LoadedSettings,
} from './types';

export interface EnginesPageData {
  engines: Record<string, EngineInfo>;
  engineIds: string[];
  profiles: Record<string, ProfileRecipe>;
}

export interface EnginesPageProps extends SettingsPageProps<EnginesPageData> {
  accounts?: Accounts;
  manageAccounts?: () => void;
  rescan: () => Promise<LoadedSettings | null>;
}

/**
 * One pending "are you sure" about disabling models a profile has chosen as its default. `used`
 * holds the ids that are actually referenced; `fallback` is the model those profiles fall back to
 * once the write lands (`''` when nothing survives — the row then says 无可用回退).
 */
interface PendingDisable {
  engine: string;
  kind: 'model' | 'group' | 'bulk';
  ids: string[];
  used: string[];
  profiles: string[];
  fallback: string;
  model?: string;
  group?: string;
}

interface ModelWrite {
  engine: string;
  ids: readonly string[];
  next: boolean;
  /** Note-only writes never send `enabled`: the Hub keeps the model's current state. */
  noteOnly?: boolean;
  note?: string | null;
  batch?: boolean;
  group?: string;
  onDone?: () => void;
  onFailed?: () => void;
}

function isInstalled(info: EngineInfo): boolean {
  return info.installed !== false;
}

function enabledModels(models: readonly EngineModel[]): EngineModel[] {
  return models.filter((model) => model.enabled !== false);
}

/**
 * The legacy `engine-catalog.js` fold rule, restored: an aggregator's small active groups (`aliyun
 * 1/1`, `clay 6/6`) open themselves, while a disabled group (`0/N`) or a >30-model dump starts
 * folded so 120 models never flood the pane. A single-group engine only folds when it is long.
 */
function defaultGroupCollapsed(group: ModelGroupView, namedGroupCount: number): boolean {
  if (namedGroupCount <= 1) return group.total > 20;
  return !(group.enabledCount > 0 && group.total <= 30);
}

/** Manual fold choices are keyed per engine *and* group, so two engines may share a group name. */
function groupStateKey(engine: string, group: ModelGroupView): string {
  return `${engine}:${group.name}`;
}

/** Case-insensitive substring test over the fields the engine search advertises. */
function hitsQuery(query: string, ...fields: readonly (string | null | undefined)[]): boolean {
  const needle = query.trim().toLowerCase();
  if (!needle) return true;
  return fields.some((field) => String(field ?? '').toLowerCase().includes(needle));
}

export function EnginesPage({
  data, loading, error, onRetry, active, anchor, ports, bridge, rescan, accounts, manageAccounts,
}: EnginesPageProps): JSX.Element {
  const dataRef = useRef(data);
  dataRef.current = data;

  const [mirror, setMirror] = useState<Record<string, EngineInfo>>(data.engines);
  const mirrorRef = useRef(mirror);
  mirrorRef.current = mirror;

  /** The server-confirmed view. Every rollback restores this, never another optimistic value. */
  const truthRef = useRef<Record<string, EngineInfo>>(data.engines);
  /** Newest intent per switch key (`engine` or `engine/model`); a stale failure never wins. */
  const intents = useRef<Record<string, number>>({});

  const [busy, setBusy] = useState<Record<string, boolean>>({});
  const [rowErrors, setRowErrors] = useState<Record<string, string | null>>({});
  const [noteEditing, setNoteEditing] = useState<{ engine: string; model: string; text: string } | null>(null);
  const [noteSaving, setNoteSaving] = useState(false);
  const [pending, setPending] = useState<PendingDisable | null>(null);
  const [rescanState, setRescanState] = useState<'idle' | 'busy' | 'failed'>('idle');

  const chains = useRef<Record<string, Promise<unknown>>>({});
  const pendingCount = useRef<Record<string, number>>({});
  const resetTimer = useRef<number | null>(null);

  // A snapshot is authoritative only for engines with nothing in flight: replacing the mirror under
  // a queued write would resurrect the state that write is about to change.
  useEffect(() => {
    const truth = { ...truthRef.current };
    const next = { ...mirrorRef.current };
    for (const [engine, info] of Object.entries(data.engines)) {
      if (pendingCount.current[engine]) continue;
      next[engine] = info;
      truth[engine] = info;
    }
    for (const engine of Object.keys(next)) {
      if (data.engines[engine] || pendingCount.current[engine]) continue;
      delete next[engine];
      delete truth[engine];
    }
    truthRef.current = truth;
    setMirror(next);
  }, [data]);

  useEffect(() => () => {
    if (resetTimer.current !== null) clearTimeout(resetTimer.current);
  }, []);

  const [collapsed, setCollapsed] = useState<Record<string, boolean>>({});
  /** Manual fold choices (`engine:group`), which outlive data refreshes and engine re-expansion. */
  const [groupCollapsed, setGroupCollapsed] = useState<Record<string, boolean>>({});
  /** Per-engine model filter; empty means "show everything, in its own fold state". */
  const [searchByEngine, setSearchByEngine] = useState<Record<string, string>>({});
  const linkedEngine = active && anchor?.match(/^engine-(?:card-)?(.+)$/)?.[1];
  useEffect(() => {
    if (linkedEngine) setCollapsed((current) => ({ ...current, [linkedEngine]: false }));
  }, [linkedEngine]);

  // ---- optimistic, serialized writes -------------------------------------------------

  const markBusy = (engine: string, delta: number): void => {
    pendingCount.current[engine] = Math.max(0, (pendingCount.current[engine] ?? 0) + delta);
    const on = pendingCount.current[engine] > 0;
    setBusy((prev) => (prev[engine] === on ? prev : { ...prev, [engine]: on }));
  };

  const enqueue = (engine: string, work: () => Promise<void>): void => {
    markBusy(engine, 1);
    const previous = chains.current[engine] ?? Promise.resolve();
    chains.current[engine] = previous
      .then(work)
      .catch(() => undefined)
      .finally(() => markBusy(engine, -1));
  };

  const patchInfo = (engine: string, patch: Partial<EngineInfo>): void => {
    setMirror((prev) => {
      const current = prev[engine];
      if (!current) return prev;
      return { ...prev, [engine]: { ...current, ...patch } };
    });
  };

  const patchModels = (engine: string, mutate: (models: EngineModel[]) => EngineModel[]): void => {
    setMirror((prev) => {
      const current = prev[engine];
      if (!current) return prev;
      const models = mutate([...(current.models ?? [])]);
      return { ...prev, [engine]: { ...current, models } };
    });
  };

  const patchTruth = (engine: string, patch: Partial<EngineInfo>): void => {
    const current = truthRef.current[engine];
    if (!current) return;
    truthRef.current = { ...truthRef.current, [engine]: { ...current, ...patch } };
  };

  const setRowError = (engine: string, message: string | null): void => {
    setRowErrors((prev) => (prev[engine] === message ? prev : { ...prev, [engine]: message }));
  };

  const intentKey = (engine: string, model?: string): string => (model ? `${engine}/${model}` : engine);

  const nextIntent = (key: string): number => {
    const token = (intents.current[key] ?? 0) + 1;
    intents.current[key] = token;
    return token;
  };

  const intentHeld = (key: string, token: number): boolean => intents.current[key] === token;

  const applyModelEnabled = (engine: string, ids: readonly string[], next: boolean): void => {
    patchModels(engine, (models) => models.map((model) => (
      ids.includes(model.id) ? { ...model, enabled: next } : model
    )));
  };

  const applyModelNote = (engine: string, ids: readonly string[], note: string | null): void => {
    patchModels(engine, (models) => models.map((model) => (
      ids.includes(model.id) ? { ...model, note } : model
    )));
  };

  /** Each member's own confirmed enabled flag — a mixed group must roll back mixed, not flat. */
  const snapshotEnabled = (engine: string, ids: readonly string[]): Map<string, boolean> => {
    const byId = new Map<string, EngineModel>(
      (truthRef.current[engine]?.models ?? []).map((model): [string, EngineModel] => [model.id, model]),
    );
    return new Map<string, boolean>(ids.map((id): [string, boolean] => [id, byId.get(id)?.enabled !== false]));
  };

  const restoreModels = (engine: string, ids: readonly string[], before: Map<string, boolean>): void => {
    const confirmed = new Map<string, EngineModel>(
      (truthRef.current[engine]?.models ?? []).map((model): [string, EngineModel] => [model.id, model]),
    );
    setMirror((prev) => {
      const current = prev[engine];
      if (!current) return prev;
      const models = (current.models ?? []).map((model) => {
        if (!ids.includes(model.id) || !before.has(model.id)) return model;
        return {
          ...model,
          enabled: before.get(model.id) === true,
          ...(confirmed.has(model.id) ? { note: confirmed.get(model.id)?.note } : {}),
        };
      });
      return { ...prev, [engine]: { ...current, models } };
    });
  };

  const commitModelTruth = (write: ModelWrite, ids: readonly string[]): void => {
    if (!ids.length) return;
    const current = truthRef.current[write.engine];
    if (!current) return;
    const models = (current.models ?? []).map((model) => {
      if (!ids.includes(model.id)) return model;
      return write.noteOnly ? { ...model, note: write.note ?? null } : { ...model, enabled: write.next };
    });
    patchTruth(write.engine, { models });
  };

  const writeModels = (write: ModelWrite): void => {
    const { engine, ids, next } = write;
    const keys = ids.map((id) => intentKey(engine, id));
    const tokens = keys.map((key) => nextIntent(key));

    if (write.noteOnly) applyModelNote(engine, ids, write.note ?? null);
    else applyModelEnabled(engine, ids, next);
    setRowError(engine, null);

    enqueue(engine, async () => {
      try {
        if (write.noteOnly) {
          await ports.setModelNote(engine, ids[0], write.note ?? '', undefined);
        } else if (write.group) {
          await ports.setModelGroupEnabled(engine, write.group, next);
        } else if (write.batch) {
          await ports.setModelsEnabled(engine, [...ids], next);
        } else {
          for (const id of ids) await ports.setModelEnabled(engine, id, next);
        }
        // Confirm the completed server write even while a newer intent owns the visible switch.
        commitModelTruth(write, ids);
        const owned = ids.filter((_, index) => intentHeld(keys[index], tokens[index]));
        if (owned.length === ids.length) setRowError(engine, null);
        write.onDone?.();
      } catch (failure) {
        const live = ids.filter((_, index) => intentHeld(keys[index], tokens[index]));
        if (live.length) restoreModels(engine, live, snapshotEnabled(engine, live));
        setRowError(engine, `${write.noteOnly ? '保存备注' : next ? '启用' : '停用'}失败：${errorText(failure)}`);
        write.onFailed?.();
      }
    });
  };

  const toggleEngine = (engine: string, next: boolean): void => {
    const key = intentKey(engine);
    const token = nextIntent(key);
    patchInfo(engine, { enabled: next });
    setRowError(engine, null);
    enqueue(engine, async () => {
      try {
        await ports.setEngineEnabled(engine, next);
        if (intentHeld(key, token)) {
          patchTruth(engine, { enabled: next });
          setRowError(engine, null);
        }
        bridge.announce(`${engineName(engine, dataRef.current.engines)} 已${next ? '启用' : '停用'}`);
      } catch (failure) {
        if (intentHeld(key, token)) {
          patchInfo(engine, { enabled: truthRef.current[engine]?.enabled !== false });
        }
        setRowError(engine, `${next ? '启用' : '停用'}失败：${errorText(failure)}`);
      }
    });
  };

  /** The profiles that would be stranded by disabling `ids`, and the models they name. */
  const defaultUsers = (engine: string, ids: readonly string[]): { used: string[]; profiles: string[] } => {
    const wanted = new Set(ids);
    const used = new Set<string>();
    for (const recipe of Object.values(dataRef.current.profiles)) {
      if (String(recipe.engine ?? '') !== engine || recipe.default_model_source === 'engine') continue;
      const model = String(recipe.default_model ?? '');
      if (wanted.has(model)) used.add(model);
    }
    const usedIds = [...used].sort((a, b) => a.localeCompare(b));
    return { used: usedIds, profiles: profileIdsUsingAnyDefault(dataRef.current.profiles, engine, usedIds) };
  };

  const groupMemberIds = (engine: string, group: string): string[] => (mirrorRef.current[engine]?.models ?? [])
    .filter((model) => String(model.group || extractModelGroup(model.id)) === group)
    .map((model) => model.id);

  /**
   * Ask before a disable that would strand a stored default. `next` is applied to exactly `ids`;
   * the fallback never names a model that is going away.
   */
  const guardDisable = (
    engine: string,
    ids: readonly string[],
    extra: Pick<PendingDisable, 'kind' | 'model' | 'group'>,
  ): boolean => {
    const { used, profiles } = defaultUsers(engine, ids);
    if (!used.length) return false;
    setPending({
      engine,
      ids: [...ids],
      used,
      profiles,
      fallback: fallbackModel(engineModels(engine, mirrorRef.current), engine, mirrorRef.current, ids),
      ...extra,
    });
    return true;
  };

  const commitGroup = (engine: string, group: string, members: readonly string[], next: boolean): void => {
    const key = JSON.stringify([engine, 'group', group]);
    const token = nextIntent(key);
    const groupPatch = (info: EngineInfo | undefined, enabled: boolean): Partial<EngineInfo> => {
      const summaries = info?.model_groups;
      const groups = new Set(info?.disabled_model_groups
        ?? summaries?.filter((summary) => summary.group_disabled).map((summary) => summary.name));
      if (enabled) groups.delete(group);
      else groups.add(group);
      return {
        disabled_model_groups: [...groups],
        model_groups: summaries?.map((summary) => summary.name === group
          ? { ...summary, group_disabled: !enabled } : summary),
      };
    };
    patchInfo(engine, groupPatch(mirrorRef.current[engine], next));
    writeModels({
      engine,
      ids: members,
      next,
      group,
      onDone: () => patchTruth(engine, groupPatch(truthRef.current[engine], next)),
      onFailed: () => {
        if (!intentHeld(key, token)) return;
        const truth = truthRef.current[engine];
        const disabled = truth?.disabled_model_groups?.includes(group)
          ?? truth?.model_groups?.some((summary) => summary.name === group && summary.group_disabled);
        patchInfo(engine, groupPatch(mirrorRef.current[engine], !disabled));
      },
    });
  };

  const confirmPending = (): void => {
    const ask = pending;
    if (!ask) return;
    setPending(null);
    if (ask.kind === 'model') {
      writeModels({ engine: ask.engine, ids: ask.ids, next: false });
      return;
    }
    if (ask.kind === 'group' && ask.group !== undefined) {
      commitGroup(ask.engine, ask.group, ask.ids, false);
      return;
    }
    writeModels({ engine: ask.engine, ids: ask.ids, next: false, batch: true });
  };

  const toggleModel = (engine: string, model: EngineModel, next: boolean): void => {
    if (!next && guardDisable(engine, [model.id], { kind: 'model', model: model.id })) return;
    writeModels({ engine, ids: [model.id], next });
  };

  const toggleGroup = (engine: string, group: string, next: boolean): void => {
    const members = groupMemberIds(engine, group);
    if (!members.length) return;
    if (!next && guardDisable(engine, members, { kind: 'group', group })) return;
    commitGroup(engine, group, members, next);
  };

  /** `[全部启用]` / `[全部停用]`: the exact list that would change, or nothing at all. */
  const bulkIds = (engine: string, next: boolean): string[] => engineModels(engine, mirrorRef.current)
    .filter((model) => (model.enabled !== false) !== next)
    .map((model) => model.id);

  const bulkToggle = (engine: string, next: boolean): void => {
    const ids = bulkIds(engine, next);
    if (!ids.length) return;
    if (!next && guardDisable(engine, ids, { kind: 'bulk' })) return;
    writeModels({ engine, ids, next, batch: true });
  };

  const saveNote = (engine: string, model: string, text: string): void => {
    const note = text.trim() || null;
    setNoteSaving(true);
    writeModels({
      engine,
      ids: [model],
      next: true,
      noteOnly: true,
      note,
      onDone: () => {
        setNoteSaving(false);
        setNoteEditing(null);
      },
      onFailed: () => {
        setNoteSaving(false);
        // The unsaved text rolls back to the confirmed note too, so a retry starts from truth.
        const confirmed = (truthRef.current[engine]?.models ?? []).find((entry) => entry.id === model);
        setNoteEditing({ engine, model, text: confirmed?.note ?? '' });
      },
    });
  };

  const runRescan = async (): Promise<void> => {
    if (rescanState === 'busy') return;
    setRescanState('busy');
    try {
      const next = await rescan();
      const total = next
        ? new Set(Object.values(next.engines).flatMap((info) => discoveredModelIds(info))).size
        : 0;
      bridge.announce(`已重新扫描：发现 ${total} 个模型`);
    } catch {
      setRescanState('failed');
      bridge.fail('扫描失败，请检查引擎是否安装');
    } finally {
      if (resetTimer.current !== null) clearTimeout(resetTimer.current);
      resetTimer.current = setTimeout(() => setRescanState('idle'), 2500) as unknown as number;
    }
  };

  // ---- ordering / grouping -----------------------------------------------------------

  const ids = useMemo(() => {
    const known = Object.keys(mirror);
    return sortEngineIds([...known, ...ENGINE_ORDER.filter((id) => !known.includes(id))]);
  }, [mirror]);
  const installed = ids.filter((id) => mirror[id] && isInstalled(mirror[id]));
  const missing = ids.filter((id) => mirror[id] && !isInstalled(mirror[id]));
  const totalModels = useMemo(
    () => new Set(ids.flatMap((id) => discoveredModelIds(mirror[id]))).size,
    [ids, mirror],
  );

  return (
    <>
      <header class="swb-page-head">
        <h2 class="swb-page-title">引擎与模型</h2>
        <span class="swb-meta">{installed.length} 个引擎已安装 · {totalModels} 个模型</span>
        <div class="swb-page-actions">
          <button
            type="button"
            class="btn btn-sm"
            data-action="rescan"
            disabled={rescanState === 'busy'}
            onClick={() => { void runRescan(); }}
          >
            {rescanState === 'busy' ? <span class="spinner spinner-12" aria-hidden="true" /> : <Icon name="refresh" />}
            {rescanState === 'busy' ? '正在扫描…' : rescanState === 'failed' ? '扫描失败' : '重新扫描'}
          </button>
        </div>
      </header>

      <div class="swb-scroll">
        {error && !Object.keys(mirror).length && (
          <div class="swb-load-error" role="alert">
            <Icon name="alert" />
            <span class="swb-load-error-text">{error}</span>
            <button type="button" class="btn btn-sm" onClick={onRetry}>
              <Icon name="refresh" />
              重试
            </button>
          </div>
        )}

        <p class="swb-inline-note">
          这里的开关立即生效：停用后不能再用它新建、恢复或追问，排队中的会话会取消，正在进行的一轮不受影响。
          {loading && ' 正在刷新目录…'}
        </p>

        {accounts?.error && <div class="swb-inline-note is-danger" role="alert">
          {accounts.error} <button class="btn btn-sm" type="button" onClick={() => { void accounts.apply(); }}>重新读取账号</button>
        </div>}
        {!ids.length && !loading && (
          <div class="list-empty">还没有发现任何引擎。安装后点「重新扫描」，或检查 PATH。</div>
        )}

        {installed.map((engine) => {
          const info = mirror[engine] ?? {};
          const models = engineModels(engine, mirror);
          const groups = collectModelGroups(info, models);
          const enabled = enabledModels(models).length;
          const rowError = rowErrors[engine];
          const rowBusy = Boolean(busy[engine]);
          const toEnable = models.filter((model) => model.enabled === false).length;
          const toDisable = models.filter((model) => model.enabled !== false).length;

          // Aggregator engines (OMP, Kimi) own named groups and fold; a flat engine (Codex, Claude
          // without prefixes) yields one switchless bucket and keeps rendering plain rows.
          const hasNamedGroups = groups.some((group) => !group.switchless);
          const namedGroupCount = groups.filter((group) => !group.switchless).length;
          const queryInput = searchByEngine[engine] ?? '';
          const query = queryInput.trim().toLowerCase();
          const searching = query.length > 0;
          const showSearch = hasNamedGroups || models.length > 10;
          const foldOf = (group: ModelGroupView): boolean => {
            const manual = groupCollapsed[groupStateKey(engine, group)];
            return manual === undefined ? defaultGroupCollapsed(group, namedGroupCount) : manual;
          };
          const everyGroupExpanded = groups.every((group) => !foldOf(group));
          const everyGroupCollapsed = groups.every((group) => foldOf(group));
          const visibleGroups = groups
            .map((group) => {
              if (!query) return { group, models: group.models };
              // A group-name hit keeps the whole group: searching "aliyun" means the vendor, not 40 ids.
              if (!group.switchless && hitsQuery(query, group.label)) {
                return { group, models: group.models };
              }
              return {
                group,
                models: group.models.filter((model) => hitsQuery(query, model.id, model.label, model.note)),
              };
            })
            .filter((entry) => !query || entry.models.length > 0);
          const visibleCount = visibleGroups.reduce((total, entry) => total + entry.models.length, 0);

          const renderModel = (model: EngineModel): JSX.Element => {
            const isDefault = String(info.default_model ?? '') === model.id;
            const noteOpen = noteEditing?.engine === engine && noteEditing.model === model.id;
            return (
              <div class="swb-model-block" key={model.id}>
                <div class="swb-model">
                  <Switch
                    checked={model.enabled !== false}
                    onChange={(next) => toggleModel(engine, model, next)}
                    label={model.id}
                  />
                  {model.label && model.label !== model.id && (
                    <span class="swb-model-caption">{model.label}</span>
                  )}
                  {isDefault && <span class="swb-badge is-accent">默认</span>}
                  {model.note && <span class="swb-model-note"><span class="swb-model-note-text">{model.note}</span></span>}
                  <span class="swb-spacer" />
                  {accounts && manageAccounts && (engine === 'agy' || engine === 'codex') &&
                    <AccountSelect accounts={accounts} manage={manageAccounts} engine={engine} model={model.id} />}
                  <button
                    type="button"
                    class="btn btn-sm btn-ghost"
                    aria-expanded={noteOpen}
                    onClick={() => setNoteEditing(
                      noteOpen ? null : { engine, model: model.id, text: model.note ?? '' },
                    )}
                  >
                    备注
                  </button>
                </div>
                {noteOpen && (
                  <div class="swb-model-note-edit">
                    <input
                      type="text"
                      value={noteEditing.text}
                      placeholder="这条备注只给人和主 Agent 看，不参与启动"
                      aria-label={`${model.id} 的备注`}
                      autoFocus
                      onInput={(event) => setNoteEditing({
                        engine, model: model.id, text: (event.currentTarget as HTMLInputElement).value,
                      })}
                      onKeyDown={(event) => {
                        if (event.key === 'Enter') {
                          event.preventDefault();
                          saveNote(engine, model.id, noteEditing.text);
                        } else if (event.key === 'Escape') {
                          event.preventDefault();
                          event.stopPropagation();
                          setNoteEditing(null);
                        }
                      }}
                    />
                    <button
                      type="button"
                      class="btn btn-sm btn-primary"
                      data-action="save-note"
                      disabled={noteSaving}
                      onClick={() => saveNote(engine, model.id, noteEditing.text)}
                    >
                      {noteSaving ? '正在保存…' : '保存备注'}
                    </button>
                    <button
                      type="button"
                      class="btn btn-sm btn-ghost"
                      onClick={() => setNoteEditing(null)}
                    >
                      取消
                    </button>
                  </div>
                )}
              </div>
            );
          };

          return (
            <section
              class="swb-engine"
              id={`engine-card-${engine}`}
              data-engine={engine}
              key={engine}
              aria-busy={rowBusy}
            >
              <header class="swb-engine-head">
                {models.length > 0 && (
                  <button type="button" class="icon-btn sm" aria-expanded={!collapsed[engine]}
                    aria-controls={`engine-models-${engine}`} aria-label={`${engineName(engine, mirror)} 的模型`}
                    onClick={() => setCollapsed((current) => ({ ...current, [engine]: !current[engine] }))}>
                    <Icon name={collapsed[engine] ? 'chevron-right' : 'chevron-down'} />
                  </button>
                )}
                <div class="swb-engine-title">
                  <span class="swb-engine-name">{engineName(engine, mirror)}</span>
                  <code class="swb-mono">{engine}</code>
                </div>
                <span class="swb-engine-meta">
                  {String(info.binary || (info.installed === false ? '找不到引擎程序' : '可用'))}
                  {models.length ? ` · ${enabled}/${models.length} 个模型` : ' · 未探测到模型'}
                </span>
                <span class="swb-spacer" />
                {rowBusy && <span class="spinner spinner-12" aria-label="正在写入" />}
                <Switch
                  checked={info.enabled !== false}
                  onChange={(next) => toggleEngine(engine, next)}
                  label={info.enabled === false ? '已停用' : '启用'}
                  title={`${engineName(engine, mirror)}：离开开关立即生效`}
                />
              </header>

              {rowError && (
                <p class="field-error swb-engine-error" role="alert">{rowError}</p>
              )}

              {pending?.engine === engine && (
                <div class="swb-confirm-row is-warning" role="alertdialog" aria-label="停用模型会影响默认模型">
                  <span class="swb-confirm-text">
                    有 {pending.profiles.length} 个 Profile 把 {pending.used.map((id) => <code key={id}>{id}</code>)}
                    {' '}设为默认模型，停用后会回退到
                    {' '}<code>{pending.fallback || '无可用回退'}</code>。
                  </span>
                  <button type="button" class="btn btn-sm" onClick={() => setPending(null)}>
                    取消
                  </button>
                  <button
                    type="button"
                    class="btn btn-sm btn-danger-text"
                    data-action="confirm-disable-model"
                    onClick={confirmPending}
                  >
                    仍然停用
                  </button>
                </div>
              )}

              {models.length > 0 && (
                <div class="swb-engine-body" id={`engine-models-${engine}`} hidden={Boolean(collapsed[engine])}>
                  <div class="swb-engine-actions">
                    <button
                      type="button"
                      class="btn btn-sm btn-ghost"
                      data-action="enable-all-models"
                      disabled={!toEnable}
                      title={toEnable ? `启用 ${toEnable} 个模型` : '已全部启用'}
                      onClick={() => bulkToggle(engine, true)}
                    >
                      全部启用
                    </button>
                    <button
                      type="button"
                      class="btn btn-sm btn-ghost"
                      data-action="disable-all-models"
                      disabled={!toDisable}
                      title={toDisable ? `停用 ${toDisable} 个模型` : '已全部停用'}
                      onClick={() => bulkToggle(engine, false)}
                    >
                      全部停用
                    </button>
                    {hasNamedGroups && groups.length >= 2 && (
                      <>
                        <button
                          type="button"
                          class="btn btn-sm btn-ghost"
                          data-action="expand-all-groups"
                          disabled={everyGroupExpanded}
                          title={everyGroupExpanded ? '所有分组都已展开' : '展开这个引擎的全部分组'}
                          onClick={() => setGroupCollapsed((current) => {
                            const next = { ...current };
                            for (const group of groups) next[groupStateKey(engine, group)] = false;
                            return next;
                          })}
                        >
                          展开全部组
                        </button>
                        <button
                          type="button"
                          class="btn btn-sm btn-ghost"
                          data-action="collapse-all-groups"
                          disabled={everyGroupCollapsed}
                          title={everyGroupCollapsed ? '所有分组都已折叠' : '折叠这个引擎的全部分组'}
                          onClick={() => setGroupCollapsed((current) => {
                            const next = { ...current };
                            for (const group of groups) next[groupStateKey(engine, group)] = true;
                            return next;
                          })}
                        >
                          折叠全部组
                        </button>
                      </>
                    )}
                    <span class="swb-spacer" />
                    {showSearch && (
                      <label class="swb-engine-search">
                        <Icon name="search" />
                        <input
                          type="search"
                          value={queryInput}
                          placeholder="筛选分组、模型或备注"
                          aria-label={`${engineName(engine, mirror)}：筛选分组、模型或备注`}
                          autoComplete="off"
                          spellcheck={false}
                          data-esc-local
                          onInput={(event) => {
                            const value = event.currentTarget.value;
                            setSearchByEngine((prev) => ({ ...prev, [engine]: value }));
                          }}
                          onKeyDown={(event) => {
                            // Escape belongs to this field while it holds a query — never to the workbench.
                            if (event.key !== 'Escape' || !event.currentTarget.value) return;
                            event.preventDefault();
                            event.stopPropagation();
                            setSearchByEngine((prev) => ({ ...prev, [engine]: '' }));
                          }}
                        />
                      </label>
                    )}
                    <span class="swb-meta">已启用 {enabled} 个</span>
                  </div>

                  {hasNamedGroups ? visibleGroups.map(({ group, models: rows }) => {
                    const domKey = group.name || 'ungrouped';
                    const bodyId = `engine-group-${engine}-${domKey}`;
                    // A live query unfolds matching groups *temporarily*: clearing it restores the
                    // manual/default fold state because `groupCollapsed` was never written.
                    const folded = searching ? false : foldOf(group);
                    return (
                      <div
                        class={group.switchless ? 'swb-group is-ungrouped' : 'swb-group'}
                        key={domKey}
                        data-group={group.name}
                        data-collapsed={folded ? 'true' : 'false'}
                      >
                        <div class="swb-group-head">
                          <button
                            type="button"
                            class="swb-group-toggle"
                            aria-expanded={!folded}
                            aria-controls={bodyId}
                            title={folded ? `展开 ${group.label}` : `折叠 ${group.label}`}
                            onClick={() => setGroupCollapsed((current) => ({
                              ...current,
                              [groupStateKey(engine, group)]: !folded,
                            }))}
                          >
                            <Icon name={folded ? 'chevron-right' : 'chevron-down'} />
                            <span class={group.switchless ? 'swb-group-name is-ungrouped' : 'swb-group-name'}>
                              {group.label}
                            </span>
                            <span class="swb-group-count">{group.enabledCount}/{group.total}</span>
                          </button>
                          {group.groupDisabled && (group.enabledCount > 0
                            ? (
                              <span
                                class="swb-group-stale"
                                title="分组已停用，只有显式启用的模型保持开启；新发现的模型默认停用"
                              >
                                新模型默认停用
                              </span>
                            )
                            : <span class="swb-badge">整组停用</span>)}
                          <span class="swb-spacer" />
                          {!group.switchless && (
                            <Switch
                              checked={group.allEnabled}
                              indeterminate={group.partial}
                              onChange={(next) => toggleGroup(engine, group.name, next)}
                              title={`${group.label}：整组开关`}
                            />
                          )}
                        </div>
                        <div class="swb-group-body" id={bodyId} hidden={folded}>
                          {rows.map(renderModel)}
                        </div>
                      </div>
                    );
                  }) : visibleGroups.flatMap((entry) => entry.models).map(renderModel)}

                  {searching && visibleCount === 0 && (
                    <div class="list-empty">没有匹配的分组或模型</div>
                  )}
                </div>
              )}
            </section>
          );
        })}

        {missing.length > 0 && (
          <Card title="未检测到" sub="这些引擎在配置里存在，但当前机器上没有找到可执行文件。">
            {missing.map((engine) => (
              <div class="swb-row" key={engine} id={`engine-card-${engine}`}>
                <span class="swb-mono">{engine}</span>
                <span class="swb-meta">{engineName(engine, mirror)}</span>
                <span class="swb-badge">未安装</span>
                <span class="swb-spacer" />
                <Switch
                  checked={mirror[engine]?.enabled !== false}
                  onChange={(next) => toggleEngine(engine, next)}
                  label="启用"
                  title="未安装的引擎即使启用也无法派发"
                />
              </div>
            ))}
          </Card>
        )}
      </div>
    </>
  );
}
