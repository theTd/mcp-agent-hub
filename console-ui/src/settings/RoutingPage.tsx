/**
 * Page 4 — `routing`.
 *
 * Two things the main agent actually reads: the free-form global instructions and the idle timeout,
 * plus the guide the Hub renders from every profile (`GET /api/profiles` →
 * `routing_guide_markdown`). The guide is not editable here — it is generated — so it is shown as a
 * code block with a copy button, and it refreshes after each save.
 *
 * When the server exposes routing presets (`data.routing.presets`), the same page becomes a
 * master/detail editor: the left list selects/edits/reorders presets without activating them, the
 * right editor changes name, description and rules, and the generated guide always names the
 * currently active preset. Without `presets` the original single-guide page renders unchanged.
 */
import type { JSX } from 'preact';
import { useEffect, useMemo, useRef, useState } from 'preact/hooks';

import { exportPreset, importPreset, modelChecks } from './preset-tools';
import { RoutePolicy } from './RoutePolicy';
import { PresetDiff } from './PresetDiff';
import './RoutingPresets.css';
import { Card, Field, Foot, FormError, Icon, copyText, errorText, useFlash } from './SettingsWorkbench';
import {
  parseTimeoutInput,
  type PresetAction,
  type PresetState,
  type RoutingGuideState,
  type RoutingGuideUpdate,
  type RoutingPreset,
  type SettingsPageProps,
} from './types';

export interface RoutingPageData {
  engines?: Record<string, import('./types').EngineInfo>;
  routing: RoutingGuideState;
}

export interface RoutingPageProps extends SettingsPageProps<RoutingPageData> {
  errorMessage: string | null;
}

const GUIDE_PREVIEW_LINES = 24;

/** `presets` present → preset editor; absent → legacy single-guide editor. */
export function RoutingPage(props: RoutingPageProps): JSX.Element {
  const presets = props.data.routing.presets;
  if (presets) return <RoutingPresetsPage {...props} presets={presets} />;
  return <LegacyRoutingPage {...props} />;
}

// ------------------------------------------------------------------------- legacy (no presets)

function LegacyRoutingPage({
  data, loading, error, onRetry, anchor, ports, bridge, errorMessage,
}: RoutingPageProps): JSX.Element {
  const dataRef = useRef(data);
  dataRef.current = data;

  const [instructions, setInstructions] = useState(data.routing.global_routing_instructions ?? '');
  const [timeoutText, setTimeoutText] = useState(String(data.routing.subagent_idle_timeout_minutes ?? 0));
  const [baseline, setBaseline] = useState(() => JSON.stringify({
    text: data.routing.global_routing_instructions ?? '',
    timeout: String(data.routing.subagent_idle_timeout_minutes ?? 0),
  }));
  const [timeoutError, setTimeoutError] = useState<string | null>(null);
  const [formError, setFormError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [saved, flashSaved] = useFlash();
  const [copied, flashCopied] = useFlash(1200);
  const [expanded, setExpanded] = useState(false);

  const saveRef = useRef<() => Promise<boolean>>(() => Promise.resolve(false));
  const revertRef = useRef<() => void>(() => undefined);
  const seededData = useRef(data);
  const seededDiscard = useRef(bridge.discardSignal);

  const seedFrom = (routing: RoutingGuideState): void => {
    setInstructions(routing.global_routing_instructions ?? '');
    setTimeoutText(String(routing.subagent_idle_timeout_minutes ?? 0));
    setBaseline(JSON.stringify({
      text: routing.global_routing_instructions ?? '',
      timeout: String(routing.subagent_idle_timeout_minutes ?? 0),
    }));
    setTimeoutError(null);
    setFormError(null);
    bridge.clearError();
  };

  const canonicalNow = JSON.stringify({ text: instructions, timeout: timeoutText.trim() });
  const dirty = canonicalNow !== baseline;
  const dirtyRef = useRef(dirty);
  dirtyRef.current = dirty;

  useEffect(() => {
    const discarded = bridge.discardSignal !== seededDiscard.current;
    if (seededData.current === data && !discarded) return;
    seededData.current = data;
    seededDiscard.current = bridge.discardSignal;
    // A refresh (5 s poll, rescan, another page's save) must not overwrite what is being typed.
    if (!discarded && dirtyRef.current) return;
    seedFrom(dataRef.current.routing);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [data, bridge.discardSignal]);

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

  const save = async (): Promise<boolean> => {
    if (saving) return false;
    const parsed = parseTimeoutInput(timeoutText);
    if (parsed.error) {
      setTimeoutError(parsed.error);
      setFormError(parsed.error);
      bridge.fail(parsed.error);
      return false;
    }
    const payload: RoutingGuideUpdate = {
      global_routing_instructions: instructions,
      subagent_idle_timeout_minutes: parsed.value ?? 0,
    };
    setSaving(true);
    bridge.clearError();
    try {
      await ports.saveRoutingGuide(payload);
      setBaseline(JSON.stringify({ text: instructions, timeout: String(payload.subagent_idle_timeout_minutes) }));
      setTimeoutError(null);
      setFormError(null);
      flashSaved();
      bridge.announce('路由指南已保存');
      await bridge.refresh();
      return true;
    } catch (failure) {
      const message = errorText(failure);
      setFormError(message);
      bridge.fail(message);
      return false;
    } finally {
      setSaving(false);
    }
  };
  saveRef.current = save;

  const revert = (): void => seedFrom(dataRef.current.routing);
  revertRef.current = revert;

  const guide = data.routing.routing_guide_markdown ?? '';
  const lines = useMemo(() => guide.split('\n'), [guide]);
  const preview = expanded ? guide : lines.slice(0, GUIDE_PREVIEW_LINES).join('\n');
  const truncated = lines.length > GUIDE_PREVIEW_LINES;
  const guideClasses = [
    'swb-guide',
    dirty ? 'is-stale' : '',
    expanded ? 'is-expanded' : '',
  ].filter(Boolean).join(' ');

  const copyGuide = async (): Promise<void> => {
    const ok = await copyText(guide);
    if (ok) {
      flashCopied();
      bridge.announce('路由指南已复制');
    } else {
      bridge.fail('复制失败：浏览器没有授予剪贴板权限');
    }
  };

  const instructionsLength = instructions.trim().length;

  return (
    <>
      <header class="swb-page-head">
        <h2 class="swb-page-title">路由指南</h2>
        <span class="swb-meta">主 Agent 派发前会读到这里的内容</span>
      </header>

      <div class="swb-scroll">
        {error && !guide && (
          <div class="swb-load-error" role="alert">
            <Icon name="alert" />
            <span class="swb-load-error-text">{error}</span>
            <button type="button" class="btn btn-sm" onClick={onRetry}>
              <Icon name="refresh" />
              重试
            </button>
          </div>
        )}

        <Card
          title="全局指令"
          sub="写给主 Agent 的通用规则：怎么挑 Profile、什么时候并行、什么情况下先问人。"
        >
          <Field
            label="全局路由指令"
            code="global_routing_instructions"
            hint={`${instructionsLength} 字 · 会拼进下面生成的指南；留空则只有 Profile 清单。`}
          >
            <textarea
              class="swb-textarea"
              rows={7}
              value={instructions}
              placeholder="例如：涉及前端样式的任务交给 ui-eng；两个以上独立子任务才并行；改动超过 3 个文件先拆步。"
              onInput={(event) => {
                setInstructions((event.currentTarget as HTMLTextAreaElement).value);
                setFormError(null);
                bridge.clearError();
              }}
            />
          </Field>
        </Card>

        <Card title="子 Agent 空闲超时" sub="一个子 Agent 多久没有新输出就收掉，避免会话堆积。">
          <div class="swb-row">
            <Field
              label="空闲超时（分钟）"
              code="subagent_idle_timeout_minutes"
              error={timeoutError}
              hint="填 0 表示永不自动关闭。"
            >
              <input
                type="number"
                min="0"
                step="1"
                value={timeoutText}
                onInput={(event) => {
                  setTimeoutText((event.currentTarget as HTMLInputElement).value);
                  setTimeoutError(null);
                  setFormError(null);
                  bridge.clearError();
                }}
              />
            </Field>
            <span class="swb-spacer" />
            <span class="swb-meta">
              {timeoutText.trim() === '0' ? '当前：不自动关闭' : `当前保存值：${data.routing.subagent_idle_timeout_minutes ?? 0} 分钟`}
            </span>
          </div>
        </Card>

        <Card
          title="生成的指南"
          sub="由 Hub 按当前 Profile 与全局指令实时渲染，只读。"
          actions={(
            <>
              {truncated && (
                <button type="button" class="btn btn-sm btn-ghost" onClick={() => setExpanded((value) => !value)}>
                  {expanded ? '收起' : `展开全部 ${lines.length} 行`}
                </button>
              )}
              <button
                type="button"
                class={copied ? 'btn btn-sm is-copied' : 'btn btn-sm'}
                data-action="copy-guide"
                disabled={!guide}
                onClick={() => { void copyGuide(); }}
              >
                <Icon name={copied ? 'check' : 'copy'} />
                {copied ? '已复制' : '复制'}
              </button>
            </>
          )}
        >
          {guide ? (
            <div class={guideClasses}>
              <pre>{preview}</pre>
            </div>
          ) : (
            <div class="list-empty">还没有可展示的指南：先保存至少一个启用的 Profile。</div>
          )}
          {loading && <p class="field-help">正在重新生成…</p>}
          {anchor === 'guide' && <span id="guide" />}
        </Card>
      </div>

      {(errorMessage || formError) && <FormError message={errorMessage || formError} />}

      <Foot
        dirty={dirty}
        saving={saving}
        saved={saved}
        hint="保存后会重新渲染下面的指南"
        onSave={() => { void save(); }}
        onRevert={revert}
      />
    </>
  );
}

// ------------------------------------------------------------------------------- presets

interface PresetDraft {
  isNew: boolean;
  id: string;
  name: string;
  description: string;
  instructions: string;
  timeoutText: string;
  /** Preset row version captured when editing started (0 for a new preset). */
  baseVersion: number;
  /** Collection revision captured when editing started. */
  startRevision: number;
  /** Timeout captured when editing started. */
  startTimeout: number;
}

type PresetDraftSeed = Partial<Pick<PresetDraft, 'name' | 'description' | 'instructions' | 'timeoutText'>>;

type PendingSwitch = { kind: 'select'; id: string } | { kind: 'new' };

function snapshotTimeout(routing: RoutingGuideState): number {
  const value = routing.subagent_idle_timeout_minutes;
  return typeof value === 'number' && Number.isFinite(value) ? value : 0;
}

function canonicalPresetDraft(draft: PresetDraft): string {
  return JSON.stringify({
    name: draft.name,
    description: draft.description,
    instructions: draft.instructions,
    timeout: draft.timeoutText.trim(),
  });
}

function draftFromPreset(item: RoutingPreset, routing: RoutingGuideState, presets: PresetState): PresetDraft {
  const timeout = snapshotTimeout(routing);
  return {
    isNew: false,
    id: item.id,
    name: String(item.name ?? ''),
    description: String(item.description ?? ''),
    instructions: String(item.instructions ?? ''),
    timeoutText: String(timeout),
    baseVersion: typeof item.version === 'number' ? item.version : 0,
    startRevision: typeof presets.revision === 'number' ? presets.revision : 0,
    startTimeout: timeout,
  };
}

function newPresetDraft(
  routing: RoutingGuideState,
  presets: PresetState,
  seed: PresetDraftSeed = {},
): PresetDraft {
  const timeout = snapshotTimeout(routing);
  return {
    isNew: true,
    id: '',
    name: seed.name ?? '',
    description: seed.description ?? '',
    instructions: seed.instructions ?? '',
    timeoutText: seed.timeoutText ?? String(timeout),
    baseVersion: 0,
    startRevision: typeof presets.revision === 'number' ? presets.revision : 0,
    startTimeout: timeout,
  };
}

interface InitialPresetState {
  id: string | null;
  draft: PresetDraft;
  baseline: string;
}

function initialPresetState(presets: PresetState, routing: RoutingGuideState): InitialPresetState {
  const items = Array.isArray(presets.items) ? presets.items : [];
  const active = presets.active ? items.find((item) => item.id === presets.active) : undefined;
  const pick = active ?? items[0];
  if (pick) {
    const draft = draftFromPreset(pick, routing, presets);
    return { id: pick.id, draft, baseline: canonicalPresetDraft(draft) };
  }
  return { id: null, draft: newPresetDraft(routing, presets), baseline: '' };
}

interface RoutingPresetsPageProps extends RoutingPageProps {
  presets: PresetState;
}

function RoutingPresetsPage({
  data, loading, error, onRetry, anchor, ports, bridge, errorMessage, presets,
}: RoutingPresetsPageProps): JSX.Element {
  const dataRef = useRef(data);
  dataRef.current = data;

  const initial = useRef<InitialPresetState | null>(null);
  if (!initial.current) initial.current = initialPresetState(presets, data.routing);

  const [selectedId, setSelectedId] = useState<string | null>(initial.current.id);
  const selectedIdRef = useRef<string | null>(selectedId);
  selectedIdRef.current = selectedId;

  const [draft, setDraft] = useState<PresetDraft>(initial.current.draft);
  const draftRef = useRef(draft);
  draftRef.current = draft;

  const [baseline, setBaseline] = useState(initial.current.baseline);
  const [nameError, setNameError] = useState<string | null>(null);
  const [timeoutError, setTimeoutError] = useState<string | null>(null);
  const [formError, setFormError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [actionBusy, setActionBusy] = useState<'delete' | 'order' | null>(null);
  const [saved, flashSaved] = useFlash();
  const [copied, flashCopied] = useFlash(1200);
  const [expanded, setExpanded] = useState(false);
  const [armedDelete, setArmedDelete] = useState(false);
  const [pending, setPending] = useState<PendingSwitch | null>(null);
  const [dragId, setDragId] = useState<string | null>(null);
  const [dragOverId, setDragOverId] = useState<string | null>(null);

  const saveRef = useRef<() => Promise<boolean>>(() => Promise.resolve(false));
  const revertRef = useRef<() => void>(() => undefined);
  const seededData = useRef(data);
  const seededDiscard = useRef(bridge.discardSignal);
  const seedForced = useRef(false);
  const pendingNew = useRef<string | null>(null);
  const dragIdRef = useRef<string | null>(null);
  const armTimer = useRef<number | undefined>(undefined);
  const nameRef = useRef<HTMLInputElement | null>(null);

  const canonicalNow = canonicalPresetDraft(draft);
  // An empty draft on a Hub without presets is nothing to lose.
  const dirty = draft.isNew ? Boolean(presets.items.length || draft.name || draft.instructions) : canonicalNow !== baseline;
  const dirtyRef = useRef(dirty);
  dirtyRef.current = dirty;

  const applySeed = (next: PresetDraft, nextBaseline: string, nextId: string | null): void => {
    draftRef.current = next;
    selectedIdRef.current = nextId;
    seedForced.current = false;
    setSelectedId(nextId);
    setDraft(next);
    setBaseline(nextBaseline);
    setNameError(null);
    setTimeoutError(null);
    setFormError(null);
    setArmedDelete(false);
    setPending(null);
    bridge.clearError();
  };

  const selectExisting = (id: string): void => {
    const routing = dataRef.current.routing;
    const snapshot = routing.presets;
    const item = snapshot?.items?.find((entry) => entry.id === id);
    if (!snapshot || !item) return;
    const next = draftFromPreset(item, routing, snapshot);
    applySeed(next, canonicalPresetDraft(next), id);
  };

  const startNew = (seed: PresetDraftSeed = {}): void => {
    const routing = dataRef.current.routing;
    const snapshot = routing.presets;
    if (!snapshot) return;
    const next = newPresetDraft(routing, snapshot, seed);
    applySeed(next, '', null);
  };

  useEffect(() => {
    const discarded = bridge.discardSignal !== seededDiscard.current;
    if (seededData.current === data && !discarded) return;
    seededData.current = data;
    seededDiscard.current = bridge.discardSignal;
    const forced = seedForced.current;
    seedForced.current = false;
    // A polling refresh must not overwrite a dirty draft; own saves, a discard or a clean page re-seed.
    if (!discarded && !forced && dirtyRef.current) return;
    const routing = dataRef.current.routing;
    const snapshot = routing.presets;
    if (!snapshot) return;
    const items = Array.isArray(snapshot.items) ? snapshot.items : [];

    if (pendingNew.current) {
      const createdName = pendingNew.current;
      pendingNew.current = null;
      const created = items.find((item) => item.name === createdName);
      if (created) {
        const next = draftFromPreset(created, routing, snapshot);
        applySeed(next, canonicalPresetDraft(next), created.id);
        return;
      }
    }

    const wantedId = selectedIdRef.current;
    const kept = wantedId ? items.find((item) => item.id === wantedId) : undefined;
    const active = snapshot.active ? items.find((item) => item.id === snapshot.active) : undefined;
    const pick = kept ?? active ?? items[0];
    if (pick) {
      const next = draftFromPreset(pick, routing, snapshot);
      applySeed(next, canonicalPresetDraft(next), pick.id);
    } else {
      const next = newPresetDraft(routing, snapshot);
      applySeed(next, '', null);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [data, bridge.discardSignal]);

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
    clearTimeout(armTimer.current);
  }, []);

  const updateDraft = (patch: Partial<PresetDraft>): void => {
    const next = { ...draftRef.current, ...patch };
    draftRef.current = next;
    setDraft(next);
    // Typing after a save outranks the refresh that save asked for: keep the new keystrokes.
    seedForced.current = false;
    setFormError(null);
    setArmedDelete(false);
    bridge.clearError();
  };

  const save = async (activate: boolean): Promise<boolean> => {
    if (saving) return false;
    const current = draftRef.current;
    const parsed = parseTimeoutInput(current.timeoutText);
    const trimmedName = current.name.trim();
    if (!trimmedName) {
      setNameError('请填写预设名称');
      setFormError('请填写预设名称');
      if (parsed.error) setTimeoutError(parsed.error);
      bridge.fail('请填写预设名称');
      return false;
    }
    if (parsed.error) {
      setTimeoutError(parsed.error);
      setFormError(parsed.error);
      bridge.fail(parsed.error);
      return false;
    }
    const snapshot = dataRef.current.routing.presets;
    if (!snapshot) return false;
    const action: PresetAction = {
      op: 'save',
      id: current.isNew ? '' : current.id,
      name: trimmedName,
      description: current.description.trim(),
      expected: current.isNew ? 0 : current.baseVersion,
      activate,
      revision: current.startRevision,
      expected_timeout: current.startTimeout,
    };
    const payload: RoutingGuideUpdate = {
      global_routing_instructions: current.instructions,
      subagent_idle_timeout_minutes: parsed.value ?? 0,
      preset_action: action,
    };
    setSaving(true);
    bridge.clearError();
    try {
      await ports.saveRoutingGuide(payload);
      setNameError(null);
      setTimeoutError(null);
      setFormError(null);
      setArmedDelete(false);
      if (current.isNew) {
        pendingNew.current = trimmedName;
      } else {
        selectedIdRef.current = current.id;
        setSelectedId(current.id);
        setBaseline(canonicalPresetDraft(current));
      }
      seedForced.current = true;
      flashSaved();
      bridge.announce(activate ? `预设「${trimmedName}」已保存并启用` : `预设「${trimmedName}」已保存`);
      await bridge.refresh();
      return true;
    } catch (failure) {
      pendingNew.current = null;
      const message = errorText(failure);
      setFormError(message);
      bridge.fail(message);
      return false;
    } finally {
      setSaving(false);
    }
  };
  saveRef.current = () => save(false);

  const revert = (): void => {
    const routing = dataRef.current.routing;
    const snapshot = routing.presets;
    if (!snapshot) return;
    const current = draftRef.current;
    if (!current.isNew) {
      const item = (snapshot.items ?? []).find((entry) => entry.id === current.id);
      if (item) {
        const next = draftFromPreset(item, routing, snapshot);
        applySeed(next, canonicalPresetDraft(next), item.id);
        return;
      }
    }
    const next = newPresetDraft(routing, snapshot);
    applySeed(next, '', null);
  };
  revertRef.current = revert;

  const requestSelect = (id: string): void => {
    if (id === selectedIdRef.current && !draftRef.current.isNew) return;
    const snapshot = dataRef.current.routing.presets;
    if (!snapshot || !(snapshot.items ?? []).some((item) => item.id === id)) return;
    if (dirtyRef.current) {
      setPending({ kind: 'select', id });
      return;
    }
    selectExisting(id);
  };

  const requestNew = (): void => {
    if (dirtyRef.current) {
      setPending({ kind: 'new' });
      return;
    }
    startNew();
  };

  const confirmPending = (): void => {
    const target = pending;
    setPending(null);
    if (!target) return;
    if (target.kind === 'select') selectExisting(target.id);
    else startNew();
  };

  const duplicateSelected = (): void => {
    const current = draftRef.current;
    const baseName = current.name.trim() || '未命名';
    startNew({
      name: `${baseName} 副本`,
      description: current.description,
      instructions: current.instructions,
      timeoutText: current.timeoutText,
    });
  };

  const armDelete = (): void => {
    clearTimeout(armTimer.current);
    setArmedDelete(true);
    armTimer.current = setTimeout(() => setArmedDelete(false), 4000) as unknown as number;
  };

  const deleteSelected = async (): Promise<void> => {
    if (saving || actionBusy !== null) return;
    const current = draftRef.current;
    const routing = dataRef.current.routing;
    const snapshot = routing.presets;
    if (!snapshot || current.isNew) return;
    // The active preset can never be deleted, even if a stale control was clicked.
    if (current.id === snapshot.active) return;
    setArmedDelete(false);
    clearTimeout(armTimer.current);
    armTimer.current = undefined;
    const deletedName = current.name.trim() || current.id;
    const payload: RoutingGuideUpdate = {
      preset_action: { op: 'delete', id: current.id, version: snapshot.version },
    };
    setActionBusy('delete');
    bridge.clearError();
    try {
      await ports.saveRoutingGuide(payload);
      const remaining = (snapshot.items ?? []).filter((item) => item.id !== current.id);
      const fallback = remaining.find((item) => item.id === snapshot.active) ?? remaining[0] ?? null;
      if (fallback) {
        const next = draftFromPreset(fallback, routing, snapshot);
        applySeed(next, canonicalPresetDraft(next), fallback.id);
      } else {
        const next = newPresetDraft(routing, snapshot);
        applySeed(next, '', null);
      }
      seedForced.current = true;
      bridge.announce(`已删除预设「${deletedName}」`);
      await bridge.refresh();
    } catch (failure) {
      const message = errorText(failure);
      setFormError(message);
      bridge.fail(message);
    } finally {
      setActionBusy(null);
    }
  };

  const submitOrder = async (ids: string[]): Promise<void> => {
    if (saving || actionBusy !== null) return;
    const routing = dataRef.current.routing;
    const snapshot = routing.presets;
    if (!snapshot) return;
    const currentIds = (snapshot.items ?? []).map((item) => item.id);
    if (currentIds.length === ids.length && currentIds.every((id, index) => id === ids[index])) return;
    const payload: RoutingGuideUpdate = {
      preset_action: { op: 'order', ids, version: snapshot.version },
    };
    setActionBusy('order');
    bridge.clearError();
    try {
      await ports.saveRoutingGuide(payload);
      setFormError(null);
      bridge.announce('预设顺序已更新');
      await bridge.refresh();
    } catch (failure) {
      const message = errorText(failure);
      setFormError(message);
      bridge.fail(message);
    } finally {
      setActionBusy(null);
    }
  };

  const moveItem = (id: string, delta: number): void => {
    const snapshot = dataRef.current.routing.presets;
    if (!snapshot) return;
    const items = snapshot.items ?? [];
    const index = items.findIndex((item) => item.id === id);
    const target = index + delta;
    if (index < 0 || target < 0 || target >= items.length) return;
    const ids = items.map((item) => item.id);
    const [moved] = ids.splice(index, 1);
    if (!moved) return;
    ids.splice(target, 0, moved);
    void submitOrder(ids);
  };

  const clearDrag = (): void => {
    dragIdRef.current = null;
    setDragId(null);
    setDragOverId(null);
  };

  const startDrag = (event: DragEvent, id: string): void => {
    if (saving || actionBusy !== null) {
      event.preventDefault();
      return;
    }
    dragIdRef.current = id;
    setDragId(id);
    try {
      event.dataTransfer?.setData('text/plain', id);
      if (event.dataTransfer) event.dataTransfer.effectAllowed = 'move';
    } catch {
      /* jsdom may not provide a writable DataTransfer */
    }
  };

  const dragOverRow = (event: DragEvent, id: string): void => {
    const source = dragIdRef.current;
    if (!source || source === id) return;
    event.preventDefault();
    try {
      if (event.dataTransfer) event.dataTransfer.dropEffect = 'move';
    } catch {
      /* ignore */
    }
    if (dragOverId !== id) setDragOverId(id);
  };

  const dropOnRow = (event: DragEvent, targetId: string): void => {
    event.preventDefault();
    let source = dragIdRef.current;
    if (!source) {
      try {
        source = event.dataTransfer?.getData('text/plain') || null;
      } catch {
        source = null;
      }
    }
    clearDrag();
    if (!source || source === targetId) return;
    const snapshot = dataRef.current.routing.presets;
    if (!snapshot) return;
    const ids = (snapshot.items ?? []).map((item) => item.id);
    const from = ids.indexOf(source);
    const to = ids.indexOf(targetId);
    if (from < 0 || to < 0) return;
    const [moved] = ids.splice(from, 1);
    if (!moved) return;
    ids.splice(to, 0, moved);
    void submitOrder(ids);
  };

  const guide = data.routing.routing_guide_markdown ?? '';
  const lines = useMemo(() => guide.split('\n'), [guide]);
  const preview = expanded ? guide : lines.slice(0, GUIDE_PREVIEW_LINES).join('\n');
  const truncated = lines.length > GUIDE_PREVIEW_LINES;
  const guideClasses = [
    'swb-guide',
    dirty ? 'is-stale' : '',
    expanded ? 'is-expanded' : '',
  ].filter(Boolean).join(' ');

  const copyGuide = async (): Promise<void> => {
    const ok = await copyText(guide);
    if (ok) {
      flashCopied();
      bridge.announce('路由指南已复制');
    } else {
      bridge.fail('复制失败：浏览器没有授予剪贴板权限');
    }
  };

  const items = Array.isArray(presets.items) ? presets.items : [];
  const [compareId, setCompareId] = useState('');
  const comparison = items.find(item => item.id === compareId);
  const checks = useMemo(() => modelChecks(draft.instructions, data.engines ?? {}), [draft.instructions, data.engines]);
  const effectiveId = presets.effective?.id ?? presets.active;
  const activeItem = items.find((item) => item.id === effectiveId) ?? null;
  const activeLabel = activeItem ? (activeItem.name || activeItem.id) : (presets.active || '未设置');
  const isDraftActive = !draft.isNew && (draft.id === presets.active || draft.id === effectiveId);
  const canActivate = draft.isNew || draft.id !== presets.active || effectiveId !== presets.active;
  const activateLabel = draft.isNew || dirty ? '保存并启用' : '启用';
  const [policyBusy, setPolicyBusy] = useState(false);
  const [importing, setImporting] = useState(false);
  const fileInput = useRef<HTMLInputElement>(null);
  const busy = saving || actionBusy !== null || policyBusy || importing;

  async function loadFile(file: File) {
    if (busy || dirtyRef.current) return;
    setImporting(true);
    try {
      if (file.size > 2 * 1024 * 1024) throw new Error('请选择小于 2 MiB 的预设文件');
      const seed = importPreset(await file.text());
      if (dirtyRef.current) throw new Error('请先保存或撤销当前修改');
      let name = seed.name;
      let suffix = 2;
      while (items.some(item => item.name.toLowerCase() === name.toLowerCase())) name = seed.name + ' ' + suffix++;
      startNew({ ...seed, name });
      bridge.announce('已导入为新草稿，请检查规则后保存');
    } catch (e) {
      setFormError(errorText(e));
    } finally {
      setImporting(false);
    }
  }

  function downloadDraft() {
    const link = document.createElement('a');
    link.href = URL.createObjectURL(new Blob([exportPreset(draft)], { type: 'application/json' }));
    link.download = 'routing-preset.json';
    link.click();
    setTimeout(() => URL.revokeObjectURL(link.href), 1000);
  }

  const instructionsLength = draft.instructions.trim().length;

  let switchTarget: { name: string; description: string; instructions: string } | null = null;
  if (pending) {
    if (pending.kind === 'new') {
      switchTarget = { name: '新建预设', description: '', instructions: '' };
    } else {
      const target = items.find((item) => item.id === pending.id);
      if (target) {
        switchTarget = {
          name: target.name || target.id,
          description: target.description ?? '',
          instructions: target.instructions ?? '',
        };
      }
    }
  }

  return (
    <>
      <header class="swb-page-head">
        <h2 class="swb-page-title">路由指南</h2>
        <span class="swb-meta">预设 · 当前生效：{activeLabel}</span>
      </header>

      <div class="swb-split-body">
        <aside class="swb-master rp-master" aria-label="路由预设">
          <div class="swb-master-tools rp-master-tools">
            <button
              type="button"
              class="btn btn-sm btn-primary"
              data-action="new-preset"
              disabled={busy}
              onClick={requestNew}
            >
              <Icon name="plus" />
              新建
            </button>
            <button
              type="button"
              class="btn btn-sm"
              data-action="duplicate-preset"
              disabled={busy}
              onClick={duplicateSelected}
            >
              <Icon name="copy" />
              复制
            </button>
          </div>
          <div class="swb-master-tools rp-master-tools">
            <input hidden type="file" accept=".json,application/json" ref={fileInput}
              onChange={e => {
                const file = e.currentTarget.files?.[0];
                e.currentTarget.value = '';
                if (file) void loadFile(file);
              }} />
            <button type="button" class="btn btn-sm" disabled={busy || dirty}
              title={dirty ? '请先保存或撤销当前修改' : '导入为新草稿'} onClick={() => fileInput.current?.click()}>导入</button>
            <button type="button" class="btn btn-sm" disabled={busy || !draft.name.trim()}
              onClick={downloadDraft}>导出 JSON</button>
          </div>
          <div class="swb-master-count">
            共 {items.length} 个 · 当前生效：{activeLabel}
          </div>
          <div class="swb-master-list" role="listbox" aria-label="路由预设列表">
            {items.map((item, index) => {
              const itemActive = item.id === effectiveId;
              const itemSelected = !draft.isNew && draft.id === item.id;
              const itemName = item.name || item.id;
              const ruleLines = String(item.instructions ?? '').split('\n').filter((line) => line.trim()).length;
              return (
                <div
                  key={item.id}
                  class="rp-row"
                  role="option"
                  aria-selected={itemSelected}
                  data-preset-id={item.id}
                  data-dragging={dragId === item.id ? 'true' : undefined}
                  data-drop-target={dragOverId === item.id ? 'true' : undefined}
                  draggable={!busy}
                  onDragStart={(event) => startDrag(event, item.id)}
                  onDragOver={(event) => dragOverRow(event, item.id)}
                  onDragLeave={() => {
                    if (dragOverId === item.id) setDragOverId(null);
                  }}
                  onDrop={(event) => dropOnRow(event, item.id)}
                  onDragEnd={clearDrag}
                >
                  <button
                    type="button"
                    class="rp-row-select" disabled={busy}
                    onClick={() => requestSelect(item.id)}
                  >
                    <span class="swb-master-name">
                      <span class="swb-master-name-text">{itemName}</span>
                      {itemActive && <span class="swb-badge is-accent">当前</span>}
                      {itemSelected && dirty && <span class="swb-badge is-warn">未保存</span>}
                    </span>
                    <span class="swb-master-meta">
                      {item.description || `${ruleLines} 行规则`}
                    </span>
                  </button>
                  <div class="rp-row-moves">
                    <button
                      type="button"
                      class="rp-move"
                      data-action="preset-move-up"
                      aria-label={`上移 ${itemName}`}
                      title="上移"
                      disabled={busy || index === 0}
                      onClick={(event) => {
                        event.stopPropagation();
                        moveItem(item.id, -1);
                      }}
                    >
                      ↑
                    </button>
                    <button
                      type="button"
                      class="rp-move"
                      data-action="preset-move-down"
                      aria-label={`下移 ${itemName}`}
                      title="下移"
                      disabled={busy || index === items.length - 1}
                      onClick={(event) => {
                        event.stopPropagation();
                        moveItem(item.id, 1);
                      }}
                    >
                      ↓
                    </button>
                  </div>
                </div>
              );
            })}
            {!items.length && (
              <div class="list-empty">
                还没有路由预设。
                <button type="button" class="btn btn-sm" data-action="empty-new" onClick={requestNew}>
                  新建第一个
                </button>
              </div>
            )}
          </div>
        </aside>

        <div class="swb-detail rp-detail">
          <div class="swb-detail-head rp-detail-head">
            <div class="swb-detail-title">
              <span class="swb-detail-name rp-detail-name">
                <span class="rp-detail-name-text">
                  {draft.name.trim() || (draft.isNew ? '新建预设' : draft.id)}
                </span>
                {isDraftActive && <span class="swb-badge is-accent">
                  {draft.id === effectiveId ? '当前生效' : '永久预设'}
                </span>}
              </span>
              <span class="swb-detail-sub">
                {draft.isNew
                  ? '新预设 · 保存并启用后生效'
                  : `ID ${draft.id} · v${draft.baseVersion}`}
                {' · '}当前生效：{activeLabel}
              </span>
            </div>
            <div class="swb-detail-actions rp-detail-actions">
              {canActivate && (
                <button
                  type="button"
                  class="btn btn-sm btn-primary"
                  data-action="activate-preset"
                  disabled={busy}
                  onClick={() => { void save(true); }}
                >
                  {saving ? '正在保存…' : activateLabel}
                </button>
              )}
              {!draft.isNew && (
                <button
                  type="button"
                  class={armedDelete ? 'btn btn-sm btn-danger' : 'btn btn-sm btn-danger-text'}
                  data-action="delete-preset"
                  aria-live="polite"
                  disabled={isDraftActive || busy}
                  title={draft.id === effectiveId ? '当前生效的预设不能删除' : isDraftActive ? '永久预设不能删除' : '删除此预设'}
                  onClick={() => {
                    if (armedDelete) {
                      void deleteSelected();
                      return;
                    }
                    armDelete();
                  }}
                  onBlur={() => setArmedDelete(false)}
                >
                  <Icon name="trash" />
                  {armedDelete ? '确认删除?' : '删除'}
                </button>
              )}
            </div>
          </div>

          <div class="swb-detail-scroll">
            {error && !guide && (
              <div class="swb-load-error" role="alert">
                <Icon name="alert" />
                <span class="swb-load-error-text">{error}</span>
                <button type="button" class="btn btn-sm" onClick={onRetry}>
                  <Icon name="refresh" />
                  重试
                </button>
              </div>
            )}

            {pending && (
              <div class="swb-confirm-row rp-switch-confirm" role="alertdialog" aria-label="放弃未保存的草稿">
                <div class="rp-switch-copy">
                  <span class="swb-confirm-text">
                    {draft.isNew ? '当前新预设草稿' : `预设「${draft.name.trim() || draft.id}」`}有未保存的草稿，
                    {switchTarget ? `切换到「${switchTarget.name}」` : '切换编辑对象'}后会丢失。
                  </span>
                  {switchTarget && (
                    <span class="rp-switch-meta">
                      名称：{draft.name || '（空）'} → {switchTarget.name || '（空）'}
                      {' · '}描述：{draft.description || '（空）'} → {switchTarget.description || '（空）'}
                    </span>
                  )}
                  {switchTarget && (
                    <PresetDiff
                      current={draft.instructions}
                      target={switchTarget.instructions}
                      currentLabel={`草稿「${draft.isNew ? '新预设' : draft.name.trim() || draft.id}」`}
                      targetLabel={`目标「${switchTarget.name}」`}
                    />
                  )}
                </div>
                <div class="rp-switch-actions">
                  <button type="button" class="btn btn-sm" data-action="cancel-switch" onClick={() => setPending(null)}>
                    留在这里
                  </button>
                  <button type="button" class="btn btn-sm btn-danger-text" data-action="confirm-switch" onClick={confirmPending}>
                    放弃草稿并切换
                  </button>
                </div>
              </div>
            )}

            <Card
              title={draft.isNew ? '预设内容' : '编辑预设'}
              sub="名称、描述与规则只影响所选预设；点「保存」不会切换当前生效。"
            >
              <div class="rp-form">
                <Field label="名称" code="name" error={nameError}>
                  <input
                    ref={nameRef}
                    type="text"
                    disabled={busy} value={draft.name}
                    placeholder="例如：默认路由"
                    onInput={(event) => {
                      updateDraft({ name: (event.currentTarget as HTMLInputElement).value });
                      setNameError(null);
                    }}
                  />
                </Field>
                <Field label="描述" code="description" optional hint="一句话说明这个预设适合什么场景。">
                  <input
                    type="text"
                    disabled={busy} value={draft.description}
                    placeholder="例如：先调研、超过三个文件先拆步"
                    onInput={(event) => updateDraft({ description: (event.currentTarget as HTMLInputElement).value })}
                  />
                </Field>
                <Field
                  label="规则"
                  code="instructions"
                  hint={`${instructionsLength} 字 · 会拼进下面生成的指南；当前生效的是「${activeLabel}」。`}
                >
                  <textarea
                    class="swb-textarea"
                    rows={10}
                    disabled={busy} value={draft.instructions}
                    placeholder="例如：涉及前端样式的任务交给 ui-eng；两个以上独立子任务才并行；改动超过 3 个文件先拆步。"
                    onInput={(event) => updateDraft({ instructions: (event.currentTarget as HTMLTextAreaElement).value })}
                  />
                </Field>
              </div>
            </Card>

            <Card title="模型可用性" sub="按当前目录检查引擎名/模型 ID。别名、实时额度和账号权限无法判断。">
              {checks.length ? checks.map(([name, status]) => <div key={name} class="swb-row">
                <code style={{ overflowWrap: 'anywhere' }}>{name}</code>
                <span class={status === '目录中可用' ? 'swb-badge' : 'swb-badge is-warn'}>{status}</span>
              </div>) : <span class="swb-meta">未识别到完整模型引用</span>}
            </Card>
            <RoutePolicy state={presets} disabled={busy} submit={async action => {
              if (action.op === 'save') throw new Error('无效的策略操作');
              setPolicyBusy(true);
              try {
                await ports.saveRoutingGuide({ preset_action: action });
                await bridge.refresh();
              } finally {
                setPolicyBusy(false);
              }
            }} />
            <Card title="对比规则" sub="选择一份已保存的预设，查看当前编辑内容相对它的改动。">
              <Field label="对比基准">
                <select value={comparison?.id ?? ''} data-action="compare-preset"
                  onChange={event => setCompareId(event.currentTarget.value)}>
                  <option value="">选择预设…</option>
                  {items.map(item => <option key={item.id} value={item.id}>{item.name}</option>)}
                </select>
              </Field>
              {comparison && <PresetDiff current={comparison.instructions} target={draft.instructions}
                currentLabel={comparison.name} targetLabel={draft.name || '草稿'} />}
            </Card>

            <Card title="子 Agent 空闲超时" sub="一个子 Agent 多久没有新输出就收掉，避免会话堆积。">
              <div class="swb-row">
                <Field
                  label="空闲超时（分钟）"
                  code="subagent_idle_timeout_minutes"
                  error={timeoutError}
                  hint="填 0 表示永不自动关闭。"
                >
                  <input
                    type="number"
                    min="0"
                    step="1"
                    disabled={busy} value={draft.timeoutText}
                    onInput={(event) => {
                      updateDraft({ timeoutText: (event.currentTarget as HTMLInputElement).value });
                      setTimeoutError(null);
                    }}
                  />
                </Field>
                <span class="swb-spacer" />
                <span class="swb-meta">
                  {draft.timeoutText.trim() === '0' ? '当前：不自动关闭' : `当前保存值：${data.routing.subagent_idle_timeout_minutes ?? 0} 分钟`}
                </span>
              </div>
            </Card>

            <Card
              title="生成的指南"
              sub={`由 Hub 按当前生效预设「${activeLabel}」实时渲染，只读。`}
              actions={(
                <>
                  {truncated && (
                    <button type="button" class="btn btn-sm btn-ghost" onClick={() => setExpanded((value) => !value)}>
                      {expanded ? '收起' : `展开全部 ${lines.length} 行`}
                    </button>
                  )}
                  <button
                    type="button"
                    class={copied ? 'btn btn-sm is-copied' : 'btn btn-sm'}
                    data-action="copy-guide"
                    disabled={!guide}
                    onClick={() => { void copyGuide(); }}
                  >
                    <Icon name={copied ? 'check' : 'copy'} />
                    {copied ? '已复制' : '复制'}
                  </button>
                </>
              )}
            >
              {guide ? (
                <div class={guideClasses}>
                  <pre>{preview}</pre>
                </div>
              ) : (
                <div class="list-empty">还没有可展示的指南：先保存至少一个启用的 Profile。</div>
              )}
              {loading && <p class="field-help">正在重新生成…</p>}
              {anchor === 'guide' && <span id="guide" />}
            </Card>
          </div>
        </div>
      </div>

      {(errorMessage || formError) && <FormError message={errorMessage || formError} />}

      <Foot
        dirty={dirty}
        saving={saving}
        saved={saved}
        canSave={actionBusy === null}
        hint={`保存后会重新渲染下面的指南（当前生效：${activeLabel}）`}
        onSave={() => { void save(false); }}
        onRevert={revert}
      />
    </>
  );
}
