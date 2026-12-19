/**
 * The settings workbench shell.
 *
 * One fullscreen takeover inside `.app-body`: a vertical rail of the settings pages, a head that morphs
 * in place into the unsaved-changes guard, and a sticky-foot contract every page shares. The shell
 * owns *chrome and data* (load, dirty aggregation, Ctrl+S dispatch, Esc, focus); each page owns its
 * own draft. That split is why `Foot`/`FormError`/`useFlash` are exported from here: pages import
 * presentational pieces, never the shell's state, so the module graph stays acyclic in practice.
 *
 * Nothing here raises a toast, an alert or a second dialog: every question is asked in place, in the
 * head (guard) or in the page's own foot (confirm strips).
 */
import type { ComponentChildren, JSX } from 'preact';
import { useCallback, useEffect, useMemo, useRef, useState } from 'preact/hooks';

import './settings-workbench.css';

import { ConcurrencyPage } from './ConcurrencyPage';
import { AccountsPage, useAccounts } from './AccountsPage';
import { EnginesPage } from './EnginesPage';
import { McpPage } from './McpPage';
import { ProfilesPage } from './ProfilesPage';
import { RoutingCriticPage } from './RoutingCriticPage';
import { ReviewerPage } from './ReviewerPage';
import { RoutingPage } from './RoutingPage';
import { UpdateAppPage } from './UpdateAppPage';
import {
  SETTINGS_PAGES,
  SETTINGS_PAGE_STORAGE_KEY,
  isSettingsPageId,
  settingsPageMeta,
  sortEngineIds,
  type SettingsPageBridge,
  type SettingsPageId,
  type SettingsPorts,
  type SettingsSaveHandler,
  type SettingsSnapshot,
  type RoutingCriticPayload,
  type ReviewerPayload,
  type UpdateSnapshot,
} from './types';

export interface SettingsWorkbenchProps {
  open: boolean;
  /** Deep link: the page to land on (wins over the remembered page). */
  page?: SettingsPageId | null;
  /** Deep link: an element id to scroll to, e.g. `engine-omp`. */
  anchor?: string | null;
  onPageChange?: (page: SettingsPageId) => void;
  returnFocusTo?: HTMLElement | null;
  refreshKey?: number;
  onClose: () => void;
  /** Fires whenever the set of pages with unsaved edits changes. */
  onDirtyChange?: (dirtyPages: SettingsPageId[]) => void;
  ports: SettingsPorts;
}

const FOCUSABLE =
  'a[href], button:not([disabled]), input:not([disabled]):not([type="hidden"]), select:not([disabled]),'
  + ' textarea:not([disabled]), summary, [tabindex]:not([tabindex="-1"])';

function isVisible(element: HTMLElement): boolean {
  return element.getClientRects().length > 0;
}

/** An error with the reading the person needs: one line, never `[object Object]`. */
export function errorText(error: unknown): string {
  if (error instanceof Error && error.message) return error.message;
  if (typeof error === 'string' && error.trim()) return error.trim();
  const detail = (error as { detail?: unknown } | null)?.detail;
  if (typeof detail === 'string' && detail.trim()) return detail.trim();
  return '操作失败，请稍后重试';
}

function readStoredPage(): SettingsPageId | null {
  try {
    const value = globalThis.localStorage?.getItem(SETTINGS_PAGE_STORAGE_KEY);
    return isSettingsPageId(value) ? value : null;
  } catch {
    return null;
  }
}

function writeStoredPage(page: SettingsPageId): void {
  try {
    globalThis.localStorage?.setItem(SETTINGS_PAGE_STORAGE_KEY, page);
  } catch {
    /* a locked-down profile still gets a working workbench, it just forgets the page */
  }
}

/** `CSS.escape` with a conservative fallback for environments that lack it. */
function cssEscape(value: string): string {
  const escape = (globalThis as { CSS?: { escape?: (input: string) => string } }).CSS?.escape;
  if (typeof escape === 'function') return escape(value);
  return value.replace(/[^A-Za-z0-9_-]/g, (char) => `\\${char}`);
}

function nextFrame(work: () => void): void {
  if (typeof requestAnimationFrame === 'function') requestAnimationFrame(work);
  else setTimeout(work, 0);
}

function later(work: () => void, delay: number): number {
  return setTimeout(work, delay) as unknown as number;
}

/** Defensive stand-in so the reviewer page always receives a shaped payload. */
const EMPTY_REVIEWER: ReviewerPayload = {
  config: {
    enabled: false,
    default_enabled: false,
    engines: {},
    backend: {
      protocol: 'chat_completions',
      base_url: '',
      model: '',
      api_key_env: '',
      extra_headers: {},
      reasoning_effort: null,
      use_env_proxy: false,
    },
    review_timeout_sec: 45,
    queue_wait_sec: 20,
    max_inflight_total: 4,
    max_auto_approvals_per_session: 30,
    min_confidence: 0.8,
    gate_mode: 'legacy',
    require_parent_principle: false,
    max_low_risk_auto_per_session: 0,
  },
  secret_status: {
    storage_supported: false,
    has_saved_key: false,
    saved_key_unreadable: false,
    saved_key_endpoint_mismatch: false,
    saved_key_hint: null,
    env_key_set: false,
    active_key_source: 'none',
  },
  engines_meta: [],
};

const EMPTY_ROUTING_CRITIC: RoutingCriticPayload = {
  routing_critic: {
    enabled: false, protocol: 'chat_completions', base_url: '', model: '',
    api_key_env: 'HUB_ROUTING_CRITIC_API_KEY', extra_headers: {}, reasoning_effort: null,
    use_env_proxy: false, timeout_sec: 15, max_concurrency: 6, max_input_chars: 24000, max_output_tokens: 2048,
  },
  configured: false,
  credential_available: false,
  secret_status: { ...EMPTY_REVIEWER.secret_status },
};

// ------------------------------------------------------------------------ shared atoms

/** Sprite icon; `name` is the id without its `i-` prefix (`copy`, `chevron-down`, …). */
export function Icon({ name, className }: { name: string; className?: string }): JSX.Element {
  return (
    <svg class={className ? `icon ${className}` : 'icon'} aria-hidden="true">
      <use href={`#i-${name}`} />
    </svg>
  );
}

export interface CardProps {
  title?: string;
  sub?: ComponentChildren;
  actions?: ComponentChildren;
  children: ComponentChildren;
  className?: string;
  id?: string;
}

/** One bordered section. Cards are the only visual grouping on a page. */
export function Card({ title, sub, actions, children, className, id }: CardProps): JSX.Element {
  return (
    <section class={className ? `swb-card ${className}` : 'swb-card'} id={id}>
      {(title || actions) && (
        <header class="swb-card-head">
          {title && <h3 class="swb-card-title">{title}</h3>}
          {actions && <div class="swb-card-actions">{actions}</div>}
        </header>
      )}
      {sub && <p class="swb-card-sub">{sub}</p>}
      {children}
    </section>
  );
}

export interface FieldProps {
  label: string;
  /** The wire key, rendered as inline code after the label. */
  code?: string;
  hint?: ComponentChildren;
  error?: string | null;
  optional?: boolean;
  children: ComponentChildren;
  class?: string;
}

export function Field({ label, code, hint, error, optional, children, class: extra }: FieldProps): JSX.Element {
  return (
    <label class={extra ? `field ${extra}` : 'field'}>
      <span class="field-label">
        {label}
        {code && <code>{code}</code>}
        {optional && <span class="opt">可选</span>}
      </span>
      {children}
      {hint && <span class="field-help">{hint}</span>}
      {error ? <span class="field-error" role="alert">{error}</span> : null}
    </label>
  );
}

export interface SwitchProps {
  checked: boolean;
  onChange: (checked: boolean) => void;
  label?: ComponentChildren;
  disabled?: boolean;
  indeterminate?: boolean;
  title?: string;
}

/** The house switch: `.switch` + `.switch-track`, focus ring and off-track border from the sheet. */
export function Switch({ checked, onChange, label, disabled, indeterminate, title }: SwitchProps): JSX.Element {
  return (
    <label class={disabled ? 'switch is-disabled' : 'switch'} title={title}>
      <input
        type="checkbox"
        checked={checked}
        disabled={disabled}
        aria-checked={indeterminate ? 'mixed' : checked}
        onChange={(event) => onChange((event.currentTarget as HTMLInputElement).checked)}
        ref={(node: HTMLInputElement | null) => {
          if (node) node.indeterminate = indeterminate === true;
        }}
      />
      <span class="switch-track" />
      {label !== undefined && <span>{label}</span>}
    </label>
  );
}

export function Pill({
  tone = 'muted',
  children,
  title,
}: {
  tone?: 'muted' | 'model' | 'effort' | 'accent' | 'warn' | 'danger';
  children: ComponentChildren;
  title?: string;
}): JSX.Element {
  const variant = tone === 'model'
    ? 'pill pill-model'
    : tone === 'effort'
      ? 'pill pill-effort'
      : tone === 'warn'
        ? 'swb-badge is-warn'
        : tone === 'danger'
          ? 'swb-badge is-danger'
          : tone === 'accent'
            ? 'swb-badge is-accent'
            : 'pill pill-muted';
  return <span class={variant} title={title}>{children}</span>;
}

let tipSequence = 0;

/**
 * The `?` affordance: the *reason* a field exists, not the field's label. Opens after a 300 ms hover
 * or immediately on focus; Esc closes only the tooltip. It is never the only explanation — every card
 * keeps a visible one-line subtitle.
 */
export function HelpTip({ label, children }: { label: string; children: ComponentChildren }): JSX.Element {
  const [open, setOpen] = useState(false);
  const timer = useRef<number | null>(null);
  const idRef = useRef(0);
  if (!idRef.current) idRef.current = ++tipSequence;
  const tipId = `swb-tip-${idRef.current}`;

  const clear = useCallback((): void => {
    if (timer.current !== null) {
      clearTimeout(timer.current);
      timer.current = null;
    }
  }, []);
  const show = (delay: number): void => {
    clear();
    timer.current = later(() => setOpen(true), delay);
  };
  const hide = (): void => {
    clear();
    setOpen(false);
  };
  useEffect(() => clear, [clear]);

  return (
    <span class="swb-help-wrap">
      <button
        type="button"
        class="swb-help"
        aria-label={label}
        aria-expanded={open}
        aria-describedby={open ? tipId : undefined}
        onMouseEnter={() => show(300)}
        onMouseLeave={hide}
        onFocus={() => show(0)}
        onBlur={hide}
        onKeyDown={(event) => {
          if (event.key === 'Escape' && open) {
            event.preventDefault();
            event.stopPropagation();
            hide();
          }
        }}
      >
        <Icon name="help-circle" />
      </button>
      {open && (
        <span class="swb-help-tip" role="tooltip" id={tipId}>
          {children}
        </span>
      )}
    </span>
  );
}

/** A 1.5 s success flash for the Save button (and any other L1 control). */
export function useFlash(durationMs = 1500): [boolean, () => void] {
  const [on, setOn] = useState(false);
  const timer = useRef<number | null>(null);
  const trigger = useCallback(() => {
    setOn(true);
    if (timer.current !== null) clearTimeout(timer.current);
    timer.current = later(() => setOn(false), durationMs);
  }, [durationMs]);
  useEffect(() => () => {
    if (timer.current !== null) clearTimeout(timer.current);
  }, []);
  return [on, trigger];
}

export function FormError({ message }: { message: string | null }): JSX.Element | null {
  if (!message) return null;
  return (
    <div class="swb-form-error" role="alert">
      <Icon name="alert" />
      <span>{message}</span>
    </div>
  );
}

export interface FootProps {
  dirty: boolean;
  saving: boolean;
  saved: boolean;
  canSave?: boolean;
  blocker?: string | null;
  hint?: ComponentChildren;
  /**
   * Items a partial save could not commit. The button morphs to `N 项未保存` so a half-applied save
   * never wears the clean "保存" face, and clicking it retries only what is left.
   */
  unsavedCount?: number | null;
  onSave?: () => void;
  onRevert?: () => void;
}

/** The sticky foot every commit-on-save page shares: one Save, one 还原, one dirty statement. */
export function Foot({
  dirty, saving, saved, canSave = true, blocker, hint, unsavedCount, onSave, onRevert,
}: FootProps): JSX.Element {
  const disabled = saving || !dirty || !canSave || Boolean(blocker);
  const failed = typeof unsavedCount === 'number' && unsavedCount > 0 && !saving && !saved;
  return (
    <footer class="swb-foot">
      <div class="swb-foot-flag">
        {dirty ? (
          <>
            <span class="swb-nav-dot" aria-hidden="true" />
            <span>有未保存的修改</span>
          </>
        ) : hint ? (
          <span>{hint}</span>
        ) : (
          <span class="swb-saved">已与保存内容一致</span>
        )}
      </div>
      {onRevert && (
        <button
          type="button"
          class="btn btn-sm btn-ghost"
          disabled={!dirty || saving}
          onClick={onRevert}
        >
          还原
        </button>
      )}
      {onSave && (
        <button
          type="button"
          class={failed ? 'btn btn-sm btn-primary is-error' : 'btn btn-sm btn-primary'}
          data-action="save"
          disabled={disabled}
          title={blocker ?? (failed ? `${unsavedCount} 项未保存：再点一次继续保存` : '保存（Ctrl+S）')}
          aria-keyshortcuts="Control+S Meta+S"
          onClick={onSave}
        >
          {saving ? (
            <>
              <span class="spinner spinner-12" aria-hidden="true" />
              正在保存…
            </>
          ) : saved ? (
            <>
              已保存
              <Icon name="check" className="icon-xs" />
            </>
          ) : failed ? `${unsavedCount} 项未保存` : '保存'}
        </button>
      )}
    </footer>
  );
}

/** A labelled read-only value row (advanced keys, engine facts). */
export function ReadonlyRows({ rows }: { rows: Array<[string, ComponentChildren]> }): JSX.Element {
  return (
    <div class="swb-readonly">
      {rows.map(([key, value]) => (
        <div class="swb-readonly-row" key={key}>
          <span class="swb-readonly-key">{key}</span>
          <span class="swb-readonly-value">{value}</span>
        </div>
      ))}
    </div>
  );
}

/** Clipboard write with a selection fallback for hosts that gate `navigator.clipboard`. */
export async function copyText(text: string): Promise<boolean> {
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    /* fall through to the selection fallback */
  }
  try {
    const area = document.createElement('textarea');
    area.value = text;
    area.setAttribute('readonly', 'true');
    area.style.position = 'fixed';
    area.style.opacity = '0';
    document.body.appendChild(area);
    area.select();
    const ok = document.execCommand('copy');
    document.body.removeChild(area);
    return ok;
  } catch {
    return false;
  }
}

// ------------------------------------------------------------------------------- shell

export function SettingsWorkbench({
  open, page = null, anchor = null, onPageChange, onClose, onDirtyChange, ports, returnFocusTo, refreshKey = 0,
}: SettingsWorkbenchProps): JSX.Element | null {
  const rootRef = useRef<HTMLDivElement | null>(null);
  const keepRef = useRef<HTMLButtonElement | null>(null);
  const tabRefs = useRef<Partial<Record<SettingsPageId, HTMLButtonElement | null>>>({});

  const [selected, setActive] = useState<SettingsPageId>(() => page ?? readStoredPage() ?? 'profiles');
  const [previousRequest, setPreviousRequest] = useState({ open, page });
  let active = selected;
  if (previousRequest.open !== open || previousRequest.page !== page) {
    setPreviousRequest({ open, page });
    if (open) {
      active = page ?? (previousRequest.open ? selected : readStoredPage() ?? selected);
      setActive(active);
    }
  }
  const accounts = useAccounts(ports.accounts, open && (active === 'accounts' || active === 'engines'));
  const [snapshot, setSnapshot] = useState<SettingsSnapshot | null>(null);
  const [revision, setRevision] = useState(0);
  const [loading, setLoading] = useState(false);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [dirtyPages, setDirtyPages] = useState<Partial<Record<SettingsPageId, boolean>>>({});
  const [guard, setGuard] = useState(false);
  const [pageErrors, setPageErrors] = useState<Partial<Record<SettingsPageId, string | null>>>({});
  const [announcement, setAnnouncement] = useState('');
  const [discardSignal, setDiscardSignal] = useState(0);
  const [saving, setSaving] = useState<SettingsPageId | null>(null);
  const [update, setUpdate] = useState<UpdateSnapshot>({ status: null, descriptor: null });

  const savesRef = useRef<Partial<Record<SettingsPageId, SettingsSaveHandler | null>>>({});
  const revertsRef = useRef<Partial<Record<SettingsPageId, (() => void) | null>>>({});
  const portsRef = useRef(ports);
  portsRef.current = ports;
  const onCloseRef = useRef(onClose);
  onCloseRef.current = onClose;
  const onDirtyChangeRef = useRef(onDirtyChange);
  onDirtyChangeRef.current = onDirtyChange;
  const activeRef = useRef(active);
  activeRef.current = active;
  const dirtyRef = useRef(dirtyPages);
  dirtyRef.current = dirtyPages;
  const guardRef = useRef(guard);
  guardRef.current = guard;
  const savingRef = useRef(saving);
  savingRef.current = saving;
  const loadedRef = useRef(false);
  const loadedRefreshKey = useRef(refreshKey);
  const loadSeq = useRef(0);
  const returnFocus = useRef<Element | null>(null);
  const announcementTimer = useRef<number | null>(null);

  const load = useCallback(async (options?: { rescan?: boolean }): Promise<SettingsSnapshot | null> => {
    const seq = ++loadSeq.current;
    setLoading(true);
    setLoadError(null);
    try {
      const next = options?.rescan
        ? await portsRef.current.rescanEngines()
        : await portsRef.current.load();
      if (seq !== loadSeq.current) return null;
      setSnapshot(next);
      setRevision((value) => value + 1);
      return next;
    } catch (error) {
      if (seq !== loadSeq.current) return null;
      setLoadError(errorText(error));
      return null;
    } finally {
      if (seq === loadSeq.current) setLoading(false);
    }
  }, []);

  // ---- open / focus / close -------------------------------------------------------------

  const focusActiveTab = useCallback((): void => {
    tabRefs.current[activeRef.current]?.focus();
  }, []);

  const closeNow = useCallback((): void => {
    setGuard(false);
    setDirtyPages({});
    setPageErrors({});
    dirtyRef.current = {};
    for (const meta of SETTINGS_PAGES) {
      savesRef.current[meta.id] = null;
      revertsRef.current[meta.id] = null;
    }
    onDirtyChangeRef.current?.([]);
    const target = returnFocus.current;
    onCloseRef.current();
    nextFrame(() => {
      if (target instanceof HTMLElement && target.isConnected) target.focus();
    });
  }, []);

  const requestClose = useCallback((): void => {
    const dirty = SETTINGS_PAGES.filter((meta) => dirtyRef.current[meta.id]).map((meta) => meta.id);
    if (dirty.length) {
      setGuard(true);
      return;
    }
    closeNow();
  }, [closeNow]);

  const discardAndClose = useCallback((): void => {
    setDiscardSignal((value) => value + 1);
    closeNow();
  }, [closeNow]);

  const selectPage = useCallback((id: SettingsPageId): void => {
    setActive(id);
    writeStoredPage(id);
    setGuard(false);
    onPageChange?.(id);
  }, [onPageChange]);

  useEffect(() => {
    if (!open) {
      loadedRef.current = false;
      setGuard(false);
      setDirtyPages({});
      setPageErrors({});
      dirtyRef.current = {};
      return;
    }
    returnFocus.current = returnFocusTo ?? document.activeElement;
    nextFrame(focusActiveTab);
  }, [open, focusActiveTab, returnFocusTo]);

  // Every non-MCP page renders from the snapshot; navigating to one is what pulls it in.
  useEffect(() => {
    if (!open || active === 'mcp' || (loadedRef.current && loadedRefreshKey.current === refreshKey)) return;
    loadedRef.current = true;
    loadedRefreshKey.current = refreshKey;
    void load();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, active, refreshKey]);

  useEffect(() => {
    if (guard) nextFrame(() => keepRef.current?.focus());
  }, [guard]);

  useEffect(() => {
    if (!announcement) return undefined;
    if (announcementTimer.current !== null) clearTimeout(announcementTimer.current);
    announcementTimer.current = later(() => setAnnouncement(''), 3500);
    return () => {
      if (announcementTimer.current !== null) clearTimeout(announcementTimer.current);
    };
  }, [announcement]);

  // The update page reads a polled snapshot; one loop here keeps every page render pure. It only
  // runs while that page is the active one: opening the workbench elsewhere must not fetch updates.
  useEffect(() => {
    if (!open || active !== 'update') return undefined;
    let cancelled = false;
    const tick = async (): Promise<void> => {
      try {
        const next = await portsRef.current.readUpdate();
        if (!cancelled) setUpdate(next);
      } catch {
        /* keep the last known state: a failed poll is not a settings error */
      }
    };
    void tick();
    const timer = setInterval(() => { void tick(); }, 2500);
    return () => {
      cancelled = true;
      clearInterval(timer);
    };
  }, [open, active]);

  // ---- anchor deep link ---------------------------------------------------------------

  /**
   * One jump per `(open, page, anchor)`. The snapshot changes on every poll/refresh, and re-running
   * the scroll + page switch there would drag the reader back to the anchor after they navigated
   * away. A miss (target not rendered yet) keeps the key unconsumed so a later snapshot can land it.
   */
  const consumedAnchor = useRef<string | null>(null);
  useEffect(() => {
    if (!open) {
      consumedAnchor.current = null;
      return;
    }
    if (!anchor) {
      consumedAnchor.current = null;
      return;
    }
    let stale = false;
    const key = `${page ?? ''}|${anchor}`;
    if (consumedAnchor.current === key) return;
    const root = rootRef.current;
    if (!root) return;
    nextFrame(() => {
      if (stale || !root.isConnected || consumedAnchor.current === key) return;
      const findTarget = (id: string) => root.querySelector<HTMLElement>(`[id="${cssEscape(id)}"]`);
      const target = (active === 'engines' && anchor.startsWith('engine-') && !anchor.startsWith('engine-card-')
        ? findTarget(anchor.replace(/^engine-/, 'engine-card-'))
        : null) ?? findTarget(anchor);
      if (!target) return;
      const owner = target.closest<HTMLElement>('[data-page]')?.dataset.page;
      if (!page && owner && isSettingsPageId(owner) && owner !== active) {
        setActive(owner);
        return;
      }
      if (owner && owner !== active) return;
      consumedAnchor.current = key;
      target.scrollIntoView?.({ block: 'center' });
    });
    return () => { stale = true; };
  }, [open, page, anchor, active, snapshot]);

  // ---- dirty aggregation --------------------------------------------------------------

  const dirtyList = useMemo(
    () => SETTINGS_PAGES.filter((meta) => dirtyPages[meta.id]).map((meta) => meta.id),
    [dirtyPages],
  );
  const dirtyKey = dirtyList.join('|');
  const dirtyRefKey = useRef('');
  if (dirtyRefKey.current !== dirtyKey) {
    dirtyRefKey.current = dirtyKey;
    dirtyRef.current = Object.fromEntries(dirtyList.map((id) => [id, true]));
  }
  useEffect(() => {
    onDirtyChangeRef.current?.(dirtyList);
    // Keyed by the ids; the array identity changes on every render by design.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [dirtyKey]);
  const dirtyLabels = dirtyList.map((id) => settingsPageMeta(id).label).join('、');

  // ---- save dispatch (Ctrl+S and the foot's button both land here) ----------------------

  /**
   * Ctrl+S calls exactly the handler the page's own Save button calls, so the button morphs
   * (正在保存… / 已保存) instead of the key silently doing nothing visible. A clean page or a page
   * already saving is not asked to save: the shortcut mirrors the button's own eligibility.
   */
  const saveActive = useCallback(async (): Promise<boolean> => {
    const id = activeRef.current;
    const handler = savesRef.current[id];
    if (!handler) {
      setAnnouncement(`${settingsPageMeta(id).label}：没有需要保存的修改`);
      return false;
    }
    if (savingRef.current) return false;
    if (!dirtyRef.current[id]) {
      setAnnouncement(`${settingsPageMeta(id).label}：没有需要保存的修改`);
      return false;
    }
    setSaving(id);
    try {
      const ok = await handler();
      setAnnouncement(ok ? `${settingsPageMeta(id).label}：已保存` : `${settingsPageMeta(id).label}：保存未完成`);
      return ok;
    } catch (error) {
      setPageErrors((prev) => ({ ...prev, [id]: errorText(error) }));
      return false;
    } finally {
      setSaving((current) => (current === id ? null : current));
    }
  }, []);

  // ---- keyboard: Ctrl+S, Esc, Tab trap -------------------------------------------------

  useEffect(() => {
    if (!open) return undefined;
    const onKeyDown = (event: KeyboardEvent): void => {
      if (event.defaultPrevented || event.isComposing
        || document.querySelector('.modal-backdrop:not([hidden]), [data-command-modal], #updatePopover')) return;
      const mod = event.ctrlKey || event.metaKey;
      if (mod && event.key.toLowerCase() === 's') {
        event.preventDefault();
        void saveActive();
        return;
      }
      if (event.key === 'Escape') {
        // A page may have consumed Esc already (tooltip, note editor, inline confirm).
        event.preventDefault();
        if (guardRef.current) {
          setGuard(false);
          nextFrame(focusActiveTab);
          return;
        }
        requestClose();
        return;
      }
      if (event.key === 'Tab') {
        const root = rootRef.current;
        if (!root) return;
        const focusables = Array.from(root.querySelectorAll<HTMLElement>(FOCUSABLE)).filter(isVisible);
        if (!focusables.length) {
          event.preventDefault();
          root.focus();
          return;
        }
        const first = focusables[0];
        const last = focusables[focusables.length - 1];
        const current = document.activeElement;
        if (!current || !root.contains(current)) {
          event.preventDefault();
          first.focus();
        } else if (event.shiftKey && current === first) {
          event.preventDefault();
          last.focus();
        } else if (!event.shiftKey && current === last) {
          event.preventDefault();
          first.focus();
        }
      }
    };
    document.addEventListener('keydown', onKeyDown);
    return () => document.removeEventListener('keydown', onKeyDown);
  }, [open, focusActiveTab, requestClose, saveActive]);

  // ---- page bridges --------------------------------------------------------------------

  const bridges = useMemo(() => {
    const make = (id: SettingsPageId): SettingsPageBridge => ({
      revision,
      discardSignal,
      registerSave(handler) {
        savesRef.current[id] = handler;
      },
      registerRevert(revert) {
        revertsRef.current[id] = revert;
      },
      setDirty(dirty) {
        setDirtyPages((prev) => (prev[id] === dirty ? prev : { ...prev, [id]: dirty }));
      },
      announce(message) {
        setAnnouncement(message);
      },
      fail(message) {
        setPageErrors((prev) => ({ ...prev, [id]: message }));
      },
      clearError() {
        setPageErrors((prev) => (prev[id] ? { ...prev, [id]: null } : prev));
      },
      async refresh() {
        await load();
      },
    });
    return Object.fromEntries(
      SETTINGS_PAGES.map((meta) => [meta.id, make(meta.id)]),
    ) as Record<SettingsPageId, SettingsPageBridge>;
  }, [discardSignal, load, revision]);

  const engineIds = useMemo(
    () => (snapshot ? sortEngineIds(Object.keys(snapshot.engines)) : []),
    [snapshot],
  );

  // One data object per page per snapshot. Pages reseed on *this identity*, not on a counter that can
  // lag a render: a lagging revision would reseed a draft the person is already editing.
  const profilesData = useMemo(() => ({
    profiles: snapshot?.profiles ?? {},
    engines: snapshot?.engines ?? {},
    defaultCwd: snapshot?.defaultCwd ?? null,
    hubPort: snapshot?.hubPort ?? null,
  }), [snapshot]);
  const enginesData = useMemo(() => ({
    engines: snapshot?.engines ?? {},
    engineIds,
    profiles: snapshot?.profiles ?? {},
  }), [snapshot, engineIds]);
  const concurrencyData = useMemo(() => ({
    concurrency: snapshot?.concurrency ?? {},
    engines: snapshot?.engines ?? {},
    engineIds,
  }), [snapshot, engineIds]);
  const routingData = useMemo(() => ({
    engines: snapshot?.engines,
    routing: snapshot?.routing ?? { global_routing_instructions: '', subagent_idle_timeout_minutes: 0, routing_guide_markdown: '' },
  }), [snapshot]);
  const routingCriticData = useMemo(() => ({
    routingCritic: snapshot?.routingCritic ?? EMPTY_ROUTING_CRITIC,
  }), [snapshot]);
  const reviewerData = useMemo(() => ({
    reviewer: snapshot?.reviewer ?? EMPTY_REVIEWER,
  }), [snapshot]);
  const mcpData = useMemo(() => ({
    state: ports.mcp.state,
    endpointUrl: ports.mcp.endpointUrl,
  }), [ports]);

  const theme = useMemo(() => {
    const current = ports.readTheme();
    return { preference: current.preference, resolved: current.resolved };
  }, [ports]);
  const updateData = useMemo(() => ({ update, theme }), [update, theme]);

  if (!open) return null;

  const activeMeta = settingsPageMeta(active);
  const initialLoading = loading && !snapshot;
  const pageError = pageErrors[active] ?? null;

  return (
    <div
      class="swb"
      ref={rootRef}
      role="region"
      aria-label="设置"
      tabIndex={-1}
      data-layout={active === 'profiles' ? 'split' : 'wide'}
      data-active-page={active}
    >
      <header class="swb-head">
        {guard ? (
          <div class="swb-guard" role="alertdialog" aria-label="有未保存的修改" aria-live="assertive">
            <Icon name="alert" />
            <span class="swb-guard-text">有未保存的修改：{dirtyLabels}</span>
            <button type="button" class="btn btn-sm btn-danger-text" data-action="discard-close" onClick={discardAndClose}>
              放弃并关闭
            </button>
            <button
              type="button"
              class="btn btn-sm"
              data-autofocus
              ref={keepRef}
              onClick={() => {
                setGuard(false);
                nextFrame(focusActiveTab);
              }}
            >
              继续编辑
            </button>
          </div>
        ) : (
          <>
            <div class="swb-crumb">
              <Icon name="sliders" />
              <span>设置</span>
              <span class="swb-crumb-sep" aria-hidden="true">›</span>
              <span class="swb-crumb-page">{activeMeta.label}</span>
            </div>
            {dirtyLabels && (
              <span class="dirty-flag">
                <span class="swb-nav-dot" aria-hidden="true" />
                有未保存的修改（{dirtyLabels}）
              </span>
            )}
            <span class="swb-live" role="status" aria-live="polite">{announcement}</span>
            <kbd>Esc</kbd>
            <button
              type="button"
              class="icon-btn swb-close"
              data-action="close-settings"
              aria-label="关闭设置"
              title="关闭设置（Esc）"
              onClick={requestClose}
            >
              <Icon name="x" />
            </button>
          </>
        )}
      </header>

      <nav class="swb-nav" role="tablist" aria-orientation="vertical" aria-label="设置页面">
        {SETTINGS_PAGES.map((meta, index) => {
          const dirty = Boolean(dirtyPages[meta.id]);
          const selected = active === meta.id;
          return (
            <button
              type="button"
              key={meta.id}
              id={`swb-tab-${meta.id}`}
              class="swb-nav-item"
              role="tab"
              aria-selected={selected}
              aria-controls={`swb-panel-${meta.id}`}
              aria-label={dirty ? `${meta.label}（有未保存的修改）` : meta.label}
              title={meta.label}
              tabIndex={selected ? 0 : -1}
              ref={(node: HTMLButtonElement | null) => {
                tabRefs.current[meta.id] = node;
              }}
              onClick={() => selectPage(meta.id)}
              onKeyDown={(event) => {
                const last = SETTINGS_PAGES.length - 1;
                let nextIndex: number | null = null;
                if (event.key === 'ArrowDown') nextIndex = index === last ? 0 : index + 1;
                else if (event.key === 'ArrowUp') nextIndex = index === 0 ? last : index - 1;
                else if (event.key === 'Home') nextIndex = 0;
                else if (event.key === 'End') nextIndex = last;
                if (nextIndex === null) return;
                event.preventDefault();
                const nextId = SETTINGS_PAGES[nextIndex].id;
                selectPage(nextId);
                nextFrame(() => tabRefs.current[nextId]?.focus());
              }}
            >
              <Icon name={meta.icon.replace('#i-', '')} />
              <span class="swb-nav-label">{meta.label}</span>
              {dirty && <span class="swb-nav-dot" aria-hidden="true" />}
            </button>
          );
        })}
        <div class="swb-nav-foot">Ctrl+S 保存当前页 · Esc 关闭</div>
      </nav>

      <main class="swb-main">
        {loadError && (
          <div class="swb-load-error" role="alert">
            <Icon name="alert" />
            <span class="swb-load-error-text">{loadError}</span>
            <button type="button" class="btn btn-sm" data-action="retry-load" onClick={() => { void load(); }}>
              <Icon name="refresh" />
              重试
            </button>
          </div>
        )}

        {initialLoading && (
          <div class="swb-skeleton" aria-busy="true" aria-label="正在读取设置">
            <div class="swb-skeleton-bar is-wide" />
            <div class="swb-skeleton-bar is-mid" />
            <div class="swb-skeleton-card" />
            <div class="swb-skeleton-card" />
          </div>
        )}

        {snapshot && (
          <>
            <section
              class="swb-page"
              data-page="profiles"
              data-layout="split"
              role="tabpanel"
              id="swb-panel-profiles"
              aria-labelledby="swb-tab-profiles"
              hidden={active !== 'profiles'}
            >
              <ProfilesPage
                data={profilesData}
                loading={loading}
                error={loadError}
                onRetry={() => { void load(); }}
                active={active === 'profiles'}
                anchor={anchor}
                ports={ports}
                bridge={bridges.profiles}
                rescan={() => load({ rescan: true })}
                errorMessage={pageError}
              />
            </section>

            <section
              class="swb-page"
              data-page="engines"
              role="tabpanel"
              id="swb-panel-engines"
              aria-labelledby="swb-tab-engines"
              hidden={active !== 'engines'}
            >
              <EnginesPage
                accounts={ports.accounts ? accounts : undefined}
                manageAccounts={() => selectPage('accounts')}
                data={enginesData}
                loading={loading}
                error={loadError}
                onRetry={() => { void load(); }}
                active={active === 'engines'}
                anchor={anchor}
                ports={ports}
                bridge={bridges.engines}
                rescan={() => load({ rescan: true })}
              />
            </section>

            <section class="swb-page" data-page="accounts" role="tabpanel"
              id="swb-panel-accounts" aria-labelledby="swb-tab-accounts" hidden={active !== 'accounts'}>
              <AccountsPage accounts={accounts} models={() => selectPage('engines')} />
            </section>

            <section
              class="swb-page"
              data-page="concurrency"
              role="tabpanel"
              id="swb-panel-concurrency"
              aria-labelledby="swb-tab-concurrency"
              hidden={active !== 'concurrency'}
            >
              <ConcurrencyPage
                data={concurrencyData}
                loading={loading}
                error={loadError}
                onRetry={() => { void load(); }}
                active={active === 'concurrency'}
                anchor={anchor}
                ports={ports}
                bridge={bridges.concurrency}
                errorMessage={pageError}
              />
            </section>

            <section
              class="swb-page"
              data-page="routing"
              role="tabpanel"
              id="swb-panel-routing"
              aria-labelledby="swb-tab-routing"
              hidden={active !== 'routing'}
            >
              <RoutingPage
                data={routingData}
                loading={loading}
                error={loadError}
                onRetry={() => { void load(); }}
                active={active === 'routing'}
                anchor={anchor}
                ports={ports}
                bridge={bridges.routing}
                errorMessage={pageError}
              />
            </section>

            <section
              class="swb-page"
              data-page="routing-critic"
              role="tabpanel"
              id="swb-panel-routing-critic"
              aria-labelledby="swb-tab-routing-critic"
              hidden={active !== 'routing-critic'}
            >
              <RoutingCriticPage
                data={routingCriticData}
                loading={loading}
                error={loadError}
                onRetry={() => { void load(); }}
                active={active === 'routing-critic'}
                anchor={anchor}
                ports={ports}
                bridge={bridges['routing-critic']}
                errorMessage={pageError}
              />
            </section>

            <section
              class="swb-page"
              data-page="reviewer"
              role="tabpanel"
              id="swb-panel-reviewer"
              aria-labelledby="swb-tab-reviewer"
              hidden={active !== 'reviewer'}
            >
              <ReviewerPage
                data={reviewerData}
                loading={loading}
                error={loadError}
                onRetry={() => { void load(); }}
                active={active === 'reviewer'}
                anchor={anchor}
                ports={ports}
                bridge={bridges.reviewer}
                errorMessage={pageError}
              />
            </section>

            <section
              class="swb-page"
              data-page="update"
              role="tabpanel"
              id="swb-panel-update"
              aria-labelledby="swb-tab-update"
              hidden={active !== 'update'}
            >
              <UpdateAppPage
                data={updateData}
                loading={loading}
                error={loadError}
                onRetry={() => { void load(); }}
                active={active === 'update'}
                anchor={anchor}
                ports={ports}
                bridge={bridges.update}
                onRefreshUpdate={async () => {
                  try {
                    const next = await portsRef.current.readUpdate();
                    setUpdate(next);
                    return next;
                  } catch {
                    return null;
                  }
                }}
              />
            </section>
          </>
        )}

        {/*
          MCP needs no Hub settings: it renders straight from the topbar socket, so it stays
          reachable before a settings load, after one failed, and without ever fetching one.
        */}
        <section
          class="swb-page"
          data-page="mcp"
          role="tabpanel"
          id="swb-panel-mcp"
          aria-labelledby="swb-tab-mcp"
          hidden={active !== 'mcp'}
        >
          <McpPage
            data={mcpData}
            loading={loading}
            error={loadError}
            onRetry={() => { void load(); }}
            active={active === 'mcp'}
            anchor={anchor}
            ports={ports}
            bridge={bridges.mcp}
          />
        </section>
      </main>
    </div>
  );
}
