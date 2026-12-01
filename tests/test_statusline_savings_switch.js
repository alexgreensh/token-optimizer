// TOKEN_OPTIMIZER_STATUS_BAR_SAVINGS hides the savings pill and nothing else.
// Same parsing as the desktop bar (switches.ts switchedOff). Run: node tests/test_statusline_savings_switch.js
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const os = require('os');
const cp = require('child_process');
const repo = path.resolve(__dirname, '..');
const base = fs.mkdtempSync(path.join(os.tmpdir(), 'status-savings-'));
const scripts = path.join(repo, 'skills/token-optimizer/scripts');
const script = path.join(base, 'statusline.js');
fs.copyFileSync(path.join(scripts, 'statusline.js'), script);
fs.writeFileSync(path.join(base, 'measure.py'), '');
const home = path.join(base, 'home');
const snap = path.join(base, 'snap');
fs.mkdirSync(home);
fs.mkdirSync(path.join(snap, 'status-bar'), { recursive: true });
fs.writeFileSync(path.join(snap, 'status-bar/global.json'), JSON.stringify({
  computed_at: Date.now() / 1000, counted_headline: { display: { short: 'PILL' } }, next_action: { short: 'NEXT' },
}));
const input = JSON.stringify({ session_id: 'abcdef123', model: { display_name: 'Test' }, workspace: { current_dir: home } });
function run(size, value) {
  const env = { ...process.env, HOME: home, USERPROFILE: home, TOKEN_OPTIMIZER_SNAPSHOT_DIR: snap, GIT_CEILING_DIRECTORIES: base };
  for (const k of ['COLUMNS', 'CLAUDE_CONFIG_DIR', 'CLAUDE_PLUGIN_DATA', 'TOKEN_OPTIMIZER_PLUGIN_DATA',
    'TOKEN_OPTIMIZER_STATUS_BAR_SIZE', 'TOKEN_OPTIMIZER_STATUS_BAR_SAVINGS']) delete env[k];
  if (size) env.TOKEN_OPTIMIZER_STATUS_BAR_SIZE = size;
  if (value !== undefined) env.TOKEN_OPTIMIZER_STATUS_BAR_SAVINGS = value;
  const r = cp.spawnSync(process.execPath, [script], { input, encoding: 'utf8', env, cwd: home });
  assert.strictEqual(r.status, 0, r.stderr);
  return r.stdout;
}
try {
  let n = 0;
  for (const size of ['', 'slim']) {
    const shown = run(size);
    assert(shown.includes('PILL'), `${size}: pill missing by default`);
    for (const off of ['0', 'false', 'OFF', 'No', ' 0 ']) {
      const out = run(size, off);
      assert(!out.includes('PILL'), `${size}: ${JSON.stringify(off)} did not hide the pill`);
      assert(out.includes('Test') && out.includes('Quality --'), `${size}: hid more than the pill`);
      if (!size) assert(out.includes('NEXT'), 'hid the next action');
      n++;
    }
    for (const on of ['', '1', 'true', 'on', '00', 'none']) {
      assert.strictEqual(run(size, on), shown, `${size}: ${JSON.stringify(on)} changed the line`);
      n++;
    }
  }
  console.log(`${n} savings switch scenarios passed`);
} finally { fs.rmSync(base, { recursive: true, force: true }); }
