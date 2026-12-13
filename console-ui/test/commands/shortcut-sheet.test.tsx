/**
 * `?` — the cheat sheet is a pure projection of its `catalog` prop: swap the data and the sheet
 * follows, so no keybind can hide here without also being wrong in `types.ts`.
 */
import { render } from 'preact';
import { act } from 'preact/test-utils';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { ShortcutSheet } from '../../src/commands/ShortcutSheet';
import { KEYBIND_CATALOG, SHORTCUT_GROUP_LABELS, SHORTCUT_GROUP_ORDER } from '../../src/commands/types';
import type { ShortcutCatalogEntry, ShortcutSheetProps } from '../../src/commands/types';

function tick(): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, 0));
}

let host: HTMLDivElement | undefined;

function mount(props: Partial<ShortcutSheetProps> = {}): HTMLDivElement {
  host = document.createElement('div');
  document.body.appendChild(host);
  act(() => {
    render(
      <ShortcutSheet open catalog={KEYBIND_CATALOG} onClose={() => undefined} {...props} />,
      host!,
    );
  });
  return host;
}

afterEach(() => {
  if (host) render(null, host);
  host = undefined;
  document.body.innerHTML = '';
});

describe('ShortcutSheet', () => {
  it('renders every catalogue row in the canonical group order', () => {
    const root = mount();
    const titles = Array.from(root.querySelectorAll('.ks-group-title')).map((node) => node.textContent);
    expect(titles).toEqual(SHORTCUT_GROUP_ORDER.map((group) => SHORTCUT_GROUP_LABELS[group]));
    expect(root.querySelectorAll('.ks-row')).toHaveLength(KEYBIND_CATALOG.length);

    const expectedKeys = KEYBIND_CATALOG.reduce(
      (total, entry) => total + entry.keys.reduce((count, chord) => count + chord.length, 0),
      0,
    );
    expect(root.querySelectorAll('kbd.ks-key')).toHaveLength(expectedKeys);
    expect(root.querySelector('.ks-grid')).not.toBeNull();
  });

  it('renders multiple chords per row as alternatives', () => {
    const root = mount();
    const row = Array.from(root.querySelectorAll('.ks-row')).find(
      (node) => node.querySelector('.ks-text')?.textContent === '启动 Sub-Agent（快速启动）',
    );
    expect(row).toBeDefined();
    expect(row!.querySelectorAll('.ks-chord')).toHaveLength(2);
    expect(row!.querySelectorAll('.ks-or')).toHaveLength(1);
    expect(row!.querySelectorAll('.ks-plus')).toHaveLength(2);
    expect(row!.textContent).toContain('Ctrl');
    expect(row!.textContent).toContain('Alt');
  });

  it('is driven only by the catalog it is handed', () => {
    const catalog: readonly ShortcutCatalogEntry[] = [
      { group: 'terminal', keys: [['Esc']], label: '交给 TUI', layer: 'T+C' },
      { group: 'terminal', keys: [['Ctrl', 'C']], label: '中断进程', layer: 'T+C', note: '两段式' },
    ];
    const root = mount({ catalog });
    expect(root.querySelectorAll('.ks-row')).toHaveLength(2);
    expect(root.querySelectorAll('.ks-group')).toHaveLength(1);
    expect(root.querySelector('.ks-group-title')?.textContent).toBe(SHORTCUT_GROUP_LABELS.terminal);
    expect(root.querySelectorAll('kbd.ks-key')).toHaveLength(3);
    expect(root.querySelector('.ks-hint')?.textContent).toBe('两段式');
  });

  it('shows the layer badge from the entry data', () => {
    const root = mount({
      catalog: [
        { group: 'global', keys: [['Ctrl', 'K']], label: '命令面板', layer: 'C' },
        { group: 'workspace', keys: [['J']], label: '下一行', layer: 'C·fleet' },
      ],
    });
    const badges = Array.from(root.querySelectorAll('.ks-layer')).map((node) => node.getAttribute('data-layer'));
    expect(badges).toEqual(['C', 'C·fleet']);
  });

  it('keeps the T-layer note visible so bare Esc and Ctrl+K are not misread', () => {
    const root = mount();
    const note = root.querySelector('.ks-note')?.textContent ?? '';
    expect(note).toContain('裸 Esc');
    expect(note).toContain('kill-line');
    expect(note).toContain('单键快捷键');
  });

  it('closes on Escape and on the close button, then returns focus to the opener', async () => {
    const opener = document.createElement('button');
    document.body.appendChild(opener);
    opener.focus();
    const onClose = vi.fn();
    const root = mount({ onClose, returnFocusTo: opener });
    await tick();
    const dialog = root.querySelector<HTMLElement>('.ks-modal');
    expect(document.activeElement).toBe(dialog);

    dialog!.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
    expect(onClose).toHaveBeenCalledTimes(1);

    root.querySelector<HTMLButtonElement>('.modal-head [aria-label="关闭"]')!.click();
    expect(onClose).toHaveBeenCalledTimes(2);

    act(() => {
      render(<ShortcutSheet open={false} catalog={KEYBIND_CATALOG} onClose={onClose} returnFocusTo={opener} />, root);
    });
    await tick();
    expect(document.activeElement).toBe(opener);
    expect(root.querySelector('.ks-modal')).toBeNull();
  });

  it('wraps Shift+Tab from the dialog container back to the last control', async () => {
    const root = mount();
    await tick();
    const dialog = root.querySelector<HTMLElement>('.ks-modal')!;
    expect(document.activeElement).toBe(dialog);
    const focusable = Array.from(dialog.querySelectorAll<HTMLElement>('button:not([disabled])'));
    const last = focusable[focusable.length - 1];

    const escapeAttempt = new KeyboardEvent('keydown', {
      key: 'Tab',
      shiftKey: true,
      bubbles: true,
      cancelable: true,
    });
    dialog.dispatchEvent(escapeAttempt);
    expect(escapeAttempt.defaultPrevented).toBe(true);
    expect(document.activeElement).toBe(last);
  });

  it('traps Tab inside the dialog', async () => {
    const root = mount();
    await tick();
    const dialog = root.querySelector<HTMLElement>('.ks-modal')!;
    const focusable = dialog.querySelectorAll<HTMLElement>('button:not([disabled])');
    const last = focusable[focusable.length - 1];
    last.focus();
    const event = new KeyboardEvent('keydown', { key: 'Tab', bubbles: true, cancelable: true });
    last.dispatchEvent(event);
    expect(event.defaultPrevented).toBe(true);
    expect(document.activeElement).toBe(focusable[0]);
  });
});
