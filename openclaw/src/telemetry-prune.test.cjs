// Pruning old compression events must not lose one that another process logs meanwhile.
const assert = require('node:assert');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { test } = require('node:test');

const home = fs.mkdtempSync(path.join(os.tmpdir(), 'to-prune-'));
process.env.HOME = home;
const { pruneOldEvents } = require('../dist/telemetry.js');
const dir = path.join(home, '.openclaw', 'token-optimizer');
const log = path.join(dir, 'compression-events.jsonl');
const line = (feature, daysAgo) => JSON.stringify({
  timestamp: new Date(Date.now() - daysAgo * 86400000).toISOString(),
  feature, original_tokens: 10, compressed_tokens: 5,
}) + '\n';
const features = () => fs.readFileSync(log, 'utf8').trim().split('\n').map((l) => JSON.parse(l).feature);

test('an event logged while old ones are pruned is kept', () => {
  fs.mkdirSync(dir, { recursive: true });
  fs.writeFileSync(log, line('old', 200) + line('recent', 1));
  const write = fs.writeFileSync;
  fs.writeFileSync = (file, ...rest) => {
    write(file, ...rest);
    if (!String(file).endsWith('.tmp')) return;
    fs.writeFileSync = write; // once: appendFileSync comes through here too
    fs.appendFileSync(log, line('meanwhile', 0));
  };
  try {
    assert.strictEqual(pruneOldEvents(90), 1);
  } finally {
    fs.writeFileSync = write;
  }
  assert.deepStrictEqual(features(), ['recent', 'meanwhile']);
  assert.deepStrictEqual(fs.readdirSync(dir), ['compression-events.jsonl']);
});

test('an event logged in the moment of the swap is kept', { skip: process.platform === 'win32' }, () => {
  fs.writeFileSync(log, line('old', 200) + line('recent', 1));
  const rename = fs.renameSync;
  fs.renameSync = (from, to) => {
    fs.appendFileSync(log, line('meanwhile', 0));
    rename(from, to);
  };
  try {
    assert.strictEqual(pruneOldEvents(90), 1);
  } finally {
    fs.renameSync = rename;
  }
  assert.deepStrictEqual(features(), ['recent', 'meanwhile']);
});

test('when another process prunes first, its result stands', { skip: process.platform === 'win32' }, () => {
  fs.writeFileSync(log, line('old', 200) + line('recent', 1));
  const write = fs.writeFileSync;
  fs.writeFileSync = (file, ...rest) => {
    write(file, ...rest);
    if (!String(file).endsWith('.tmp')) return;
    fs.writeFileSync = write;
    write(`${log}.other`, line('recent', 1) + line('new', 0));
    fs.renameSync(`${log}.other`, log);
  };
  try {
    assert.strictEqual(pruneOldEvents(90), 0);
  } finally {
    fs.writeFileSync = write;
  }
  assert.deepStrictEqual(features(), ['recent', 'new']);
  assert.deepStrictEqual(fs.readdirSync(dir), ['compression-events.jsonl']);
});

test('while one process prunes, another skips it', () => {
  fs.writeFileSync(log, line('old', 200) + line('recent', 1));
  const [rename, lock] = [fs.renameSync, `${log}.prune.lock`];
  let second;
  fs.renameSync = (from, to) => {
    fs.renameSync = rename;
    second = pruneOldEvents(90);
    rename(from, to);
  };
  try {
    assert.strictEqual(pruneOldEvents(90), 1);
  } finally {
    fs.renameSync = rename;
  }
  assert.strictEqual(second, 0);
  assert.strictEqual(fs.existsSync(lock), false);

  fs.writeFileSync(log, line('old', 200) + line('recent', 1));
  fs.writeFileSync(lock, String(process.pid)); // held by a process that is alive
  fs.utimesSync(lock, 1, 1); // for however long
  assert.strictEqual(pruneOldEvents(90), 0);
  assert.strictEqual(fs.existsSync(lock), true);

  const { pid } = require('node:child_process').spawnSync(process.execPath, ['-e', '0']);
  fs.writeFileSync(lock, String(pid)); // left by one that is gone
  assert.strictEqual(pruneOldEvents(90), 0);
  assert.strictEqual(fs.existsSync(lock), true); // not old enough
  fs.utimesSync(lock, 1, 1);
  assert.strictEqual(pruneOldEvents(90), 0); // clears it
  assert.strictEqual(pruneOldEvents(90), 1);
});

test('with nothing old the log is left alone', () => {
  const before = fs.statSync(log).ino;
  assert.strictEqual(pruneOldEvents(90), 0);
  assert.strictEqual(fs.statSync(log).ino, before);
});
