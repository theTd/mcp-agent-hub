import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import {
  scanContent,
  scanPeContent,
  checkPe,
  assertPayloadMemberAllowed,
  assertDistAssetsClean,
  assertSplashTokensMirror,
  assertWave0BundleListed,
  readPayloadNames,
  assertNoPythonEntry,
  assertStaticRuntime,
  assertModuleImportsListed,
  payloadFile,
  HUB_MEMBER,
} from './check-portable-privacy.mjs';

function repoFixture(files) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'hub-wave0-'));
  for (const [name, content] of Object.entries(files)) {
    const target = path.join(dir, name);
    fs.mkdirSync(path.dirname(target), { recursive: true });
    fs.writeFileSync(target, content);
  }
  return dir;
}

function withFixture(files, run) {
  const dir = repoFixture(files);
  try {
    run(dir);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

const WAVE0_BUNDLE = { 'static/dist/wave0.mjs': 'export const banner = () => {};\n', 'static/dist/wave0.css': '.wave0-root{color:CanvasText}\n' };

test('rejects reviewer secret files and atomic temp files even with fake ciphertext', () => {
  const fake = Buffer.from(JSON.stringify({ version: 1, bound_base_url: 'https://x.invalid', ciphertext: 'ZmFrZQ==' }));
  assert.doesNotThrow(() => scanContent(fake, []));
  for (const name of [
    'data/approval_reviewer_secret.json',
    'approval_reviewer_secret.json',
    'data/approval_reviewer_secret.json.tmp1a2b',
    'APPROVAL_REVIEWER_SECRET.JSON',
    'routing_critic_secret.json',
    'data/routing_critic_secret.json.tmp1234',
    'nested/DATA/ROUTING_CRITIC_SECRET.JSON.TMP1',
    'ROUTING_CRITIC_SECRET.JSON',
  ]) {
    assert.throws(() => assertPayloadMemberAllowed(name), /Forbidden payload member/, name);
  }
});

test('allows exactly one program and nothing of Python', () => {
  assert.doesNotThrow(() => assertPayloadMemberAllowed(HUB_MEMBER));
  for (const name of [
    'server.py', 'x.PYD', 'x.pyc', 'x.pyw', 'a.whl', 'desktop/portable/bootstrap.ps1', 'run.cmd', 'x.dll',
    'desktop/portable/requirements.lock', 'desktop/portable/runtime.json', '.venv/pyvenv.cfg',
    'Lib/site-packages/a.txt', 'hub.exe', 'terminal-core/target/debug/hub.exe', 'static/hub.exe',
  ]) {
    assert.throws(() => assertPayloadMemberAllowed(name), /Forbidden payload member/, name);
  }
  for (const encoding of ['utf8', 'utf16le']) {
    for (const text of ['\\Scripts\\python.exe', 'pythonw.exe', 'python3.exe -c pass', 'python3.14.exe', 'py.exe -3 script.py', 'py -3 -B script.py',
      'python tools/hook.py', 'python3 -u "D:/x/hook.py"', '"command": "python engine_policies/claude_pre_tool_hook.py"',
      'python -m ensurepip', 'pip install x', 'hub_terminal_core.pyd', 'native.pyd']) {
      assert.throws(() => assertNoPythonEntry(Buffer.from(` ${text}\0`, encoding)), /must not install or start Python/, text);
    }
  }
  for (const text of ['PYTHONPATH .py python syntax', 'a happy.executor', 'copy hook.py to disk', 'Python files (*.py)', 'numpy script.py']) {
    assert.doesNotThrow(() => assertNoPythonEntry(Buffer.from(text)), text);
  }
});

test('takes hub.exe from an explicit absolute path only', () => {
  const file = path.resolve('candidate', 'hub.exe');
  assert.equal(payloadFile(HUB_MEMBER, 'base', file), file);
  assert.equal(payloadFile(HUB_MEMBER, 'base', ''), path.join('base', HUB_MEMBER));
  assert.equal(payloadFile('static/index.html', 'base', file), path.join('base', 'static/index.html'));
  assert.throws(() => payloadFile(HUB_MEMBER, 'base', 'hub.exe'), /absolute path/);
});

test('every imported console module must be packaged', () => {
  const sources = { 'static/js/a.js': "import { x } from './b.js';\nimport('../dist/c.mjs')", 'static/js/b.js': '' };
  const read = name => sources[name];
  assert.doesNotThrow(() => assertModuleImportsListed(['static/js/a.js', 'static/js/b.js', 'static/dist/c.mjs'], read));
  assert.throws(() => assertModuleImportsListed(['static/js/a.js', 'static/dist/c.mjs'], read), /imports static\/js\/b\.js/);
  assert.throws(() => assertModuleImportsListed(['static/js/a.js', 'static/js/b.js'], read), /imports static\/dist\/c\.mjs/);
  assert.doesNotThrow(() => assertModuleImportsListed(readPayloadNames()));
});

test('the committed payload manifest passes the member gate', () => {
  const names = readPayloadNames();
  assert.ok(names.includes(HUB_MEMBER));
  for (const name of names) assert.doesNotThrow(() => assertPayloadMemberAllowed(name), name);
});

test('rejects private paths in UTF-8 and either UTF-16 alignment', () => {
  for (const text of ['C:\\Users\\release-test\\repo', 'C:/Users/release-test/repo']) {
    for (const encoding of ['utf8', 'utf16le']) {
      for (const prefix of [Buffer.alloc(0), Buffer.from([0xff])]) {
        assert.throws(() => scanContent(Buffer.concat([prefix, Buffer.from(text, encoding)]), [['test home', 'C:\\Users\\release-test']]));
      }
    }
  }
});
test('rejects usernames, machine names and private keys while accepting generic examples', () => {
  assert.throws(() => scanContent(Buffer.from('built by release-user'), [['username', 'release-user', true]]));
  assert.throws(() => scanContent(Buffer.from('MACHINE-SECRET'), [['machine', 'MACHINE-SECRET', true]]));
  assert.throws(() => scanContent(Buffer.from('-----BEGIN PRIVATE KEY-----'), []));
  assert.doesNotThrow(() => scanContent(Buffer.from('C:\\Users\\me\\bin\\python.exe'), []));
});

test('detects identifiers across scan chunk boundaries', () => {
  assert.throws(() => scanContent(Buffer.from('x'.repeat(4090) + 'C:\\Users\\release-test\\repo'), [['home', 'C:\\Users\\release-test']]));
});

test('rejects absolute CodeView PDB paths and accepts a basename', () => {
  function fixture(pdb) {
    const bytes = Buffer.alloc(2048);
    bytes.writeUInt32LE(128, 0x3c);
    bytes.write('PE\0\0', 128, 'ascii');
    bytes.writeUInt16LE(0x8664, 132);
    bytes.writeUInt16LE(1, 134);
    bytes.writeUInt16LE(240, 148);
    bytes.writeUInt16LE(0x20b, 152);
    bytes.writeUInt32LE(0x1000, 312);
    bytes.writeUInt32LE(28, 316);
    bytes.writeUInt32LE(0x1000, 400);
    bytes.writeUInt32LE(0x1000, 404);
    bytes.writeUInt32LE(0x400, 412);
    bytes.writeUInt32LE(2, 0x400 + 12);
    bytes.writeUInt32LE(25 + pdb.length, 0x400 + 16);
    bytes.writeUInt32LE(0x500, 0x400 + 24);
    bytes.write('RSDS', 0x500, 'ascii');
    bytes.write(pdb, 0x500 + 24, 'utf8');
    return bytes;
  }
  assert.throws(() => checkPe(fixture('E:\\private-build\\hub.pdb')), /absolute PDB/);
  assert.doesNotThrow(() => checkPe(fixture('hub.pdb')));
});

function peFixture(sections, size = 0x800) {
  const bytes = Buffer.alloc(size);
  bytes.writeUInt32LE(0x80, 0x3c);
  bytes.write('PE\0\0', 0x80, 'ascii');
  bytes.writeUInt16LE(0x8664, 0x84);
  bytes.writeUInt16LE(sections.length, 0x86);
  bytes.writeUInt16LE(240, 0x94);
  bytes.writeUInt16LE(0x20b, 0x98);
  const table = 0x98 + 240;
  sections.forEach((section, i) => {
    const header = table + i * 40;
    bytes.write(section.name, header, 'latin1');
    bytes.writeUInt32LE(section.size ?? 0x100, header + 8);
    bytes.writeUInt32LE(0x1000 + i * 0x1000, header + 12);
    bytes.writeUInt32LE(section.size ?? 0x100, header + 16);
    bytes.writeUInt32LE(section.offset ?? 0, header + 20);
    bytes.writeUInt32LE(section.characteristics ?? 0x40000040, header + 36);
  });
  return bytes;
}

test('refuses a program that needs a C runtime from the machine', () => {
  // One directory entry per DLL, then the names, in a section that is mapped elsewhere than stored.
  function program(names, directory = 1) {
    const [entry, field] = directory === 1 ? [20, 12] : [32, 4];
    const bytes = peFixture([{ name: '.rdata', offset: 0x400, size: 0x400 }]);
    bytes.writeUInt32LE(0x1000, 0x98 + 112 + directory * 8);
    names.forEach((name, i) => {
      bytes.writeUInt32LE(0x1200 + i * 0x40, 0x400 + i * entry + field);
      bytes.write(name, 0x600 + i * 0x40, 'latin1');
    });
    return bytes;
  }
  const system = ['KERNEL32.dll', 'api-ms-win-core-synch-l1-2-0.dll', 'bcryptprimitives.dll'];
  assert.doesNotThrow(() => assertStaticRuntime(program(system)));
  for (const name of ['VCRUNTIME140.dll', 'vcruntime140_1.dll', 'MSVCP140.dll', 'ucrtbase.dll', 'api-ms-win-crt-heap-l1-1-0.dll', 'VCRUNTIME140D.dll']) {
    assert.throws(() => assertStaticRuntime(program([...system, name])), /external C runtime/, name);
  }
  assert.throws(() => assertStaticRuntime(program(['VCRUNTIME140.dll'], 13)), /external C runtime/, 'loaded late');
  assert.throws(() => assertStaticRuntime(program([])), /imports were not read/);
});

const textSection = { name: '.text', offset: 0x200, size: 0x100, characteristics: 0x60000020 };
const rdataSection = { name: '.rdata', offset: 0x300, size: 0x100, characteristics: 0x40000040 };
const cui = [['build username', 'cui', true]];

test('ignores short word markers inside executable code', () => {
  const bytes = peFixture([textSection, rdataSection]);
  Buffer.from([0x4c, 0x8d, 0x0d, 0x63, 0x75, 0x69, 0x00]).copy(bytes, 0x200);
  assert.doesNotThrow(() => checkPe(bytes));
  assert.doesNotThrow(() => scanPeContent(bytes, cui));
});

test('uses the checked hub section layout only for the exact embedded program', () => {
  const hub = peFixture([textSection, rdataSection]);
  const app = peFixture([{ name: '.rdata', offset: 0x300, size: 0x1100 }], 0x1400);
  hub.write('cui', 0x201, 'latin1'); // call displacement inside the nested .text
  hub.copy(app, 0x400);
  assert.throws(() => scanPeContent(app, cui), /build username/);
  assert.doesNotThrow(() => scanPeContent(app, cui, hub));
  const other = Buffer.from(hub);
  other[0x280] = 1;
  assert.throws(() => scanPeContent(app, [], other), /embedded hub/);
  hub.copy(app, 0xc00);
  assert.throws(() => scanPeContent(app, [], hub), /embedded hub/);
  app.fill(0, 0xc00);
  for (const offset of [0x304, 0x400 + 0x300, 0xc00]) {
    const copy = Buffer.from(app);
    copy.write('cui', offset, 'utf16le');
    assert.throws(() => scanPeContent(copy, cui, copy.subarray(0x400, 0xc00)), /build username/);
  }
  hub.write('built-by-builduser', 0x250);
  hub.copy(app, 0x400);
  assert.throws(() => scanPeContent(app, [['username', 'builduser', true]], hub), /username/);
});

test('ignores short word markers inside .pdata and .reloc tables', () => {
  const bytes = peFixture([
    textSection,
    { name: '.pdata', offset: 0x300, size: 0x100, characteristics: 0x40000040 },
    { name: '.reloc', offset: 0x400, size: 0x100, characteristics: 0x42000040 },
  ]);
  bytes.write('cui', 0x300, 'latin1');
  bytes.write('cui', 0x402, 'latin1');
  assert.doesNotThrow(() => scanPeContent(bytes, cui));
});

test('rejects short word markers in data sections, headers and overlay', () => {
  for (const offset of [0x1e0, 0x300, 0x7f0]) {
    const bytes = peFixture([textSection, rdataSection]);
    bytes.write('cui', offset, 'latin1');
    assert.throws(() => scanPeContent(bytes, cui), /build username/, `offset 0x${offset.toString(16)}`);
  }
});

test('rejects long identifiers, paths and credentials even inside executable code', () => {
  const long = peFixture([textSection, rdataSection]);
  long.write('built-by-builduser', 0x200, 'latin1');
  assert.throws(() => scanPeContent(long, [['build username', 'builduser', true]]), /build username/);

  const home = peFixture([textSection, rdataSection]);
  home.write('C:\\Users\\cui\\repo', 0x200, 'latin1');
  assert.throws(() => scanPeContent(home, cui), /absolute user directory/);

  const key = peFixture([textSection, rdataSection]);
  key.write('-----BEGIN PRIVATE KEY-----', 0x200, 'latin1');
  assert.throws(() => scanPeContent(key, cui), /credential material/);
});

test('scans data despite zero-size or out-of-range executable sections', () => {
  const zero = peFixture([{ ...textSection, size: 0 }]);
  zero.write('cui', 0x200, 'latin1');
  assert.throws(() => scanPeContent(zero, cui), /build username/);

  const beyond = peFixture([{ ...textSection, offset: 0x9000 }]);
  beyond.write('cui', 0x200, 'latin1');
  assert.throws(() => scanPeContent(beyond, cui), /build username/);
});

test('refuses runtime desktop app status, requests and atomic write artifacts', () => {
  for (const name of [
    'app-status.json', 'data/app-request.json', 'runtime/.app-request.json.nonce.tmp',
    'runtime/app-status.json.tmp', 'runtime/app-status.atomic', 'runtime/app-request.claimed',
    'runtime/.APP-STATUS.JSON.pending', 'runtime/app-request.tmp',
  ]) {
    assert.throws(() => assertPayloadMemberAllowed(name), /Forbidden payload member/, name);
  }
});

test('refuses source maps in the payload manifest', () => {
  for (const name of ['static/dist/wave0.mjs.map', 'static/dist/wave0.css.map', 'static/js/app.js.map']) {
    assert.throws(() => assertPayloadMemberAllowed(name), /Forbidden payload member/, name);
  }
  assert.doesNotThrow(() => assertPayloadMemberAllowed('static/dist/wave0.mjs'));
  assert.doesNotThrow(() => assertPayloadMemberAllowed('static/dist/wave0.css'));
});

test('keeps static/dist to exactly the wave0 bundle', () => {
  withFixture(WAVE0_BUNDLE, dir => {
    assert.deepEqual(assertDistAssetsClean(dir), ['static/dist/wave0.mjs', 'static/dist/wave0.css']);
  });
  for (const extra of ['static/dist/unexpected-vendor.mjs', 'static/dist/wave0.mjs.map', 'static/dist/assets/wave0.css']) {
    withFixture({ ...WAVE0_BUNDLE, [extra]: 'x' }, dir => {
      assert.throws(() => assertDistAssetsClean(dir), /static\/dist may only hold/, extra);
    });
  }
  withFixture({ 'static/dist/wave0.mjs': 'export {};\n' }, dir => {
    assert.throws(() => assertDistAssetsClean(dir), /static\/dist is missing wave0\.css/);
  });
  withFixture({}, dir => {
    assert.throws(() => assertDistAssetsClean(dir), /static\/dist is missing/);
  });
});

test('requires the wave0 bundle to be listed in the payload manifest unconditionally', () => {
  withFixture(WAVE0_BUNDLE, dir => {
    assert.deepEqual(
      assertWave0BundleListed(['static/index.html', 'static/dist/wave0.mjs', 'static/dist/wave0.css'], dir),
      ['static/dist/wave0.mjs', 'static/dist/wave0.css'],
    );
  });
  withFixture(WAVE0_BUNDLE, dir => {
    assert.throws(
      () => assertWave0BundleListed(['static/index.html', 'static/dist/wave0.css'], dir),
      /payload\.txt must list static\/dist\/wave0\.mjs/,
    );
  });
  withFixture(WAVE0_BUNDLE, dir => {
    assert.throws(
      () => assertWave0BundleListed(['static/index.html'], dir),
      /payload\.txt must list static\/dist\/wave0\.mjs, static\/dist\/wave0\.css/,
    );
  });
  // No build at all is a hard release error, not a silent skip.
  withFixture({ 'static/index.html': '' }, dir => {
    assert.throws(() => assertWave0BundleListed(['static/index.html'], dir), /static\/dist is missing; run the console-ui build first/);
  });
});

test('requires desktop/splash/tokens.css to mirror static/css/tokens.css byte for byte', () => {
  const tokens = ':root{--wave0-surface:Canvas}\n';
  withFixture({ 'static/css/tokens.css': tokens, 'desktop/splash/tokens.css': tokens }, dir => {
    assert.equal(assertSplashTokensMirror(dir), 'desktop/splash/tokens.css');
  });
  withFixture({}, dir => assert.equal(assertSplashTokensMirror(dir), null));
  withFixture({ 'static/css/tokens.css': tokens }, dir => {
    assert.throws(() => assertSplashTokensMirror(dir), /requires a byte-identical desktop\/splash\/tokens\.css/);
  });
  withFixture({ 'desktop/splash/tokens.css': tokens }, dir => {
    assert.throws(() => assertSplashTokensMirror(dir), /tracked without static\/css\/tokens\.css/);
  });
  withFixture({ 'static/css/tokens.css': tokens, 'desktop/splash/tokens.css': ':root{--wave0-surface:CanvasText}\n' }, dir => {
    assert.throws(() => assertSplashTokensMirror(dir), /must be byte-identical/);
  });
});

test('scans the mirrored splash tokens like any other payload resource', () => {
  assert.throws(() => scanContent(Buffer.from(':root{--wave0-surface:"C:\\Users\\release-test"}\n'), [['home', 'C:\\Users\\release-test']]), /home/);
  assert.doesNotThrow(() => scanContent(Buffer.from(':root{--wave0-surface:Canvas}\n'), [['home', 'C:\\Users\\release-test']]));
});

test('reads the payload manifest without blank lines', () => {
  withFixture({ 'desktop/portable/payload.txt': 'static/index.html\r\n\r\nstatic/dist/wave0.mjs\n  static/dist/wave0.css  \n' }, dir => {
    assert.deepEqual(readPayloadNames(dir), ['static/index.html', 'static/dist/wave0.mjs', 'static/dist/wave0.css']);
  });
});
