/**
 * The xterm palette for the active appearance.
 *
 * xterm paints into a canvas, so a transparent CSS colour would render as garbage: every entry is an
 * opaque fallback too. The console keeps the authoritative values in `tokens.css` (`--term-*`), and
 * this module reads them at call time, which is what makes a live theme flip repaint open terminals.
 */
import type { ResolvedTheme } from './theme-types';

export interface XtermTheme {
  background: string;
  foreground: string;
  cursor: string;
  cursorAccent: string;
  selectionBackground: string;
  selectionInactiveBackground: string;
  black: string;
  red: string;
  green: string;
  yellow: string;
  blue: string;
  magenta: string;
  cyan: string;
  white: string;
  brightBlack: string;
  brightRed: string;
  brightGreen: string;
  brightYellow: string;
  brightBlue: string;
  brightMagenta: string;
  brightCyan: string;
  brightWhite: string;
}

export interface TerminalThemeResult {
  theme: XtermTheme;
  minimumContrastRatio: number;
  cursorBlink: false;
}

/** The dark palette the console shipped before the theme switch existed (unchanged on purpose). */
export const XTERM_THEME_DARK: Readonly<XtermTheme> = {
  background: '#0b0e14',
  foreground: '#d7dce5',
  cursor: '#7aa7ff',
  cursorAccent: '#0b0e14',
  selectionBackground: '#2b4a7d',
  selectionInactiveBackground: '#22344f',
  black: '#1b2029',
  red: '#f26b6b',
  green: '#3fcf8e',
  yellow: '#f2b347',
  blue: '#5b9bff',
  magenta: '#b48cfa',
  cyan: '#4fc6d6',
  white: '#d7dce5',
  brightBlack: '#5c6577',
  brightRed: '#ff8a8a',
  brightGreen: '#5fe0a8',
  brightYellow: '#ffcb6b',
  brightBlue: '#82b1ff',
  brightMagenta: '#c9a8ff',
  brightCyan: '#7fdbe6',
  brightWhite: '#f5f7fa',
};

/** Light palette: every ANSI colour darkened until it reads on a near-white canvas. */
export const XTERM_THEME_LIGHT: Readonly<XtermTheme> = {
  background: '#fbfcfe',
  foreground: '#1d2430',
  cursor: '#2f6bdb',
  cursorAccent: '#fbfcfe',
  selectionBackground: '#c7d8f8',
  selectionInactiveBackground: '#dde5f3',
  black: '#1b2029',
  red: '#c0392f',
  green: '#1f7a56',
  yellow: '#8a5f10',
  blue: '#2f5fbf',
  magenta: '#7a4bb5',
  cyan: '#1d6f7c',
  white: '#767f8c',
  brightBlack: '#6b7482',
  brightRed: '#a52a1e',
  brightGreen: '#17694a',
  brightYellow: '#7d5510',
  brightBlue: '#1f4da8',
  brightMagenta: '#61399a',
  brightCyan: '#155c67',
  brightWhite: '#2a3240',
};

type AnsiKey = keyof Pick<
  XtermTheme,
  | 'black' | 'red' | 'green' | 'yellow' | 'blue' | 'magenta' | 'cyan' | 'white'
  | 'brightBlack' | 'brightRed' | 'brightGreen' | 'brightYellow'
  | 'brightBlue' | 'brightMagenta' | 'brightCyan' | 'brightWhite'
>;

const ANSI_CSS_VARS: Readonly<Record<AnsiKey, string>> = {
  black: '--term-black',
  red: '--term-red',
  green: '--term-green',
  yellow: '--term-yellow',
  blue: '--term-blue',
  magenta: '--term-magenta',
  cyan: '--term-cyan',
  white: '--term-white',
  brightBlack: '--term-bright-black',
  brightRed: '--term-bright-red',
  brightGreen: '--term-bright-green',
  brightYellow: '--term-bright-yellow',
  brightBlue: '--term-bright-blue',
  brightMagenta: '--term-bright-magenta',
  brightCyan: '--term-bright-cyan',
  brightWhite: '--term-bright-white',
};

function resolvedFromElement(element: HTMLElement): ResolvedTheme {
  const declared = element.dataset.theme;
  if (declared === 'light' || declared === 'dark') return declared;
  if (typeof window !== 'undefined' && typeof window.matchMedia === 'function') {
    return window.matchMedia('(prefers-color-scheme: light)').matches ? 'light' : 'dark';
  }
  return 'dark';
}

/**
 * The live xterm palette. Falls back to the constants when `tokens.css` is not loaded (a bare page,
 * jsdom, or the portable splash before the stylesheet arrives).
 */
export function readTerminalTheme(root?: HTMLElement | null): TerminalThemeResult {
  const element = root ?? (typeof document === 'undefined' ? null : document.documentElement);
  const resolved: ResolvedTheme = element ? resolvedFromElement(element) : 'dark';
  const fallback = resolved === 'light' ? XTERM_THEME_LIGHT : XTERM_THEME_DARK;
  const read = (name: string): string => {
    if (!element || typeof getComputedStyle !== 'function') return '';
    try {
      return getComputedStyle(element).getPropertyValue(name).trim();
    } catch {
      return '';
    }
  };
  const theme: XtermTheme = {
    ...fallback,
    background: read('--term-bg') || fallback.background,
    foreground: read('--term-fg') || fallback.foreground,
    cursor: read('--term-cursor') || fallback.cursor,
    cursorAccent: read('--term-cursor-accent') || fallback.cursorAccent,
    selectionBackground: read('--term-selection-bg') || fallback.selectionBackground,
    selectionInactiveBackground:
      read('--term-selection-inactive-bg') || fallback.selectionInactiveBackground,
  };
  for (const key of Object.keys(ANSI_CSS_VARS) as AnsiKey[]) {
    const value = read(ANSI_CSS_VARS[key]);
    if (value) theme[key] = value;
  }
  return {
    theme,
    // On a light canvas the blue/green ANSI ramp needs a real contrast floor; dark keeps xterm's own.
    minimumContrastRatio: resolved === 'light' ? 4.5 : 1,
    cursorBlink: false,
  };
}
