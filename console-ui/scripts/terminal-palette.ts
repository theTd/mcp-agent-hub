import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import type { Plugin } from 'vite';

const MODULE_ID = 'virtual:hub-terminal-palette';
const RESOLVED_ID = '\0' + MODULE_ID;
const TOKENS = new URL('../../static/css/tokens.css', import.meta.url);

function palette(css: string, selector: RegExp) {
  const block = selector.exec(css)?.[1] ?? '';
  const tokens = Object.fromEntries(
    Array.from(block.matchAll(/(--term-[\w-]+):\s*([^;]+);/g), ([, name, value]) => [name, value]),
  );
  if (!/^#[\da-f]{6}$/i.test(tokens['--term-bg'] ?? '') || Object.keys(tokens).length !== 22) {
    throw new Error('Incomplete terminal palette in tokens.css');
  }
  // The tokenless fallback must be opaque. Composite the two translucent selection tokens
  // against the canvas, matching how they look when the live stylesheet is present.
  const background = tokens['--term-bg'].slice(1).match(/../g)?.map((hex) => parseInt(hex, 16)) ?? [];
  for (const [name, value] of Object.entries(tokens)) {
    const rgba = /^rgba\(([^)]+)\)$/.exec(value);
    if (!rgba) continue;
    const [red, green, blue, alpha] = rgba[1].split(',').map(Number);
    const blended = [red, green, blue].map((channel, index) =>
      Math.round(channel * alpha + background[index] * (1 - alpha)).toString(16).padStart(2, '0'));
    tokens[name] = '#' + blended.join('');
  }
  return tokens;
}

export function terminalPalette(): Plugin {
  return {
    name: 'hub-terminal-palette',
    resolveId(id) { return id === MODULE_ID ? RESOLVED_ID : undefined; },
    load(id) {
      if (id !== RESOLVED_ID) return undefined;
      this.addWatchFile(fileURLToPath(TOKENS));
      const css = readFileSync(TOKENS, 'utf8');
      const dark = palette(css, /:root\s*,\s*:root\[data-theme="dark"\]\s*\{([^}]+)\}/);
      const light = palette(css, /:root\[data-theme="light"\]\s*\{([^}]+)\}/);
      return 'export default ' + JSON.stringify({ dark, light });
    },
  };
}
