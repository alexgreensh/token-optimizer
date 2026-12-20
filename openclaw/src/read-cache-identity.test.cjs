// Read-cache identity and persisted excerpts.
// - Two paths that differ only in credential-shaped parts must not share a cache record.
// - Digest excerpts (first/last lines of a text file) are redacted on disk and in the block message,
//   including a digest cached by an older version.
// Values are made up and joined at runtime, so no literal here matches a real-secret shape.
const { test, after } = require('node:test');
const assert = require('node:assert/strict');
const crypto = require('node:crypto');
const fs = require('node:fs'), os = require('node:os'), path = require('node:path');
const { loadSource } = require('./test-source-loader.cjs');

const KEYS = ['HOME', 'USERPROFILE', 'TOKEN_OPTIMIZER_READ_CACHE_MODE', 'TOKEN_OPTIMIZER_READ_CACHE'];
const original = Object.fromEntries(KEYS.map(key => [key, process.env[key]]));
const home = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), 'read-cache-identity-')));
process.env.HOME = home;
process.env.USERPROFILE = home;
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
const CACHE_DIR = path.join(home, '.openclaw', 'token-optimizer', 'read-cache');

const fake = tail => 'gh' + 'p_' + 'FakeFake0123456789FakeFake' + tail;
const SECRET_A = fake('0123456789');
const SECRET_B = fake('9876543210');
let serial = 0;
function read(file, session) {
  const event = { agentId: 'main', sessionId: session, toolInput: { file_path: file } };
  const decision = cache.handleReadBefore(event);
  if (!decision) cache.handleReadAfter({ ...event, result: fs.readFileSync(file, 'utf8') });
  return decision;
}
const cacheText = session => fs.readFileSync(path.join(CACHE_DIR, `main-${session}.json`), 'utf-8');

function placeIn(sub, name, body) {
  const dir = path.join(home, `case-${serial}`, sub);
  fs.mkdirSync(dir, { recursive: true });
  const file = path.join(dir, name);
  // Leave room for a net-positive digest without changing either excerpt.
  const lines = body.split('\n');
  lines.splice(3, 0, 'body '.repeat(100));
  fs.writeFileSync(file, lines.join('\n'));
  fs.utimesSync(file, 1700000000, 1700000000);
  return file;
}

test('paths that redact alike keep separate cache records', () => {
  const session = `id${++serial}`;
  const first = placeIn(SECRET_A, 'notes.txt', 'alpha\n');
  const second = placeIn(SECRET_B, 'notes.txt', 'beta\n');
  assert.equal(read(first, session), null);
  assert.equal(read(second, session), null, 'the second file was served the first file\'s record');
  const repeat = read(second, session);
  assert.ok(repeat && repeat.block, 'a real repeat read is still recognised');
  const text = cacheText(session);
  assert.ok(!text.includes('FakeFake'), text);
});

test('hint-serve records keep paths that redact alike apart', () => {
  const session = `id${++serial}`;
  const hinted = path.join(home, 'h', SECRET_A, 'plan.md');
  cache.recordHintServe(session, [hinted]);
  assert.equal(cache.claimHintFollow(session, path.join(home, 'h', SECRET_B, 'plan.md')), false);
  assert.equal(cache.claimHintFollow(session, hinted), true);
  const text = fs.readFileSync(path.join(CACHE_DIR, `hint-serves-${session}.json`), 'utf-8');
  assert.ok(!text.includes('FakeFake'), text);
});

const LOG = [`open /srv/${SECRET_A}/key.pem`, 'two', 'three', 'four', 'five', 'six', 'seven', `close /srv/${SECRET_A}/key.pem`].join('\n');

test('digest excerpts are redacted on disk and in the block message', () => {
  const session = `id${++serial}`;
  const file = placeIn('logs', 'run.log', LOG);
  assert.equal(read(file, session), null);
  const { message } = read(file, session);
  assert.ok(message.includes('First 3:\nopen /srv/[REDACTED]/key.pem'), message);
  assert.ok(!message.includes('FakeFake'), message);
  assert.ok(!cacheText(session).includes('FakeFake'), cacheText(session));
});

test('a digest cached by an older version is redacted when served', () => {
  const session = `id${++serial}`;
  const file = placeIn('logs', 'old.log', LOG);
  const mtime = fs.statSync(file).mtimeMs / 1000;
  const key = 'sha256:' + crypto.createHash('sha256').update(file).digest('hex');
  const row = { mtime, offset: 0, limit: 0, tokensEst: 10, readCount: 1, lastAccess: 1, digest: `8 lines\nFirst 3:\nopen /srv/${SECRET_A}/key.pem` };
  fs.mkdirSync(CACHE_DIR, { recursive: true });
  fs.writeFileSync(path.join(CACHE_DIR, `main-${session}.json`), JSON.stringify({ files: { [key]: row } }));
  assert.equal(read(file, session), null, 'unverified legacy digest must be refreshed');
  const { message } = read(file, session);
  assert.ok(message.includes('open /srv/[REDACTED]/key.pem'), message);
  assert.ok(!message.includes('FakeFake'), message);
});

test('an older redacted-path record is dropped, never served', () => {
  const session = `id${++serial}`;
  const file = placeIn(SECRET_A, 'legacy.txt', 'alpha\n');
  const mtime = fs.statSync(file).mtimeMs / 1000;
  const legacyKey = file.replace(SECRET_A, '[REDACTED]');
  const row = { mtime, offset: 0, limit: 0, tokensEst: 10, readCount: 1, lastAccess: 1, digest: 'another file\'s digest' };
  fs.mkdirSync(CACHE_DIR, { recursive: true });
  fs.writeFileSync(path.join(CACHE_DIR, `main-${session}.json`), JSON.stringify({ files: { [legacyKey]: row } }));
  assert.equal(read(file, session), null);
  assert.ok(!cacheText(session).includes('[REDACTED]'), cacheText(session));
});
