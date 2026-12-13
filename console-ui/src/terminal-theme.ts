/**
 * The xterm palette for the active appearance.
 *
 * xterm paints into a canvas, so a transparent CSS colour would render as garbage: every entry is an
 * opaque fallback too. The console keeps the authoritative values in `tokens.css` (`--term-*`), and
 * this module reads them at call time, which is what makes a live theme flip repaint open terminals.
 */
import palette from 'virtual:hub-terminal-palette';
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

const CSS_VARS: Readonly<Record<keyof XtermTheme, string>> = {
  background: '--term-bg',
  foreground: '--term-fg',
  cursor: '--term-cursor',
  cursorAccent: '--term-cursor-accent',
  selectionBackground: '--term-selection-bg',
  selectionInactiveBackground: '--term-selection-inactive-bg',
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

function makePalette(read: (key: keyof XtermTheme, token: string) => string): XtermTheme {
  return Object.fromEntries(Object.entries(CSS_VARS).map(([key, token]) =>
    [key, read(key as keyof XtermTheme, token)])) as unknown as XtermTheme;
}

export const XTERM_THEME_DARK: Readonly<XtermTheme> = Object.freeze(makePalette((_, token) => palette.dark[token]));
export const XTERM_THEME_LIGHT: Readonly<XtermTheme> = Object.freeze(makePalette((_, token) => palette.light[token]));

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
  const theme = makePalette((key, token) => read(token) || fallback[key]);
  return {
    theme,
    // On a light canvas the blue/green ANSI ramp needs a real contrast floor; dark keeps xterm's own.
    minimumContrastRatio: resolved === 'light' ? 4.5 : 1,
    cursorBlink: false,
  };
}
