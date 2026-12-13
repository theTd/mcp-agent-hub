/**
 * The top-bar appearance control: one button that shows the current preference and cycles
 * 深色 → 浅色 → 跟随系统. The same store drives the Settings segmented control.
 */
import type { JSX } from 'preact';
import { useEffect, useState } from 'preact/hooks';

import { consoleTheme, type ThemeController } from './theme';
import type { ThemePreference } from './theme-types';

export interface ThemeIslandProps {
  theme?: ThemeController;
}

const THEME_ICON: Readonly<Record<ThemePreference, string>> = {
  system: '#i-monitor',
  dark: '#i-moon',
  light: '#i-sun',
};

/** What the next click does, so the tooltip and `aria-label` promise the right thing. */
const THEME_HINT: Readonly<Record<ThemePreference, string>> = {
  system: '跟随系统（点击切换为深色）',
  dark: '深色（点击切换为浅色）',
  light: '浅色（点击切换为跟随系统）',
};

export function ThemeIsland({ theme = consoleTheme() }: ThemeIslandProps): JSX.Element {
  const [state, setState] = useState(() => theme.getState());
  const [error, setError] = useState(() => theme.getError());

  useEffect(() => {
    const unsubscribe = theme.subscribe((next) => {
      setState(next);
      setError(theme.getError());
    });
    void theme.init();
    return unsubscribe;
  }, [theme]);

  const hint = `外观主题：${THEME_HINT[state.preference]}`;
  // Icon-only and square: the top bar is an icon rail, and the word collided with the update button.
  return (
    <div class="theme-wrap">
      <button
        id="themeButton"
        type="button"
        class="theme-btn"
        data-preference={state.preference}
        aria-label={hint}
        title={hint}
        onClick={() => {
          void theme.cycle().then(() => setError(theme.getError()));
        }}
      >
        <svg className="icon theme-icon" viewBox="0 0 24 24" aria-hidden="true" focusable="false">
          <use href={THEME_ICON[state.preference]} />
        </svg>
      </button>
      {error ? (
        <button
          type="button"
          class="theme-error"
          role="status"
          title={error}
          onClick={() => {
            theme.dismissError();
            setError(null);
          }}
        >
          {error}
        </button>
      ) : null}
    </div>
  );
}
