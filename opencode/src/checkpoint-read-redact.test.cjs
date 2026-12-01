// Checkpoint rows written by an older version were never redacted, so their text is redacted when it is
// read for the model. Values are made up and joined at runtime: no literal here matches a real-secret shape.
const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs'), path = require('node:path'), vm = require('node:vm');
const Module = require('node:module');
const ts = require(process.env.TEST_TYPESCRIPT_PATH || 'typescript');

// Evaluate the sources with a private module cache, so no stub leaks into other test files.
function loadSource(entry, stub) {
  const cache = new Map();
  function load(filename) {
    if (cache.has(filename)) return cache.get(filename).exports;
    const module = { exports: {} };
    cache.set(filename, module);
    const native = Module.createRequire(filename);
    const sourceRequire = request => {
      const replacement = stub(request);
      if (replacement !== undefined) return replacement;
      if (!/^\.{1,2}\//.test(request)) return native(request);
      return load(path.resolve(path.dirname(filename), request.replace(/\.js$/, '.ts')));
    };
    const source = ts.transpileModule(fs.readFileSync(filename, 'utf8'), {
      compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 }, fileName: filename,
    }).outputText;
    vm.runInThisContext(Module.wrap(source), { filename })
      .call(module.exports, module.exports, sourceRequire, module, filename, path.dirname(filename));
    return module.exports;
  }
  return load(path.resolve(__dirname, entry));
}

let dashboardError = '';
const schema = { number: () => ({ optional: () => ({ describe: () => undefined }) }) };
const load = (entry, redact) => loadSource(entry, request => {
  if (request === 'bun:sqlite') return { Database: class {} };
  if (request === '@opencode-ai/plugin') return { tool: Object.assign(def => def, { schema }) };
  if (request === '../dashboard/generator.js') return { writeDashboard: () => { throw new Error(dashboardError); } };
  if (redact && /\/redact\.js$/.test(request)) return { redact };
  return undefined;
});
const same = text => text;
const broken = () => { throw new Error('redactor failed'); };

const SECRET = 'gh' + 'p_' + 'FakeFake0123456789FakeFake0123456789';
const PLAIN = 'notes';
const content = name => `# Checkpoint: stop\n\n## Topic Summary\nplease edit ${name} for auth\n\n## Active Files\n- /proj/app/${name}/a.ts\n`;
const row = name => ({
  session_id: 's1', trigger: 'stop', mode: 'general', quality_score: 80, fill_pct: 0.4, created_at: 1700000000,
  active_files: JSON.stringify([`/proj/app/${name}/a.ts`]), decisions: JSON.stringify([`use ${name} for auth`]),
  content: content(name), dbPath: '/db/s1.db',
});

const BUILDERS = {
  'lean, filtered': (redact, name) => load('./continuity/resume-lean.ts', redact)
    .buildLeanResumeContext(row(name), 's1', 3500, 'edit the app auth notes', '/proj/app'),
  'lean, unfiltered': (redact, name) => load('./continuity/resume-lean.ts', redact).buildLeanResumeContext(row(name), 's1'),
  'matched checkpoint': (redact, name) => load('./continuity/matcher.ts', redact)
    .findBestCheckpoint('please edit auth', [row(name)], 0.1).content,
};
for (const [label, build] of Object.entries(BUILDERS)) {
  test(`${label}: an old row shows no credential`, () => {
    const shown = build(undefined, SECRET);
    assert.ok(!shown.includes(SECRET), shown);
    assert.ok(shown.includes('[REDACTED]'), shown);
  });
  test(`${label}: plain text is unchanged byte for byte`, () => {
    const shown = build(undefined, PLAIN);
    assert.equal(shown, build(same, PLAIN));
    assert.ok(shown.includes('notes'), shown);
  });
}

test('lean: a credential in the topic across the 200-character cut leaves no part behind', () => {
  // "please edit " is 12, 178 and a space make 191, so a raw cut at 200 would keep 9 characters of the secret.
  const shown = BUILDERS['lean, unfiltered'](undefined, 'a'.repeat(178) + ' ' + SECRET);
  assert.ok(!shown.includes(SECRET.slice(0, 6)), shown);
});
test('matched checkpoint: a credential across the length cut leaves no part behind', () => {
  // maxChars 100: "please edit auth " is 17, 74 more make 91, so a raw cut at 100 would keep 9 characters.
  const old = { ...row(PLAIN), content: 'please edit auth ' + 'a'.repeat(73) + ' ' + SECRET };
  const shown = load('./continuity/matcher.ts').findBestCheckpoint('please edit auth', [old], 0.1, 100).content;
  assert.ok(!shown.includes(SECRET.slice(0, 6)), shown);
});
test('lean: nothing is returned when the redactor fails', () => {
  assert.throws(() => BUILDERS['lean, unfiltered'](broken, SECRET), /redactor failed/);
});
test('matched checkpoint: no match is returned when the redactor fails', () => {
  assert.equal(load('./continuity/matcher.ts', broken).findBestCheckpoint('please edit auth', [row(SECRET)], 0.1), null);
});

async function dashboard(message, redact) {
  dashboardError = message;
  const { output } = await load('./tools/dashboard.ts', redact).createDashboardTool(() => '/data').execute({});
  return output;
}
test('dashboard error: a path shows no credential', async () => {
  assert.equal(await dashboard(`EACCES: /x/${SECRET}/dashboard.html`), 'Failed to generate dashboard: EACCES: /x/[REDACTED]/dashboard.html');
});
test('dashboard error: plain text is unchanged', async () => {
  assert.equal(await dashboard('EACCES: /x/notes.html'), 'Failed to generate dashboard: EACCES: /x/notes.html');
});
test('dashboard error: the text is withheld when the redactor fails', async () => {
  assert.equal(await dashboard(`EACCES: /x/${SECRET}`, broken), 'Failed to generate dashboard: [error text withheld]');
});
