// Checkpoints written by an older version were never redacted, so their text is redacted when it is read
// for the model. Values are made up and joined at runtime: no literal here matches a real-secret shape.
const { test, after } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs'), os = require('node:os'), path = require('node:path');
const { loadSource } = require('./test-source-loader.cjs');

const KEYS = ['HOME', 'USERPROFILE', 'TOKEN_OPTIMIZER_CHECKPOINT_ROOT'];
const original = Object.fromEntries(KEYS.map(key => [key, process.env[key]]));
const home = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), 'read-redact-')));
const root = path.join(home, 'checkpoints');
fs.mkdirSync(root);
process.env.HOME = home;
process.env.USERPROFILE = home;
process.env.TOKEN_OPTIMIZER_CHECKPOINT_ROOT = root;
after(() => {
  for (const [key, value] of Object.entries(original)) {
    if (value === undefined) delete process.env[key];
    else process.env[key] = value;
  }
  fs.rmSync(home, { recursive: true, force: true });
});

const load = (entry, redact) => loadSource(entry, request => {
  if (request === 'os' || request === 'node:os') return { ...os, homedir: () => home };
  if (redact && /\/redact(\.js)?$/.test(request)) return { redact };
  return undefined;
});
const same = text => text;
const broken = () => { throw new Error('redactor failed'); };

const SECRET = 'gh' + 'p_' + 'FakeFake0123456789FakeFake0123456789';
const PLAIN = 'notes';
const text = name => ['# Checkpoint', '> Quality: 80/100', '> Fill: 40%', '', '## Key Decisions', '',
  `- use /proj/app/${name}.ts for auth`, '', '## File Changes', '', `- /proj/app/${name}/a.ts`, '',
  '## User Instructions', '', `- open ${name}.ts`, '', '## Recent Messages', '', '### User', '',
  `please edit ${name}.ts`, ''].join('\n');
const entry = { path: '/cp/s1/progressive-50.md', sessionDirName: 's1', trigger: 'progressive-50', createdAt: 1700000000000 };

const BUILDERS = {
  'hint, filtered': (m, content) => m.buildContinuityHint({ entry, score: 1, content }, 'edit the app auth notes', '/proj/app'),
  'hint, excerpt': (m, content) => m.buildContinuityHint({ entry, score: 1, content }),
  'lean, filtered': (m, content) => m.buildResumeLeanBlock(entry, content, 3500, 'edit the app auth notes', '/proj/app'),
  'lean, unfiltered': (m, content) => m.buildResumeLeanBlock(entry, content),
};
for (const [label, build] of Object.entries(BUILDERS)) {
  test(`${label}: an old checkpoint shows no credential`, () => {
    const shown = build(load('./continuity.ts'), text(SECRET));
    assert.ok(!shown.includes(SECRET), shown);
    assert.ok(shown.includes('[REDACTED]'), shown);
  });
  test(`${label}: plain text is unchanged byte for byte`, () => {
    const shown = build(load('./continuity.ts'), text(PLAIN));
    assert.equal(shown, build(load('./continuity.ts', same), text(PLAIN)));
    assert.ok(shown.includes('notes'), shown);
  });
  test(`${label}: nothing is returned when the redactor fails`, () => {
    assert.throws(() => build(load('./continuity.ts', broken), text(SECRET)), /redactor failed/);
  });
}

test('hint excerpt: a credential across the 800-character cut leaves no part behind', () => {
  // 790 + 1 space = 791 characters come first, so a raw cut at 800 would keep 9 characters of the secret.
  const shown = BUILDERS['hint, excerpt'](load('./continuity.ts'), 'a'.repeat(790) + ' ' + SECRET + ' end');
  assert.ok(!shown.includes(SECRET.slice(0, 6)), shown);
});

let serial = 0;
function stored(content) {
  const session = `restore${++serial}`;
  const dir = path.join(root, session);
  fs.mkdirSync(dir);
  const file = path.join(dir, 'progressive-50-1.md');
  fs.writeFileSync(file, content);
  fs.writeFileSync(path.join(dir, 'manifest.jsonl'),
    JSON.stringify({ file, trigger: 'progressive-50', createdAt: new Date().toISOString() }) + '\n');
  return session;
}
test('restore after compaction: an old checkpoint shows no credential', () => {
  const shown = load('./smart-compact.ts').restoreCheckpoint(stored(text(SECRET)));
  assert.equal(shown, text('[REDACTED]'));
});
test('restore after compaction: a credential across the 4,000-character cut leaves no part behind', () => {
  // 3,990 + 1 space = 3,991 characters come first, so a raw cut at 4,000 would keep 9 characters of the secret.
  const shown = load('./smart-compact.ts').restoreCheckpoint(stored('a'.repeat(3990) + ' ' + SECRET + ' end'));
  assert.ok(!shown.includes(SECRET.slice(0, 6)), shown.slice(-60));
});
test('restore after compaction: plain text is unchanged byte for byte', () => {
  assert.equal(load('./smart-compact.ts').restoreCheckpoint(stored(text(PLAIN))), text(PLAIN));
});
test('restore after compaction: the text is withheld when the redactor fails', () => {
  const session = stored(text(SECRET));
  assert.equal(load('./smart-compact.ts', broken).restoreCheckpoint(session), null);
});

function unsafe(name) {
  const dir = path.join(root, `health${++serial}`);
  fs.mkdirSync(dir);
  fs.symlinkSync('/nonexistent', path.join(dir, `${name}.md`));
  fs.symlinkSync('/nonexistent', path.join(root, `${name}-dir`));
  return [`Skipped unsafe checkpoint file: ${path.join(dir, name)}.md`,
    `Skipped unsafe checkpoint directory: ${path.join(root, name)}-dir`];
}
test('doctor issues: paths show no credential, plain ones are unchanged', () => {
  const plain = unsafe(PLAIN);
  unsafe(SECRET);
  const { issues } = load('./checkpoint-policy.ts').getCheckpointHealth();
  assert.ok(!issues.join('\n').includes(SECRET), issues.join('\n'));
  for (const line of plain) assert.ok(issues.includes(line), issues.join('\n'));
  assert.equal(issues.length, 4, issues.join('\n')); // 2 symlinks x 2 names
});
test('doctor issues: the path is withheld when the redactor fails', () => {
  const { issues } = load('./checkpoint-policy.ts', broken).getCheckpointHealth();
  assert.deepEqual([...new Set(issues)].sort(),
    ['Skipped unsafe checkpoint directory: [path withheld]', 'Skipped unsafe checkpoint file: [path withheld]']);
});
