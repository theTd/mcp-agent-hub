/**
 * Page 1 — `profiles`.
 *
 * A 240px master column (search + one row per recipe) next to the detail editor. The draft is the
 * unit of work: it survives switching pages, it is compared against the last confirmed recipe for
 * dirty detection, and only the semantic fields are ever sent back (computed launch views stay out
 * of the payload, unknown stored keys are preserved by omission).
 */
import type { JSX } from 'preact';
import { useEffect, useMemo, useRef, useState } from 'preact/hooks';

import { Card, Field, Foot, FormError, Icon, ReadonlyRows, Switch, errorText, useFlash } from './SettingsWorkbench';
import {
  APPROVAL_ENGINES,
  BYPASS_HELP,
  ENGINE_ORDER,
  FALLBACK_COMMANDS,
  KIND_ONLY_TUI_HELP,
  TASK_MODES,
  anchorId,
  canonicalProfileDraft,
  engineDefaultModel,
  engineModels,
  engineName,
  engineThinkingLevels,
  extraProfileEntries,
  formatValue,
  newProfileDraft,
  profileDraftFromRecipe,
  profileIdsUsingDefault,
  sortEngineIds,
  sortProfileEntries,
  validateProfileDraft,
  type EngineInfo,
  type ProfileDraft,
  type ProfileFieldErrors,
  type ProfileRecipe,
  type SettingsPageProps,
  type SettingsSnapshot,
} from './types';

export interface ProfilesPageData {
  profiles: Record<string, ProfileRecipe>;
  engines: Record<string, EngineInfo>;
  defaultCwd: string | null;
  hubPort: number | null;
}

export interface ProfilesPageProps extends SettingsPageProps<ProfilesPageData> {
  /** Re-runs discovery through the shell so every page sees the same fresh snapshot. */
  rescan: () => Promise<SettingsSnapshot | null>;
  /** Shell-level failure for this page (save/delete raised outside the form). */
  errorMessage: string | null;
}

type Pending = { kind: 'select'; id: string } | { kind: 'new' } | null;

function profileExistsError(error: unknown): boolean {
  const status = (error as { status?: unknown } | null)?.status;
  if (status === 409) return true;
  const message = errorText(error);
  return message.includes('已存在') || message.includes('profile_exists');
}

export function ProfilesPage({
  data, loading, error, onRetry, anchor, ports, bridge, rescan, errorMessage,
}: ProfilesPageProps): JSX.Element {
  const dataRef = useRef(data);
  dataRef.current = data;

  // The first draft is seeded *synchronously*, so there is no window in which the page shows an empty
  // form (and no window in which an early keystroke could be overwritten by a late seed).
  const initial = useRef<{
    id: string | null;
    draft: ProfileDraft;
    baseline: string;
    seed: string;
  } | null>(null);
  if (!initial.current) {
    const list = sortProfileEntries(data.profiles);
    if (list.length) {
      const [id, recipe] = list[0];
      const draft = profileDraftFromRecipe(id, recipe);
      initial.current = { id, draft, baseline: canonicalProfileDraft(draft), seed: '' };
    } else {
      const draft = newProfileDraft('', data.profiles, data.engines);
      const canonical = canonicalProfileDraft(draft);
      initial.current = { id: null, draft, baseline: canonical, seed: canonical };
    }
  }

  const [selectedId, setSelectedId] = useState<string | null>(initial.current.id);
  const selectedIdRef = useRef<string | null>(null);
  selectedIdRef.current = selectedId;

  const [draft, setDraft] = useState<ProfileDraft>(initial.current.draft);
  const draftRef = useRef(draft);
  draftRef.current = draft;

  const [baseline, setBaseline] = useState(initial.current.baseline);
  const [seedCanonical, setSeedCanonical] = useState(initial.current.seed);
  const seedCanonicalRef = useRef('');
  seedCanonicalRef.current = seedCanonical;

  const [errors, setErrors] = useState<ProfileFieldErrors>({});
  const [formError, setFormError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [saved, flashSaved] = useFlash();
  const [armedDelete, setArmedDelete] = useState(false);
  const [pending, setPending] = useState<Pending>(null);
  const [filter, setFilter] = useState('');
  const [rescanState, setRescanState] = useState<'idle' | 'busy' | 'done' | 'failed'>('idle');
  const [rescanCount, setRescanCount] = useState(0);

  const nameRef = useRef<HTMLInputElement | null>(null);
  const idRef = useRef<HTMLInputElement | null>(null);
  const engineRef = useRef<HTMLSelectElement | null>(null);
  const commandRef = useRef<HTMLInputElement | null>(null);
  const argsRef = useRef<HTMLTextAreaElement | null>(null);
  const envRef = useRef<HTMLTextAreaElement | null>(null);
  const delayRef = useRef<HTMLInputElement | null>(null);
  const armTimer = useRef<number | null>(null);
  const flashTimer = useRef<number | null>(null);

  const engines = data.engines;
  const profiles = data.profiles;
  const draftCanonical = useMemo(() => canonicalProfileDraft(draft), [draft]);
  const dirty = draft.isNew ? draftCanonical !== seedCanonical : draftCanonical !== baseline;
  const dirtyRef = useRef(dirty);
  dirtyRef.current = dirty;

  // ---- seeding ---------------------------------------------------------------------

  const applyDraft = (next: ProfileDraft, seed: string): void => {
    setDraft(next);
    setBaseline(canonicalProfileDraft(next));
    if (next.isNew) {
      setSeedCanonical(seed);
      seedCanonicalRef.current = seed;
    }
    setErrors({});
    setFormError(null);
    setArmedDelete(false);
    setPending(null);
    bridge.clearError();
  };

  const selectId = (id: string): void => {
    const recipe = dataRef.current.profiles[id];
    if (!recipe) return;
    setSelectedId(id);
    applyDraft(profileDraftFromRecipe(id, recipe), '');
  };

  const startNew = (engine = ''): void => {
    const next = newProfileDraft(engine, dataRef.current.profiles, dataRef.current.engines);
    setSelectedId(null);
    applyDraft(next, canonicalProfileDraft(next));
  };

  // Reseed only when a *new* snapshot arrives (load/save) or the shell discards the drafts. The
  // mount seed already happened in the state initializer above. A dirty draft outranks a background
  // refresh (a 5 s poll, a rescan, another page's save): the person's edits are never wiped by a
  // snapshot they did not ask for.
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
    if (!discarded && !forced && dirtyRef.current) return;
    const current = selectedIdRef.current;
    const list = sortProfileEntries(dataRef.current.profiles);
    if (current && dataRef.current.profiles[current]) {
      selectId(current);
      return;
    }
    if (list.length) selectId(list[0][0]);
    else startNew();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [data, bridge.discardSignal]);

  // Deep link: `#profile-<id>` (or a bare id) selects that recipe — once, and never over an edit.
  const consumedProfileAnchor = useRef<string | null>(null);
  useEffect(() => {
    if (!anchor || consumedProfileAnchor.current === anchor) return;
    const wanted = anchor.startsWith('profile-') ? anchor.slice('profile-'.length) : anchor;
    if (!dataRef.current.profiles[wanted]) return;
    consumedProfileAnchor.current = anchor;
    if (dirtyRef.current) return;
    selectId(wanted);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [anchor, data]);

  useEffect(() => {
    bridge.setDirty(dirty);
  }, [bridge, dirty]);

  const saveRef = useRef<() => Promise<boolean>>(() => Promise.resolve(false));
  const revertRef = useRef<() => void>(() => undefined);
  useEffect(() => {
    bridge.registerSave(() => saveRef.current());
    bridge.registerRevert(() => revertRef.current());
    return () => {
      bridge.registerSave(null);
      bridge.registerRevert(null);
    };
  }, [bridge]);

  useEffect(() => () => {
    if (armTimer.current !== null) clearTimeout(armTimer.current);
    if (flashTimer.current !== null) clearTimeout(flashTimer.current);
  }, []);

  // ---- form plumbing ---------------------------------------------------------------

  const update = (patch: Partial<ProfileDraft>): void => {
    setDraft((current) => ({ ...current, ...patch }));
    setFormError(null);
    setArmedDelete(false);
    // Typing after a save outranks the refresh that save asked for: keep the new keystrokes.
    seedForced.current = false;
    bridge.clearError();
  };

  const changeEngine = (engine: string): void => {
    const defaults = draft.isNew
      ? newProfileDraft(engine, dataRef.current.profiles, dataRef.current.engines)
      : null;
    update(defaults
      ? {
        engine,
        command: defaults.command,
        configDir: defaults.configDir,
        argsText: defaults.argsText,
        envText: defaults.envText,
        taskMode: defaults.taskMode,
        delayText: defaults.delayText,
        defaultModel: '',
        defaultThinking: '',
        bypassApprovals: false,
      }
      : { engine, defaultModel: '', defaultThinking: '', bypassApprovals: false });
  };

  const focusFirstError = (fieldErrors: ProfileFieldErrors): void => {
    if (fieldErrors.engine) engineRef.current?.focus();
    else if (fieldErrors.id) idRef.current?.focus();
    else if (fieldErrors.command) commandRef.current?.focus();
    else if (fieldErrors.args) argsRef.current?.focus();
    else if (fieldErrors.env) envRef.current?.focus();
    else if (fieldErrors.delay) delayRef.current?.focus();
    else nameRef.current?.focus();
  };

  const save = async (): Promise<boolean> => {
    // Ctrl+S and the foot's button both land here: a second submit while one is in flight would
    // duplicate the write (and a 409 on a rename), so the save itself is single-flight.
    if (saving) return false;
    const current = draftRef.current;
    const validation = validateProfileDraft(current, {
      existingIds: Object.keys(dataRef.current.profiles),
      engines: dataRef.current.engines,
    });
    setErrors(validation.errors);
    setFormError(validation.formError);
    if (!validation.payload) {
      bridge.fail(validation.formError ?? '请先修正表单里的错误');
      focusFirstError(validation.errors);
      return false;
    }
    setSaving(true);
    bridge.clearError();
    try {
      const savedRecipe = await ports.saveProfile(validation.payload, { createOnly: current.isNew });
      const merged: ProfileRecipe = { ...(current.base ?? {}), ...(savedRecipe ?? {}), ...validation.payload };
      const next = profileDraftFromRecipe(validation.payload.id, merged);
      setSelectedId(validation.payload.id);
      selectedIdRef.current = validation.payload.id;
      setDraft(next);
      setBaseline(canonicalProfileDraft(next));
      setErrors({});
      setFormError(null);
      flashSaved();
      bridge.announce(`Profile「${validation.payload.name}」已保存`);
      seedForced.current = true;
      await bridge.refresh();
      return true;
    } catch (failure) {
      if (profileExistsError(failure)) {
        setErrors((prev) => ({ ...prev, id: `ID「${current.id.trim()}」已存在，请换一个` }));
        idRef.current?.focus();
      }
      const message = profileExistsError(failure)
        ? `ID「${current.id.trim()}」已存在，请换一个`
        : errorText(failure);
      setFormError(message);
      bridge.fail(message);
      return false;
    } finally {
      setSaving(false);
    }
  };
  saveRef.current = save;

  const revert = (): void => {
    const current = draftRef.current;
    if (current.base) selectId(current.base.id);
    else startNew(current.engine);
  };
  revertRef.current = revert;

  const requestSelect = (id: string): void => {
    if (id === selectedId) return;
    if (dirty) {
      setPending({ kind: 'select', id });
      return;
    }
    selectId(id);
  };

  const requestNew = (): void => {
    if (dirty) {
      setPending({ kind: 'new' });
      return;
    }
    startNew(draft.engine);
  };

  const confirmPending = (): void => {
    if (!pending) return;
    if (pending.kind === 'select') selectId(pending.id);
    else startNew(draft.engine);
    setPending(null);
  };

  // ---- header actions --------------------------------------------------------------

  const runRescan = async (): Promise<void> => {
    if (rescanState === 'busy') return;
    setRescanState('busy');
    if (flashTimer.current !== null) clearTimeout(flashTimer.current);
    try {
      const next = await rescan();
      const count = next
        ? new Set(Object.values(next.engines).flatMap((info) => engineModels('', { '': info }).map((model) => model.id))).size
        : 0;
      setRescanCount(count);
      setRescanState('done');
      bridge.announce(`已重新扫描：发现 ${count} 个模型`);
    } catch {
      setRescanState('failed');
      bridge.fail('扫描失败，请检查引擎是否安装');
    } finally {
      flashTimer.current = setTimeout(() => setRescanState('idle'), 2500) as unknown as number;
    }
  };

  const duplicate = (): void => {
    const current = draftRef.current;
    const base = current.id.trim() || 'profile';
    let id = `${base}-copy`;
    let suffix = 2;
    while (dataRef.current.profiles[id]) {
      id = `${base}-copy-${suffix}`;
      suffix += 1;
    }
    const next: ProfileDraft = {
      ...current,
      isNew: true,
      id,
      name: current.name ? `${current.name} 副本` : '',
      base: null,
    };
    setSelectedId(null);
    applyDraft(next, canonicalProfileDraft(newProfileDraft(next.engine, dataRef.current.profiles, dataRef.current.engines)));
    bridge.setDirty(true);
    setTimeout(() => {
      nameRef.current?.focus();
      nameRef.current?.select();
    }, 0);
  };

  const deleteProfile = async (): Promise<void> => {
    const id = selectedIdRef.current;
    if (!id) return;
    const recipe = dataRef.current.profiles[id];
    const name = String(recipe?.name || id);
    setArmedDelete(false);
    if (armTimer.current !== null) clearTimeout(armTimer.current);
    try {
      await ports.deleteProfile(id);
      selectedIdRef.current = null;
      setSelectedId(null);
      if (recipe) ports.onUndoDeleteProfile?.({ id, name, recipe });
      bridge.announce(`已删除 ${name}`);
      seedForced.current = true;
      await bridge.refresh();
    } catch (failure) {
      bridge.fail(`删除失败：${errorText(failure)}`);
    }
  };

  const armDelete = (): void => {
    if (armTimer.current !== null) clearTimeout(armTimer.current);
    setArmedDelete(true);
    armTimer.current = setTimeout(() => setArmedDelete(false), 4000) as unknown as number;
  };

  // ---- derived ---------------------------------------------------------------------

  const rows = useMemo(() => {
    const list = sortProfileEntries(profiles);
    const needle = filter.trim().toLowerCase();
    if (!needle) return list;
    return list.filter(([id, recipe]) => [id, recipe.name, recipe.engine, recipe.when_to_use]
      .some((value) => String(value ?? '').toLowerCase().includes(needle)));
  }, [profiles, filter]);

  const engineOptions = useMemo(
    () => sortEngineIds([...Object.keys(engines), ...ENGINE_ORDER]),
    [engines],
  );
  const models = engineModels(draft.engine, engines);
  const thinkingLevels = engineThinkingLevels(draft.engine, draft.defaultModel, engines);
  const approvalApplies = !draft.engine || APPROVAL_ENGINES.includes(draft.engine);
  const defaultModelForEngine = engineDefaultModel(draft.engine, engines);
  const defaultModelLabel = models.find((model) => model.id === defaultModelForEngine)?.label || defaultModelForEngine;
  const advancedRows = extraProfileEntries(draft.base);
  const usingProfiles = draft.defaultModel
    ? profileIdsUsingDefault(profiles, draft.engine, draft.defaultModel)
    : [];

  return (
    <>
      <header class="swb-page-head">
        <h2 class="swb-page-title">Profile</h2>
        <span class="swb-meta">{Object.keys(profiles).length} 个可调用配方</span>
        <div class="swb-page-actions">
          <button
            type="button"
            class="btn btn-sm"
            data-action="rescan"
            disabled={rescanState === 'busy'}
            title="重新扫描本机引擎的模型与思考等级"
            onClick={() => { void runRescan(); }}
          >
            {rescanState === 'busy' ? <span class="spinner spinner-12" aria-hidden="true" /> : <Icon name="refresh" />}
            {rescanState === 'busy'
              ? '正在扫描…'
              : rescanState === 'done'
                ? `发现 ${rescanCount} 个模型`
                : rescanState === 'failed'
                  ? '扫描失败'
                  : '重新扫描'}
          </button>
          <button type="button" class="btn btn-primary btn-sm" data-action="new-profile" onClick={requestNew}>
            <Icon name="plus" />
            新建
          </button>
        </div>
      </header>

      <div class="swb-split-body">
        <div class="swb-master" role="listbox" aria-label="Profile 列表">
          <div class="swb-master-tools">
            <label class="search-input">
              <Icon name="search" />
              <input
                type="search"
                value={filter}
                placeholder="搜索名称、ID 或引擎"
                aria-label="搜索 Profile"
                onInput={(event) => setFilter((event.currentTarget as HTMLInputElement).value)}
              />
            </label>
          </div>
          <div class="swb-master-count">共 {rows.length} 个</div>
          {error && (
            <div class="swb-load-error" role="alert">
              <Icon name="alert" />
              <span class="swb-load-error-text">{error}</span>
              <button type="button" class="btn btn-sm" onClick={onRetry}>
                <Icon name="refresh" />
                重试
              </button>
            </div>
          )}
          <div
            class="swb-master-list"
            onKeyDown={(event) => {
              if (event.key !== 'ArrowDown' && event.key !== 'ArrowUp') return;
              event.preventDefault();
              const index = rows.findIndex(([id]) => id === selectedId);
              const nextIndex = event.key === 'ArrowDown'
                ? Math.min(rows.length - 1, index + 1)
                : Math.max(0, index - 1);
              const nextId = rows[nextIndex]?.[0];
              if (nextId) requestSelect(nextId);
            }}
          >
            {rows.map(([id, recipe]) => {
              const selected = !draft.isNew && id === selectedId;
              const disabled = recipe.enabled === false;
              const unsaved = selected && dirty;
              return (
                <button
                  type="button"
                  key={id}
                  id={anchorId('profile', id)}
                  class={[
                    'swb-master-row',
                    disabled ? 'is-disabled' : '',
                  ].filter(Boolean).join(' ')}
                  role="option"
                  aria-selected={selected}
                  onClick={() => requestSelect(id)}
                >
                  <span class="swb-master-name">
                    <span class="swb-master-name-text">{String(recipe.name || id)}</span>
                    {unsaved && <span class="swb-badge is-warn">未保存</span>}
                    {disabled && <span class="swb-badge">已停用</span>}
                  </span>
                  <span class="swb-master-meta">
                    {id} · {String(recipe.engine || '—')}
                  </span>
                </button>
              );
            })}
            {!rows.length && (
              <div class="list-empty">
                还没有 Profile。
                <button type="button" class="btn btn-sm" data-action="empty-new" onClick={requestNew}>
                  新建第一个
                </button>
              </div>
            )}
          </div>
        </div>

        <div class="swb-detail">
          <div class="swb-detail-head">
            <div class="swb-detail-title">
              <span class="swb-detail-name">{draft.name || draft.id || '新建 Profile'}</span>
              <span class={draft.isNew ? 'swb-detail-sub' : 'swb-detail-sub is-mono'}>
                {draft.isNew ? '新 Profile · 保存后即可通过 MCP 调用' : draft.id}
              </span>
            </div>
            <Switch
              checked={draft.enabled}
              onChange={(checked) => update({ enabled: checked })}
              label="启用"
              title={draft.enabled ? '停用后主 Agent 无法再通过它派发' : '启用后主 Agent 可以派发到它'}
            />
            {!draft.isNew && (
              <>
                <button type="button" class="btn btn-sm" data-action="duplicate-profile" onClick={duplicate}>
                  <Icon name="copy" />
                  复制为新 Profile
                </button>
                <button
                  type="button"
                  class={armedDelete ? 'btn btn-sm btn-danger' : 'btn btn-sm btn-danger-text'}
                  data-action="delete-profile"
                  aria-live="polite"
                  onClick={() => {
                    if (armedDelete) {
                      void deleteProfile();
                      return;
                    }
                    armDelete();
                  }}
                  onBlur={() => setArmedDelete(false)}
                >
                  <Icon name="trash" />
                  {armedDelete ? '确认删除?' : '删除'}
                </button>
              </>
            )}
          </div>

          <div class="swb-detail-scroll">
            {pending && (
              <div class="swb-confirm-row" role="alertdialog" aria-label="放弃未保存的修改">
                <span class="swb-confirm-text">
                  {draft.isNew ? '当前 Profile 还没有保存' : '当前 Profile 有未保存的修改'}
                  ，切换后会丢失。
                </span>
                <button type="button" class="btn btn-sm" data-action="cancel-switch" onClick={() => setPending(null)}>
                  留在这里
                </button>
                <button type="button" class="btn btn-sm btn-danger-text" data-action="confirm-switch" onClick={confirmPending}>
                  继续切换
                </button>
              </div>
            )}

            <Card title="基本">
              <div class="form-grid">
                <Field label="显示名称" code="name" error={errors.name}>
                  <input
                    ref={nameRef}
                    type="text"
                    value={draft.name}
                    placeholder={draft.id || '例如 代码审查员'}
                    onInput={(event) => update({ name: (event.currentTarget as HTMLInputElement).value })}
                  />
                </Field>
                <Field
                  label="Profile ID"
                  code="id"
                  error={errors.id}
                  hint={draft.isNew ? '主 Agent 调用时使用的 agent_type，保存后不可修改。' : 'ID 创建后不可修改；需要改名时请用「复制为新 Profile」。'}
                >
                  <input
                    ref={idRef}
                    type="text"
                    class="mono-input"
                    value={draft.id}
                    readOnly={!draft.isNew}
                    spellcheck={false}
                    onInput={(event) => {
                      update({ id: (event.currentTarget as HTMLInputElement).value });
                      setErrors((prev) => ({ ...prev, id: undefined }));
                    }}
                  />
                </Field>
                <Field label="引擎" code="engine" error={errors.engine}>
                  <select
                    ref={engineRef}
                    value={draft.engine}
                    onChange={(event) => changeEngine((event.currentTarget as HTMLSelectElement).value)}
                  >
                    <option value="">选择引擎…</option>
                    {engineOptions.map((engine) => (
                      <option value={engine} key={engine}>
                        {engine} · {engineName(engine, engines)}
                      </option>
                    ))}
                  </select>
                </Field>
                <Field label="启动命令" code="command" error={errors.command}>
                  <input
                    ref={commandRef}
                    type="text"
                    class="mono-input"
                    value={draft.command}
                    placeholder={FALLBACK_COMMANDS[draft.engine] ?? '例如 claude.exe'}
                    spellcheck={false}
                    onInput={(event) => update({ command: (event.currentTarget as HTMLInputElement).value })}
                  />
                </Field>
                <Field
                  label="默认模型"
                  code="default_model"
                  error={errors.model}
                  hint={models.length ? '留空则继承该引擎的默认值。' : '该引擎没有模型探测结果，启动时不会注入模型参数。'}
                >
                  <select
                    value={draft.defaultModel}
                    disabled={!models.length}
                    onChange={(event) => update({ defaultModel: (event.currentTarget as HTMLSelectElement).value, defaultThinking: '' })}
                  >
                    <option value="">引擎默认（{defaultModelLabel || '自动'}）</option>
                    {models.map((model) => (
                      <option value={model.id} key={model.id} disabled={model.enabled === false}>
                        {model.label && model.label !== model.id ? `${model.label} (${model.id})` : model.id}
                        {model.enabled === false && '（已停用）'}
                      </option>
                    ))}
                  </select>
                </Field>
                <Field
                  label="默认思考等级"
                  code="default_thinking_level"
                  error={errors.thinking}
                  hint={thinkingLevels.length ? '按模型默认时由引擎决定。' : '该模型没有可选的思考等级。'}
                >
                  <select
                    value={draft.defaultThinking}
                    disabled={!thinkingLevels.length}
                    onChange={(event) => update({ defaultThinking: (event.currentTarget as HTMLSelectElement).value })}
                  >
                    <option value="">按模型默认</option>
                    {thinkingLevels.map((level) => (
                      <option value={level} key={level}>{level}</option>
                    ))}
                  </select>
                </Field>
                <Field label="何时调用" code="when_to_use" class="full" hint="写给主 Agent 的派发依据：一句话说清什么任务交给它。">
                  <textarea
                    rows={2}
                    value={draft.whenToUse}
                    onInput={(event) => update({ whenToUse: (event.currentTarget as HTMLTextAreaElement).value })}
                  />
                </Field>
                <Field label="说明" code="description" class="full" optional hint="会出现在路由指南里，帮助主 Agent 判断边界。">
                  <textarea
                    rows={2}
                    value={draft.description}
                    onInput={(event) => update({ description: (event.currentTarget as HTMLTextAreaElement).value })}
                  />
                </Field>
              </div>
              {usingProfiles.length > 0 && (
                <p class="swb-card-sub">
                  {usingProfiles.length} 个 Profile 把 <code title={draft.defaultModel}>{models.find((model) => model.id === draft.defaultModel)?.label || draft.defaultModel}</code> 设为默认模型。
                </p>
              )}
            </Card>

            <Card title="审批">
              <div class="swb-row">
                <Switch
                  checked={draft.bypassApprovals}
                  disabled={!approvalApplies}
                  onChange={(checked) => update({ bypassApprovals: checked })}
                  label="跳过高风险审批"
                  title={approvalApplies ? '打开后高风险操作直接执行' : '该引擎没有 Hub 注入的审批参数'}
                />
                <span class="swb-spacer" />
                {draft.bypassApprovals && <span class="swb-badge is-danger">高风险</span>}
              </div>
              <p class={approvalApplies ? 'field-help warn' : 'field-help'}>
                {approvalApplies
                  ? BYPASS_HELP
                  : `不适用：${draft.engine} 引擎没有 Hub 注入的审批参数，这个开关对它没有作用。`}
              </p>
            </Card>

            <details class="swb-adv">
              <summary>高级：参数、环境变量与启动细节</summary>
              <div class="swb-adv-body">
                <div class="form-grid">
                  <Field
                    label="参数"
                    code="args"
                    class="full"
                    error={errors.args}
                    hint="每行一个参数；模型与思考等级由 Hub 启动时注入，不要写在这里。"
                  >
                    <textarea
                      ref={argsRef}
                      rows={3}
                      class="mono-input"
                      value={draft.argsText}
                      spellcheck={false}
                      onInput={(event) => update({ argsText: (event.currentTarget as HTMLTextAreaElement).value })}
                    />
                  </Field>
                  <Field
                    label="环境变量"
                    code="env"
                    class="full"
                    error={errors.env}
                    hint="每行一个 KEY=VALUE，空行或 # 注释行忽略；启动面板传入的同名变量会覆盖这里。"
                  >
                    <textarea
                      ref={envRef}
                      rows={3}
                      class="mono-input"
                      value={draft.envText}
                      spellcheck={false}
                      onInput={(event) => update({ envText: (event.currentTarget as HTMLTextAreaElement).value })}
                    />
                  </Field>
                  {draft.engine === 'claude' && (
                    <Field label="配置目录" code="config_dir" class="full" hint="留空则使用 Claude 的默认配置目录。">
                      <input
                        type="text"
                        class="mono-input"
                        value={draft.configDir}
                        spellcheck={false}
                        onInput={(event) => update({ configDir: (event.currentTarget as HTMLInputElement).value })}
                      />
                    </Field>
                  )}
                  <Field label="任务传入方式" code="task_mode">
                    <select
                      value={draft.taskMode}
                      onChange={(event) => update({ taskMode: (event.currentTarget as HTMLSelectElement).value })}
                    >
                      {TASK_MODES.map((mode) => (
                        <option value={mode.value} key={mode.value || 'unset'}>{mode.label}</option>
                      ))}
                    </select>
                  </Field>
                  <Field label="启动等待（秒）" code="startup_delay_sec" error={errors.delay} hint="留空使用 Hub 默认的 2.5 秒。">
                    <input
                      ref={delayRef}
                      type="number"
                      step="0.5"
                      min="0"
                      value={draft.delayText}
                      onInput={(event) => update({ delayText: (event.currentTarget as HTMLInputElement).value })}
                    />
                  </Field>
                  <Field
                    label="提交键"
                    code="submit_key"
                    error={errors.submitKey}
                    hint={'默认 \\r（Enter）；支持 \\n、\\t 与 \\\\。'}
                  >
                    <input
                      type="text"
                      class="mono-input"
                      value={draft.submitKeyText}
                      spellcheck={false}
                      onInput={(event) => update({ submitKeyText: (event.currentTarget as HTMLInputElement).value })}
                    />
                  </Field>
                  <Field label="会话形式" code="kind" hint={KIND_ONLY_TUI_HELP}>
                    <input type="text" class="mono-input" value="tui" readOnly />
                  </Field>
                </div>

                {advancedRows.length > 0 && (
                  <div class="swb-adv-group">
                    <span class="swb-adv-title">其他已存字段（只读）</span>
                    <ReadonlyRows rows={advancedRows.map(([key, value]) => [key, formatValue(value)])} />
                  </div>
                )}

                <div class="swb-adv-group">
                  <span class="swb-adv-title">引擎自动识别信息（只读）</span>
                  <ReadonlyRows
                    rows={[
                      ['引擎', engines[draft.engine]?.name || draft.engine || '—'],
                      ['可执行文件', engines[draft.engine]?.binary || draft.command || '—'],
                      ['模型参数', engines[draft.engine]?.cli_flags_template?.model || '自动'],
                      ['思考等级参数', engines[draft.engine]?.cli_flags_template?.thinking_level
                        || engines[draft.engine]?.cli_flags_template?.thinking || '自动'],
                      ['已启用模型', `${models.filter((model) => model.enabled !== false).length} / ${models.length}`],
                    ]}
                  />
                </div>
                <p class="swb-env-hint">
                  默认工作目录 {data.defaultCwd || '（Hub 默认）'} · Hub 端口 {data.hubPort ?? '—'} ·
                  启动模板可用 {'{cwd}'} / {'{port}'}
                </p>
              </div>
            </details>
          </div>

          {(errorMessage || formError) && <FormError message={errorMessage || formError} />}

          <Foot
            dirty={dirty}
            saving={saving}
            saved={saved}
            blocker={formError && !dirty ? formError : null}
            hint={loading ? '正在刷新…' : '本页保存后立即生效'}
            onSave={() => { void save(); }}
            onRevert={revert}
          />
        </div>
      </div>
    </>
  );
}
