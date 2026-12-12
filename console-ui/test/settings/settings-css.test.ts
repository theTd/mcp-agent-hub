/**
 * The Flexbox §4.5 gate, as a test.
 *
 * A flex item whose own `overflow` is not `visible` gets an implied `min-height: 0` instead of
 * `min-height: auto`. Inside a vertical scroll pane that means the stacked children would rather
 * shrink and clip than let the pane scroll: on Settings → 引擎与模型 an expanded engine clipped its
 * 120 models, and collapsing one engine shrank the whole card row to a 2px border sliver.
 *
 * These assertions read the authored stylesheets directly (the test transform compiles `?raw` and
 * CSS imports down to nothing), so they guard the source a person edits.
 */
/// <reference types="node" />
import { existsSync, readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { describe, expect, it } from 'vitest';

function cssPath(relative: string): string {
  const found = [relative, `console-ui/${relative}`]
    .map((candidate) => resolve(process.cwd(), candidate))
    .find((candidate) => existsSync(candidate));
  if (!found) throw new Error(`${relative} not found from ${process.cwd()}`);
  return found;
}

interface Rule {
  selectors: string[];
  body: string;
}

/** Every style rule of a sheet, keyed by its flattened selector list; comments removed. */
function parseRules(path: string): Rule[] {
  const source = readFileSync(path, 'utf8').replace(/\/\*[\s\S]*?\*\//g, ' ');
  const flat = source.replace(/\s+/g, ' ');
  const rules: Rule[] = [];
  for (const match of flat.matchAll(/([^{}]+)\{([^{}]*)\}/g)) {
    const selectors = (match[1] ?? '')
      .split(',')
      .map((selector) => selector.trim())
      .filter(Boolean);
    rules.push({ selectors, body: (match[2] ?? '').trim() });
  }
  return rules;
}

/** The bodies of every rule naming `selector` (a declaration block can be split across rules). */
function bodies(rules: Rule[], selector: string): string[] {
  return rules.filter((rule) => rule.selectors.includes(selector)).map((rule) => rule.body);
}

function declarations(rules: Rule[], selector: string): string {
  return bodies(rules, selector).join(' ; ');
}

const workbench = parseRules(cssPath('src/settings/settings-workbench.css'));
const fleetRail = parseRules(cssPath('src/fleet-rail.css'));
const consoleCss = parseRules(cssPath('../static/css/hub-console.css'));

describe('settings-workbench.css · flex stack guards', () => {
  it('keeps every scroll port a real scroll port', () => {
    for (const selector of ['.swb-scroll', '.swb-detail-scroll', '.swb-master-list']) {
      const body = declarations(workbench, selector);
      expect(body, selector).toContain('flex-direction: column');
      expect(body, selector).toContain('min-height: 0');
      expect(body, selector).toMatch(/overflow-y:\s*auto/);
    }
  });

  it('never lets a stacked child of a scroll port shrink', () => {
    for (const selector of ['.swb-nav > *', '.swb-scroll > *', '.swb-col > *', '.swb-detail-scroll > *', '.swb-master-list > *']) {
      expect(declarations(workbench, selector), selector).toContain('flex-shrink: 0');
    }
  });

  it('pins the engine card and both of its bands, so collapsing one cannot erase the row', () => {
    for (const selector of ['.swb-engine', '.swb-engine-head', '.swb-engine-body']) {
      expect(declarations(workbench, selector), selector).toMatch(/flex:\s*none/);
    }
    // The engine is still the `overflow: hidden` frame the fix is about — not a rule nobody uses.
    expect(declarations(workbench, '.swb-engine')).toContain('overflow: hidden');
    expect(declarations(workbench, '.swb-engine-body')).toContain('flex-direction: column');
  });

  it('leaves the scroll panes themselves free to absorb spare height', () => {
    // `flex: 1` + `min-height: 0` on the port is the legitimate half of the pattern; guarding the
    // children must not turn the pane into a fixed-height block.
    expect(declarations(workbench, '.swb-scroll')).toMatch(/flex:\s*1/);
    expect(declarations(workbench, '.swb-detail-scroll')).toMatch(/flex:\s*1/);
    expect(declarations(workbench, '.swb-master-list')).toMatch(/flex:\s*1/);
  });
});

describe('fleet-rail.css · flex stack guards', () => {
  it('keeps session and archive rows at their height while the list scrolls', () => {
    // The archive list puts `.fl-row` (overflow: hidden) straight into the scroll port, so it hit
    // the exact same §4.5 shrink.
    expect(declarations(fleetRail, '.fl-list')).toMatch(/overflow-y:\s*auto/);
    expect(declarations(fleetRail, '.fl-list > *')).toContain('flex-shrink: 0');
    expect(declarations(fleetRail, '.fleet-rail .fl-archive-row')).toContain('overflow: hidden');
  });
});

/**
 * The containment gate: a `position: absolute` child must be positioned by its own control, not by
 * an ancestor outside the scroll pane.
 *
 * `.switch input` is absolutely positioned. While `.switch` was `position: static` it resolved
 * against `.swb`, and `.swb input[type="checkbox"]` repainted it as a real 15×15 box, so the 177
 * switch inputs escaped `.swb-scroll` and pushed `html.scrollHeight` to 9225px —
 * `scrollIntoView({ block: 'center' })` then scrolled the window itself and shoved the TopBar and
 * the page head off the top, with no way to scroll back.
 */
describe('switch input containment', () => {
  it('positions `.switch` so its absolute input cannot escape', () => {
    expect(declarations(consoleCss, '.switch')).toContain('position: relative');
    // Belt and braces in the workbench sheet, which also loads over the console sheet.
    expect(declarations(workbench, '.swb .switch')).toContain('position: relative');
  });

  it('keeps the switch input a zero-size, decoration-free box', () => {
    const input = declarations(consoleCss, '.switch input');
    expect(input).toContain('position: absolute');
    expect(input).toMatch(/width:\s*0/);
    expect(input).toMatch(/height:\s*0/);
    expect(input).toContain('pointer-events: none');
    expect(input).toContain('opacity: 0');
  });

  it('does not let `.swb input[type="checkbox"]` repaint a switch input as a checkbox', () => {
    // The switch input is declared after the checkbox chrome on purpose, and at higher
    // specificity, so it wins on both counts.
    const reset = declarations(workbench, '.swb .switch > input[type="checkbox"]');
    expect(reset).toContain('position: absolute');
    expect(reset).toMatch(/width:\s*0/);
    expect(reset).toMatch(/height:\s*0/);
    expect(reset).toMatch(/border:\s*0/);
    expect(reset).toContain('background: transparent');

    // The custom tick/dash pseudo-elements must never fire on a switch either.
    for (const selector of [
      '.swb .switch > input[type="checkbox"]:checked::after',
      '.swb .switch > input[type="checkbox"]:indeterminate::after',
    ]) {
      expect(declarations(workbench, selector), selector).toContain('content: none');
    }
  });

  it('clips both the fullscreen workbench and the root so nothing can scroll the window', () => {
    expect(declarations(workbench, '.swb')).toContain('overflow: hidden');
    // `body` alone is not enough: `html` is the root scroller that `scrollIntoView` moves.
    expect(declarations(consoleCss, 'html')).toContain('overflow: hidden');
  });
});
