/**
 * The top-bar appearance control: a fixed 28×28 icon-only button whose icon and label describe the
 * current preference and what the next click does. The Settings segmented control keeps the words.
 */
import { render } from 'preact';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';

import { ThemeIsland } from '../src/ThemeIsland';
import type { ThemeController, ThemeState } from '../src/theme';

class FakeTheme implements ThemeController {
  state: ThemeState = { preference: 'system', resolved: 'dark' };
  error: string | null = null;
  private listeners = new Set<(state: ThemeState) => void>();

  getState(): ThemeState {
    return this.state;
  }
  getError(): string | null {
    return this.error;
  }
  subscribe(listener: (state: ThemeState) => void): () => void {
    this.listeners.add(listener);
    return () => {
      this.listeners.delete(listener);
    };
  }
  async init(): Promise<void> {}
  async setPreference(preference: ThemeState['preference']): Promise<void> {
    this.state = { preference, resolved: preference === 'light' ? 'light' : 'dark' };
    for (const listener of [...this.listeners]) listener(this.state);
  }
  async cycle(): Promise<void> {
    const order: Array<ThemeState['preference']> = ['dark', 'light', 'system'];
    await this.setPreference(order[(order.indexOf(this.state.preference) + 1) % order.length] as ThemeState['preference']);
  }
  dismissError(): void {
    this.error = null;
  }
  destroy(): void {}
}

async function flush(): Promise<void> {
  for (let index = 0; index < 6; index += 1) await Promise.resolve();
  await new Promise((resolve) => setTimeout(resolve, 32));
}

let host: HTMLDivElement;

beforeEach(() => {
  document.body.textContent = '';
  host = document.createElement('div');
  document.body.appendChild(host);
});

afterEach(() => {
  render(null, host);
});

describe('theme button', () => {
  it('is an icon-only control with the preference glyph and a truthful label', async () => {
    const theme = new FakeTheme();
    render(<ThemeIsland theme={theme} />, host);
    await flush();

    const button = host.querySelector<HTMLButtonElement>('#themeButton');
    expect(button?.className).toBe('theme-btn');
    // No text child: the word moved out of the icon rail.
    expect(button?.textContent?.trim()).toBe('');
    expect(button?.querySelector('use')?.getAttribute('href')).toBe('#i-monitor');
    expect(button?.getAttribute('aria-label')).toBe('外观主题：跟随系统（点击切换为深色）');
    expect(button?.getAttribute('title')).toBe('外观主题：跟随系统（点击切换为深色）');
  });

  it('speaks each preference and promises the next one', async () => {
    const theme = new FakeTheme();
    theme.state = { preference: 'dark', resolved: 'dark' };
    render(<ThemeIsland theme={theme} />, host);
    await flush();

    const button = host.querySelector<HTMLButtonElement>('#themeButton');
    expect(button?.querySelector('use')?.getAttribute('href')).toBe('#i-moon');
    expect(button?.getAttribute('title')).toBe('外观主题：深色（点击切换为浅色）');

    button?.click();
    await flush();
    expect(button?.querySelector('use')?.getAttribute('href')).toBe('#i-sun');
    expect(button?.getAttribute('title')).toBe('外观主题：浅色（点击切换为跟随系统）');

    button?.click();
    await flush();
    expect(button?.querySelector('use')?.getAttribute('href')).toBe('#i-monitor');
    expect(button?.getAttribute('title')).toBe('外观主题：跟随系统（点击切换为深色）');
  });
});
