// Release gate: scan uncompressed resources as well as the actual PE, without printing private values.
import fs from 'node:fs';
import path from 'node:path';
import os from 'node:os';
import { fileURLToPath } from 'node:url';
import { execFileSync } from 'node:child_process';
import crypto from 'node:crypto';

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../..');
const escape = value => value.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');

function decodedTexts(bytes, markers) {
  // Bound regex input size, including arbitrary binary interpreted as UTF-16.
  const decoded = [bytes.toString('utf8'), bytes.toString('latin1'), bytes.subarray(0, Math.floor(bytes.length / 2) * 2).toString('utf16le'), bytes.subarray(1, 1 + Math.floor((bytes.length - 1) / 2) * 2).toString('utf16le')];
  const overlap = Math.max(1024, ...markers.map(([, value]) => (value?.length || 0) + 2));
  return decoded.flatMap(text => { const chunks = []; for (let i = 0; i < text.length; i += 4096) chunks.push(text.slice(Math.max(0, i - overlap), i + 4096)); return chunks; });
}

function scanMarkers(texts, markers) {
  for (const [label, value, word] of markers) {
    if (!value || value.length < 3) continue;
    const pattern = escape(value).replaceAll('\\\\', '[\\\\/]');
    const matcher = new RegExp(word ? `(?<![A-Za-z0-9_])${pattern}(?![A-Za-z0-9_])` : pattern, 'i');
    if (texts.some(text => matcher.test(text))) throw new Error(`Privacy gate rejected ${label}`);
  }
}

function scanCredentials(texts) {
  for (const text of texts) {
    if (/[A-Z]:[\\/]Users[\\/](?!me[\\/]|Public[\\/]|Default[\\/])[^\s"'<>\\/]+[\\/]/i.test(text)) throw new Error('Privacy gate rejected an absolute user directory');
    if (/-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----|\bAKIA[A-Z0-9]{16}\b/.test(text)) throw new Error('Privacy gate rejected credential material');
  }
}

export function scanContent(bytes, markers) {
  const texts = decodedTexts(bytes, markers);
  scanMarkers(texts, markers);
  scanCredentials(texts);
}

export function checkPe(bytes) {
  const pe = bytes.readUInt32LE(0x3c);
  if (bytes.toString('ascii', pe, pe + 4) !== 'PE\0\0' || bytes.readUInt16LE(pe + 4) !== 0x8664) throw new Error('Expected a Windows x64 PE');
  const optional = pe + 24;
  if (bytes.readUInt16LE(optional) !== 0x20b) throw new Error('Expected PE32+');
  const debugRva = bytes.readUInt32LE(optional + 112 + 6 * 8);
  const debugSize = bytes.readUInt32LE(optional + 116 + 6 * 8);
  const sections = optional + bytes.readUInt16LE(pe + 20);
  const toOffset = rva => {
    for (let i = 0; i < bytes.readUInt16LE(pe + 6); i++) {
      const s = sections + i * 40;
      const va = bytes.readUInt32LE(s + 12);
      if (rva >= va && rva < va + Math.max(bytes.readUInt32LE(s + 8), bytes.readUInt32LE(s + 16))) return bytes.readUInt32LE(s + 20) + rva - va;
    }
    throw new Error('Invalid PE debug directory');
  };
  if (debugRva && debugSize) {
    const debug = toOffset(debugRva);
    for (let i = 0; i + 28 <= debugSize; i += 28) {
      if (bytes.readUInt32LE(debug + i + 12) !== 2) continue;
      const raw = bytes.readUInt32LE(debug + i + 24);
      if (bytes.toString('ascii', raw, raw + 4) !== 'RSDS') throw new Error('Unsupported CodeView record');
      const pdb = bytes.subarray(raw + 24, raw + bytes.readUInt32LE(debug + i + 16)).toString('utf8').split('\0')[0];
      if (/^[A-Za-z]:|^[\\/]/.test(pdb)) throw new Error('Privacy gate rejected an absolute PDB path');
    }
  }
}

const C_RUNTIME = /^(?:vcruntime|vccorlib|msvcp|msvcr|concrt|vcomp|ucrtbase|api-ms-win-crt-)/i;

/** The DLLs a program names in its import and delay-import tables. */
export function peImports(bytes) {
  const directories = bytes.readUInt32LE(0x3c) + 24 + 112;
  const sections = peSections(bytes);
  const toOffset = rva => {
    const section = sections.find(s => rva >= s.address && rva < s.address + s.size);
    if (!section) throw new Error('Invalid PE import directory');
    return section.offset + rva - section.address;
  };
  const names = [];
  for (const [index, entry, name] of [[1, 20, 12], [13, 32, 4]]) {
    const table = bytes.readUInt32LE(directories + index * 8);
    if (!table) continue;
    for (let at = toOffset(table); bytes.readUInt32LE(at + name); at += entry) {
      const start = toOffset(bytes.readUInt32LE(at + name));
      names.push(bytes.toString('latin1', start, bytes.indexOf(0, start)));
    }
  }
  return names;
}

/** A clean Windows has no Visual C++ runtime, so the package carries its whole C runtime. */
export function assertStaticRuntime(bytes) {
  const names = peImports(bytes);
  if (!names.length) throw new Error('The program names no DLL at all, so its imports were not read');
  const found = names.filter(name => C_RUNTIME.test(name));
  if (found.length) throw new Error(`The program needs an external C runtime (${found.join(', ')}). Build it with -Ctarget-feature=+crt-static`);
}

const IMAGE_SCN_MEM_EXECUTE = 0x20000000;
const BINARY_ONLY_SECTIONS = new Set(['.pdata', '.reloc']);

function peSections(bytes) {
  const pe = bytes.readUInt32LE(0x3c);
  const count = bytes.readUInt16LE(pe + 6);
  const table = pe + 24 + bytes.readUInt16LE(pe + 20);
  const sections = [];
  for (let i = 0; i < count; i++) {
    const header = table + i * 40;
    sections.push({
      name: bytes.toString('latin1', header, header + 8).split('\0', 1)[0],
      address: bytes.readUInt32LE(header + 12),
      size: bytes.readUInt32LE(header + 16),
      offset: bytes.readUInt32LE(header + 20),
      characteristics: bytes.readUInt32LE(header + 36),
    });
  }
  return sections;
}

function mergeRanges(ranges) {
  const merged = [];
  for (const [start, end] of ranges.sort((a, b) => a[0] - b[0] || a[1] - b[1])) {
    const last = merged[merged.length - 1];
    if (last && start <= last[1]) last[1] = Math.max(last[1], end);
    else merged.push([start, end]);
  }
  return merged;
}

// Executable code and unwind/relocation tables hold opcodes and RVAs, not strings,
// so a short word such as a 3-character username can occur there by chance.
function binaryOnlyRanges(bytes) {
  const ranges = [];
  for (const section of peSections(bytes)) {
    if (!(section.characteristics & IMAGE_SCN_MEM_EXECUTE) && !BINARY_ONLY_SECTIONS.has(section.name)) continue;
    const start = Math.min(Math.max(section.offset, 0), bytes.length);
    const end = Math.min(Math.max(section.offset + section.size, start), bytes.length);
    if (end > start) ranges.push([start, end]);
  }
  return mergeRanges(ranges);
}

function complementRanges(ranges, length) {
  const result = [];
  let cursor = 0;
  for (const [start, end] of ranges) {
    if (start > cursor) result.push([cursor, start]);
    cursor = Math.max(cursor, end);
  }
  if (cursor < length) result.push([cursor, length]);
  return result;
}

export function scanPeContent(bytes, markers, embeddedHub) {
  checkPe(bytes);
  const binary = binaryOnlyRanges(bytes);
  if (embeddedHub) {
    // include_bytes! puts hub.exe in the launcher's read-only data. Only the
    // exact program already scanned on its own can contribute code ranges.
    checkPe(embeddedHub);
    const at = bytes.indexOf(embeddedHub);
    if (at < 0 || bytes.indexOf(embeddedHub, at + 1) !== -1 ||
        !peSections(bytes).some(s => s.name === '.rdata' && at >= s.offset && at + embeddedHub.length <= s.offset + s.size)) {
      throw new Error('Expected one byte-identical embedded hub.exe in .rdata');
    }
    for (const [start, end] of binaryOnlyRanges(embeddedHub)) binary.push([at + start, at + end]);
  }
  const everywhere = [];
  const shortWords = [];
  for (const marker of markers) {
    const [, value, word] = marker;
    if (word && (value?.length || 0) < 5) shortWords.push(marker);
    else everywhere.push(marker);
  }
  const allTexts = decodedTexts(bytes, everywhere);
  scanMarkers(allTexts, everywhere);
  scanCredentials(allTexts);
  if (!shortWords.length) return;
  // Short words are only meaningful in headers, data/resources and overlay.
  for (const [start, end] of complementRanges(mergeRanges(binary), bytes.length)) {
    scanMarkers(decodedTexts(bytes.subarray(start, end), shortWords), shortWords);
  }
}

function hostMarkers() {
  let common;
  try { common = execFileSync('git', ['-c', `safe.directory=${root.replaceAll('\\', '/')}`, 'rev-parse', '--path-format=absolute', '--git-common-dir'], { cwd: root, encoding: 'utf8' }).trim(); }
  catch { throw new Error('Cannot determine source repository for privacy checking'); }
  return [
    ['build workspace', root], ['original repository', path.dirname(common)],
    ['home directory', os.homedir()], ['Cargo cache', process.env.CARGO_HOME],
    ['workspace owner', root.match(/[\\/]Users[\\/]([^\\/]+)/i)?.[1], true],
    ['build username', os.userInfo().username, true], ['build machine name', os.hostname(), true],
  ];
}

// The one program in the package. Its file may come from an explicit absolute path, like in build.rs.
export const HUB_MEMBER = 'terminal-core/target/release/hub.exe';

export function payloadFile(name, baseDir = root, override = process.env.HUB_DESKTOP_HUB_EXE) {
  if (name !== HUB_MEMBER || !override) return path.join(baseDir, name);
  if (!path.isAbsolute(override)) throw new Error('HUB_DESKTOP_HUB_EXE must be an absolute path');
  return override;
}

// Nothing in the package may be Python, install Python or start it.
const PYTHON_MEMBER = /\.(?:py[a-z]?|whl|lock|ps1|cmd|bat|dll)$|(?:^|\/)(?:\.?venv|site-packages|__pycache__|runtime\.json|requirements[^/]*)(?:\/|$)/i;
// Programs, extension modules, installers, and a command line that runs a script.
const PYTHON_ENTRY = /python[\d.]*w?\.exe|\bpyw?\.exe|\.pyd\b|\bensurepip\b|\bget-pip\b|\bpip install\b|hub_terminal_core|bootstrap\.ps1|\bpy(?:thon[\d.]*)?w?["']?\s+(?:-\S{1,40}\s+){0,8}["']?[^\s"']{1,200}\.pyw?\b/i;

export function assertNoPythonEntry(bytes) {
  if (decodedTexts(bytes, []).some(text => PYTHON_ENTRY.test(text))) throw new Error('The package must not install or start Python');
}

/** A console module that is imported but not packaged would leave the whole page dead. */
export function assertModuleImportsListed(names, read = name => fs.readFileSync(path.join(root, name), 'utf8')) {
  for (const name of names.filter(n => /^static\/js\/.*\.js$/.test(n))) {
    for (const [, target] of read(name).matchAll(/(?:from|import)\s*\(?\s*['"](\.{1,2}\/[^'"]+)['"]/g)) {
      const wanted = path.posix.join(path.posix.dirname(name), target);
      if (!names.includes(wanted)) throw new Error(`${name} imports ${wanted}, which payload.txt does not list`);
    }
  }
}

export function assertPayloadMemberAllowed(name) {
  if (name === HUB_MEMBER) return;
  if (PYTHON_MEMBER.test(name)) throw new Error('Forbidden payload member');
  if (name.includes('..') || name.includes(':') || name.includes('\\') || /(?:^|\/)(?:config\.json|agent_profiles\.json)|\.(?:db|sqlite|log|exe|pdb|map)$/i.test(name)) throw new Error('Forbidden payload member');
  if (/(?:^|\/)\.?app-(?:status|request)\.(?:json|tmp|temp|atomic|claimed)\b[^/]*(?:\/|$)/i.test(name)) {
    throw new Error('Forbidden payload member');
  }
  // A DPAPI ciphertext is still the reviewer credential: it must never ship, even as a fixture.
  if (/(?:^|\/)(?:approval_reviewer|routing_critic)_secret\.json(?:\.tmp[^/]*)?(?:\/|$)/i.test(name)) {
    throw new Error('Forbidden payload member');
  }
}

const SOURCE_TOKENS = 'static/css/tokens.css';
const SPLASH_TOKENS = 'desktop/splash/tokens.css';
const DIST_ASSETS = ['static/dist/wave0.mjs', 'static/dist/wave0.css'];

export function readPayloadNames(baseDir = root) {
  return fs.readFileSync(path.join(baseDir, 'desktop/portable/payload.txt'), 'utf8').split(/\r?\n/).map(line => line.trim()).filter(Boolean);
}

// The Wave 0 build must stay a fixed pair of files: a stray chunk, map or hashed asset would ship
// unreviewed source and break the offline console that loads exactly these two URLs.
export function assertDistAssetsClean(baseDir = root) {
  const distDir = path.join(baseDir, 'static/dist');
  if (!fs.existsSync(distDir)) throw new Error('static/dist is missing; run the console-ui build first');
  const entries = fs.readdirSync(distDir, { withFileTypes: true });
  const allowed = new Set(DIST_ASSETS.map(name => path.posix.basename(name)));
  const unexpected = entries.filter(entry => !entry.isFile() || !allowed.has(entry.name));
  if (unexpected.length) {
    throw new Error(`static/dist may only hold ${[...allowed].join(' and ')}; found ${unexpected.map(entry => `${entry.name}${entry.isDirectory() ? '/' : ''}`).join(', ')}`);
  }
  const missing = DIST_ASSETS.filter(name => !fs.existsSync(path.join(baseDir, name)));
  if (missing.length) throw new Error(`static/dist is missing ${missing.map(name => path.posix.basename(name)).join(', ')}`);
  return DIST_ASSETS;
}

// The splash copy is a build artifact of the console tokens; a stale copy is a theme drift bug.
export function assertSplashTokensMirror(baseDir = root) {
  const source = path.join(baseDir, SOURCE_TOKENS);
  const splash = path.join(baseDir, SPLASH_TOKENS);
  const hasSource = fs.existsSync(source);
  const hasSplash = fs.existsSync(splash);
  if (!hasSource && !hasSplash) return null;
  if (!hasSource) throw new Error(`${SPLASH_TOKENS} is tracked without ${SOURCE_TOKENS}; the splash copy must mirror the console tokens`);
  if (!hasSplash) throw new Error(`${SOURCE_TOKENS} requires a byte-identical ${SPLASH_TOKENS}`);
  if (!fs.readFileSync(source).equals(fs.readFileSync(splash))) throw new Error(`${SPLASH_TOKENS} must be byte-identical to ${SOURCE_TOKENS}`);
  return SPLASH_TOKENS;
}

// The Wave 0 build must ship as a fixed pair of files, listed unconditionally: a release whose
// payload.txt silently forgot them would boot a console with no islands at all.
export function assertWave0BundleListed(names = readPayloadNames(), baseDir = root) {
  const assets = assertDistAssetsClean(baseDir);
  const missing = assets.filter(name => !names.includes(name));
  if (missing.length) throw new Error(`payload.txt must list ${missing.join(', ')}`);
  return assets;
}

export function checkRelease(exe, report) {
  const markers = hostMarkers();
  const names = readPayloadNames();
  const sources = [...names, 'desktop/splash/index.html', 'desktop/splash/splash.css', 'desktop/splash/splash.js', 'desktop/splash/hub-icon.svg'];
  const checks = ['UTF-8/ASCII/UTF-16', 'host identifiers and paths', 'credentials', 'PE section-aware short identifier scan', 'explicit resource manifest', 'x64 PE and CodeView/PDB for hub.exe', 'no Python files, installer or launcher', 'no external C runtime'];
  const tokensMirror = assertSplashTokensMirror();
  if (tokensMirror) sources.push(SOURCE_TOKENS, tokensMirror);
  checks.push(tokensMirror ? 'splash design tokens mirror the console tokens' : 'no splash design tokens to mirror');
  if (!names.includes(HUB_MEMBER)) throw new Error(`payload.txt must list ${HUB_MEMBER}`);
  assertWave0BundleListed(names);
  assertModuleImportsListed(names);
  checks.push('wave0 bundle is exactly wave0.mjs and wave0.css');
  const hashes = {};
  let hub;
  for (const name of new Set(sources)) {
    if (process.env.PRIVACY_DEBUG) console.error(`Scanning ${name}`);
    assertPayloadMemberAllowed(name);
    const full = payloadFile(name);
    if (fs.lstatSync(full).isSymbolicLink()) throw new Error('Symbolic payload member');
    const bytes = fs.readFileSync(full);
    try {
      if (name === HUB_MEMBER) { scanPeContent(bytes, markers); assertStaticRuntime(bytes); hub = bytes; }
      else scanContent(bytes, markers);
      // The package's own documentation may say that Python is not needed.
      if (!name.endsWith('.md')) assertNoPythonEntry(bytes);
    } catch (error) { throw new Error(`${name}: ${error.message}`); }
    hashes[name] = crypto.createHash('sha256').update(bytes).digest('hex');
  }
  let exeHash;
  if (exe) {
    const bytes = fs.readFileSync(exe);
    scanPeContent(bytes, markers, hub);
    checks.push('one byte-identical embedded hub.exe');
    assertStaticRuntime(bytes);
    assertNoPythonEntry(bytes);
    exeHash = crypto.createHash('sha256').update(bytes).digest('hex');
  }
  const result = { passed: true, exe_sha256: exeHash, source_files: hashes, checks: [...checks, ...(exe ? ['x64 PE and CodeView/PDB'] : [])] };
  if (report) fs.writeFileSync(report, JSON.stringify(result, null, 2) + '\n');
  return result;
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  try {
    const arg = name => { const i = process.argv.indexOf(name); return i < 0 ? undefined : process.argv[i + 1]; };
    const result = checkRelease(arg('--exe'), arg('--report'));
    console.log(`Privacy gate passed: ${Object.keys(result.source_files).length} resources${result.exe_sha256 ? ' and x64 EXE' : ''}`);
  } catch (error) { console.error(error.message); process.exitCode = 1; }
}
