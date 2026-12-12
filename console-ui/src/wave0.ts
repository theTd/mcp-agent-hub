/**
 * Wave 0 public entry for the console islands.
 *
 * `static/js/*.js` imports this bundle (through `/static/dist/wave0.mjs`), and `index.html` gets its
 * islands mounted by `mountWave0()`. Importing the module mounts nothing: every DOM touch happens
 * inside a function, which is what the smoke test in `desktop/scripts/test-console-update.mjs`
 * relies on.
 */
import './wave0.css';
import './status-rail.css';
import './topbar-shell.css';
import './fleet-rail.css';
import './thumbnail-wall.css';
import './workspace-tabs.css';
import './approval-deck.css';
import './launch-modal.css';
import './transcript-diff.css';
import './steer-composer.css';
import './inspector-drawer.css';

export { mountWave1 } from './wave1';
export { withResumeGap } from './pane-terminal';

import { h, render } from 'preact';

import {
  announce,
  banner,
  bannerEntries,
  fieldError,
  morph,
  mountFeedbackLayer,
  resetFeedback,
  snackbar,
  type BannerHandle,
  type BannerOptions,
  type FeedbackTone,
  type MorphOptions,
  type MorphState,
  type SnackbarOptions,
} from './feedback';
import { FeedbackLayer } from './FeedbackLayer';
import {
  consoleTheme,
  createHttpThemeMirror,
  createThemeController,
  isThemePreference,
  nextThemePreference,
  resolveTheme,
  setConsoleTheme,
  THEME_EVENT,
  THEME_KEY,
  THEME_MIRROR_PATH,
  themePreferenceLabel,
  type ThemeController,
  type ThemeState,
} from './theme';
import type { ResolvedTheme, ThemePreference } from './theme-types';
import { readTerminalTheme, XTERM_THEME_DARK, XTERM_THEME_LIGHT, type XtermTheme } from './terminal-theme';
import { ThemeIsland } from './ThemeIsland';
import {
  createUpdateController,
  UPDATE_FAST_POLL_MS,
  UPDATE_FAST_POLL_WINDOW_MS,
  UPDATE_JUST_UPDATED_MS,
  UPDATE_POLL_MS,
  type ActOutcome,
  type UpdateController,
  type UpdateRequestBody,
  type UpdateTimers,
  type UpdateTransport,
  type UpdateViewState,
  type UpdateVisibility,
} from './update-controller';
import {
  bridgeChanged,
  canonicalVersion,
  compareVersions,
  deriveUpdateButton,
  errorHintText,
  findReceipt,
  formatMiB,
  formatMiBPair,
  FRESH_CHECK_MS,
  GENERIC_UPDATE_ERROR,
  versionLabel,
  type DesktopUpdateStatus,
  type UpdateActionName,
  type UpdateButtonDescriptor,
  type UpdateClientInfo,
  type UpdateConsoleState,
} from './update-state';
import { UpdateIsland } from './UpdateIsland';
import { UpdateSettingsIsland } from './UpdateSettingsIsland';

export {
  announce,
  banner,
  bannerEntries,
  bridgeChanged,
  canonicalVersion,
  compareVersions,
  consoleTheme,
  createHttpThemeMirror,
  createThemeController,
  createUpdateController,
  deriveUpdateButton,
  errorHintText,
  FeedbackLayer,
  fieldError,
  findReceipt,
  formatMiB,
  formatMiBPair,
  FRESH_CHECK_MS,
  GENERIC_UPDATE_ERROR,
  isThemePreference,
  morph,
  mountFeedbackLayer,
  nextThemePreference,
  readTerminalTheme,
  resetFeedback,
  resolveTheme,
  setConsoleTheme,
  snackbar,
  THEME_EVENT,
  THEME_KEY,
  THEME_MIRROR_PATH,
  themePreferenceLabel,
  ThemeIsland,
  UPDATE_FAST_POLL_MS,
  UPDATE_FAST_POLL_WINDOW_MS,
  UPDATE_JUST_UPDATED_MS,
  UPDATE_POLL_MS,
  UpdateIsland,
  UpdateSettingsIsland,
  versionLabel,
  XTERM_THEME_DARK,
  XTERM_THEME_LIGHT,
};

export type {
  ActOutcome,
  BannerHandle,
  BannerOptions,
  DesktopUpdateStatus,
  FeedbackTone,
  MorphOptions,
  MorphState,
  ResolvedTheme,
  SnackbarOptions,
  ThemeController,
  ThemePreference,
  ThemeState,
  UpdateActionName,
  UpdateButtonDescriptor,
  UpdateClientInfo,
  UpdateConsoleState,
  UpdateController,
  UpdateRequestBody,
  UpdateTimers,
  UpdateTransport,
  UpdateViewState,
  UpdateVisibility,
  XtermTheme,
};

// ------------------------------------------------------------------------------ HTTP transport

export interface Wave0TransportOptions {
  /** Prefix for hub URLs, e.g. `''` (same origin) or the tunnel base. */
  baseUrl?: string;
  fetchImpl?: typeof fetch;
  timeoutMs?: number;
}

function hubError(status: number, message: string, retryAfter: number | null): Error {
  const error = new Error(message);
  Object.assign(error, { status, retryAfter });
  return error;
}

async function readPayload(response: Response): Promise<unknown> {
  const type = response.headers.get('content-type') ?? '';
  if (type.includes('application/json')) {
    try {
      return await response.json();
    } catch {
      return null;
    }
  }
  try {
    return await response.text();
  } catch {
    return null;
  }
}

function detailOf(payload: unknown): string | null {
  if (payload && typeof payload === 'object') {
    const detail = (payload as { detail?: unknown }).detail;
    if (typeof detail === 'string' && detail.trim()) return detail.trim();
  }
  return null;
}

/** The two bridge calls the update surface owns, with retry-after and status preserved on errors. */
export function createHubTransport(options: Wave0TransportOptions = {}): UpdateTransport {
  const base = options.baseUrl ?? '';
  const fetchImpl = options.fetchImpl ?? (typeof fetch === 'function' ? fetch.bind(globalThis) : null);
  const timeoutMs = options.timeoutMs ?? 5_000;

  const call = async (method: 'GET' | 'POST', path: string, body?: unknown): Promise<Response> => {
    if (!fetchImpl) throw hubError(0, '当前环境不支持网络请求', null);
    const controller = typeof AbortController === 'function' ? new AbortController() : null;
    const timer = controller
      ? setTimeout(() => controller.abort(), timeoutMs)
      : null;
    try {
      return await fetchImpl(`${base}${path}`, {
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
    async status() {
      const response = await call('GET', '/api/hub/desktop-update/status');
      const payload = await readPayload(response);
      if (response.status === 404) return null;
      if (!response.ok) {
        throw hubError(response.status, detailOf(payload) ?? `状态读取失败（${response.status}）`, null);
      }
      return payload && typeof payload === 'object' ? (payload as DesktopUpdateStatus) : null;
    },
    async request(body: UpdateRequestBody) {
      const response = await call('POST', '/api/hub/desktop-update/request', body);
      const payload = await readPayload(response);
      if (!response.ok) {
        const retryAfter = Number(response.headers.get('retry-after'));
        throw hubError(
          response.status,
          detailOf(payload) ?? `更新请求失败（${response.status}）`,
          Number.isFinite(retryAfter) ? retryAfter : null,
        );
      }
      return payload && typeof payload === 'object' ? (payload as { request_id?: string }) : null;
    },
  };
}

// ------------------------------------------------------------------------------------ mounting

export interface Wave0MountOptions {
  baseUrl?: string;
  fetchImpl?: typeof fetch;
  /** Overrides for the DOM slots; by default the ids `index.html` renders are used. */
  updateRoot?: Element | null;
  themeRoot?: Element | null;
  settingsRoot?: Element | null;
  bannerSlot?: Element | null;
  snackbarSlot?: Element | null;
  client?: UpdateClientInfo;
  getActiveSessionCount?: () => number;
  theme?: ThemeController;
  storage?: Storage | null;
  timers?: UpdateTimers;
  visibility?: UpdateVisibility;
  /** Skip the update controller entirely (a page with only the theme control). */
  withoutUpdate?: boolean;
}

export interface Wave0Handle {
  updateController: UpdateController | null;
  theme: ThemeController;
  destroy(): void;
}

function mountAt(root: Element | null | undefined, vnode: Parameters<typeof render>[0]): Element | null {
  if (!root) return null;
  render(vnode, root);
  return root;
}

/**
 * Mount every island the console page declares. Safe to call once per document; the returned handle
 * unmounts the trees and stops polling.
 */
export function mountWave0(options: Wave0MountOptions = {}): Wave0Handle {
  if (typeof document === 'undefined') {
    throw new Error('mountWave0 needs a document');
  }
  const find = (id: string): Element | null => document.getElementById(id);
  const updateRoot = options.updateRoot ?? find('updateIsland');
  const themeRoot = options.themeRoot ?? find('themeIsland');
  const settingsRoot = options.settingsRoot ?? find('updateSettingsIsland');
  const theme = options.theme ?? consoleTheme();

  const controller = options.withoutUpdate
    ? null
    : createUpdateController({
      transport: createHubTransport({ baseUrl: options.baseUrl, fetchImpl: options.fetchImpl }),
      client: options.client ?? { kind: 'desktop' },
      storage: options.storage,
      timers: options.timers,
      visibility: options.visibility,
    });

  const mounted: Element[] = [];
  const add = (root: Element | null): void => {
    if (root) mounted.push(root);
  };

  if (controller) {
    add(mountAt(updateRoot, h(UpdateIsland, {
      controller,
      getActiveSessionCount: options.getActiveSessionCount,
    })));
    add(mountAt(settingsRoot, h(UpdateSettingsIsland, { controller, theme })));
  }
  add(mountAt(themeRoot, h(ThemeIsland, { theme })));

  const unmountFeedback = mountFeedbackLayer({
    banner: options.bannerSlot ?? find('bannerSlot'),
    snackbar: options.snackbarSlot ?? find('snackbarSlot'),
  });

  void theme.init();
  controller?.start();

  return {
    updateController: controller,
    theme,
    destroy(): void {
      controller?.stop();
      for (const root of mounted) render(null, root);
      unmountFeedback();
    },
  };
}
