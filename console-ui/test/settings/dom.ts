/**
 * jsdom plumbing shared by the seven page suites: mounting, the three lookups the house components
 * need (`label.field`, `label.switch`, a button by its text) and the event shapes Preact listens for.
 */
import type { ComponentChildren } from 'preact';
import { render } from 'preact';
import { vi } from 'vitest';

/**
 * Preact flushes `useEffect` after paint; under jsdom that lands on a ~100 ms fallback timer, so a
 * test that types before the first effect has run would race the page's own seeding.
 */
export async function flush(ms = 200): Promise<void> {
  for (let index = 0; index < 6; index += 1) await Promise.resolve();
  await new Promise((resolve) => setTimeout(resolve, ms));
}

export function makeHost(): HTMLDivElement {
  document.body.textContent = '';
  const host = document.createElement('div');
  document.body.appendChild(host);
  return host;
}

export function mount(host: HTMLElement, node: ComponentChildren): void {
  render(node, host);
}

export function unmount(host: HTMLElement): void {
  render(null, host);
}

export function all<T extends Element>(root: ParentNode, selector: string): T[] {
  return Array.from(root.querySelectorAll(selector)) as T[];
}

export function within(root: ParentNode, selector: string): HTMLElement {
  const node = root.querySelector(selector);
  if (!node) throw new Error(`missing element: ${selector}`);
  return node as HTMLElement;
}

export function text(root: ParentNode, selector: string): string {
  return (root.querySelector(selector)?.textContent ?? '').replace(/\s+/g, ' ').trim();
}

export function bodyText(root: ParentNode): string {
  return (root.textContent ?? '').replace(/\s+/g, ' ').trim();
}

export type Control = HTMLInputElement | HTMLTextAreaElement | HTMLSelectElement;

/** The control inside the `Field` whose visible label starts with `label`. */
export function fieldControl(root: ParentNode, label: string): Control {
  const field = all<HTMLElement>(root, 'label.field').find((node) => (
    (node.querySelector('.field-label')?.textContent ?? '').startsWith(label)
  ));
  if (!field) throw new Error(`field not found: ${label}`);
  const control = field.querySelector('input, textarea, select');
  if (!control) throw new Error(`control not found: ${label}`);
  return control as Control;
}

/** The checkbox inside the `Switch` whose caption is exactly `label`. */
export function switchInput(root: ParentNode, label: string): HTMLInputElement {
  const row = all<HTMLElement>(root, 'label.switch').find((node) => (node.textContent ?? '').trim() === label);
  if (!row) throw new Error(`switch not found: ${label}`);
  const input = row.querySelector('input');
  if (!input) throw new Error(`switch input not found: ${label}`);
  return input as HTMLInputElement;
}

export function button(root: ParentNode, label: string): HTMLButtonElement {
  const hit = all<HTMLButtonElement>(root, 'button').find((node) => (
    (node.textContent ?? '').replace(/\s+/g, ' ').trim() === label
  ));
  if (!hit) throw new Error(`button not found: ${label}`);
  return hit;
}

export function action(root: ParentNode, name: string): HTMLButtonElement {
  const hit = root.querySelector(`[data-action="${name}"]`);
  if (!hit) throw new Error(`action not found: ${name}`);
  return hit as HTMLButtonElement;
}

export function click(node: Element): void {
  (node as HTMLElement).click();
}

/** `input` for text controls, `change` for selects — the two events Preact's handlers listen for. */
export function setValue(control: Control, value: string): void {
  control.value = value;
  const name = control.tagName === 'SELECT' ? 'change' : 'input';
  control.dispatchEvent(new Event(name, { bubbles: true }));
}

export function toggle(input: HTMLInputElement, next: boolean): void {
  input.checked = next;
  input.dispatchEvent(new Event('change', { bubbles: true }));
}

export function press(node: Element, key: string): void {
  node.dispatchEvent(new KeyboardEvent('keydown', { key, bubbles: true, cancelable: true }));
}

/** jsdom has no clipboard; `copyText` prefers `navigator.clipboard.writeText` when it exists. */
export function stubClipboard(): ReturnType<typeof vi.fn> {
  const writeText = vi.fn(async (_value: string): Promise<void> => undefined);
  Object.defineProperty(navigator, 'clipboard', {
    configurable: true,
    value: { writeText },
  });
  return writeText;
}
