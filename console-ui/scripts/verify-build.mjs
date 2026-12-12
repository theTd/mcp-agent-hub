#!/usr/bin/env node
// Deterministic-asset gate for the Wave 0 console bundle. Runs after `vite build` and refuses to
// leave a `static/dist` that the portable payload privacy gate would have to reject later.
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const repoRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../..');
const distDir = path.resolve(repoRoot, 'static/dist');

const REQUIRED = ['wave0.mjs', 'wave0.css'];
// A closing quote after two backslashes belongs to a JS string for the backslash key.
// UNC host names cannot start with a quote. Keep detecting raw and JS-escaped UNC paths.
const ABSOLUTE_HOST_PATH = /(?:^|[^\w:/\\])(?:[A-Za-z]:[\\/]|\\{2,4}[^\\/"'])/;
const SOURCE_MAP_REFERENCE = /sourceMappingURL/i;

function fail(message) {
  console.error(`verify-build: ${message}`);
  process.exit(1);
}

function mask(value) {
  const trimmed = value.trim();
  if (trimmed.length <= 3) return trimmed;
  return `${trimmed.slice(0, 3)}…`;
}

function lfFile(name) {
  const target = path.join(distDir, name);
  let stat;
  try {
    stat = fs.lstatSync(target);
  } catch {
    fail(`missing ${name}; run the vite build first`);
  }
  if (!stat.isFile() || stat.isSymbolicLink()) fail(`${name} must be a regular file`);
  if (stat.size === 0) fail(`${name} is empty`);

  const original = fs.readFileSync(target, 'utf8');
  if (original.trim() === '') fail(`${name} contains only whitespace`);
  if (SOURCE_MAP_REFERENCE.test(original)) fail(`${name} references a source map`);
  const hostPath = ABSOLUTE_HOST_PATH.exec(original);
  if (hostPath) fail(`${name} contains the absolute host path "${mask(hostPath[0])}"`);

  // A CRLF checkout would otherwise make `git diff --exit-code -- static/dist` noisy on Windows.
  const normalized = original.replace(/\r\n?/g, '\n');
  if (normalized !== original) fs.writeFileSync(target, normalized, 'utf8');
  return { bytes: Buffer.byteLength(normalized, 'utf8'), normalized: normalized !== original };
}

if (!fs.existsSync(distDir)) fail(`missing ${path.relative(repoRoot, distDir) || 'static/dist'}`);

const entries = fs.readdirSync(distDir, { withFileTypes: true });
const unexpected = entries.filter(entry => !REQUIRED.includes(entry.name));
if (unexpected.length) {
  fail(
    `static/dist must contain exactly ${REQUIRED.join(' and ')}, found: ` +
      entries
        .map(entry => `${entry.name}${entry.isDirectory() ? '/' : ''}`)
        .join(', '),
  );
}

let normalizedCount = 0;
for (const name of REQUIRED) {
  const result = lfFile(name);
  if (result.normalized) normalizedCount += 1;
  console.log(`verify-build: ${name} ok (${result.bytes} bytes${result.normalized ? ', normalized to LF' : ', LF'})`);
}

console.log(
  `verify-build: static/dist holds exactly ${REQUIRED.join(' + ')}; ` +
    'no source maps, no host paths' +
    (normalizedCount ? `, ${normalizedCount} file(s) normalized to LF` : ''),
);
