/**
 * The review's contrast gate, as a test: a control that is only outlined by the hairline token does
 * not reach 3:1, so pills, CWD chips and an expanded override button must use `--text-3`. The
 * stylesheet must also stay token-only — no raw colour, no italic, no pulse animation.
 */
/// <reference types="node" />
import { existsSync, readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { describe, expect, it } from 'vitest';

// Read the authored stylesheet directly: the CSS pipeline compiles `?raw`/imports down to nothing
// in the test transform, and this gate is about the source a person edits.
const cssPath = ['src/commands/commands.css', 'console-ui/src/commands/commands.css']
  .map((candidate) => resolve(process.cwd(), candidate))
  .find((candidate) => existsSync(candidate));
if (!cssPath) throw new Error(`commands.css not found from ${process.cwd()}`);
const css = readFileSync(cssPath, 'utf8');

function block(selector: string): string {
  const escaped = selector.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  const match = new RegExp(`${escaped}\\s*\\{([^}]*)\\}`).exec(css);
  if (!match) throw new Error(`missing rule: ${selector}`);
  return match[1];
}

describe('commands.css', () => {
  it('gives thinking pills, CWD chips and expanded overrides a 3:1 control border', () => {
    expect(block('.ql-modal .level-pill')).toContain('border: 1px solid var(--text-3)');
    expect(block('.ql-chip')).toContain('border: 1px solid var(--text-3)');
    expect(block('.ql-ov[aria-expanded="true"]')).toContain('border-color: var(--text-3)');
  });

  it('stays token-only and free of the retired motion patterns', () => {
    expect(css).not.toMatch(/#[0-9a-fA-F]{3,8}\b/);
    expect(css).not.toMatch(/\brgba?\(/);
    expect(css).not.toMatch(/font-style\s*:\s*italic/i);
    expect(css).not.toMatch(/@keyframes\s+pulse\b/);
    expect(css).not.toMatch(/animation(?:-name)?\s*:[^;{}]*\bpulse\b/);
  });
});
