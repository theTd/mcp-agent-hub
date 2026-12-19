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

  it('keeps every model group, its head and its body non-shrinking, so a fold cannot crush a sibling', () => {
    // Collapsing a 120-model group is the case that started this: the group card, its head and the
    // body it hides are all flex items of an `overflow: hidden` frame, so each needs an explicit
    // `flex: none` / `flex-shrink: 0` — otherwise the fold shrinks the neighbours instead of folding.
    for (const selector of ['.swb-engine-body > *', '.swb-group', '.swb-group-head', '.swb-group-body']) {
      expect(declarations(workbench, selector), selector).toMatch(/flex:\s*none|flex-shrink:\s*0/);
    }
    expect(declarations(workbench, '.swb-group')).toContain('flex-direction: column');
    expect(declarations(workbench, '.swb-group-body')).toContain('flex-direction: column');
    expect(declarations(workbench, '.swb-group-body')).toContain('gap: 4px');
    expect(declarations(workbench, '.swb-group-body')).toContain('flex: none');
    // The fold only works because the workbench hides `[hidden]` outright.
    expect(declarations(workbench, '.swb [hidden]')).toContain('display: none !important');
  });

  it('gives the group fold control and the engine filter their own swb-token chrome', () => {
    const toggle = declarations(workbench, '.swb-group-toggle');
    expect(toggle).toContain('display: flex');
    expect(toggle).toContain('min-width: 0');
    expect(toggle).toContain('background: transparent');
    expect(toggle).toContain('cursor: pointer');
    expect(declarations(workbench, '.swb-group-toggle:hover')).toContain('background: var(--bg-2)');
    expect(declarations(workbench, '.swb-group-toggle:focus-visible'))
      .toContain('outline: 2px solid var(--focus-ring)');
    // A long group name ellipsizes instead of pushing the count out of the head.
    expect(declarations(workbench, '.swb-group-toggle .swb-group-name')).toContain('text-overflow: ellipsis');

    const search = declarations(workbench, '.swb-engine-search');
    expect(search).toContain('height: var(--ctl-sm)');
    expect(search).toContain('border: 1px solid var(--line-2)');
    expect(search).toContain('min-width: 150px');
    expect(declarations(workbench, '.swb-engine-search:focus-within')).toContain('border-color: var(--focus-ring)');
    // The ring is the wrapper's; the inner field must not paint a second one.
    expect(declarations(workbench, '.swb-engine-search input:focus')).toContain('outline: none');
    // Wrapping is the action bar's job, so the filter moves to its own line on a narrow pane.
    expect(declarations(workbench, '.swb-engine-actions')).toContain('flex-wrap: wrap');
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
describe('settings-workbench.css · code block wrapping', () => {
  it('wraps the generated routing guide instead of letting it run off the card', () => {
    // Playtest: one long unbroken URL in the guide pasted outside `.swb-guide` (a bare `.code-block`)
    // and pushed `.swb-card` wider than `.swb-scroll`, so the guide has to wrap on its own.
    const pre = declarations(workbench, '.swb-guide pre');
    expect(pre).toContain('white-space: pre-wrap');
    expect(pre).toContain('overflow-wrap: anywhere');
    expect(pre).toContain('max-width: 100%');
    expect(pre).toContain('box-sizing: border-box');
  });

  it('gives the guide pre symmetric padding, since the copy button lives in the card header', () => {
    const pre = declarations(workbench, '.swb-guide pre');
    expect(pre).toContain('padding: var(--sp-3) 14px');
    expect(pre).not.toContain('40px');

    const snippet = declarations(workbench, '.swb-snippet pre');
    expect(snippet).toContain('padding: var(--sp-3) 14px');
    expect(snippet).not.toContain('40px');
    // Snippets stay `pre` — they scroll inside themselves rather than wrapping.
    expect(snippet).toContain('white-space: pre');
    expect(snippet).toMatch(/overflow:\s*auto/);
  });

  it('lifts the preview height once the guide is expanded', () => {
    // Without this, 展开全部 only unlocks the text inside a 360px scroll box.
    expect(declarations(workbench, '.swb-guide.is-expanded pre')).toContain('max-height: none');
  });

  it('keeps the guide, the snippet and every card from being widened by one long token', () => {
    expect(declarations(workbench, '.swb-guide')).toContain('min-width: 0');
    expect(declarations(workbench, '.swb-guide')).toContain('position: relative');
    expect(declarations(workbench, '.swb-snippet')).toContain('min-width: 0');
    expect(declarations(workbench, '.swb-snippet')).toContain('max-width: 100%');
    // `.swb-card` is a flex column item of `.swb-scroll`; without `min-width: 0` it sizes to its
    // widest unbreakable descendant.
    expect(declarations(workbench, '.swb-card')).toContain('min-width: 0');
  });

  it('keeps the stale marker on the guide it belongs to', () => {
    expect(declarations(workbench, '.swb-guide.is-stale pre')).toContain('border-style: dashed');
    // The overlaid copy buttons are gone; their absolute rules would reintroduce the 40px gutter.
    expect(declarations(workbench, '.swb-guide-copy')).toBe('');
    expect(declarations(workbench, '.swb-snippet-copy')).toBe('');
  });
});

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

describe('accounts.css · model account select', () => {
  const accounts = parseRules(cssPath('src/settings/accounts.css'));
  const select = declarations(accounts, '.swb-model .swb-account-select');

  it('is wide enough for the longest pool label and never narrower than the short ones', () => {
    // The longest label across the three policies is "用量均衡（账号池无可用账号）": 14em of text at the
    // 12px dense size (the 13.3em "权重随机（账号池 · 64 可用）" before it), plus the 8px left and
    // >= 24px right padding and the 2px border.
    const width = Number(/(?:^|[;\s])width: (\d+)px/.exec(select)?.[1]);
    const padding = /padding: (\S+) (\S+)(?: (\S+) (\S+))?;?/.exec(select)!;
    const sides = parseFloat(padding[2]) + parseFloat(padding[4] ?? padding[2]);
    expect('用量均衡（账号池无可用账号）').toHaveLength(14);
    expect(width - sides - 2).toBeGreaterThanOrEqual(14 * 12 + 12);
    expect(width - sides - 2).toBeGreaterThanOrEqual(Math.ceil(13.3 * 12) + 12);
    expect(width).toBeLessThanOrEqual(240);
    expect(select).toMatch(new RegExp(`flex: 0 1 ${width}px`));
    expect(select).toMatch(/min-width: 140px/);
    expect(select).toMatch(/font-size: var\(--fs-dense\)/);
  });

  it('keeps the pool row weight fixed-width beside the reorder buttons', () => {
    const weight = declarations(accounts, '.swb-account-pool-weight');
    expect(weight).toMatch(/flex: 0 0 auto/);
    expect(weight).toMatch(/margin-left: auto/);
    expect(weight).toMatch(/white-space: nowrap/);
    expect(declarations(accounts, '.swb-account-pool-weight input')).toMatch(/(?:^|[;\s])width: 52px/);
    // The name is the only part that gives way: it ellipsizes instead of pushing the row wider.
    const name = declarations(accounts, '.swb-account-pool-name');
    expect(name).toMatch(/min-width: 0/);
    expect(name).toMatch(/text-overflow: ellipsis/);
    expect(declarations(accounts, '.swb-account-pool-item .swb-card-actions')).toMatch(/flex: 0 0 auto/);
  });

  it('wraps a pool row with telemetry and a cooldown instead of overflowing the card', () => {
    // At 780px the card is narrower than name + usage + in-flight + cooldown + clear + weight + ↑/↓:
    // the row wraps, and every pill keeps its text on one line instead of squeezing it.
    const item = declarations(accounts, '.swb-account-pool-item');
    expect(item).toMatch(/flex-wrap: wrap/);
    expect(item).toMatch(/min-width: 0/);
    expect(declarations(accounts, '.swb-account-pool-name')).toMatch(/flex: 0 1 auto/);
    for (const selector of ['.swb-account-usage', '.swb-account-cooldown',
      '.swb-account-pool-item .btn.swb-account-cooldown-clear']) {
      const rule = declarations(accounts, selector);
      expect(rule, selector).toMatch(/flex: 0 0 auto/);
      expect(rule, selector).toMatch(/white-space: nowrap/);
    }
    expect(declarations(accounts, '.swb-account-usage')).toMatch(/font-variant-numeric: tabular-nums/);
    // A stale reading is told apart without colour alone.
    const stale = declarations(accounts, '.swb-account-usage.is-stale');
    expect(stale).toMatch(/border-style: dashed/);
    expect(stale).toMatch(/color: var\(--text-3\)/);
  });

  it('keeps text clear of the chevron the global select rule draws at the right edge', () => {
    // hub-console.css paints the chevron 9-14px from the right; a 6px right padding ran text into it.
    expect(bodies(consoleCss, 'select').join(';')).toMatch(/background-position: right 14px center/);
    const padding = /padding: (\S+) (\S+)(?: (\S+) (\S+))?;?/.exec(select);
    expect(padding).not.toBeNull();
    const right = parseFloat(padding![2]);
    expect(right).toBeGreaterThanOrEqual(24);
  });
});
