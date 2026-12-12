/**
 * The console's keyboard model, in three layers.
 *
 *   T  — a text field or a terminal has focus (`.xterm`, `input`, `textarea`, `select`,
 *        `[contenteditable]`, or an IME is composing / AltGr is held). Only the handful of chords
 *        that can never mean "type this character" may run here.
 *   C  — the console's own command layer (single letters, brackets, `/`). Never runs while T is true.
 *   M  — mutations (launch, close, submit, approve, terminate). These ignore key repeat, yet every
 *        repeat event is still claimed: a held `Ctrl+W` must not close the browser tab underneath us.
 *
 * The classification is a pure function of the event plus a small context, so the matrix can be
 * tested without a DOM, and `installKeybinds` stays a thin, single, capture-phase listener.
 */
import type { SlotView } from './hub-types';

// ------------------------------------------------------------------------------- intents

export type KeybindIntent =
  | { type: 'session-prev' }
  | { type: 'session-next' }
  | { type: 'attention-first' }
  | { type: 'launch' }
  | { type: 'settings' }
  | { type: 'close-tab' }
  | { type: 'toggle-split' }
  | { type: 'submit' }
  | { type: 'escape' }
  | { type: 'attention-prev' }
  | { type: 'attention-next' }
  | { type: 'fleet-next' }
  | { type: 'fleet-prev' }
  | { type: 'fleet-open' }
  | { type: 'fleet-toggle-select' }
  | { type: 'fleet-terminate' }
  | { type: 'focus-fleet-search' }
  | { type: 'deck-approve-once' }
  | { type: 'deck-approve-session' }
  | { type: 'deck-deny' }
  | { type: 'deck-deny-feedback' }
  | { type: 'deck-principle' }
  | { type: 'deck-choice'; index: number }
  | { type: 'slot-view'; view: SlotView }
  | { type: 'slot-view-toggle' }
  | { type: 'inspector-toggle' }
  | { type: 'context-expand' };

/**
 * Who owns an Escape right now, most specific first. A host that installs the keybinds reads this to
 * decide what to close, so the priority lives here instead of in each host's own if-chain.
 *
 *   modal     — the topmost dialog owns it; nothing under it may close.
 *   inspector — the drawer (focus inside it, or the console layer with the drawer open).
 *   terminal  — a bare Escape in `.xterm` belongs to the running TUI, never to the console.
 *   none      — the key was not the console's.
 */
export type EscapeScope = 'modal' | 'inspector' | 'terminal' | 'none';

export interface KeybindHandlers {
  sessionPrev?(): void;
  sessionNext?(): void;
  attentionFirst?(): void;
  launch?(): void;
  settings?(): void;
  closeTab?(): void;
  toggleSplit?(): void;
  submit?(): void;
  /** Returns true when an overlay (modal → drawer → selection → wall) consumed the key. */
  escape?(): boolean | void;
  attentionPrev?(): void;
  attentionNext?(): void;
  fleetNext?(): void;
  fleetPrev?(): void;
  fleetOpen?(): void;
  fleetToggleSelect?(): void;
  fleetTerminate?(): void;
  focusFleetSearch?(): void;
  deckApproveOnce?(): void;
  deckApproveSession?(): void;
  deckDeny?(): void;
  deckDenyFeedback?(): void;
  deckPrinciple?(): void;
  deckChoice?(index: number): void;
  slotView?(view: SlotView): void;
  /** `Ctrl+Alt+T`: the focused pane flips between 记录 and 终端. */
  slotViewToggle?(): void;
  /** `Ctrl+I`: the inspector drawer opens (overview) or closes. */
  inspectorToggle?(): void;
  /** `Alt+S`: the collapsed 补充上下文 bar of the focused pane expands and takes focus. */
  contextExpand?(): void;
  /** Escape, with the scope the console resolved; `true` means "this key was consumed". */
  escapeScope?(scope: EscapeScope): boolean | void;
}

/** Everything the classifier needs to know about where the keystroke landed. */
export interface KeybindContext {
  /** Inside a terminal or a text field — the T layer. */
  textTarget: boolean;
  /** Focus is inside the Fleet rail. */
  fleetFocused: boolean;
  /** The Approval Deck is mounted and visible. */
  deckOpen: boolean;
  /** Focus is inside the Approval Deck. */
  deckFocused: boolean;
  /** Focus is the document body (no control owns it). */
  bodyFocused: boolean;
  /** The focused element activates on Enter by itself (a real button or link). */
  nativeActivatable: boolean;
  /** The key is an auto-repeat from being held down. */
  repeat: boolean;
}

/** The slice of the DOM event the classifier reads; a `KeyboardEvent` satisfies it. */
export interface KeybindEvent {
  key: string;
  ctrlKey?: boolean;
  metaKey?: boolean;
  altKey?: boolean;
  shiftKey?: boolean;
  repeat?: boolean;
  isComposing?: boolean;
  getModifierState?(key: string): boolean;
}

const MUTATION_INTENTS: ReadonlySet<KeybindIntent['type']> = new Set([
  'launch',
  'close-tab',
  'toggle-split',
  'submit',
  'fleet-toggle-select',
  'fleet-terminate',
  'deck-approve-once',
  'deck-approve-session',
  'deck-deny',
  'deck-deny-feedback',
  'deck-principle',
  'deck-choice',
  'slot-view-toggle',
  'inspector-toggle',
  'context-expand',
]);

/** AltGr arrives as Ctrl+Alt on Windows; those are characters, not shortcuts. */
export function isAltGraphHeld(event: KeybindEvent): boolean {
  try {
    return event.getModifierState?.('AltGraph') === true;
  } catch {
    return false;
  }
}

/** True while an IME is composing, where every key belongs to the composition. */
export function isComposingEvent(event: KeybindEvent): boolean {
  return event.isComposing === true || isAltGraphHeld(event);
}

/**
 * T-layer detection. A terminal is a text surface even though it holds no `<input>`: xterm reads
 * every printable key itself, so the console must stay out of the way.
 */
export function isTextOrTerminalTarget(target: Element | null | undefined): boolean {
  if (!target || typeof target.closest !== 'function') return false;
  return Boolean(
    target.closest(
      '.xterm, .xterm-helper-textarea, input, textarea, select, [contenteditable]:not([contenteditable="false"])',
    ),
  );
}

/** A real control that owns Enter itself; the console must never double-fire it. */
export function isNativeActivatable(target: Element | null | undefined): boolean {
  if (!target || typeof target.closest !== 'function') return false;
  return Boolean(target.closest('button, a[href], summary'));
}

function isLetter(key: string, letter: string): boolean {
  return key.toLowerCase() === letter;
}

function noModifiers(event: KeybindEvent): boolean {
  return !event.ctrlKey && !event.metaKey && !event.altKey;
}

/**
 * One keystroke → one intent, or `null` when the console leaves the key alone. Ordering matters:
 * `Ctrl+Enter` is checked before `Enter`, and `Alt+A` before the Deck's plain `A`.
 */
export function classifyKey(event: KeybindEvent, context: KeybindContext): KeybindIntent | null {
  const intent = classifyChord(event, context);
  if (intent && event.repeat === true && MUTATION_INTENTS.has(intent.type)) return null;
  return intent;
}

/**
 * The chord before the repeat filter: what the keyboard model owns, whatever the app then does with
 * it. A held key still belongs to the console (see `isSuppressedRepeat`), because the browser's own
 * `Ctrl+W` is a closed tab and the console cannot take that back after the fact.
 */
export function classifyChord(event: KeybindEvent, context: KeybindContext): KeybindIntent | null {
  const key = typeof event.key === 'string' ? event.key : '';
  if (!key || key === 'Unidentified') return null;
  if (isComposingEvent(event)) return null;
  return classify(event, context, key);
}

/**
 * True for a key-repeat of a chord the console owns but deliberately does not run twice. The caller
 * must still `preventDefault()` it: holding `Ctrl+W` or `Ctrl+N` must never reach the host window.
 */
export function isSuppressedRepeat(event: KeybindEvent, context: KeybindContext): boolean {
  if (event.repeat !== true) return false;
  const intent = classifyChord(event, context);
  return Boolean(intent && MUTATION_INTENTS.has(intent.type));
}

function classify(
  event: KeybindEvent,
  context: KeybindContext,
  key: string,
): KeybindIntent | null {
  const ctrl = event.ctrlKey === true;
  const meta = event.metaKey === true;
  const alt = event.altKey === true;
  const mod = (ctrl || meta) && !alt;

  // ---------------------------------------------------------------- T and C: always available
  if (key === 'Enter' && mod) return { type: 'submit' };
  if (isLetter(key, 'n') && mod) return { type: 'launch' };
  if (isLetter(key, 'n') && alt && !(ctrl || meta)) return { type: 'launch' };
  if (key === ',' && mod) return { type: 'settings' };
  if (isLetter(key, 'w') && mod) return { type: 'close-tab' };
  if (isLetter(key, 'w') && alt && !(ctrl || meta)) return { type: 'close-tab' };
  if ((key === '\\' || key === '|') && mod) return { type: 'toggle-split' };
  // Ctrl+Alt+T survives a focused terminal: xterm reads characters, not chords, so this is one of
  // the few keys that can never mean "type this". AltGr is already filtered out above.
  if (isLetter(key, 't') && alt && (ctrl || meta)) return { type: 'slot-view-toggle' };
  if (isLetter(key, 'i') && mod) return { type: 'inspector-toggle' };
  if (isLetter(key, 's') && alt && !(ctrl || meta)) return { type: 'context-expand' };
  if (key === 'ArrowUp' && alt && !(ctrl || meta)) return { type: 'session-prev' };
  if (key === 'ArrowDown' && alt && !(ctrl || meta)) return { type: 'session-next' };
  if (isLetter(key, 'a') && alt && !(ctrl || meta)) return { type: 'attention-first' };
  if (key === 'Escape') return { type: 'escape' };

  // ------------------------------------------------------------------------------ C only
  if (context.textTarget) return null;

  if (key === '[' && noModifiers(event)) return { type: 'attention-prev' };
  if (key === ']' && noModifiers(event)) return { type: 'attention-next' };
  if (key === '/' && noModifiers(event)) return { type: 'focus-fleet-search' };

  if (context.fleetFocused && noModifiers(event)) {
    if (isLetter(key, 'j')) return { type: 'fleet-next' };
    if (isLetter(key, 'k')) return { type: 'fleet-prev' };
    if (isLetter(key, 't')) return { type: 'fleet-toggle-select' };
    if (key === 'Delete') return { type: 'fleet-terminate' };
    // A row is a real button: Enter there is the browser's click, not a second open().
    if (key === 'Enter' && !context.nativeActivatable) return { type: 'fleet-open' };
  }

  const deckOwnsKeys = context.deckOpen && (context.deckFocused || context.bodyFocused);
  if (deckOwnsKeys && noModifiers(event)) {
    if (isLetter(key, 'a')) return { type: 'deck-approve-once' };
    if (isLetter(key, 's')) return { type: 'deck-approve-session' };
    if (isLetter(key, 'r')) return { type: 'deck-deny' };
    if (isLetter(key, 'c')) return { type: 'deck-deny-feedback' };
    if (isLetter(key, 'p')) return { type: 'deck-principle' };
    if (/^[1-9]$/.test(key)) return { type: 'deck-choice', index: Number(key) };
  }

  // A digit answers a Deck question; only outside one does it switch the slot's view.
  if (!deckOwnsKeys && noModifiers(event) && (key === '1' || key === '2')) {
    return { type: 'slot-view', view: key === '1' ? 'transcript' : 'terminal' };
  }

  return null;
}

/** Call the handler that owns an intent; missing handlers mean "nobody asked for this key". */
export function dispatchIntent(handlers: KeybindHandlers, intent: KeybindIntent): void {
  switch (intent.type) {
    case 'session-prev': handlers.sessionPrev?.(); return;
    case 'session-next': handlers.sessionNext?.(); return;
    case 'attention-first': handlers.attentionFirst?.(); return;
    case 'launch': handlers.launch?.(); return;
    case 'settings': handlers.settings?.(); return;
    case 'close-tab': handlers.closeTab?.(); return;
    case 'toggle-split': handlers.toggleSplit?.(); return;
    case 'submit': handlers.submit?.(); return;
    case 'attention-prev': handlers.attentionPrev?.(); return;
    case 'attention-next': handlers.attentionNext?.(); return;
    case 'fleet-next': handlers.fleetNext?.(); return;
    case 'fleet-prev': handlers.fleetPrev?.(); return;
    case 'fleet-open': handlers.fleetOpen?.(); return;
    case 'fleet-toggle-select': handlers.fleetToggleSelect?.(); return;
    case 'fleet-terminate': handlers.fleetTerminate?.(); return;
    case 'focus-fleet-search': handlers.focusFleetSearch?.(); return;
    case 'deck-approve-once': handlers.deckApproveOnce?.(); return;
    case 'deck-approve-session': handlers.deckApproveSession?.(); return;
    case 'deck-deny': handlers.deckDeny?.(); return;
    case 'deck-deny-feedback': handlers.deckDenyFeedback?.(); return;
    case 'deck-principle': handlers.deckPrinciple?.(); return;
    case 'deck-choice': handlers.deckChoice?.(intent.index); return;
    case 'slot-view': handlers.slotView?.(intent.view); return;
    case 'slot-view-toggle': handlers.slotViewToggle?.(); return;
    case 'inspector-toggle': handlers.inspectorToggle?.(); return;
    case 'context-expand': handlers.contextExpand?.(); return;
    default:
      // `escape` is owned by the installer: it needs the handler's return value, not a fire-and-forget.
      return;
  }
}

// ------------------------------------------------------------------------------ installing

export interface KeybindOptions {
  document?: Document | null;
  /** Override the Deck detection (the Deck root's id or class differs in a host page). */
  isDeckOpen?: () => boolean;
  deckSelector?: string;
  fleetSelector?: string;
  /** Is the inspector drawer open? Defaults to "the `#inspectorDrawer` node says `data-open="true"`". */
  isInspectorOpen?: () => boolean;
  inspectorSelector?: string;
  /** The topmost dialog; a modal always owns Escape. */
  modalSelector?: string;
}

const DECK_SELECTOR = '#approvalDeck, .approval-deck';
const FLEET_SELECTOR = '#fleetRail, .fleet-rail';
const INSPECTOR_SELECTOR = '#inspectorDrawer';
const MODAL_SELECTOR = '.modal-backdrop:not([hidden])';

function defaultDeckOpen(doc: Document, selector: string): boolean {
  const deck = doc.querySelector(selector);
  if (!deck) return false;
  return !(deck as HTMLElement).hidden;
}

/** Whether an Escape that reached the console layer belongs to the drawer rather than the pane. */
export function resolveEscapeScope(
  doc: Document | null,
  active: Element | null,
  context: KeybindContext,
  options: {
    isInspectorOpen?: () => boolean;
    inspectorSelector?: string;
    modalSelector?: string;
  } = {},
): EscapeScope {
  if (!doc) return 'none';
  const modalSelector = options.modalSelector ?? MODAL_SELECTOR;
  if (doc.querySelector(modalSelector)) return 'modal';
  const inspectorSelector = options.inspectorSelector ?? INSPECTOR_SELECTOR;
  const inInspector = Boolean(active && typeof active.closest === 'function'
    && active.closest(inspectorSelector));
  if (inInspector) return 'inspector';
  // `<aside id="inspectorDrawer">` stays mounted while closed (it is a CSS transform, not a mount),
  // so bare presence is not openness: the drawer marks itself with `data-open="true"`.
  const open = options.isInspectorOpen
    ? options.isInspectorOpen()
    : (doc.querySelector(inspectorSelector) as HTMLElement | null)?.getAttribute('data-open') === 'true';
  // The drawer is the topmost console surface while it is open: Escape in the command layer closes
  // it and returns focus to its trigger. A bare Escape inside a terminal is the TUI's own key.
  if (open && !context.textTarget) return 'inspector';
  if (active && typeof active.closest === 'function' && active.closest('.xterm')) return 'terminal';
  return 'none';
}

/**
 * The one listener. Capture phase, so a terminal or a modal cannot swallow a chord the console owns;
 * Escape is offered to `handlers.escape` first and left alone when nothing claims it.
 */
export function installKeybinds(
  handlers: KeybindHandlers,
  options: KeybindOptions = {},
): () => void {
  const doc = options.document ?? (typeof document === 'undefined' ? null : document);
  if (!doc) return () => undefined;
  const deckSelector = options.deckSelector ?? DECK_SELECTOR;
  const fleetSelector = options.fleetSelector ?? FLEET_SELECTOR;
  const isDeckOpen = options.isDeckOpen ?? (() => defaultDeckOpen(doc, deckSelector));

  const onKeyDown = (event: KeyboardEvent): void => {
    const active: Element | null = doc.activeElement;
    const deckOpen = isDeckOpen();
    const context: KeybindContext = {
      textTarget: isTextOrTerminalTarget(active) || isComposingEvent(event),
      fleetFocused: Boolean(active && typeof active.closest === 'function' && active.closest(fleetSelector)),
      deckOpen,
      deckFocused: Boolean(active && typeof active.closest === 'function' && active.closest(deckSelector)),
      bodyFocused: !active || active === doc.body || active === doc.documentElement,
      nativeActivatable: isNativeActivatable(active),
      repeat: event.repeat === true,
    };
    const intent = classifyKey(event, context);
    if (!intent) {
      // A held mutation chord is ours even when we refuse to repeat it: swallow it so the browser
      // never closes the tab (`Ctrl+W`) or opens a window (`Ctrl+N`) because a key was held down.
      if (isSuppressedRepeat(event, context)) event.preventDefault();
      return;
    }
    if (intent.type === 'escape') {
      const scope = resolveEscapeScope(doc, active, context, {
        isInspectorOpen: options.isInspectorOpen,
        inspectorSelector: options.inspectorSelector,
        modalSelector: options.modalSelector,
      });
      const handled = scope === 'terminal'
        // Never claim it: the terminal must see a bare Escape as "interrupt this turn".
        ? false
        : handlers.escapeScope?.(scope) === true || handlers.escape?.() === true;
      if (handled) event.preventDefault();
      return;
    }
    event.preventDefault();
    dispatchIntent(handlers, intent);
  };

  doc.addEventListener('keydown', onKeyDown, true);
  return () => {
    doc.removeEventListener('keydown', onKeyDown, true);
  };
}
