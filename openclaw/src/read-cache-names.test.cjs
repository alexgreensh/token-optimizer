// The model reads these block messages, so a credential in a file name must not be in them.
// Values are made up and joined at runtime, so no literal here matches a real-secret shape.
const { test, after } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs'), os = require('node:os'), path = require('node:path');
const { loadSource } = require('./test-source-loader.cjs');

const KEYS = ['HOME', 'USERPROFILE', 'TOKEN_OPTIMIZER_READ_CACHE_MODE', 'TOKEN_OPTIMIZER_READ_CACHE'];
const original = Object.fromEntries(KEYS.map(key => [key, process.env[key]]));
const home = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), 'read-cache-names-')));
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

// The ignore list is read once per process, from the fixture home.
fs.mkdirSync(path.join(home, '.openclaw'));
fs.writeFileSync(path.join(home, '.openclaw', '.contextignore'), '*.blocked\n');
// telemetry.ts redacts again on its own, so the rows are captured as read-cache hands them over.
const rows = [];
const cache = loadSource('./read-cache.ts', request => {
  if (request === 'os' || request === 'node:os') return { ...os, homedir: () => home };
  if (request === './telemetry') return { logCompressionEvent: row => rows.push(row) };
  if (request === './v5-features') return { isV5Enabled: () => true };
  return undefined;
});

const SECRET = 'gh' + 'p_' + 'FakeFake0123456789FakeFake0123456789';
const NAMES = [['secret', `${SECRET}.txt`, '[REDACTED].txt'], ['plain', 'notes.txt', 'notes.txt']];
let serial = 0;
function read(file, session) {
  const event = { agentId: 'main', sessionId: session, toolInput: { file_path: file } };
  const decision = cache.handleReadBefore(event);
  if (!decision) cache.handleReadAfter({ ...event, result: fs.readFileSync(file, 'utf8') });
  return decision;
}
// Both the digest and the delta must be cheaper than the source, including the reason.
const padding = 'unchanged line\n'.repeat(60);
function place(name) {
  const dir = path.join(home, `case-${++serial}`);
  fs.mkdirSync(dir);
  const file = path.join(dir, name);
  fs.writeFileSync(file, 'one\ntwo\nthree\n' + padding);
  return { file, session: `s${serial}` };
}

for (const [label, name, shown] of NAMES) {
  test(`delta read names no credential: ${label}`, () => {
    const { file, session } = place(name);
    rows.length = 0;
    assert.equal(read(file, session), null);
    fs.writeFileSync(file, 'one\ntwo changed\nthree\n' + padding);
    fs.utimesSync(file, 1700000000, 1700000000);
    const { message } = read(file, session);
    assert.ok(message.startsWith(`[Token Optimizer] Delta read: ${shown} changed `), message);
    assert.ok(message.includes('two changed'), message);
    assert.ok(!message.includes(SECRET), message);
    assert.deepEqual(rows.map(row => row.commandPattern), [`Read:${shown}`]);
  });

  test(`repeat read digest names no credential: ${label}`, () => {
    const { file, session } = place(name);
    rows.length = 0;
    assert.equal(read(file, session), null);
    const { message } = read(file, session);
    assert.ok(message.includes(`\nStructural digest of ${shown}:\n`), message);
    assert.ok(!message.includes(SECRET), message);
    assert.deepEqual(rows.map(row => row.commandPattern), [`Read:${shown}`]);
  });

  test(`.contextignore block names no credential: ${label}`, () => {
    const { file, session } = place(name.replace('.txt', '.blocked'));
    const { message } = read(file, session);
    assert.equal(message, `[Token Optimizer] File blocked by .contextignore: ${shown.replace('.txt', '.blocked')}\nRemove the pattern from .contextignore if you need access.`);
  });
}
