/**
 * Page 1 — `profiles`.
 *
 * A 240px master column (search + one row per profile) next to the detail editor. The draft is the
 * unit of work: it survives switching pages and is compared against the last confirmed profile. A new
 * profile can inherit a trusted template, or be written from scratch for any engine the owner has;
 * a profile the Hub marks `editable` shows every field the owner may change (command, directories,
 * environment, arguments, MCP servers, approval).
 */
import type { JSX } from 'preact';
import { useEffect, useMemo, useRef, useState } from 'preact/hooks';

import { Card, Field, Foot, FormError, Icon, Switch, errorText, useFlash } from './SettingsWorkbench';
import {
  anchorId,
  engineDefaultModel,
  engineModels,
  engineName,
  newProfileDraft,
  profileDraftFromRecipe,
  profileIdsUsingDefault,
  profilePayload,
  profileTemplates,
  sortProfileEntries,
  validateNewProfile,
  type EngineInfo,
  type LoadedSettings,
  type ProfileDraft,
  type ProfileFieldErrors,
  type ProfileRecipe,
  type SettingsPageProps,
} from './types';

export interface ProfilesPageData {
  profiles: Record<string, ProfileRecipe>;
  engines: Record<string, EngineInfo>;
  /** Whether this Hub can make and delete profiles. */
  canDerive: boolean;
  /** Whether the owner may edit every field of a profile here. */
  canEdit?: boolean;
}

export interface ProfilesPageProps extends SettingsPageProps<ProfilesPageData> {
  /** Re-runs discovery through the shell so every page sees the same fresh snapshot. */
  rescan: () => Promise<LoadedSettings | null>;
  /** Shell-level failure for this page (save/delete raised outside the form). */
  errorMessage: string | null;
}

type Pending = { kind: 'select'; id: string } | { kind: 'new' } | null;

const canonical = (draft: ProfileDraft): string => JSON.stringify(profilePayload(draft));

const LOCKED_NOTE = '引擎、启动命令、参数、环境变量和审批方式写在受信配置文件里，这里不能改。模型和思考等级留空时沿用配置文件里的值。';
const EDITABLE_NOTE = '这些字段保存在这个账号的 Hub 配置文件里；保存后对新会话生效，已归档的会话不受影响。';
const CANNOT_DERIVE = '当前 Hub 还不支持在这里新建 Profile';
const NO_ENGINE = '当前 Hub 还没有可用的引擎';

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
  } | null>(null);
  if (!initial.current) {
    const list = sortProfileEntries(data.profiles);
    const id = list[0]?.[0] ?? null;
    const draft = id ? profileDraftFromRecipe(id, data.profiles[id]) : newProfileDraft('', data.profiles);
    initial.current = { id, draft, baseline: canonical(draft) };
  }

  const [selectedId, setSelectedId] = useState<string | null>(initial.current.id);
  const selectedIdRef = useRef<string | null>(null);
  selectedIdRef.current = selectedId;

  const [draft, setDraft] = useState<ProfileDraft>(initial.current.draft);
  const draftRef = useRef(draft);
  draftRef.current = draft;

  const [baseline, setBaseline] = useState(initial.current.baseline);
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
  const templateRef = useRef<HTMLSelectElement | null>(null);
  const armTimer = useRef<number | null>(null);
  const flashTimer = useRef<number | null>(null);

  const engines = data.engines;
  const profiles = data.profiles;
  const { canDerive } = data;
  const canEdit = data.canEdit === true || Object.values(profiles).some((entry) => entry.editable === true);
  const dirty = useMemo(() => canonical(draft) !== baseline, [draft, baseline]);
  const dirtyRef = useRef(dirty);
  dirtyRef.current = dirty;

  // ---- seeding ---------------------------------------------------------------------

  const applyDraft = (next: ProfileDraft, seed = next): void => {
    setDraft(next);
    setBaseline(canonical(seed));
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
    applyDraft(profileDraftFromRecipe(id, recipe));
  };

  const startNew = (): void => {
    const templates = profileTemplates(dataRef.current.profiles);
    const own = templates.find(([, recipe]) => recipe.engine === draftRef.current.engine) ?? templates[0];
    setSelectedId(null);
    applyDraft(newProfileDraft(own?.[0] ?? '', dataRef.current.profiles));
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

  const save = async (): Promise<boolean> => {
    // Ctrl+S and the foot's button both land here: a second submit while one is in flight would
    // duplicate the write (and a 409 on a rename), so the save itself is single-flight.
    if (saving) return false;
    const current = draftRef.current;
    const payload = profilePayload(current);
    const found = validateNewProfile(current, dataRef.current.profiles);
    setErrors(found);
    const problem = Object.values(found).find(Boolean) ?? null;
    setFormError(problem);
    if (problem) {
      bridge.fail(problem);
      if (found.template) templateRef.current?.focus();
      else if (found.id) idRef.current?.focus();
      return false;
    }
    setSaving(true);
    bridge.clearError();
    try {
      const saved = await ports.saveProfile(payload, { createOnly: current.isNew });
      const next = profileDraftFromRecipe(payload.id, saved);
      setSelectedId(payload.id);
      selectedIdRef.current = payload.id;
      setDraft(next);
      setBaseline(canonical(next));
      setErrors({});
      setFormError(null);
      flashSaved();
      bridge.announce(`Profile「${next.name || next.id}」已保存`);
      seedForced.current = true;
      await bridge.refresh();
      return true;
    } catch (failure) {
      const message = errorText(failure);
      if ((failure as { code?: unknown } | null)?.code === 'profile_exists') {
        setErrors((prev) => ({ ...prev, id: message }));
        idRef.current?.focus();
      }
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
    if (current.isNew) startNew();
    else selectId(current.id);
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
    startNew();
  };

  const confirmPending = (): void => {
    if (!pending) return;
    if (pending.kind === 'select') selectId(pending.id);
    else startNew();
    setPending(null);
  };

  // ---- header actions --------------------------------------------------------------

  const runRescan = async (): Promise<void> => {
    if (rescanState === 'busy') return;
    setRescanState('busy');
    if (flashTimer.current !== null) clearTimeout(flashTimer.current);
    try {
      const next = await rescan();
      if (!next) throw new Error('not loaded');
      const count = new Set(Object.values(next.engines).flatMap((info) => engineModels('', { '': info }).map((model) => model.id))).size;
      setRescanCount(count);
      setRescanState('done');
      bridge.announce(`已重新扫描：发现 ${count} 个模型`);
    } catch {
      setRescanState('failed');
      bridge.fail('扫描失败，请稍后重试');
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
    // A trusted template can seed a copy; an owner-editable profile is copied field for field instead.
    const template = !current.editable && profileTemplates(dataRef.current.profiles)
      .some(([own]) => own === (current.template || current.id)) ? current.template || current.id : '';
    const next: ProfileDraft = {
      ...current, isNew: true, editable: true, id, template, name: current.name ? `${current.name} 副本` : '',
    };
    if (!template) next.engine = current.engine;
    setSelectedId(null);
    applyDraft(next, newProfileDraft(template, dataRef.current.profiles));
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
      if (ports.onUndoDeleteProfile && recipe) ports.onUndoDeleteProfile({ recipe, name });
      else bridge.announce(`已删除 ${name}`);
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

  const templates = useMemo(() => profileTemplates(profiles), [profiles]);
  const recipe: ProfileRecipe | undefined = draft.isNew ? undefined : profiles[draft.id];
  const models = engineModels(draft.engine, engines);
  const defaultModelForEngine = engineDefaultModel(draft.engine, engines);
  const defaultModelLabel = models.find((model) => model.id === defaultModelForEngine)?.label || defaultModelForEngine;
  const usingProfiles = draft.defaultModel
    ? profileIdsUsingDefault(profiles, draft.engine, draft.defaultModel)
    : [];
  const engineIds = useMemo(() => Object.keys(engines).sort((a, b) => engineName(a, engines).localeCompare(engineName(b, engines), 'zh-CN')), [engines]);
  const canCreate = canEdit ? engineIds.length > 0 || templates.length > 0 : canDerive && templates.length > 0;
  const canDuplicate = canDerive || canEdit;
  // New Hubs say directly whether the row may be deleted; older ones only allowed derived profiles.
  const canDelete = Boolean(recipe && (typeof recipe.removable === 'boolean' ? recipe.removable : Boolean(recipe.template)));
  // A profile made from a template inherits the trusted file's fields; its own fields open once the
  // profile is the account's (editable), or when a new profile is written from scratch.
  const showAdvanced = canEdit && (draft.isNew ? !draft.template : recipe?.editable === true);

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
            title="重新读取引擎和模型"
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
          <button type="button" class="btn btn-primary btn-sm" data-action="new-profile"
            disabled={!canCreate}
            title={!canCreate ? (!canEdit && !canDerive ? CANNOT_DERIVE : NO_ENGINE) : undefined} onClick={requestNew}>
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
                {filter.trim() ? '没有匹配的 Profile。' : '还没有 Profile。请新建一个，或在受信配置文件里添加。'}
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
                <button type="button" class="btn btn-sm" data-action="duplicate-profile"
                  disabled={!canDuplicate} title={canDuplicate ? undefined : CANNOT_DERIVE} onClick={duplicate}>
                  <Icon name="copy" />
                  复制为新 Profile
                </button>
                {canDelete && <button
                  type="button"
                  class={armedDelete ? 'btn btn-sm btn-danger' : 'btn btn-sm btn-danger-text'}
                  data-action="delete-profile"
                  title="删除后这个 ID 不能再用。已归档的会话不受影响"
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
                </button>}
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

            <p class="swb-inline-note">{canEdit ? EDITABLE_NOTE : LOCKED_NOTE}</p>
            {recipe?.unavailable && (
              <p class="swb-inline-note is-warn">当前不能启动：{recipe.unavailable}</p>
            )}
            <Card title="基本">
              <div class="form-grid">
                <Field label="显示名称" code="name">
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
                  hint={draft.isNew ? '主 Agent 调用时使用的 agent_type，保存后不可修改，删除后也不能再用。' : 'ID 创建后不可修改；需要改名时请用「复制为新 Profile」。'}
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
                {draft.isNew ? (
                  <Field label="模板" code="template" error={errors.template}
                    hint="沿用模板的启动命令和审批方式；也可以不用模板，直接为任意引擎新建。">
                    <select
                      ref={templateRef}
                      value={draft.template}
                      onChange={(event) => {
                        const template = event.currentTarget.value;
                        update({ template, engine: profiles[template]?.engine ?? '', defaultModel: '', defaultThinking: '' });
                        setErrors((prev) => ({ ...prev, template: undefined, engine: undefined }));
                      }}
                    >
                      <option value="">不使用模板（直接选择引擎）</option>
                      {templates.map(([id, { name, engine }]) => (
                        <option value={id} key={id}>{name || id} · {engineName(engine, engines)}</option>
                      ))}
                    </select>
                  </Field>
                ) : (
                  <Field label="引擎" code="engine"
                    hint={recipe?.template ? `由「${profiles[recipe.template]?.name || recipe.template}」派生。` : undefined}>
                    <input type="text" value={engineName(draft.engine, engines)} readOnly />
                  </Field>
                )}
                {draft.isNew && !draft.template && (
                  <Field label="引擎" code="engine" error={errors.engine} hint="从这个引擎的模型目录里选择默认模型。">
                    <select
                      value={draft.engine}
                      onChange={(event) => update({ engine: event.currentTarget.value, defaultModel: '', defaultThinking: '' })}
                    >
                      <option value="">选择引擎…</option>
                      {engineIds.map((id) => (
                        <option value={id} key={id}>{engineName(id, engines)}</option>
                      ))}
                    </select>
                  </Field>
                )}
                <Field
                  label="默认模型"
                  code="default_model"
                  hint="留空则沿用配置文件或引擎的默认值。"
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
                  hint="小写英文，例如 high。Hub 不检查模型是否支持。"
                >
                  <input
                    type="text"
                    value={draft.defaultThinking}
                    placeholder="按配置文件"
                    spellcheck={false}
                    onInput={(event) => update({ defaultThinking: event.currentTarget.value })}
                  />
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

            {showAdvanced && (
              <>
                <Card title="审批">
                  <div class="form-grid">
                    <Field label="跳过审批" code="bypass_approvals" class="full"
                      hint="打开后这个 Profile 的高风险操作会直接执行，不再询问。">
                      <Switch
                        checked={draft.bypassApprovals}
                        onChange={(checked) => update({ bypassApprovals: checked })}
                        label="跳过审批（bypass_approvals）"
                      />
                    </Field>
                  </div>
                </Card>

                <Card title="启动与命令">
                  <div class="form-grid">
                    <Field label="可执行文件" code="executable" error={errors.executable}
                      hint={draft.isNew && !draft.template ? '引擎的启动命令或可执行文件路径。' : '留空沿用配置文件里的值。'}>
                      <input
                        type="text"
                        class="mono-input"
                        value={draft.executable}
                        spellcheck={false}
                        placeholder={draft.isNew && !draft.template ? '例如 codex' : '按配置文件'}
                        onInput={(event) => update({ executable: event.currentTarget.value })}
                      />
                    </Field>
                    <Field label="工作目录" code="cwd" error={errors.cwd}
                      hint={draft.isNew && !draft.template ? '新会话的默认目录。' : '留空沿用配置文件里的值。'}>
                      <input
                        type="text"
                        class="mono-input"
                        value={draft.cwd}
                        spellcheck={false}
                        placeholder={draft.isNew && !draft.template ? '例如 ~/work 或项目目录' : '按配置文件'}
                        onInput={(event) => update({ cwd: event.currentTarget.value })}
                      />
                    </Field>
                    <Field label="主目录" code="home" hint="引擎的登录目录；留空沿用配置文件或默认目录。">
                      <input
                        type="text"
                        class="mono-input"
                        value={draft.home}
                        spellcheck={false}
                        placeholder="按配置文件"
                        onInput={(event) => update({ home: event.currentTarget.value })}
                      />
                    </Field>
                    <Field label="并发上限" code="max_concurrency" error={errors.maxConcurrency} hint="同时最多跑几个会话；留空不限。">
                      <input
                        type="text"
                        inputMode="numeric"
                        value={draft.maxConcurrency}
                        placeholder="不限"
                        onInput={(event) => update({ maxConcurrency: event.currentTarget.value })}
                      />
                    </Field>
                    <Field label="回环代理" code="loopback_proxy" error={errors.loopbackProxy}
                      hint="只接受 http://127.0.0.1:端口；留空沿用配置文件。">
                      <input
                        type="text"
                        class="mono-input"
                        value={draft.loopbackProxy}
                        spellcheck={false}
                        placeholder="按配置文件"
                        onInput={(event) => update({ loopbackProxy: event.currentTarget.value })}
                      />
                    </Field>
                  </div>
                </Card>

                <Card title="高级">
                  <div class="form-grid">
                    <Field label="额外可读目录" code="roots" class="full" optional hint="每行一个目录路径。">
                      <textarea
                        rows={2}
                        class="mono-input"
                        value={draft.roots}
                        spellcheck={false}
                        onInput={(event) => update({ roots: (event.currentTarget as HTMLTextAreaElement).value })}
                      />
                    </Field>
                    <Field label="环境变量" code="env" class="full" optional error={errors.env} hint="每行一个 KEY=VALUE。">
                      <textarea
                        rows={3}
                        class="mono-input"
                        value={draft.env}
                        spellcheck={false}
                        onInput={(event) => update({ env: (event.currentTarget as HTMLTextAreaElement).value })}
                      />
                    </Field>
                    <Field label="启动参数" code="args" class="full" optional hint="每行一个参数，按顺序追加到启动命令后。">
                      <textarea
                        rows={2}
                        class="mono-input"
                        value={draft.args}
                        spellcheck={false}
                        onInput={(event) => update({ args: (event.currentTarget as HTMLTextAreaElement).value })}
                      />
                    </Field>
                    <Field label="可用模型" code="models" class="full" optional hint="每行或逗号分隔一个模型 ID；留空沿用配置文件。">
                      <textarea
                        rows={2}
                        class="mono-input"
                        value={draft.models}
                        spellcheck={false}
                        onInput={(event) => update({ models: (event.currentTarget as HTMLTextAreaElement).value })}
                      />
                    </Field>
                    <Field label="MCP 服务器" code="mcp_servers" class="full" optional error={errors.mcpServers}
                      hint='JSON 对象，例如 {"fs":{"command":"npx","args":["-y","@modelcontextprotocol/server-filesystem"]}}；也支持 url 接入。'>
                      <textarea
                        rows={4}
                        class="mono-input"
                        value={draft.mcpServers}
                        spellcheck={false}
                        onInput={(event) => update({ mcpServers: (event.currentTarget as HTMLTextAreaElement).value })}
                      />
                    </Field>
                  </div>
                </Card>
              </>
            )}

            {(draft.bypassApprovals || recipe?.bypass_approvals) && <p class="swb-inline-note is-warn">这个 Profile 跳过审批，高风险操作会直接执行。</p>}
          </div>

          {(errorMessage || formError) && <FormError message={errorMessage || formError} />}

          <Foot
            dirty={dirty}
            saving={saving}
            saved={saved}
            blocker={formError && !dirty ? formError : null}
            hint={loading ? '正在刷新…' : '保存后对新会话生效'}
            onSave={() => { void save(); }}
            onRevert={revert}
          />
        </div>
      </div>
    </>
  );
}
