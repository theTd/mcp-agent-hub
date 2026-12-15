import type { JSX } from 'preact';
import { useEffect, useLayoutEffect, useRef, useState } from 'preact/hooks';
import type { PresetState } from './settings/types';
import './routing-switcher.css';

interface Props {
  state: PresetState;
  activate(id: string, version: number): Promise<void>;
  manage(): void;
  onTemporary?(id: string, minutes: number): Promise<void>;
}

const SHORTCUT_LABEL = 'Ctrl+Alt+P';
const DEFAULT_TEMPORARY_MINUTES = 60;
const MAX_TEMPORARY_MINUTES = 10080;
const SOURCE_LABELS: Readonly<Record<string, string>> = {
  global: '全局',
  project: '项目',
  session: '会话',
  temporary: '临时',
  fallback: '回退',
};

function sourceLabel(source: string): string {
  const key = source.trim().toLowerCase();
  return SOURCE_LABELS[key] ?? (source.trim() || '');
}

function isEditableTarget(target: EventTarget | null): boolean {
  if (typeof Element === 'undefined' || !(target instanceof Element)) return false;
  return Boolean(target.closest(
    'input, textarea, select, [contenteditable]:not([contenteditable="false"]), .xterm',
  ));
}

function parseTemporaryMinutes(raw: string): number | null {
  const text = raw.trim();
  if (!/^\d+$/.test(text)) return null;
  const minutes = Number(text);
  if (!Number.isSafeInteger(minutes) || minutes < 1 || minutes > MAX_TEMPORARY_MINUTES) return null;
  return minutes;
}

export function RoutingSwitcher({ state, activate, manage, onTemporary }: Props) {
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const [query, setQuery] = useState('');
  const [activeIndex, setActiveIndex] = useState(0);
  const [tempId, setTempId] = useState('');
  const [tempMinutes, setTempMinutes] = useState(String(DEFAULT_TEMPORARY_MINUTES));
  const [tempBusy, setTempBusy] = useState(false);
  const [tempError, setTempError] = useState('');
  const root = useRef<HTMLDivElement>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const searchInput = useRef<HTMLInputElement>(null);
  const optionRefs = useRef<Array<HTMLButtonElement | null>>([]);
  const openRef = useRef(open);
  openRef.current = open;

  const items = state.items;
  const effective = state.effective;
  const effectiveId = effective?.id ?? state.active;
  const source = (effective?.source ?? '').trim();
  const sourceKey = source.toLowerCase();
  const effectiveItem = items.find(p => p.id === effectiveId);
  const activeItem = items.find(p => p.id === state.active);
  const displayName = (effective?.name && effective.name.trim())
    || effectiveItem?.name || activeItem?.name || effectiveId || '未设置';
  const overridden = sourceKey === 'temporary' || sourceKey === 'fallback';
  const previous = items.find(p => p.id === state.previous);
  const normalizedQuery = query.trim().toLocaleLowerCase();
  const filtered = normalizedQuery
    ? items.filter(p => p.name.toLocaleLowerCase().includes(normalizedQuery)
      || (p.description ?? '').toLocaleLowerCase().includes(normalizedQuery))
    : items;
  const highlighted = filtered.length ? Math.min(activeIndex, filtered.length - 1) : -1;
  const sourceHint = source ? `，${sourceLabel(source)}来源生效` : '';

  useLayoutEffect(() => {
    if (!open) return;
    setQuery('');
    setActiveIndex(0);
    setTempError('');
    setTempMinutes(String(DEFAULT_TEMPORARY_MINUTES));
    setTempId(items.some(p => p.id === effectiveId) ? effectiveId : items[0]?.id ?? '');
    searchInput.current?.focus();
  }, [open]);

  useEffect(() => {
    if (!open) return;
    const doc = root.current!.ownerDocument;
    const outside = (e: Event) => {
      if (!root.current?.contains(e.target as Node)) setOpen(false);
    };
    doc.addEventListener('pointerdown', outside);
    doc.addEventListener('focusin', outside);
    return () => {
      doc.removeEventListener('pointerdown', outside);
      doc.removeEventListener('focusin', outside);
    };
  }, [open]);

  useEffect(() => {
    const doc = root.current?.ownerDocument ?? (typeof document === 'undefined' ? null : document);
    if (!doc) return;
    const onGlobalKeyDown = (event: KeyboardEvent) => {
      if (event.defaultPrevented || event.repeat || event.isComposing || event.keyCode === 229) return;
      if (event.getModifierState?.('AltGraph')) return;
      if (!(event.ctrlKey || event.metaKey) || !event.altKey || event.shiftKey) return;
      const key = typeof event.key === 'string' ? event.key.toLowerCase() : '';
      if (key !== 'p' && event.code !== 'KeyP') return;
      const target = event.target instanceof Element ? event.target : doc.activeElement;
      // Ctrl+Alt also arrives as AltGr on some layouts and is common in editors; never steal it
      // while typing in an input, contenteditable or terminal outside our own popover.
      if (target && isEditableTarget(target) && !root.current?.contains(target)) return;
      event.preventDefault();
      event.stopPropagation();
      if (openRef.current) {
        setOpen(false);
        trigger.current?.focus();
      } else {
        setOpen(true);
      }
    };
    doc.addEventListener('keydown', onGlobalKeyDown, true);
    return () => doc.removeEventListener('keydown', onGlobalKeyDown, true);
  }, []);

  function choose(id: string) {
    setOpen(false);
    if (busy || tempBusy) return;
    if (!overridden && id === state.active && id === effectiveId) return;
    setBusy(true);
    let pending: Promise<void>;
    try {
      pending = Promise.resolve(activate(id, state.version));
    } catch {
      pending = Promise.resolve();
    }
    void pending.catch(() => undefined).finally(() => setBusy(false));
  }

  async function submitTemporary() {
    if (!onTemporary || tempBusy || busy) return;
    if (!tempId) {
      setTempError('请选择预设');
      return;
    }
    const minutes = parseTemporaryMinutes(tempMinutes);
    if (minutes === null) {
      setTempError('临时时长需为 1–10080 分钟的整数');
      return;
    }
    setTempError('');
    setTempBusy(true);
    try {
      await onTemporary(tempId, minutes);
      setOpen(false);
    } catch (error) {
      setTempError(error instanceof Error ? error.message : String(error));
    } finally {
      setTempBusy(false);
    }
  }

  async function cancelTemporary() {
    if (!onTemporary || tempBusy || busy) return;
    setTempError('');
    setTempBusy(true);
    try {
      await onTemporary('', 0);
      setOpen(false);
    } catch (error) {
      setTempError(error instanceof Error ? error.message : String(error));
    } finally {
      setTempBusy(false);
    }
  }

  function onMenuKeyDown(event: JSX.TargetedKeyboardEvent<HTMLDivElement>) {
    if (!open) return;
    if (event.isComposing || event.keyCode === 229) return;
    if (event.key === 'Escape') {
      event.preventDefault();
      event.stopPropagation();
      setOpen(false);
      trigger.current?.focus();
      return;
    }
    const target = event.target as HTMLElement | null;
    const inTempField = Boolean(target && (target.tagName === 'SELECT'
      || (target.tagName === 'INPUT' && (target as HTMLInputElement).type === 'number')));
    if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
      if (inTempField || !filtered.length) return;
      event.preventDefault();
      const delta = event.key === 'ArrowDown' ? 1 : -1;
      const base = highlighted < 0 ? (delta > 0 ? -1 : 0) : highlighted;
      const next = (base + delta + filtered.length) % filtered.length;
      setActiveIndex(next);
      optionRefs.current[next]?.scrollIntoView?.({ block: 'nearest' });
      if (target !== searchInput.current && target?.closest('.route-list')) {
        optionRefs.current[next]?.focus();
      }
      return;
    }
    if (event.key !== 'Enter' || inTempField) return;
    const optionButton = target?.closest<HTMLButtonElement>('.route-list button');
    if (optionButton) {
      event.preventDefault();
      const id = optionButton.dataset.presetId;
      if (id) choose(id);
      return;
    }
    if (target?.closest('button')) return;
    if (target !== searchInput.current && !target?.closest('.route-list')) return;
    event.preventDefault();
    if (filtered.length && highlighted >= 0) choose(filtered[highlighted].id);
  }

  return <div class="route-switch" ref={root} onKeyDown={onMenuKeyDown}>
    <button type="button" class="btn" ref={trigger} disabled={busy || tempBusy}
      aria-haspopup="true" aria-expanded={open} aria-keyshortcuts="Control+Alt+P"
      title={`全局路由预设 · ${displayName}${sourceHint} · 快捷键 ${SHORTCUT_LABEL}`}
      onClick={() => setOpen(!open)}>
      <span>路由</span>
      <strong title={effectiveId || undefined}>{busy ? '切换中…' : displayName}</strong>
      {source && sourceKey !== 'global' && <em class="route-source" data-source={sourceKey}
        title={`生效来源：${sourceLabel(source)}`}>{sourceLabel(source)}</em>}
      <span aria-hidden="true">▾</span>
    </button>
    {open && <section class="route-options" aria-label="全局路由预设">
      <header>
        <span>全局路由预设 <small>v{state.revision}</small></span>
        <kbd class="route-chord" title={`快捷键 ${SHORTCUT_LABEL}`}>{SHORTCUT_LABEL}</kbd>
      </header>
      <div class="route-effective" data-source={sourceKey || undefined}>
        <span class="route-effective-label">当前生效</span>
        <strong title={effectiveId || undefined}>{displayName}</strong>
        {source && <span class="route-badge" data-source={sourceKey}>{sourceLabel(source)}</span>}
        {effective && Number.isFinite(effective.revision)
          && <small class="route-effective-rev">r{effective.revision}</small>}
        {sourceKey === 'temporary' && <p class="route-hint">
          当前由临时覆盖生效；点击预设永久切换会取消临时覆盖。
        </p>}
        {sourceKey === 'fallback' && <p class="route-hint">
          目标预设不可用，当前已自动回退；点击预设永久切换会清除目标的回退。
        </p>}
      </div>
      <label class="route-search">
        <span class="route-search-label">搜索</span>
        <input ref={searchInput} type="search" value={query}
          placeholder="搜索名称或描述…" aria-label="搜索路由预设"
          aria-controls="route-option-list"
          aria-activedescendant={highlighted >= 0 ? `route-option-${filtered[highlighted].id}` : undefined}
          onInput={(event) => {
            setQuery(event.currentTarget.value);
            setActiveIndex(0);
          }} />
      </label>
      <div id="route-option-list" class="route-list" role="group" aria-label="路由预设列表">
        {filtered.map((p, index) => {
          const isCurrent = p.id === effectiveId;
          const isPermanent = p.id === state.active && p.id !== effectiveId;
          const optionName = isCurrent && effective?.name?.trim() ? effective.name.trim() : p.name;
          return <button type="button" key={p.id} id={`route-option-${p.id}`}
            data-preset-id={p.id} data-highlighted={index === highlighted ? '' : undefined}
            ref={(node) => { optionRefs.current[index] = node; }}
            aria-pressed={isCurrent}
            onMouseEnter={() => setActiveIndex(index)}
            onClick={() => choose(p.id)}>
            <span>
              {isCurrent ? '✓ ' : ''}{optionName}
              {isCurrent && source && sourceKey !== 'global' && <>
                {' '}<small class="route-badge" data-source={sourceKey}>{sourceLabel(source)}</small>
              </>}
              {isPermanent && <> <small class="route-tag">已设为永久</small></>}
            </span>
            {p.description && <small>{p.description}</small>}
          </button>;
        })}
      </div>
      {filtered.length === 0 && <p class="route-empty" role="status">没有匹配的预设</p>}
      {onTemporary && <form class="route-temp" noValidate onSubmit={(event) => {
        event.preventDefault();
        void submitTemporary();
      }}>
        <div class="route-temp-title">临时启用 <small>到期自动恢复 · 1–10080 分钟</small></div>
        <div class="route-temp-row">
          <label class="route-temp-field">
            <span>预设</span>
            <select aria-label="临时启用预设" value={tempId}
              disabled={tempBusy || busy || items.length === 0}
              onChange={(event) => setTempId(event.currentTarget.value)}>
              {items.map(p => <option key={p.id} value={p.id}>{p.name}</option>)}
            </select>
          </label>
          <label class="route-temp-field route-temp-minutes">
            <span>时长（分钟）</span>
            <input type="number" min={1} max={MAX_TEMPORARY_MINUTES} step={1}
              aria-label="临时启用时长（分钟）" value={tempMinutes}
              disabled={tempBusy || busy}
              onInput={(event) => setTempMinutes(event.currentTarget.value)} />
          </label>
        </div>
        <div class="route-temp-actions">
          <button type="submit" disabled={tempBusy || busy || !tempId || items.length === 0}>
            {tempBusy ? '处理中…' : '临时启用'}
          </button>
          {sourceKey === 'temporary' && <button type="button" disabled={tempBusy || busy}
            onClick={() => void cancelTemporary()}>取消临时覆盖</button>}
        </div>
        {tempError && <p class="route-error" role="alert">{tempError}</p>}
      </form>}
      <p class="route-note">点击预设为永久切换，会清除临时覆盖与目标回退。</p>
      {previous && <button type="button" class="route-back"
        onClick={() => choose(previous.id)}>↶ 切回「{previous.name}」</button>}
      <button type="button" class="route-manage"
        onClick={() => { setOpen(false); manage(); }}>管理路由预设…</button>
    </section>}
  </div>;
}
