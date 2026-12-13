/**
 * The console theme preference: `dark` / `light` / `system`, stored locally, mirrored to the hub so
 * the desktop splash and the next window open on the same theme.
 *
 * The controller owns one `<html>` dataset (`data-theme`, `data-theme-pref`) and announces a change
 * as `hub:themechange` on the root, which is how xterm instances learn to re-read their palette.
 */
import type { ThemePreference, ResolvedTheme } from './theme-types';

export const THEME_KEY = 'subAgentHub.console.theme.v1';
export const THEME_MIRROR_PATH = '/api/hub/ui-theme';
export const THEME_EVENT = 'hub:themechange';

export const THEME_PREFERENCES: readonly ThemePreference[] = ['dark', 'light', 'system'];

export interface ThemeState {
  preference: ThemePreference;
  resolved: ResolvedTheme;
}

export interface ThemeStorage {
  getItem(key: string): string | null;
  setItem(key: string, value: string): void;
  removeItem?(key: string): void;
}

export interface ThemeMedia {
  matches: boolean;
  addEventListener?: (type: 'change', listener: () => void) => void;
  removeEventListener?: (type: 'change', listener: () => void) => void;
}

export interface ThemeMirror {
  /** `GET /api/hub/ui-theme`; `null` for 404 / unavailable. */
  read(): Promise<{ preference?: string } | null>;
  /** `POST /api/hub/ui-theme`; rejects on network / 5xx, which is the only surfaced error. */
  write(preference: ThemePreference): Promise<unknown>;
}

export interface ThemeMirrorOptions {
  /** Prefix for hub URLs, e.g. `''` (same origin) or the tunnel base. */
  baseUrl?: string;
  fetchImpl?: typeof fetch;
  timeoutMs?: number;
}

export interface ThemeControllerOptions {
  root?: HTMLElement | null;
  storage?: ThemeStorage | null;
  media?: ThemeMedia | null;
  mirror?: ThemeMirror | null;
  fallback?: ResolvedTheme;
}

export interface ThemeController {
  getState(): ThemeState;
  subscribe(listener: (state: ThemeState) => void): () => void;
  setPreference(preference: ThemePreference): Promise<void>;
  cycle(): Promise<void>;
  init(): Promise<void>;
  destroy(): void;
  getError(): string | null;
  dismissError(): void;
}

export function isThemePreference(value: unknown): value is ThemePreference {
  return value === 'dark' || value === 'light' || value === 'system';
}

export function resolveTheme(preference: ThemePreference, prefersLight: boolean): ResolvedTheme {
  if (preference === 'light') return 'light';
  if (preference === 'dark') return 'dark';
  return prefersLight ? 'light' : 'dark';
}

export function themePreferenceLabel(preference: ThemePreference): string {
  if (preference === 'light') return '浅色';
  if (preference === 'dark') return '深色';
  return '跟随系统';
}

export function nextThemePreference(preference: ThemePreference): ThemePreference {
  const index = THEME_PREFERENCES.indexOf(preference);
  return THEME_PREFERENCES[(index + 1) % THEME_PREFERENCES.length] ?? 'system';
}

function safeStorage(): ThemeStorage | null {
  try {
    return globalThis.localStorage ?? null;
  } catch {
    return null;
  }
}

function defaultMedia(): ThemeMedia | null {
  if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') return null;
  return window.matchMedia('(prefers-color-scheme: light)');
}

function readStored(storage: ThemeStorage | null): ThemePreference | null {
  if (!storage) return null;
  try {
    const value = storage.getItem(THEME_KEY);
    return isThemePreference(value) ? value : null;
  } catch {
    return null;
  }
}

function mirrorError(status: number, message: string): Error {
  return Object.assign(new Error(message), { status });
}

/**
 * The real desktop mirror (`desktop_theme_bridge.py`): `GET` seeds a page that has no local choice,
 * `POST` keeps the splash and the next window on the same theme.
 *
 * A source-mode hub answers `404` (the bridge is only mounted for a desktop-owned run); the caller
 * treats that as "no mirror here" and stays silent. `read()` never throws: a failed seed simply
 * leaves the local preference in charge.
 */
export function createHttpThemeMirror(options: ThemeMirrorOptions = {}): ThemeMirror {
  const base = options.baseUrl ?? '';
  const timeoutMs = options.timeoutMs ?? 5_000;

  const call = async (method: 'GET' | 'POST', body?: unknown): Promise<Response> => {
    const fetchImpl = options.fetchImpl ?? (typeof fetch === 'function' ? fetch.bind(globalThis) : null);
    if (!fetchImpl) throw mirrorError(0, '当前环境不支持网络请求');
    const controller = typeof AbortController === 'function' ? new AbortController() : null;
    const timer = controller ? setTimeout(() => controller.abort(), timeoutMs) : null;
    try {
      return await fetchImpl(`${base}${THEME_MIRROR_PATH}`, {
        method,
        cache: 'no-store',
        credentials: 'same-origin',
        headers: body === undefined
          ? { Accept: 'application/json' }
          : { Accept: 'application/json', 'Content-Type': 'application/json' },
        body: body === undefined ? undefined : JSON.stringify(body),
        signal: controller?.signal,
      });
    } finally {
      if (timer) clearTimeout(timer);
    }
  };

  return {
    async read() {
      let response: Response;
      try {
        response = await call('GET');
      } catch {
        return null;
      }
      if (!response.ok) return null;
      const payload = await response.json().catch(() => null);
      return payload && typeof payload === 'object' ? (payload as { preference?: string }) : null;
    },
    async write(preference: ThemePreference) {
      const response = await call('POST', { preference });
      if (!response.ok) throw mirrorError(response.status, `主题同步失败（${response.status}）`);
      return null;
    },
  };
}

/** The preference a document's `<html>` currently carries, when a test or the desktop seeded it. */
export function readDocumentPreference(root?: HTMLElement | null): ThemePreference | null {
  const element = root ?? (typeof document === 'undefined' ? null : document.documentElement);
  if (!element) return null;
  const pref = element.dataset.themePref;
  return isThemePreference(pref) ? pref : null;
}

export function createThemeController(options: ThemeControllerOptions = {}): ThemeController {
  const storage = options.storage === undefined ? safeStorage() : options.storage;
  const media = options.media === undefined ? defaultMedia() : options.media;
  const mirror: ThemeMirror | null = options.mirror ?? null;
  const root = options.root ?? (typeof document === 'undefined' ? null : document.documentElement);
  const fallback = options.fallback ?? 'dark';

  const listeners = new Set<(state: ThemeState) => void>();
  let preference: ThemePreference = readStored(storage) ?? readDocumentPreference(root) ?? 'system';
  let prefersLight = media?.matches ?? false;
  let resolved: ResolvedTheme = resolveTheme(preference, prefersLight) ?? fallback;
  let error: string | null = null;
  let initialized = false;
  let mediaBound = false;
  let storageBound = false;

  /** Bumped by every deliberate choice: an older seed/write that lands afterwards is discarded. */
  let epoch = 0;
  /** One mirror POST at a time; `wanted` always holds only the newest target. */
  let writing = false;
  let wanted: ThemePreference | null = null;
  let mirrored: ThemePreference | null = null;
  let mirrorGone = false;
  const waiters: Array<() => void> = [];

  function state(): ThemeState {
    return { preference, resolved };
  }

  function publish(): void {
    const next = state();
    for (const listener of [...listeners]) listener(next);
  }

  function apply(announce: boolean): void {
    const nextResolved = resolveTheme(preference, prefersLight);
    const previous = resolved;
    resolved = nextResolved;
    if (root) {
      root.dataset.theme = resolved;
      root.dataset.themePref = preference;
      // Native controls (selects, scrollbars, form fields) follow the same choice.
      root.style.colorScheme = resolved;
    }
    if (announce && previous !== resolved) {
      const detail = { preference, resolved, previous };
      if (typeof root?.dispatchEvent === 'function' && typeof CustomEvent === 'function') {
        root.dispatchEvent(new CustomEvent(THEME_EVENT, { detail }));
      } else if (typeof document !== 'undefined') {
        document.dispatchEvent(new CustomEvent(THEME_EVENT, { detail }));
      }
    }
    publish();
  }

  function store(pref: ThemePreference): void {
    if (!storage) return;
    try {
      storage.setItem(THEME_KEY, pref);
    } catch {
      /* storage may be denied in a locked-down profile; the theme still flips for this session */
    }
  }

  async function setPreference(next: ThemePreference, sync = true): Promise<void> {
    if (!isThemePreference(next)) return;
    preference = next;
    // Any deliberate choice (or another tab's choice) invalidates a seed that is still in flight.
    epoch += 1;
    store(preference);
    apply(true);
    if (!sync || !mirror) return;
    await requestMirror(preference);
  }

  async function cycle(): Promise<void> {
    await setPreference(nextThemePreference(preference));
  }

  /**
   * Serialised, latest-wins mirror writes. Only one `POST` is ever in flight, and a click that lands
   * while it runs replaces the queued target instead of queueing a second, older value — so a slow
   * `light` POST can never overwrite the `dark` the person just picked.
   *
   * A failed `POST` never drops a newer choice: the loop keeps going while `wanted` holds one, so the
   * theme the person picked *after* the failure still reaches the desktop. The error stays on screen
   * only while no later write has succeeded — a newer success clears it.
   */
  async function drainMirror(): Promise<void> {
    if (writing || !mirror || mirrorGone) return;
    writing = true;
    try {
      while (wanted !== null && !mirrorGone) {
        const target = wanted;
        wanted = null;
        if (target === mirrored) continue;
        try {
          await mirror.write(target);
          mirrored = target;
          if (error) {
            error = null;
            publish();
          }
        } catch (failure) {
          const status = (failure as { status?: unknown })?.status;
          if (status === 404) {
            // No desktop bridge on this hub (source mode): the local choice is the whole story.
            mirrorGone = true;
            break;
          }
          error = '主题已在本机切换，但未能同步到桌面端';
          publish();
          // A newer preference queued during this POST is not the failure's collateral: send it now,
          // and let its success clear the error above. Only an empty queue ends the attempt.
          if (wanted === null) break;
        }
      }
    } finally {
      writing = false;
      while (waiters.length) waiters.shift()?.();
    }
  }

  function requestMirror(pref: ThemePreference): Promise<void> {
    if (!mirror || mirrorGone) return Promise.resolve();
    wanted = pref;
    if (writing) return new Promise<void>((resolve) => { waiters.push(resolve); });
    return drainMirror();
  }

  async function init(): Promise<void> {
    if (initialized) return;
    initialized = true;
    apply(false);
    if (media && !mediaBound) {
      media.addEventListener?.('change', () => {
        prefersLight = media.matches;
        if (preference === 'system') apply(true);
      });
      mediaBound = true;
    }
    if (typeof window !== 'undefined' && !storageBound) {
      window.addEventListener('storage', (event) => {
        if (event.key !== THEME_KEY) return;
        const next = isThemePreference(event.newValue) ? event.newValue : 'system';
        if (next === preference) return;
        preference = next;
        epoch += 1;
        apply(true);
      });
      storageBound = true;
    }
    if (readStored(storage) !== null || !mirror) return;
    const origin = epoch;
    let remote: { preference?: string } | null = null;
    try {
      remote = await mirror.read();
    } catch {
      return; // no bridge: stay on the local preference
    }
    // The seed is stale the moment the person picks a theme, or another tab writes one: drop it.
    if (epoch !== origin) return;
    if (readStored(storage) !== null) return;
    if (!isThemePreference(remote?.preference)) return;
    mirrored = remote.preference;
    // Seed from the desktop's mirror without writing it straight back.
    await setPreference(remote.preference, false);
  }

  function destroy(): void {
    listeners.clear();
  }

  // The very first paint: the inline bootstrap in `index.html` already ran, but a direct mount (tests,
  // a second island) still needs the dataset to describe the same decision.
  if (root && !root.dataset.theme) apply(false);

  return {
    getState: state,
    subscribe(listener) {
      listeners.add(listener);
      return () => listeners.delete(listener);
    },
    setPreference: (next: ThemePreference) => setPreference(next),
    cycle,
    init,
    destroy,
    getError: () => error,
    dismissError: () => {
      if (!error) return;
      error = null;
      publish();
    },
  };
}

// ------------------------------------------------------------------------ the live singleton

let singleton: ThemeController | null = null;

/** The console-wide controller; created on first use so importing the bundle mounts nothing. */
export function consoleTheme(): ThemeController {
  // The production controller carries the real mirror: it seeds from the desktop on first run and
  // keeps the splash/next window on the same theme afterwards. A source-mode hub 404s, which the
  // mirror treats as "nothing to sync" instead of an error.
  if (!singleton) singleton = createThemeController({ mirror: createHttpThemeMirror() });
  return singleton;
}

/** Replace the singleton (tests, or a host that seeds a fake mirror). */
export function setConsoleTheme(controller: ThemeController | null): void {
  singleton = controller;
}

export type { ThemePreference, ResolvedTheme };
