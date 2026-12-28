// The 64 KB cap belongs to the fallback digest, whose whole text is redacted. A large .py or .ts
// file keeps its signatures: only its short digest is redacted. A .js digest over the cap (a
// minified one-liner, or a digest line that is a long "http://u:" run) is the line count, and the
// read hook returns fast either way.
const { test, after } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs'), os = require('node:os'), path = require('node:path');
const { loadSource } = require('./test-source-loader.cjs');

const KEYS = ['HOME', 'USERPROFILE', 'CLAUDE_CONFIG_DIR', 'CODEX_HOME', 'TOKEN_OPTIMIZER_PLUGIN_DATA',
  'TOKEN_OPTIMIZER_READ_CACHE_MODE', 'TOKEN_OPTIMIZER_READ_CACHE'];
const original = Object.fromEntries(KEYS.map(key => [key, process.env[key]]));
const home = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), 'read-cache-cap-')));
process.env.HOME = home;
process.env.USERPROFILE = home;
process.env.CLAUDE_CONFIG_DIR = path.join(home, '.claude');
process.env.CODEX_HOME = path.join(home, '.codex');
process.env.TOKEN_OPTIMIZER_PLUGIN_DATA = path.join(home, 'plugin-data');
process.env.TOKEN_OPTIMIZER_READ_CACHE_MODE = 'block';
delete process.env.TOKEN_OPTIMIZER_READ_CACHE;
after(() => {
  for (const [key, value] of Object.entries(original)) {
    if (value === undefined) delete process.env[key];
    else process.env[key] = value;
  }
  fs.rmSync(home, { recursive: true, force: true });
});

const cache = loadSource('./read-cache.ts', request => {
  if (request === 'os' || request === 'node:os') return { ...os, homedir: () => home };
  if (request === './telemetry') return { logCompressionEvent: () => {} };
  if (request === './v5-features') return { isV5Enabled: () => false };
  return undefined;
});

let n = 0;
function twoReads(name, text) {
  const dir = path.join(home, `case${n++}`);
  fs.mkdirSync(dir);
  const file = path.join(dir, name);
  fs.writeFileSync(file, text);
  const event = { agentId: 'main', sessionId: `s${n}`, toolInput: { file_path: file } };
  assert.equal(cache.handleReadBefore(event), null);
  cache.handleReadAfter({ ...event, result: text });
  const start = process.hrtime.bigint();
  const result = cache.handleReadBefore(event);
  const ms = Number(process.hrtime.bigint() - start) / 1e6;
  assert.ok(result && result.block, 'expected the redundant read to be blocked');
  return { message: result.message, ms };
}

// ~200 KB of body with a few signatures at known lines.
function bigBody(lineFor) {
  const out = [];
  for (let i = 0; i < 4000; i++) out.push(lineFor(i));
  return out;
}

test('a 200 KB .py file keeps its signatures', () => {
  const lines = ['import os', 'class Alpha(Base):', '    def method_one(self, x):',
    ...bigBody(i => `        value_${i} = compute_something(${i}) + 1  # pad`), 'def tail_function(a, b):', '    return a'];
  const text = lines.join('\n');
  assert.ok(Buffer.byteLength(text) > 190 * 1024, String(Buffer.byteLength(text)));
  const { message } = twoReads('big.py', text);
  for (const sig of ['L1: import os', 'L2: class Alpha', 'L3: def method_one', 'def tail_function'])
    assert.ok(message.includes(sig), message);
});

test('a 200 KB .ts file keeps its signatures', () => {
  const lines = ['export interface Shape {', '  id: string;', '}', 'export async function loadAll(a: number) {',
    ...bigBody(i => `  const value_${i} = computeSomething(${i}) + 1; // padding text`), '}',
    'export const LIMIT = 5;', 'export class Tail {}'];
  const text = lines.join('\n');
  assert.ok(Buffer.byteLength(text) > 190 * 1024, String(Buffer.byteLength(text)));
  const { message } = twoReads('big.ts', text);
  for (const sig of ['L1: export interface Shape', 'L4: export async function loadAll(a: number)',
    'export const LIMIT', 'export class Tail'])
    assert.ok(message.includes(sig), message);
});

test('a minified single-line .js near 400 KB returns in under a second', () => {
  let body = 'export function m(a,b)';
  while (body.length < 400 * 1024) body += '(a=>b||"http://u:"+a,c&&d?e:f)';
  const { message, ms } = twoReads('app.min.js', body);
  assert.ok(ms < 1000, `took ${ms} ms`);
  assert.ok(message.includes('1 lines'), message.slice(0, 300));
  assert.ok(message.length < 400, message.slice(0, 300));
});

test('a .js digest line that is a long "http://u:" run returns in under a second', () => {
  const text = ['export function first() {}', 'export function ' + 'http://u:'.repeat(45000), 'last'].join('\n');
  assert.ok(Buffer.byteLength(text) > 390 * 1024);
  const { message, ms } = twoReads('run.js', text);
  assert.ok(ms < 1000, `took ${ms} ms`);
  assert.ok(!message.includes('http://u:'), message.slice(0, 300));
  assert.ok(message.includes('3 lines'), message.slice(0, 300));
});
