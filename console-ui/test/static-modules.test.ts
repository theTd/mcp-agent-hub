/**
 * A module that calls a shared ui-kit helper without importing it only fails in the browser, at boot,
 * as a ReferenceError. `hub-console.js` shipped exactly that (`icon()` with no import), so this test
 * walks every legacy module and checks that each ui-kit export it calls is actually bound there.
 */
import { readFileSync, readdirSync } from 'node:fs';
import path from 'node:path';
import process from 'node:process';

import { describe, expect, it } from 'vitest';

const JS_DIR = path.resolve(process.cwd(), '../static/js');

function readModule(name: string): string {
  return readFileSync(path.join(JS_DIR, name), 'utf8');
}

/** Names `ui-kit.js` exports — the helper surface every module is allowed to call. */
function uiKitExports(): string[] {
  const source = readModule('ui-kit.js');
  const names = new Set<string>();
  for (const match of source.matchAll(/export\s+(?:async\s+)?(?:function|const|let|class)\s+([A-Za-z_$][\w$]*)/g)) {
    if (match[1]) names.add(match[1]);
  }
  for (const match of source.matchAll(/export\s*\{([^}]*)\}/g)) {
    for (const part of (match[1] ?? '').split(',')) {
      const name = part.trim().split(/\s+as\s+/).pop()?.trim();
      if (name) names.add(name);
    }
  }
  // Single-character helpers (`$`, `$$`) are too easy to hit inside a string to police this way.
  return [...names].filter((name) => name.length > 1);
}

/** Every local binding a module declares or imports at the top level. */
function boundNames(source: string): Set<string> {
  const bound = new Set<string>();
  for (const match of source.matchAll(/import\s+([^;]+?)\s+from\s+['"][^'"]+['"]/g)) {
    const clause = (match[1] ?? '').trim();
    const braces = clause.match(/\{([^}]*)\}/);
    if (braces) {
      for (const part of (braces[1] ?? '').split(',')) {
        const name = part.trim().split(/\s+as\s+/).pop()?.trim();
        if (name) bound.add(name);
      }
    }
    const namespace = clause.match(/\*\s+as\s+([A-Za-z_$][\w$]*)/);
    if (namespace?.[1]) bound.add(namespace[1]);
    const fallback = clause.split(',')[0]?.replace(/\{[^}]*\}/, '').trim();
    if (fallback && !fallback.startsWith('*') && /^[A-Za-z_$][\w$]*$/.test(fallback)) bound.add(fallback);
  }
  for (const match of source.matchAll(/(?:^|\n)\s*(?:export\s+)?(?:async\s+)?(?:function|const|let|var|class)\s+([A-Za-z_$][\w$]*)/g)) {
    if (match[1]) bound.add(match[1]);
  }
  return bound;
}

/** Comments and quoted strings out of the way, so a mention in prose is not a call. Template literals
 * stay: the bug this guards (`banner.innerHTML = \`${icon('alert')}…\``) lived inside one. */
function codeOnly(source: string): string {
  return source
    .replace(/\/\*[\s\S]*?\*\//g, ' ')
    .replace(/(^|[^:])\/\/[^\n]*/g, '$1 ')
    .replace(/'(?:[^'\\\n]|\\.)*'/g, "''")
    .replace(/"(?:[^"\\\n]|\\.)*"/g, '""');
}

describe('legacy modules', () => {
  const files = readdirSync(JS_DIR, { withFileTypes: true })
    .filter((entry) => entry.isFile() && entry.name.endsWith('.js'))
    .map((entry) => entry.name);

  it('reads the whole legacy surface', () => {
    expect(files.sort()).toEqual([
      'console-state.js', 'hub-api.js', 'hub-console.js', 'hub-view.js', 'markdown-lite.js',
      'session-card-fields.js', 'session-status-text.js', 'session-workspace.js',
      'transcript-view.js', 'ui-kit.js',
    ]);
    expect(files).toContain('hub-console.js');
  });

  it('never calls a ui-kit helper it did not import', () => {
    const helpers = uiKitExports();
    expect(helpers).toContain('icon');
    const offenders: string[] = [];
    for (const file of files) {
      if (file === 'ui-kit.js') continue;
      const source = readModule(file);
      const code = codeOnly(source);
      const bound = boundNames(source);
      for (const helper of helpers) {
        if (bound.has(helper)) continue;
        if (new RegExp(`(?<![\\w$.])${helper.replace(/\$/g, '\\$')}\\s*\\(`).test(code)) {
          offenders.push(`${file}: ${helper}()`);
        }
      }
    }
    expect(offenders).toEqual([]);
  });

  it('builds the connection banner without an HTML string', () => {
    const source = readModule('hub-console.js');
    expect(source).not.toContain('banner.innerHTML');
    expect(source).toContain('spriteIcon');
  });
});
