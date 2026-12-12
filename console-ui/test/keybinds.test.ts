/**
 * The keyboard model: a pure classification matrix (T / C / M layers) plus the single capture-phase
 * listener that applies it.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import {
  classifyChord,
  classifyKey,
  dispatchIntent,
  installKeybinds,
  isAltGraphHeld,
  isComposingEvent,
  isNativeActivatable,
  isSuppressedRepeat,
  isTextOrTerminalTarget,
} from '../src/keybinds';
import type { KeybindContext, KeybindEvent, KeybindHandlers } from '../src/keybinds';

const base: KeybindContext = {
  textTarget: false,
  fleetFocused: false,
  deckOpen: false,
  deckFocused: false,
  bodyFocused: true,
  nativeActivatable: false,
  repeat: false,
};

const text: KeybindContext = { ...base, textTarget: true, bodyFocused: false };
const fleet: KeybindContext = { ...base, fleetFocused: true, bodyFocused: false };
const deckOnBody: KeybindContext = { ...base, deckOpen: true };
const deckOnDeck: KeybindContext = { ...base, deckOpen: true, deckFocused: true, bodyFocused: false };

function ev(key: string, patch: Partial<KeybindEvent> = {}): KeybindEvent {
  return { key, ...patch };
}

describe('key classification — always available chords', () => {
  it('answers the global chords even from a terminal or a text field', () => {
    expect(classifyKey(ev('Enter', { ctrlKey: true }), text)).toEqual({ type: 'submit' });
    expect(classifyKey(ev('Enter', { metaKey: true }), text)).toEqual({ type: 'submit' });
    expect(classifyKey(ev('n', { ctrlKey: true }), text)).toEqual({ type: 'launch' });
    expect(classifyKey(ev('N', { metaKey: true }), text)).toEqual({ type: 'launch' });
    expect(classifyKey(ev('n', { altKey: true }), text)).toEqual({ type: 'launch' });
    expect(classifyKey(ev(',', { ctrlKey: true }), text)).toEqual({ type: 'settings' });
    expect(classifyKey(ev('w', { ctrlKey: true }), text)).toEqual({ type: 'close-tab' });
    expect(classifyKey(ev('w', { altKey: true }), text)).toEqual({ type: 'close-tab' });
    expect(classifyKey(ev('\\', { ctrlKey: true }), text)).toEqual({ type: 'toggle-split' });
    expect(classifyKey(ev('|', { metaKey: true }), text)).toEqual({ type: 'toggle-split' });
    expect(classifyKey(ev('ArrowUp', { altKey: true }), text)).toEqual({ type: 'session-prev' });
    expect(classifyKey(ev('ArrowDown', { altKey: true }), text)).toEqual({ type: 'session-next' });
    expect(classifyKey(ev('a', { altKey: true }), text)).toEqual({ type: 'attention-first' });
    expect(classifyKey(ev('Escape'), text)).toEqual({ type: 'escape' });
  });

  it('refuses a chord that also holds Alt (AltGr) or a third modifier', () => {
    expect(classifyKey(ev('Enter', { ctrlKey: true, altKey: true }), base)).toBeNull();
    expect(classifyKey(ev('n', { ctrlKey: true, altKey: true }), base)).toBeNull();
    expect(classifyKey(ev('n', { altKey: true, ctrlKey: true }), base)).toBeNull();
    expect(classifyKey(ev('\\', { ctrlKey: true, altKey: true }), base)).toBeNull();
  });
});

describe('key classification — the command layer', () => {
  it('never fires a bare key inside a terminal or a text field', () => {
    for (const key of ['[', ']', '/', 'j', 'k', 't', 'Delete', 'Enter', 'a', 's', 'r', 'c', 'p', '1', '2']) {
      expect(classifyKey(ev(key), text)).toBeNull();
    }
  });

  it('maps brackets and slash outside text surfaces', () => {
    expect(classifyKey(ev('['), base)).toEqual({ type: 'attention-prev' });
    expect(classifyKey(ev(']'), base)).toEqual({ type: 'attention-next' });
    expect(classifyKey(ev('/'), base)).toEqual({ type: 'focus-fleet-search' });
    expect(classifyKey(ev(']', { ctrlKey: true }), base)).toBeNull();
    expect(classifyKey(ev('/', { altKey: true }), base)).toBeNull();
  });

  it('walks the fleet list with j / k / t / Delete while the rail owns focus', () => {
    expect(classifyKey(ev('j'), fleet)).toEqual({ type: 'fleet-next' });
    expect(classifyKey(ev('k'), fleet)).toEqual({ type: 'fleet-prev' });
    expect(classifyKey(ev('t'), fleet)).toEqual({ type: 'fleet-toggle-select' });
    expect(classifyKey(ev('Delete'), fleet)).toEqual({ type: 'fleet-terminate' });
    expect(classifyKey(ev('Enter'), fleet)).toEqual({ type: 'fleet-open' });
    expect(classifyKey(ev('j', { shiftKey: true }), fleet)).toEqual({ type: 'fleet-next' });
  });

  it('leaves Enter alone when the focused row is a real button', () => {
    expect(classifyKey(ev('Enter'), { ...fleet, nativeActivatable: true })).toBeNull();
  });

  it('ignores fleet letters when focus is anywhere else', () => {
    expect(classifyKey(ev('j'), base)).toBeNull();
    expect(classifyKey(ev('Delete'), base)).toBeNull();
    expect(classifyKey(ev('Enter'), base)).toBeNull();
  });

  it('switches the slot view with 1 / 2 only outside the Deck', () => {
    expect(classifyKey(ev('1'), base)).toEqual({ type: 'slot-view', view: 'transcript' });
    expect(classifyKey(ev('2'), base)).toEqual({ type: 'slot-view', view: 'terminal' });
    expect(classifyKey(ev('1', { ctrlKey: true }), base)).toBeNull();
    expect(classifyKey(ev('3'), base)).toBeNull();
  });
});

describe('key classification — the approval deck', () => {
  it('owns its letters and digits while it is open', () => {
    for (const context of [deckOnBody, deckOnDeck]) {
      expect(classifyKey(ev('a'), context)).toEqual({ type: 'deck-approve-once' });
      expect(classifyKey(ev('A'), context)).toEqual({ type: 'deck-approve-once' });
      expect(classifyKey(ev('s'), context)).toEqual({ type: 'deck-approve-session' });
      expect(classifyKey(ev('r'), context)).toEqual({ type: 'deck-deny' });
      expect(classifyKey(ev('c'), context)).toEqual({ type: 'deck-deny-feedback' });
      expect(classifyKey(ev('p'), context)).toEqual({ type: 'deck-principle' });
      expect(classifyKey(ev('4'), context)).toEqual({ type: 'deck-choice', index: 4 });
    }
  });

  it('loses both layers once focus is in the Fleet rail', () => {
    const context: KeybindContext = { ...base, deckOpen: true, fleetFocused: true, bodyFocused: false };
    expect(classifyKey(ev('a'), context)).toBeNull();
    expect(classifyKey(ev('1'), context)).toEqual({ type: 'slot-view', view: 'transcript' });
  });

  it('does nothing while it is closed', () => {
    expect(classifyKey(ev('a'), base)).toBeNull();
    expect(classifyKey(ev('s'), base)).toBeNull();
    expect(classifyKey(ev('4'), base)).toBeNull();
  });
});

describe('key classification — composition and repeat', () => {
  it('drops every key while an IME is composing', () => {
    expect(classifyKey(ev('Enter', { isComposing: true }), base)).toBeNull();
    expect(classifyKey(ev('[', { isComposing: true }), base)).toBeNull();
    expect(classifyKey(ev('n', { ctrlKey: true, isComposing: true }), base)).toBeNull();
  });

  it('treats AltGr as a character, not a shortcut', () => {
    const altGraph = { key: 'a', getModifierState: (key: string) => key === 'AltGraph' };
    expect(isAltGraphHeld(altGraph)).toBe(true);
    expect(isAltGraphHeld(ev('a'))).toBe(false);
    expect(isComposingEvent(ev('a', altGraph))).toBe(true);
    expect(classifyKey(ev('n', { ctrlKey: true, ...altGraph }), base)).toBeNull();
  });

  it('suppresses held-key repeats for mutations only', () => {
    const repeat = { repeat: true };
    expect(classifyKey(ev('n', { ctrlKey: true, ...repeat }), base)).toBeNull();
    expect(classifyKey(ev('w', { ctrlKey: true, ...repeat }), base)).toBeNull();
    expect(classifyKey(ev('Enter', { ctrlKey: true, ...repeat }), base)).toBeNull();
    expect(classifyKey(ev('a', { ...repeat }), deckOnBody)).toBeNull();
    expect(classifyKey(ev('1', { ...repeat }), deckOnBody)).toBeNull();

    expect(classifyKey(ev('[', { ...repeat }), base)).toEqual({ type: 'attention-prev' });
    expect(classifyKey(ev('j', { ...repeat }), fleet)).toEqual({ type: 'fleet-next' });
    expect(classifyKey(ev('ArrowUp', { altKey: true, ...repeat }), base)).toEqual({ type: 'session-prev' });
  });

  it('ignores an empty or unidentified key', () => {
    expect(classifyKey(ev(''), base)).toBeNull();
    expect(classifyKey(ev('Unidentified'), base)).toBeNull();
  });
});

describe('DOM helpers', () => {
  let host: HTMLDivElement;

  beforeEach(() => {
    document.body.textContent = '';
    host = document.createElement('div');
    document.body.appendChild(host);
  });

  function node(tag: string, className?: string, attrs: Record<string, string> = {}): HTMLElement {
    const element = document.createElement(tag);
    if (className) element.className = className;
    for (const [name, value] of Object.entries(attrs)) element.setAttribute(name, value);
    host.appendChild(element);
    return element;
  }

  it('spots text fields, contenteditable surfaces and terminals', () => {
    const xterm = node('div', 'xterm');
    const inner = document.createElement('span');
    xterm.appendChild(inner);
    expect(isTextOrTerminalTarget(xterm)).toBe(true);
    expect(isTextOrTerminalTarget(inner)).toBe(true);
    expect(isTextOrTerminalTarget(node('input'))).toBe(true);
    expect(isTextOrTerminalTarget(node('textarea'))).toBe(true);
    expect(isTextOrTerminalTarget(node('select'))).toBe(true);
    expect(isTextOrTerminalTarget(node('div', undefined, { contenteditable: 'true' }))).toBe(true);
    expect(isTextOrTerminalTarget(node('div', undefined, { contenteditable: 'false' }))).toBe(false);
    expect(isTextOrTerminalTarget(node('div', 'fl-row'))).toBe(false);
    expect(isTextOrTerminalTarget(null)).toBe(false);
  });

  it('spots controls that own Enter by themselves', () => {
    expect(isNativeActivatable(node('button'))).toBe(true);
    expect(isNativeActivatable(node('a', undefined, { href: '#x' }))).toBe(true);
    expect(isNativeActivatable(node('summary'))).toBe(true);
    expect(isNativeActivatable(node('div', undefined, { role: 'button' }))).toBe(false);
    expect(isNativeActivatable(null)).toBe(false);
  });
});

describe('dispatchIntent', () => {
  it('calls only the handler that owns the intent', () => {
    const handlers: KeybindHandlers = {
      launch: vi.fn(),
      submit: vi.fn(),
      deckChoice: vi.fn(),
      slotView: vi.fn(),
    };
    dispatchIntent(handlers, { type: 'launch' });
    dispatchIntent(handlers, { type: 'submit' });
    dispatchIntent(handlers, { type: 'deck-choice', index: 3 });
    dispatchIntent(handlers, { type: 'slot-view', view: 'terminal' });
    expect(handlers.launch).toHaveBeenCalledTimes(1);
    expect(handlers.submit).toHaveBeenCalledTimes(1);
    expect(handlers.deckChoice).toHaveBeenCalledWith(3);
    expect(handlers.slotView).toHaveBeenCalledWith('terminal');
  });

  it('is silent when nobody registered a handler, and leaves Escape to the installer', () => {
    const handlers: KeybindHandlers = {};
    expect(() => dispatchIntent(handlers, { type: 'fleet-terminate' })).not.toThrow();
    expect(() => dispatchIntent(handlers, { type: 'escape' })).not.toThrow();
  });
});

describe('installKeybinds', () => {
  let uninstall: (() => void) | null = null;

  beforeEach(() => {
    document.body.textContent = '';
  });

  afterEach(() => {
    uninstall?.();
    uninstall = null;
    document.body.textContent = '';
  });

  function press(key: string, patch: KeyboardEventInit = {}): KeyboardEvent {
    const event = new KeyboardEvent('keydown', {
      key,
      bubbles: true,
      cancelable: true,
      ...patch,
    });
    document.dispatchEvent(event);
    return event;
  }

  function clearBody(): void {
    document.body.textContent = '';
  }

  function mountFleetRow(tag: 'div' | 'button'): HTMLElement {
    clearBody();
    const rail = document.createElement('aside');
    rail.className = 'fleet-rail';
    const row = document.createElement(tag);
    row.className = 'fl-row';
    if (tag === 'div') (row as HTMLDivElement).tabIndex = 0;
    rail.appendChild(row);
    document.body.appendChild(rail);
    return row;
  }

  function mountTextField(): HTMLInputElement {
    clearBody();
    const field = document.createElement('input');
    document.body.appendChild(field);
    return field;
  }

  function mountDeck(hidden: boolean): void {
    clearBody();
    const deck = document.createElement('div');
    deck.id = 'approvalDeck';
    deck.hidden = hidden;
    document.body.appendChild(deck);
  }

  it('runs the handler and claims the key', () => {
    const submit = vi.fn();
    uninstall = installKeybinds({ submit });

    const event = press('Enter', { ctrlKey: true });
    expect(submit).toHaveBeenCalledTimes(1);
    expect(event.defaultPrevented).toBe(true);
  });

  it('leaves a key nobody claimed untouched', () => {
    uninstall = installKeybinds({ submit: vi.fn() });
    const event = press('x');
    expect(event.defaultPrevented).toBe(false);
  });

  it('lets Escape decide whether it was consumed', () => {
    const escape = vi.fn(() => false);
    uninstall = installKeybinds({ escape });
    expect(press('Escape').defaultPrevented).toBe(false);
    expect(escape).toHaveBeenCalledTimes(1);

    uninstall();
    const claim = vi.fn(() => true);
    uninstall = installKeybinds({ escape: claim });
    expect(press('Escape').defaultPrevented).toBe(true);
    expect(claim).toHaveBeenCalledTimes(1);
  });

  it('still submits from inside a text field, but will not fire a bare command there', () => {
    const submit = vi.fn();
    const attentionNext = vi.fn();
    uninstall = installKeybinds({ submit, attentionNext });

    const field = mountTextField();
    field.focus();

    press(']');
    expect(attentionNext).not.toHaveBeenCalled();

    press('Enter', { ctrlKey: true });
    expect(submit).toHaveBeenCalledTimes(1);
    expect(document.activeElement).toBe(field);
  });

  it('reads the Fleet rail and the Deck from focus and the DOM', () => {
    const fleetPrev = vi.fn();
    const fleetOpen = vi.fn();
    const deckDeny = vi.fn();
    uninstall = installKeybinds({ fleetPrev, fleetOpen, deckDeny });

    const row = mountFleetRow('div');
    row.focus();
    press('k');
    expect(fleetPrev).toHaveBeenCalledTimes(1);

    // A row is a plain option element, so Enter has no native meaning and the console opens it.
    press('Enter');
    expect(fleetOpen).toHaveBeenCalledTimes(1);

    // The same row as a real button owns Enter; the console must not fire a second open().
    const button = mountFleetRow('button');
    button.focus();
    press('Enter');
    expect(fleetOpen).toHaveBeenCalledTimes(1);

    mountDeck(false);
    press('r');
    expect(deckDeny).toHaveBeenCalledTimes(1);
  });

  it('ignores a Deck that is not mounted or is hidden', () => {
    const deckDeny = vi.fn();
    uninstall = installKeybinds({ deckDeny });
    press('r');
    expect(deckDeny).not.toHaveBeenCalled();

    mountDeck(true);
    press('r');
    expect(deckDeny).not.toHaveBeenCalled();
  });

  it('stops listening once uninstalled', () => {
    const launch = vi.fn();
    const off = installKeybinds({ launch });
    press('n', { ctrlKey: true });
    expect(launch).toHaveBeenCalledTimes(1);

    off();
    press('n', { ctrlKey: true });
    expect(launch).toHaveBeenCalledTimes(1);
  });

  it('keeps claiming a held Ctrl+W so the browser cannot close the tab', () => {
    const closeTab = vi.fn();
    uninstall = installKeybinds({ closeTab });

    expect(press('w', { ctrlKey: true }).defaultPrevented).toBe(true);
    const repeat = press('w', { ctrlKey: true, repeat: true });
    expect(repeat.defaultPrevented).toBe(true);
    expect(closeTab).toHaveBeenCalledTimes(1);
  });

  it('claims a held Alt+W and Alt+N even with nothing to act on', () => {
    const closeTab = vi.fn();
    const launch = vi.fn();
    uninstall = installKeybinds({ closeTab, launch });

    expect(press('w', { altKey: true, repeat: true }).defaultPrevented).toBe(true);
    expect(press('n', { altKey: true, repeat: true }).defaultPrevented).toBe(true);
    expect(closeTab).not.toHaveBeenCalled();
    expect(launch).not.toHaveBeenCalled();
  });

  it('launches once while Ctrl+N is held, and claims every repeat', () => {
    const launch = vi.fn();
    uninstall = installKeybinds({ launch });

    expect(press('n', { ctrlKey: true }).defaultPrevented).toBe(true);
    for (let i = 0; i < 3; i += 1) {
      expect(press('n', { ctrlKey: true, repeat: true }).defaultPrevented).toBe(true);
    }
    expect(launch).toHaveBeenCalledTimes(1);
  });

  it('still repeats a navigation chord, because holding ] is how you walk a long queue', () => {
    const attentionNext = vi.fn();
    uninstall = installKeybinds({ attentionNext });

    const repeat = press(']', { repeat: true });
    expect(repeat.defaultPrevented).toBe(true);
    expect(attentionNext).toHaveBeenCalledTimes(1);
  });
});

describe('key classification — held chords', () => {
  it('classifies a repeated mutation chord without running it', () => {
    const held = ev('w', { ctrlKey: true, repeat: true });
    expect(classifyKey(held, base)).toBeNull();
    expect(classifyChord(held, base)).toEqual({ type: 'close-tab' });
    expect(isSuppressedRepeat(held, base)).toBe(true);
  });

  it('does not treat a first press or a navigation key as a suppressed repeat', () => {
    expect(isSuppressedRepeat(ev('w', { ctrlKey: true }), base)).toBe(false);
    expect(isSuppressedRepeat(ev(']', { repeat: true }), base)).toBe(false);
    expect(isSuppressedRepeat(ev('x', { repeat: true }), base)).toBe(false);
  });
});
