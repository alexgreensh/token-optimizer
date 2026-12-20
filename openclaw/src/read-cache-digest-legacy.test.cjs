// A fallback digest cached by an older version kept the raw first/last lines, key body included.
// Such an entry (no digest marker) must rebuild its digest on the next read, and the old text must
// leave the cache file. Another file's old entry, never read again, must leave it too.
// Also: a file over 64 KB gets its line count only, with no redaction pass over its text.
// The key is made up and joined at runtime, so no literal here matches a real-key shape.
const { test, after } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs'), os = require('node:os'), path = require('node:path');
const { loadSource } = require('./test-source-loader.cjs');

const KEYS = ['HOME', 'USERPROFILE', 'CLAUDE_CONFIG_DIR', 'CODEX_HOME', 'TOKEN_OPTIMIZER_PLUGIN_DATA',
  'TOKEN_OPTIMIZER_READ_CACHE_MODE', 'TOKEN_OPTIMIZER_READ_CACHE'];
const original = Object.fromEntries(KEYS.map(key => [key, process.env[key]]));
const home = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), 'read-cache-legacy-')));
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

const DASH = '-'.repeat(5);
const KIND = ['PRIVATE', 'KEY'].join(' ');
const BODY = ['MIIE' + 'Qa'.repeat(30), 'Zx9' + 'Kb'.repeat(30), 'Pq7' + 'Lm'.repeat(30)];
const cacheDir = path.join(home, '.openclaw', 'token-optimizer', 'read-cache');
const pathKey = file => 'sha256:' + require('node:crypto').createHash('sha256').update(file).digest('hex');

test('an old fallback digest without the marker is rebuilt and leaves the cache file', () => {
  const dir = path.join(home, 'legacy');
  fs.mkdirSync(dir);
  const file = path.join(dir, 'notes.txt');
  const other = path.join(dir, 'other.txt');
  const text = ['intro one', 'intro two', 'intro three', 'intro four',
    `${DASH}BEGIN ${KIND}${DASH}`, 'Ab' + 'Cd'.repeat(30), ...BODY, `${DASH}END ${KIND}${DASH}`].join('\n');
  fs.writeFileSync(file, text);
  fs.writeFileSync(other, text);
  // The digest an older version stored: the raw last three lines.
  const oldDigest = `10 lines\nFirst 3:\nintro one\nintro two\nintro three\nLast 3:\n${BODY[1]}\n${BODY[2]}\n${DASH}END ${KIND}${DASH}`;
  const entryFor = f => ({ mtime: fs.statSync(f).mtimeMs / 1000, offset: 0, limit: 0, tokensEst: 100,
    readCount: 1, lastAccess: Date.now() / 1000, digest: oldDigest });
  fs.mkdirSync(cacheDir, { recursive: true });
  const cacheFile = path.join(cacheDir, 'main-s9.json');
  assert.equal(pathKey(file).length, 'sha256:'.length + 64);
  fs.writeFileSync(cacheFile, JSON.stringify({ files: { [pathKey(file)]: entryFor(file), [pathKey(other)]: entryFor(other) } }));

  const event = { agentId: 'main', sessionId: 's9', toolInput: { file_path: file } };
  assert.equal(cache.handleReadBefore(event), null, 'legacy metadata alone cannot prove delivery');
  cache.handleReadAfter({ ...event, result: text });
  const result = cache.handleReadBefore(event);
  assert.ok(result && result.block, 'expected the redundant read to be blocked from the cache entry');
  for (const line of BODY.slice(1)) assert.ok(!result.message.includes(line), result.message);
  assert.ok(result.message.includes('intro one'), result.message);
  const stored = fs.readFileSync(cacheFile, 'utf8');
  for (const line of BODY) assert.ok(!stored.includes(line), 'old key body still in the cache file');
  assert.ok(!stored.includes(oldDigest.split('\n').slice(-3).join('\\n')), 'old digest text still in the cache file');

  // Rebuilt once: the marked digest is served as stored on the read after.
  const saved = JSON.parse(stored).files[pathKey(file)];
  assert.equal(cache.handleReadBefore(event), null, 'the next full retry must pass');
  cache.handleReadAfter({ ...event, result: text });
  const again = cache.handleReadBefore(event);
  assert.equal(JSON.parse(fs.readFileSync(cacheFile, 'utf8')).files[pathKey(file)].digest, saved.digest);
  assert.ok(again.message.includes(saved.digest), again.message);
});

test('a file over 64 KB gets its line count only, with no redaction pass', () => {
  const dir = path.join(home, 'big');
  fs.mkdirSync(dir);
  const file = path.join(dir, 'big.txt');
  const lines = ['opening marker', 'http://u:'.repeat(8000), 'last one', 'a', 'b', 'c', 'd'];
  fs.writeFileSync(file, lines.join('\n'));
  assert.ok(fs.statSync(file).size > 64 * 1024);
  const event = { agentId: 'main', sessionId: 'big1', toolInput: { file_path: file } };
  assert.equal(cache.handleReadBefore(event), null);
  cache.handleReadAfter({ ...event, result: lines.join('\n') });
  const { message } = cache.handleReadBefore(event);
  assert.ok(message.includes('\n7 lines'), message);
  assert.ok(!message.includes('opening marker') && !message.includes('http://u:'), message);
  assert.ok(message.length < 400, message);
});
