// Helper for packaged-entry-redaction.test.cjs (not a test): drives dist/index.js with invented fixtures.
const fs = require('fs'), path = require('path');
const distIndex = path.resolve(process.argv[2]);
const home = process.env.HOME;
const SECRET = 'gh' + 'p_' + 'FakeFake0123456789FakeFake0123456789';
const root = path.join(home, 'ckpt'); process.env.TOKEN_OPTIMIZER_CHECKPOINT_ROOT = root;
process.env.TOKEN_OPTIMIZER_READ_CACHE_MODE = 'block';
fs.mkdirSync(path.join(home, '.openclaw'), { recursive: true });
fs.writeFileSync(path.join(home, '.openclaw', '.contextignore'), '*.blocked\n');
const sd = path.join(root, 'sess-a'); fs.mkdirSync(sd, { recursive: true });
const cp = path.join(sd, 'legacy.md');
fs.writeFileSync(cp, `# Checkpoint\n\nlegacy raw body token ${SECRET} end\n`);
fs.writeFileSync(path.join(sd, 'manifest.jsonl'), JSON.stringify({ file: cp, trigger: 'compact', createdAt: new Date().toISOString() }) + '\n');
const mod = require(distIndex); const entry = mod.default;
const handlers = {}; const injected = [];
const api = { logger: { info() {}, warn() {}, error(e) { console.error('ERR', e); } }, on: (e, h) => { handlers[e] = h; },
  registerService() {}, registerTool() {}, registerCommand() {}, registerCli() {},
  session: { workflow: { enqueueNextTurnInjection: async (o) => { injected.push(o.text); return { enqueued: true }; } } } };
(async () => {
  (entry.register || entry)(api);
  await handlers.after_compaction({ messageCount: 3 }, { sessionId: 'sess-a', sessionKey: 'k' });
  const restored = injected.join('\n');
  const dir = path.join(home, 'w'); fs.mkdirSync(dir, { recursive: true });
  const blocked = path.join(dir, `${SECRET}.blocked`); fs.writeFileSync(blocked, 'x\n');
  const r = await handlers.before_tool_call({ toolName: 'Read', params: { file_path: blocked } }, { sessionId: 'sess-r', agentId: 'main' });
  const out = { restoredLen: restored.length, restoredHasSecret: restored.includes(SECRET), restoredRedacted: restored.includes('[REDACTED]'),
    blockReason: r && r.blockReason, blockHasSecret: !!(r && r.blockReason.includes(SECRET)) };
  console.log(JSON.stringify(out));
  process.exit(out.restoredLen > 0 && !out.restoredHasSecret && out.restoredRedacted && out.blockReason && !out.blockHasSecret ? 0 : 1);
})();
