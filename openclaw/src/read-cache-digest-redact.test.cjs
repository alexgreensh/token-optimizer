// H2: the fallback digest shows the first and last lines of a file to the model and persists them.
// A private key whose BEGIN marker sits in the omitted middle must not leave its body lines there.
// The key is made up and joined at runtime, so no literal here matches a real-key shape.
const { test, after } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs'), os = require('node:os'), path = require('node:path');
const { loadSource } = require('./test-source-loader.cjs');

const KEYS = ['HOME', 'USERPROFILE', 'CLAUDE_CONFIG_DIR', 'CODEX_HOME', 'TOKEN_OPTIMIZER_PLUGIN_DATA',
  'TOKEN_OPTIMIZER_READ_CACHE_MODE', 'TOKEN_OPTIMIZER_READ_CACHE'];
const original = Object.fromEntries(KEYS.map(key => [key, process.env[key]]));
const home = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), 'read-cache-digest-')));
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

const rows = [];
const cache = loadSource('./read-cache.ts', request => {
  if (request === 'os' || request === 'node:os') return { ...os, homedir: () => home };
  if (request === './telemetry') return { logCompressionEvent: row => rows.push(row) };
  if (request === './v5-features') return { isV5Enabled: () => true };
  return undefined;
});

const DASH = '-'.repeat(5);
const KIND = ['PRIVATE', 'KEY'].join(' ');
const BODY = ['MIIE' + 'Qa'.repeat(30), 'Zx9' + 'Kb'.repeat(30), 'Pq7' + 'Lm'.repeat(30)];

test('fallback digest keeps no key body when BEGIN falls in the omitted middle', () => {
  const dir = path.join(home, 'case');
  fs.mkdirSync(dir);
  const file = path.join(dir, 'notes.txt');
  const text = ['intro one', 'intro two', 'intro three', 'intro four',
    `${DASH}BEGIN ${KIND}${DASH}`, 'Ab' + 'Cd'.repeat(30), ...BODY, `${DASH}END ${KIND}${DASH}`].join('\n');
  fs.writeFileSync(file, text);
  const event = { agentId: 'main', sessionId: 's1', toolInput: { file_path: file } };
  assert.equal(cache.handleReadBefore(event), null);
  cache.handleReadAfter({ ...event, result: text });
  const { message } = cache.handleReadBefore(event);
  assert.ok(message.includes('intro one'), message);
  assert.ok(message.includes('10 lines'), message);
  for (const line of BODY) assert.ok(!message.includes(line), message);
  const stored = fs.readFileSync(path.join(home, '.openclaw', 'token-optimizer', 'read-cache', 'main-s1.json'), 'utf8');
  for (const line of BODY) assert.ok(!stored.includes(line), 'key body persisted in the cache');
  for (const row of rows) for (const line of BODY) assert.ok(!row.compressedText.includes(line), row.compressedText);
});
