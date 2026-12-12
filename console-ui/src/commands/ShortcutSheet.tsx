/**
 * `?`: the grouped shortcut cheat sheet.
 *
 * It renders the `catalog` prop and nothing else — no keybind is hard-coded here, so the sheet cannot
 * drift away from `keybinds.ts`. Two columns of groups, `<kbd>` chips, and the T-layer note that
 * explains why bare `Esc`, `Ctrl+K` and single letters behave differently inside a terminal.
 */
import type { JSX } from 'preact';
import { useEffect, useRef } from 'preact/hooks';

import { groupShortcutCatalog } from './types';
import type { ShortcutSheetProps } from './types';
import './commands.css';

const T_LAYER_NOTE = '终端与输入层（T）：裸 Esc 交给 TUI 中断当前轮；Ctrl+K 在 .xterm 内仍是 TUI 的 kill-line，不会打开命令面板；单键快捷键在 T 层全部不生效。';

function Icon({ href, className = 'icon' }: { href: string; className?: string }): JSX.Element {
  return (
    <svg className={className} viewBox="0 0 24 24" aria-hidden="true" focusable="false">
      <use href={href} />
    </svg>
  );
}

function focusables(root: HTMLElement): HTMLElement[] {
  const selector = 'button:not([disabled]), input:not([disabled]), textarea:not([disabled]), select:not([disabled]), [tabindex]:not([tabindex="-1"])';
  return Array.from(root.querySelectorAll<HTMLElement>(selector))
    .filter((element) => !element.closest('[hidden]'));
}

export function ShortcutSheet(props: ShortcutSheetProps): JSX.Element | null {
  const { open, catalog, onClose, returnFocusTo } = props;
  const dialogRef = useRef<HTMLDivElement | null>(null);
  const openerRef = useRef<HTMLElement | null>(null);
  const wasOpen = useRef(false);

  useEffect(() => {
    if (!open) {
      wasOpen.current = false;
      return undefined;
    }
    if (wasOpen.current) return undefined;
    wasOpen.current = true;
    openerRef.current = returnFocusTo
      ?? (typeof document !== 'undefined' && document.activeElement instanceof HTMLElement
        ? document.activeElement
        : null);
    const timer = setTimeout(() => dialogRef.current?.focus(), 0);
    return () => clearTimeout(timer);
  }, [open, returnFocusTo]);

  useEffect(() => {
    if (open) return;
    const opener = openerRef.current;
    openerRef.current = null;
    if (opener && opener.isConnected) opener.focus();
  }, [open]);

  if (!open) return null;

  const groups = groupShortcutCatalog(catalog);

  const onKeyDown = (event: JSX.TargetedKeyboardEvent<HTMLDivElement>): void => {
    if (event.key === 'Escape') {
      event.preventDefault();
      event.stopPropagation();
      onClose();
      return;
    }
    if (event.key === 'Tab') {
      const root = dialogRef.current;
      if (!root) return;
      const items = focusables(root);
      if (!items.length) return;
      const first = items[0];
      const last = items[items.length - 1];
      const active = document.activeElement;
      // The dialog container itself holds initial focus; Shift+Tab there must wrap, not escape.
      if (event.shiftKey && (active === first || active === root)) {
        event.preventDefault();
        last.focus();
      } else if (!event.shiftKey && (active === last || active === root)) {
        event.preventDefault();
        first.focus();
      }
    }
  };

  return (
    <div
      class="modal-backdrop"
      onMouseDown={(event) => {
        if (event.target === event.currentTarget) onClose();
      }}
    >
      <div
        class="modal ks-modal"
        role="dialog"
        aria-modal="true"
        aria-labelledby="ks-title"
        tabIndex={-1}
        ref={dialogRef}
        onKeyDown={onKeyDown}
      >
        <header class="modal-head">
          <h3 class="modal-title" id="ks-title">
            <Icon href="#i-help-circle" />快捷键
          </h3>
          <span class="grow" />
          <kbd>Esc</kbd>
          <button type="button" class="icon-btn" aria-label="关闭" onClick={onClose}>
            <Icon href="#i-x" />
          </button>
        </header>

        <div class="modal-body ks-body">
          <div class="ks-grid">
            {groups.map((group) => (
              <section key={group.group} class="ks-group" aria-label={group.label}>
                <h4 class="ks-group-title">{group.label}</h4>
                <dl class="ks-list">
                  {group.entries.map((entry, index) => (
                    <div key={`${group.group}-${index}`} class="ks-row">
                      <dt class="ks-keys">
                        {entry.keys.map((chord, chordIndex) => (
                          <span key={`chord-${chordIndex}`} class="ks-chord">
                            {chordIndex > 0 ? <span class="ks-or" aria-hidden="true">/</span> : null}
                            {chord.map((key, keyIndex) => (
                              <span key={`${key}-${keyIndex}`} class="ks-key-slot">
                                {keyIndex > 0 ? <span class="ks-plus" aria-hidden="true">+</span> : null}
                                <kbd class="ks-key">{key}</kbd>
                              </span>
                            ))}
                          </span>
                        ))}
                      </dt>
                      <dd class="ks-label">
                        <span class="ks-text">{entry.label}</span>
                        {entry.note ? <span class="ks-hint">{entry.note}</span> : null}
                        <span class="ks-layer" data-layer={entry.layer}>{entry.layer}</span>
                      </dd>
                    </div>
                  ))}
                </dl>
              </section>
            ))}
          </div>
          <p class="ks-note">{T_LAYER_NOTE}</p>
        </div>
      </div>
    </div>
  );
}
