/**
 * Theme preference plumbing and the xterm palette: the controller writes one dataset, the terminal
 * reader turns `--term-*` into an ITheme, and a light canvas gets a real contrast floor.
 */
import { afterEach, describe, expect, it, vi } from 'vitest';

import {
  createThemeController,
  nextThemePreference,
  resolveTheme,
  THEME_EVENT,
  THEME_KEY,
  themePreferenceLabel,
  type ThemeMirror,
  type ThemeStorage,
} from '../src/theme';
import { readTerminalTheme, XTERM_THEME_DARK, XTERM_THEME_LIGHT } from '../src/terminal-theme';
import palette from 'virtual:hub-terminal-palette';

function memoryStorage(seed: Record<string, string> = {}): ThemeStorage & { dump(): Record<string, string> } {
  const map = new Map(Object.entries(seed));
  return {
    getItem: (key) => map.get(key) ?? null,
    setItem: (key, value) => {
      map.set(key, value);
    },
    removeItem: (key) => {
      map.delete(key);
    },
    dump: () => Object.fromEntries(map),
  };
}

function createMedia(matches = false) {
  const listeners = new Set<() => void>();
  return {
    get matches() {
      return matches;
    },
    set matches(next: boolean) {
      matches = next;
    },
    addEventListener: (_type: 'change', listener: () => void) => {
      listeners.add(listener);
    },
    removeEventListener: (_type: 'change', listener: () => void) => {
      listeners.delete(listener);
    },
    emit(): void {
      for (const listener of [...listeners]) listener();
    },
  };
}

function resetDocument(): void {
  delete document.documentElement.dataset.theme;
  delete document.documentElement.dataset.themePref;
  document.documentElement.removeAttribute('style');
}

afterEach(() => {
  resetDocument();
  vi.restoreAllMocks();
});

describe('theme resolution', () => {
  it('maps preference + OS choice to the resolved theme', () => {
    expect(resolveTheme('dark', true)).toBe('dark');
    expect(resolveTheme('light', false)).toBe('light');
    expect(resolveTheme('system', true)).toBe('light');
    expect(resolveTheme('system', false)).toBe('dark');
  });

  it('cycles 深色 → 浅色 → 跟随系统', () => {
    expect(nextThemePreference('dark')).toBe('light');
    expect(nextThemePreference('light')).toBe('system');
    expect(nextThemePreference('system')).toBe('dark');
    expect(themePreferenceLabel('system')).toBe('跟随系统');
  });

  it('stamps both datasets and announces a resolved flip', async () => {
    const flips: string[] = [];
    document.documentElement.addEventListener(THEME_EVENT, (event) => {
      flips.push((event as CustomEvent<{ resolved: string }>).detail.resolved);
    });
    const controller = createThemeController({
      root: document.documentElement,
      storage: memoryStorage(),
      media: createMedia(false),
      mirror: null,
    });
    await controller.init();
    expect(document.documentElement.dataset.theme).toBe('dark');
    expect(document.documentElement.dataset.themePref).toBe('system');

    await controller.setPreference('light');
    expect(document.documentElement.dataset.theme).toBe('light');
    expect(document.documentElement.dataset.themePref).toBe('light');
    expect(flips).toEqual(['light']);
  });

  it('follows the OS while the preference is 跟随系统', async () => {
    const media = createMedia(false);
    const controller = createThemeController({
      root: document.documentElement,
      storage: memoryStorage(),
      media,
      mirror: null,
    });
    await controller.init();
    expect(controller.getState().resolved).toBe('dark');
    media.matches = true;
    media.emit();
    expect(controller.getState().resolved).toBe('light');
  });

  it('seeds from the desktop mirror only when nothing is stored locally', async () => {
    const storage = memoryStorage();
    const mirror: ThemeMirror = {
      read: async () => ({ preference: 'light' }),
      write: async () => undefined,
    };
    const controller = createThemeController({ root: document.documentElement, storage, media: createMedia(), mirror });
    await controller.init();
    expect(controller.getState().preference).toBe('light');
    expect(storage.getItem(THEME_KEY)).toBe('light');
  });

  it('ignores a 404 mirror and surfaces a real failure inline', async () => {
    const storage404 = memoryStorage();
    const controller404 = createThemeController({
      root: document.documentElement,
      storage: storage404,
      media: createMedia(),
      mirror: {
        read: async () => null,
        write: async () => {
          throw Object.assign(new Error('no bridge'), { status: 404 });
        },
      },
    });
    await controller404.init();
    await controller404.setPreference('light');
    expect(controller404.getError()).toBeNull();

    const controller500 = createThemeController({
      root: document.documentElement,
      storage: memoryStorage(),
      media: createMedia(),
      mirror: {
        read: async () => null,
        write: async () => {
          throw Object.assign(new Error('boom'), { status: 500 });
        },
      },
    });
    await controller500.init();
    await controller500.setPreference('dark');
    expect(controller500.getError()).toBeTruthy();
    expect(controller500.getState().resolved).toBe('dark');
  });
});

describe('terminal theme', () => {
  it('uses the generated token palette for opaque fallbacks across both themes', () => {
    expect(XTERM_THEME_DARK.background).toBe(palette.dark['--term-bg']);
    expect(XTERM_THEME_LIGHT.foreground).toBe(palette.light['--term-fg']);
    for (const theme of [XTERM_THEME_DARK, XTERM_THEME_LIGHT]) {
      expect(Object.values(theme)).toHaveLength(22);
      for (const color of Object.values(theme)) expect(color).toMatch(/^#[\da-f]{6}$/i);
    }
  });
  it('keeps xterm opaque and gives the light canvas a 4.5 contrast floor', () => {
    document.documentElement.dataset.theme = 'light';
    const light = readTerminalTheme();
    expect(light.minimumContrastRatio).toBe(4.5);
    expect(light.cursorBlink).toBe(false);
    expect(light.theme.background).toBe(XTERM_THEME_LIGHT.background);

    document.documentElement.dataset.theme = 'dark';
    const dark = readTerminalTheme();
    expect(dark.minimumContrastRatio).toBe(1);
    expect(dark.theme.background).toBe(XTERM_THEME_DARK.background);
  });

  it('reads the live --term-* custom properties, with the palette as the fallback', () => {
    document.documentElement.dataset.theme = 'dark';
    const stub = (_element: Element): CSSStyleDeclaration => {
      const values: Record<string, string> = {
        '--term-bg': '#010203',
        '--term-fg': '#040506',
        '--term-cursor': '#070809',
        '--term-red': '#0a0b0c',
      };
      return {
        getPropertyValue: (name: string) => values[name] ?? '',
      } as unknown as CSSStyleDeclaration;
    };
    vi.spyOn(globalThis, 'getComputedStyle').mockImplementation(stub as typeof globalThis.getComputedStyle);

    const result = readTerminalTheme();
    expect(result.theme.background).toBe('#010203');
    expect(result.theme.foreground).toBe('#040506');
    expect(result.theme.cursor).toBe('#070809');
    expect(result.theme.red).toBe('#0a0b0c');
    // Untouched entries keep the constant for this appearance, never an empty string.
    expect(result.theme.green).toBe(XTERM_THEME_DARK.green);
    expect(result.theme.selectionBackground).toBe(XTERM_THEME_DARK.selectionBackground);
  });
});
