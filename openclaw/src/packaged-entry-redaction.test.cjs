// Finding 1 guard: the manifest loads the committed JavaScript (package.json openclaw.extensions),
// so drive dist/index.js itself: a legacy raw checkpoint restored after compaction, and a
// .contextignore block of a credential-named file, must reach the model redacted.
// Runs in a child process with a throwaway HOME. Values are invented and joined at runtime.
const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs'), os = require('node:os'), path = require('node:path');
const { spawnSync } = require('node:child_process');

const ENTRY = path.resolve(__dirname, '..', require('../package.json').openclaw.extensions[0]);

test('packaged entry point redacts a legacy checkpoint and a blocked file name', () => {
  const home = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), 'packaged-entry-')));
  try {
    const env = { ...process.env, HOME: home, USERPROFILE: home, CLAUDE_CONFIG_DIR: path.join(home, 'cc'), CODEX_HOME: path.join(home, 'cx') };
    delete env.TOKEN_OPTIMIZER_READ_CACHE;
    const proc = spawnSync('node', [path.join(__dirname, 'packaged-entry-probe.cjs'), ENTRY], { cwd: home, env, encoding: 'utf-8', timeout: 60000, windowsHide: true });
    assert.equal(proc.status, 0, proc.stdout + proc.stderr);
    const out = JSON.parse(proc.stdout.trim().split('\n').pop());
    assert.ok(out.restoredLen > 0 && out.restoredRedacted && !out.restoredHasSecret, proc.stdout);
    assert.ok(out.blockReason.includes('[REDACTED].blocked') && !out.blockHasSecret, proc.stdout);
  } finally {
    fs.rmSync(home, { recursive: true, force: true });
  }
});
