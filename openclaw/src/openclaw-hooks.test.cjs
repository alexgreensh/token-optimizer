/**
 * End-to-end regression for issue #384 bug 1, driven through the built plugin
 * entry with a mock OpenClaw host. Fires OpenClaw-shaped tool events
 * (lowercase ids, `path` param) and asserts the in-session features engage:
 * read interception blocks a redundant read, write invalidation clears it,
 * and sessions_spawn triggers the pre-fanout checkpoint. Also pins that every
 * hook the plugin registers exists in the OpenClaw 2026.12.x typed hook
 * catalog (the dead before_agent_start registration produced a gateway
 * "unknown typed hook" warning on every startup).
 *
 * Requires dist/ to be built first (CI: `npm run build` before bun test).
 */
const { test, before, after } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");

const DIST_INDEX = path.join(__dirname, "..", "dist", "index.js");

// Typed hook catalog from docs/plugins/hooks/reference.md (OpenClaw 2026.12.x).
const KNOWN_HOOKS = new Set([
  "before_model_resolve", "agent_turn_prepare", "before_prompt_build", "before_agent_run",
  "before_model_request", "before_agent_reply", "before_agent_finalize", "agent_end",
  "heartbeat_prompt_contribution", "model_call_started", "model_call_ended", "llm_input",
  "llm_output", "before_tool_call", "after_tool_call", "resolve_exec_env",
  "tool_result_persist", "before_message_write", "before_channel_ingress", "inbound_claim",
  "channel_pairing_requested", "message_received", "message_sending",
  "reply_payload_sending", "message_sent", "before_dispatch", "reply_dispatch",
  "session_start", "session_end", "before_compaction", "after_compaction", "before_reset",
  "run_stopped", "subagent_spawned", "subagent_ended", "subagent_progress",
  "subagent_delivery_target", "gateway_start", "gateway_stop", "cron_reconciled",
  "cron_changed", "before_install", "skill_changed",
]);

const KEYS = ["HOME", "USERPROFILE", "TOKEN_OPTIMIZER_READ_CACHE_MODE", "TOKEN_OPTIMIZER_READ_CACHE"];
const original = Object.fromEntries(KEYS.map((k) => [k, process.env[k]]));

let home;
let handlers;
let unknownHooks;

before(() => {
  if (!fs.existsSync(DIST_INDEX)) return; // dist not built in this environment
  home = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "oc-hooks-")));
  process.env.HOME = home;
  process.env.USERPROFILE = home;
  process.env.TOKEN_OPTIMIZER_READ_CACHE_MODE = "block";
  delete process.env.TOKEN_OPTIMIZER_READ_CACHE;

  // Minimal OpenClaw install: agents/main/sessions/sess-1.jsonl with one turn.
  const sessionsDir = path.join(home, ".openclaw", "agents", "main", "sessions");
  fs.mkdirSync(sessionsDir, { recursive: true });
  const lines = [
    { type: "session", id: "sess-1", timestamp: "2026-12-09T10:00:00.000Z" },
    {
      type: "message",
      timestamp: "2026-12-09T10:00:01.000Z",
      message: { role: "user", content: [{ type: "text", text: "hello there session" }] },
    },
    {
      type: "message",
      timestamp: "2026-12-09T10:00:05.000Z",
      message: {
        role: "assistant",
        model: "claude-opus-4-8",
        usage: { inputTokens: 900, outputTokens: 120 },
      },
    },
  ];
  fs.writeFileSync(
    path.join(sessionsDir, "sess-1.jsonl"),
    lines.map((l) => JSON.stringify(l)).join("\n") + "\n"
  );

  handlers = {};
  unknownHooks = [];
  const api = {
    registerService() {},
    on(name, fn) {
      if (!KNOWN_HOOKS.has(name)) unknownHooks.push(name);
      (handlers[name] ||= []).push(fn);
    },
    session: { workflow: { enqueueNextTurnInjection: async () => ({ enqueued: true }) } },
    logger: { info() {}, warn() {}, error() {}, debug() {} },
  };
  const entry = require(DIST_INDEX);
  const register = entry.register ?? (entry.default && entry.default.register);
  assert.ok(register, "plugin entry exports register");
  register(api);
});

after(() => {
  for (const [k, v] of Object.entries(original)) {
    if (v === undefined) delete process.env[k];
    else process.env[k] = v;
  }
  if (home) fs.rmSync(home, { recursive: true, force: true });
});

async function fire(name, event, ctx) {
  const results = [];
  for (const fn of handlers[name] ?? []) results.push(await fn(event, ctx));
  return results;
}

// A read counts as cached only after the host reports that its full text was delivered.
function delivered(target) {
  const text = fs.readFileSync(target, "utf8");
  return fire("after_tool_call",
    { toolName: "read", params: { path: target }, result: { content: [{ type: "text", text }] } }, CTX);
}

const CTX = { agentId: "main", sessionId: "sess-1", sessionKey: "agent:main:sess-1" };

test("every registered hook exists in the OpenClaw typed hook catalog", () => {
  if (!handlers) return;
  assert.deepEqual(unknownHooks, []);
});

test("lowercase `read` with `path` engages the read cache and blocks the redundant re-read", async () => {
  if (!handlers) return;
  const target = path.join(home, "note.txt");
  fs.writeFileSync(target, "hello world ".repeat(100));

  const first = await fire("before_tool_call", { toolName: "read", params: { path: target } }, CTX);
  assert.ok(!first.some((r) => r && r.block), "first read must pass");

  const unconfirmed = await fire("before_tool_call", { toolName: "read", params: { path: target } }, CTX);
  assert.ok(!unconfirmed.some((r) => r && r.block), "a read never seen delivered must not be blocked");
  await delivered(target);

  const second = await fire("before_tool_call", { toolName: "read", params: { path: target } }, CTX);
  assert.ok(
    second.some((r) => r && r.block === true),
    "redundant read must be blocked in block mode; before the fix the lowercase id never matched"
  );
});

test("lowercase `write` with `path` invalidates the cached read", async () => {
  if (!handlers) return;
  const target = path.join(home, "note2.txt");
  fs.writeFileSync(target, "v1 ".repeat(50));
  await fire("before_tool_call", { toolName: "read", params: { path: target } }, CTX);
  await delivered(target);
  const cached = await fire("before_tool_call", { toolName: "read", params: { path: target } }, CTX);
  assert.ok(cached.some((r) => r && r.block === true), "the read is cached before the write");

  fs.writeFileSync(target, "v2 ".repeat(50));
  await fire("after_tool_call", { toolName: "write", params: { path: target } }, CTX);

  const afterWrite = await fire("before_tool_call", { toolName: "read", params: { path: target } }, CTX);
  assert.ok(
    !afterWrite.some((r) => r && r.block),
    "read after a write must be treated as a fresh read"
  );
});

test("sessions_spawn triggers the pre-fanout checkpoint", async () => {
  if (!handlers) return;
  await fire("before_tool_call", { toolName: "sessions_spawn", params: { agentId: "helper" } }, CTX);
  const ckptDir = path.join(home, ".openclaw", "token-optimizer", "checkpoints");
  assert.ok(fs.existsSync(ckptDir), "checkpoint dir must exist after a spawn");
  assert.ok(fs.readdirSync(ckptDir).length > 0, "spawn must capture a checkpoint");
});
