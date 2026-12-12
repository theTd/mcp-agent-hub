/**
 * The four-tier feedback layer the Wave 0 console uses instead of transient toasts.
 *
 *   L1 `morph()`      — action-local pending / success / error on the control that was clicked
 *   L1 `fieldError()` — one inline validation sentence under the offending input
 *   L2 `banner()`     — persistent, scoped, prioritised message strip under the top bar
 *   L3 `snackbar()`   — one slim bottom bar for cross-region or undoable completions
 *
 * Everything is rendered with text nodes only (no `innerHTML`), every timer is owned by this module
 * so a second call replaces the first, and a failure inside an undo action is routed to `banner()`.
 */
import { h, render } from 'preact';

import { BannerStack, SnackbarStack } from './FeedbackLayer';

export type FeedbackTone = 'run' | 'warning' | 'danger' | 'success';

export type MorphState = 'pending' | 'success' | 'error';

export interface MorphOptions {
  state: MorphState;
  text?: string;
  timeoutMs?: number;
}

export interface FeedbackAction {
  label: string;
  run: () => void;
}

export interface BannerOptions {
  id?: string;
  message: string;
  tone?: FeedbackTone;
  /** Element (or element id) to render inside; defaults to `#bannerSlot`. */
  scope?: Element | string | null;
  action?: FeedbackAction | null;
  dismissible?: boolean;
  autoClearMs?: number;
  onDismiss?: () => void;
  details?: readonly { label: string; run?: () => void }[];
  detailsLabel?: string;
}

export interface BannerEntry {
  id: string;
  message: string;
  tone: FeedbackTone;
  action: FeedbackAction | null;
  dismissible: boolean;
}

export interface BannerHandle {
  (): void;
  id: string;
}

export interface SnackbarOptions {
  message: string;
  tone?: FeedbackTone;
  durationMs?: number;
  undo?: FeedbackAction | null;
}

export interface SnackbarEntry {
  id: string;
  message: string;
  tone: FeedbackTone;
  durationMs: number;
  undo: FeedbackAction | null;
}

const TONE_RANK: Readonly<Record<FeedbackTone, number>> = {
  danger: 3,
  warning: 2,
  run: 1,
  success: 1,
};

const MAX_SNACKBAR_QUEUE = 3;
const DEFAULT_SNACKBAR_MS = 4_000;

// ---------------------------------------------------------------------------- store

interface BannerRecord extends BannerEntry {
  host: Element;
  onDismiss?: BannerOptions['onDismiss'];
  details?: BannerOptions['details'];
  detailsLabel?: string;
}

let bannerSeq = 0;
let snackbarSeq = 0;
const banners: BannerRecord[] = [];
const bannerTimers = new Map<string, ReturnType<typeof setTimeout>>();
let activeSnackbar: SnackbarEntry | null = null;
const snackbarQueue: SnackbarEntry[] = [];
let snackbarTimer: ReturnType<typeof setTimeout> | null = null;

interface HostState {
  wrapper: HTMLElement;
  kind: 'banner' | 'snackbar';
}
const hosts = new Map<Element, HostState>();

function defaultBannerHost(): Element | null {
  if (typeof document === 'undefined') return null;
  return document.getElementById('bannerSlot') ?? document.body;
}

function defaultSnackbarHost(): Element | null {
  if (typeof document === 'undefined') return null;
  return document.getElementById('snackbarSlot') ?? document.body;
}

function resolveHost(scope: Element | string | null | undefined, kind: 'banner' | 'snackbar'): Element | null {
  if (scope instanceof Element) return scope;
  if (typeof scope === 'string' && scope) {
    const found = typeof document === 'undefined' ? null : document.getElementById(scope);
    if (found) return found;
  }
  return kind === 'banner' ? defaultBannerHost() : defaultSnackbarHost();
}

function ensureHost(host: Element, kind: 'banner' | 'snackbar'): HostState {
  const existing = hosts.get(host);
  if (existing && existing.kind === kind) return existing;
  const wrapper = document.createElement('div');
  wrapper.className = kind === 'banner' ? 'banner-stack' : 'snackbar-stack';
  host.appendChild(wrapper);
  const state: HostState = { wrapper, kind };
  hosts.set(host, state);
  return state;
}

function sortedBanners(host: Element): BannerEntry[] {
  return banners
    .filter((entry) => entry.host === host)
    .slice()
    .sort((left, right) => TONE_RANK[right.tone] - TONE_RANK[left.tone]);
}

function paint(host: Element): void {
  const state = ensureHost(host, 'banner');
  render(
    h(BannerStack, {
      entries: sortedBanners(host),
      onDismiss: (id: string) => {
        const entry = banners.find((banner) => banner.id === id);
        try {
          entry?.onDismiss?.();
        } finally {
          if (banners.find((banner) => banner.id === id) === entry) clearBanner(id);
        }
      },
      onAction: (id: string) => runBannerAction(id),
    }),
    state.wrapper,
  );
  for (const node of state.wrapper.querySelectorAll<HTMLElement>('[data-banner-id]')) {
    const entry = banners.find((banner) => banner.id === node.dataset.bannerId);
    const previous = node.querySelector<HTMLDetailsElement>('.banner-details');
    if (!entry?.details?.length) {
      previous?.remove();
      continue;
    }
    const details = document.createElement('details');
    details.className = 'banner-details';
    details.open = previous?.open ?? false;
    const summary = document.createElement('summary');
    summary.textContent = entry.detailsLabel ?? '查看详情';
    const list = document.createElement('ul');
    for (const item of entry.details) {
      const row = document.createElement('li');
      if (item.run) {
        const button = document.createElement('button');
        button.type = 'button';
        button.className = 'banner-action';
        button.textContent = item.label;
        button.addEventListener('click', item.run);
        row.append(button);
      } else {
        row.textContent = item.label;
      }
      list.append(row);
    }
    details.append(summary, list);
    if (previous) previous.replaceWith(details);
    else node.querySelector('.banner-text')?.after(details);
  }
}

function paintSnackbar(): void {
  const host = defaultSnackbarHost();
  if (!host) return;
  const state = ensureHost(host, 'snackbar');
  render(
    h(SnackbarStack, {
      entry: activeSnackbar,
      onDismiss: () => dismissSnackbar(),
      onUndo: () => runSnackbarUndo(),
      onPausedChange: (paused: boolean) => setSnackbarPaused(paused),
    }),
    state.wrapper,
  );
}

function clearBannerTimer(id: string): void {
  const timer = bannerTimers.get(id);
  if (timer !== undefined) {
    clearTimeout(timer);
    bannerTimers.delete(id);
  }
}

export function clearBanner(id: string): void {
  clearBannerTimer(id);
  const index = banners.findIndex((entry) => entry.id === id);
  if (index < 0) return;
  const [removed] = banners.splice(index, 1);
  if (removed) paint(removed.host);
}

function runBannerAction(id: string): void {
  const entry = banners.find((item) => item.id === id);
  if (!entry?.action) return;
  try {
    entry.action.run();
  } catch (error) {
    banner({
      id: `${id}-error`,
      message: error instanceof Error ? error.message : String(error ?? '操作失败'),
      tone: 'danger',
    });
  }
}

/**
 * L2: one persistent, scoped banner. A repeated `id` updates the banner in place instead of stacking
 * a second copy; tones order the stack (danger > warning > run/success) so the worst news is first.
 */
export function banner(options: BannerOptions): BannerHandle {
  const host = resolveHost(options.scope, 'banner');
  const id = options.id ?? `banner-${(bannerSeq += 1)}`;
  if (!host) {
    const noop = (() => undefined) as BannerHandle;
    noop.id = id;
    return noop;
  }
  const entry: BannerRecord = {
    id,
    message: options.message,
    tone: options.tone ?? 'run',
    action: options.action ?? null,
    dismissible: options.dismissible !== false,
    onDismiss: options.onDismiss,
    details: options.details,
    detailsLabel: options.detailsLabel,
    host,
  };
  const existing = banners.findIndex((item) => item.id === id);
  if (existing >= 0) banners.splice(existing, 1);
  banners.push(entry);
  clearBannerTimer(id);
  if (options.autoClearMs && options.autoClearMs > 0) {
    bannerTimers.set(id, setTimeout(() => clearBanner(id), options.autoClearMs));
  }
  paint(entry.host);
  const handle = (() => clearBanner(id)) as BannerHandle;
  handle.id = id;
  return handle;
}

// -------------------------------------------------------------------------- snackbar

function clearSnackbarTimer(): void {
  if (snackbarTimer !== null) {
    clearTimeout(snackbarTimer);
    snackbarTimer = null;
  }
}

function scheduleSnackbar(entry: SnackbarEntry): void {
  clearSnackbarTimer();
  snackbarTimer = setTimeout(() => dismissSnackbar(), entry.durationMs);
}

/** L3: one slim bottom bar; at most one visible and three waiting behind it. */
export function snackbar(options: SnackbarOptions): () => void {
  const entry: SnackbarEntry = {
    id: `snackbar-${(snackbarSeq += 1)}`,
    message: options.message,
    tone: options.tone ?? 'run',
    durationMs: options.durationMs ?? DEFAULT_SNACKBAR_MS,
    undo: options.undo ?? null,
  };
  if (!activeSnackbar) {
    activeSnackbar = entry;
    paintSnackbar();
    scheduleSnackbar(entry);
  } else if (snackbarQueue.length < MAX_SNACKBAR_QUEUE) {
    snackbarQueue.push(entry);
  }
  return () => dismissSnackbar(entry.id);
}

function dismissSnackbar(id?: string): void {
  if (id && activeSnackbar && activeSnackbar.id !== id) {
    const index = snackbarQueue.findIndex((entry) => entry.id === id);
    if (index >= 0) snackbarQueue.splice(index, 1);
    return;
  }
  clearSnackbarTimer();
  activeSnackbar = snackbarQueue.shift() ?? null;
  paintSnackbar();
  if (activeSnackbar) scheduleSnackbar(activeSnackbar);
}

function runSnackbarUndo(): void {
  const entry = activeSnackbar;
  if (!entry?.undo) return;
  const action = entry.undo;
  // The undo runs at most once: drop the bar before the action so a double click cannot replay it.
  dismissSnackbar();
  try {
    action.run();
  } catch (error) {
    banner({
      message: error instanceof Error ? error.message : String(error ?? '撤销失败'),
      tone: 'danger',
    });
  }
}

/** Pause the visible bar's dismissal clock while the pointer or focus rests on it. */
export function setSnackbarPaused(paused: boolean): void {
  if (!activeSnackbar) return;
  if (paused) clearSnackbarTimer();
  else scheduleSnackbar(activeSnackbar);
}

// ------------------------------------------------------------------------------ morph

interface MorphRecord {
  status: HTMLElement;
  timer: ReturnType<typeof setTimeout> | null;
  minWidth: string;
  addedAnchorClass: boolean;
  /** Wrappers around the anchor's own bare text: `visibility` cannot reach a text node. */
  bareWrappers: HTMLSpanElement[];
}

const morphRecords = new WeakMap<Element, MorphRecord>();

const DEFAULT_OK_MS = 1_200;
const DEFAULT_ERROR_MS = 2_000;

function morphGlyph(state: MorphState): string {
  if (state === 'success') return '✓';
  if (state === 'error') return '✗';
  return '…';
}

/**
 * L1: show a state on the control that was clicked without replacing it (its listeners survive) and
 * without letting the label width jump (the current width is locked while the state is visible).
 */
export function morph(anchor: Element, options: MorphOptions): () => void {
  if (typeof HTMLElement === 'undefined' || !(anchor instanceof HTMLElement)) return () => undefined;
  let record = morphRecords.get(anchor);
  if (!record) {
    const status = document.createElement('span');
    status.className = 'morph-status';
    // `visibility: hidden` on the children cannot reach a bare text node, and a legacy button such as
    // `[icon]保存配置` is exactly that — the old label used to sit underneath the morphed one. Wrap
    // each real text node (listeners on the icons stay untouched) and unwrap it on clear.
    const bareWrappers: HTMLSpanElement[] = [];
    for (const node of Array.from(anchor.childNodes)) {
      if (node.nodeType !== 3 || !(node.textContent ?? '').trim()) continue;
      const wrapper = document.createElement('span');
      wrapper.className = 'morph-bare';
      anchor.replaceChild(wrapper, node);
      wrapper.appendChild(node);
      bareWrappers.push(wrapper);
    }
    anchor.appendChild(status);
    const addedAnchorClass = !anchor.classList.contains('morph-anchor');
    if (addedAnchorClass) anchor.classList.add('morph-anchor');
    record = {
      status,
      timer: null,
      minWidth: anchor.style.minWidth,
      addedAnchorClass,
      bareWrappers,
    };
    morphRecords.set(anchor, record);
    const width = typeof anchor.getBoundingClientRect === 'function' ? anchor.getBoundingClientRect().width : 0;
    if (width > 0) anchor.style.minWidth = `${Math.ceil(width)}px`;
  }
  if (record.timer !== null) {
    clearTimeout(record.timer);
    record.timer = null;
  }
  const text = options.text ?? morphGlyph(options.state);
  record.status.textContent = text;
  anchor.dataset.morphState = options.state;
  const timeout = options.timeoutMs ?? (options.state === 'success'
    ? DEFAULT_OK_MS
    : options.state === 'error'
      ? DEFAULT_ERROR_MS
      : 0);
  const clear = (): void => {
    const current = morphRecords.get(anchor);
    if (!current) return;
    if (current.timer !== null) clearTimeout(current.timer);
    current.timer = null;
    current.status.remove();
    for (const wrapper of current.bareWrappers) {
      const parent = wrapper.parentNode;
      if (!parent) continue;
      while (wrapper.firstChild) parent.insertBefore(wrapper.firstChild, wrapper);
      wrapper.remove();
    }
    morphRecords.delete(anchor);
    anchor.style.minWidth = current.minWidth;
    delete anchor.dataset.morphState;
    if (current.addedAnchorClass) anchor.classList.remove('morph-anchor');
  };
  if (timeout > 0) {
    record.timer = setTimeout(clear, timeout);
  }
  return clear;
}

// ------------------------------------------------------------------------ fieldError

interface FieldRecord {
  input: HTMLElement;
  element: HTMLParagraphElement;
  bound: boolean;
}

const fieldRecords = new WeakMap<HTMLElement, FieldRecord>();

function descriptionTokens(input: HTMLElement): string[] {
  return (input.getAttribute('aria-describedby') ?? '')
    .split(/\s+/)
    .filter(Boolean);
}

function setDescriptionTokens(input: HTMLElement, tokens: string[]): void {
  const unique = [...new Set(tokens)];
  if (unique.length) input.setAttribute('aria-describedby', unique.join(' '));
  else input.removeAttribute('aria-describedby');
}

/**
 * L1: one inline validation sentence under `input`. The `aria-describedby` token this function owns
 * is appended to whatever the field already pointed at and removed again on clear.
 */
export function fieldError(
  input: HTMLElement,
  message: string | null,
): { message: string | null; element: HTMLParagraphElement | null } {
  if (typeof HTMLElement === 'undefined' || !(input instanceof HTMLElement)) {
    return { message: null, element: null };
  }
  const text = typeof message === 'string' && message.trim() ? message.trim() : null;
  let record = fieldRecords.get(input);
  if (!record) {
    const element = document.createElement('p');
    element.className = 'field-error';
    element.hidden = true;
    element.id = `${input.id || 'field'}-error-${Math.floor(Math.random() * 1e6).toString(36)}`;
    const container = input.closest('.field') ?? input.parentElement;
    if (container) container.appendChild(element);
    else input.insertAdjacentElement('afterend', element);
    record = { input, element, bound: false };
    fieldRecords.set(input, record);
  }
  if (!record.bound) {
    // The next edit clears the message: the person has already started fixing it.
    input.addEventListener('input', () => fieldError(input, null));
    input.addEventListener('change', () => fieldError(input, null));
    record.bound = true;
  }
  const tokens = descriptionTokens(input).filter((token) => token !== record.element.id);
  if (text) {
    record.element.textContent = text;
    record.element.hidden = false;
    input.classList.add('is-invalid');
    input.setAttribute('aria-invalid', 'true');
    tokens.push(record.element.id);
  } else {
    record.element.textContent = '';
    record.element.hidden = true;
    input.classList.remove('is-invalid');
    input.removeAttribute('aria-invalid');
  }
  setDescriptionTokens(input, tokens);
  return { message: text, element: record.element };
}

// --------------------------------------------------------------------------- announcer

let announcer: HTMLElement | null = null;

/** Polite, visually hidden announcement for actions whose confirmation is not on screen. */
export function announce(message: string): void {
  if (typeof document === 'undefined') return;
  if (!announcer || !announcer.isConnected) {
    announcer = document.createElement('p');
    announcer.className = 'sr-only';
    announcer.setAttribute('role', 'status');
    announcer.setAttribute('aria-live', 'polite');
    document.body.appendChild(announcer);
  }
  announcer.textContent = '';
  // Clear first so repeating the same sentence is announced again.
  setTimeout(() => {
    if (announcer) announcer.textContent = message;
  }, 30);
}

// ----------------------------------------------------------------------------- test API

/** The current banner stack, in render order (tests and the island read this). */
export function bannerEntries(): readonly BannerEntry[] {
  return banners.slice().sort((left, right) => TONE_RANK[right.tone] - TONE_RANK[left.tone]);
}

export function activeSnackbarEntry(): SnackbarEntry | null {
  return activeSnackbar;
}

export function queuedSnackbarCount(): number {
  return snackbarQueue.length;
}

/** Remove every banner and bar; used by tests and by a full remount. */
export function resetFeedback(): void {
  for (const entry of banners.splice(0, banners.length)) clearBannerTimer(entry.id);
  snackbarQueue.length = 0;
  activeSnackbar = null;
  clearSnackbarTimer();
  for (const [host, state] of hosts) {
    render(null, state.wrapper);
    state.wrapper.remove();
    hosts.delete(host);
  }
}

/** Mount the two default slots (`#bannerSlot`, `#snackbarSlot`) so the layer is live. */
export function mountFeedbackLayer(slots: { banner?: Element | null; snackbar?: Element | null } = {}): () => void {
  const bannerHost = slots.banner ?? defaultBannerHost();
  const snackbarHost = slots.snackbar ?? defaultSnackbarHost();
  if (bannerHost) {
    ensureHost(bannerHost, 'banner');
    paint(bannerHost);
  }
  if (snackbarHost) {
    ensureHost(snackbarHost, 'snackbar');
    paintSnackbar();
  }
  return () => resetFeedback();
}
