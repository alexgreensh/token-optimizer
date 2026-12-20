const { test, after } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { loadSource } = require('./test-source-loader.cjs');

const home = fs.mkdtempSync(path.join(os.tmpdir(), 'read-delivery-'));
const keys = ['HOME', 'TOKEN_OPTIMIZER_READ_CACHE_MODE', 'TOKEN_OPTIMIZER_READ_CACHE'];
const saved = keys.map(key => process.env[key]);
process.env.HOME = home;
process.env.TOKEN_OPTIMIZER_READ_CACHE = '1';
after(() => {
  keys.forEach((key, i) => {
    if (saved[i] === undefined) delete process.env[key];
    else process.env[key] = saved[i];
  });
  fs.rmSync(home, { recursive: true, force: true });
});

const events = [];
const cache = loadSource('./read-cache.ts', request => {
  if (request === './telemetry') return { logCompressionEvent: event => events.push(event) };
  if (request === './v5-features') return { isV5Enabled: () => true };
});
const source = Array.from({ length: 90 }, (_, i) => 'line ' + i).join('\n');
let serial = 0;
function fixture(text = source, mode = 'block') {
  events.length = 0;
  process.env.TOKEN_OPTIMIZER_READ_CACHE_MODE = mode;
  const sessionId = 'delivery' + ++serial;
  const file = path.join(home, sessionId + '.txt');
  fs.writeFileSync(file, text);
  fs.utimesSync(file, 1700000000, 1700000000);
  return { toolName: 'read', agentId: 'a', sessionId, toolInput: { path: file } };
}
function delivered(event) {
  const text = fs.readFileSync(event.toolInput.path, 'utf8');
  cache.handleReadAfter({ ...event, result: { content: [{ type: 'text', text }] } });
}

test('errors, missing results, partial responses and ranges do not earn coverage or hints', () => {
  const e = fixture();
  cache.recordHintServe(e.sessionId, [e.toolInput.path]);
  for (const fields of [{ error: 'timeout' }, { result: {isError: true, content: source} },
                         {}, { result: source.slice(0, 100) }]) {
    assert.equal(cache.handleReadBefore(e), null);
    cache.handleReadAfter({ ...e, ...fields });
  }
  const range = { ...e, toolInput: { ...e.toolInput, offset: 90, limit: 1 } };
  assert.equal(cache.handleReadBefore(range), null);
  cache.handleReadAfter({ ...range, result: 'line 89' });
  assert.equal(cache.handleReadBefore(range), null);
  assert.equal(cache.getActiveReadTokens('a', e.sessionId), 0);
  assert.equal(cache.claimHintFollow(e.sessionId, e.toolInput.path), true);
  assert.equal(cache.handleReadBefore(e), null);
  assert.deepEqual(events, []);
});

test('observation, tiny files, LCS overflow and truncated deltas never earn credit', () => {
  for (const [text, mode, change] of [
    [source, 'warn', 'changed'], [source, 'shadow', 'changed'],
    ['tiny', 'block', 'x'], ['line\n'.repeat(2100), 'block', 'changed'],
    [source, 'block', 'extra\n'.repeat(205)],
  ]) {
    const e = fixture(text, mode);
    assert.equal(cache.handleReadBefore(e), null);
    delivered(e);
    fs.appendFileSync(e.toolInput.path, '\n' + change);
    assert.equal(cache.handleReadBefore(e), null);
    cache.handleReadAfter({ ...e, error: 'failed' });
    assert.equal(cache.handleReadBefore(e), null);
    assert.deepEqual(events, []);
  }
});

test('delta charges the whole answer and only a successful full retry clears the debt', () => {
  const e = fixture();
  assert.equal(cache.handleReadBefore(e), null);
  delivered(e);
  fs.appendFileSync(e.toolInput.path, '\nnew');
  const delta = cache.handleReadBefore(e);
  assert.ok(delta.block && delta.message.includes('+ new'));
  assert.equal(events[0].compressedText, delta.message);
  const range = { ...e, toolInput: { ...e.toolInput, limit: 2 } };
  assert.equal(cache.handleReadBefore(range), null);
  cache.handleReadAfter({ ...range, result: 'line 0\nline 1' });
  fs.appendFileSync(e.toolInput.path, '\nnewer');
  assert.equal(cache.handleReadBefore(e), null);
  cache.handleReadAfter({ ...e, error: 'timeout' });
  assert.equal(cache.handleReadBefore(e), null);
  delivered(e);
  delivered(e);
  assert.equal(events.length, 2);
  assert.equal(events[1].originalTokens, 0);
  assert.equal(events[1].compressedTokens, events[0].originalTokens);
});

test('restoring mtime cannot hide a same-size rewrite, even across agents', () => {
  const e = fixture();
  assert.equal(cache.handleReadBefore(e), null);
  delivered(e);
  assert.equal(cache.handleReadBefore({ ...e, agentId: 'other' }), null);
  fs.writeFileSync(e.toolInput.path, source.replace('line 2', 'line x'));
  fs.utimesSync(e.toolInput.path, 1700000000, 1700000000);
  assert.equal(cache.handleReadBefore(e), null);
  assert.deepEqual(events, []);
});
