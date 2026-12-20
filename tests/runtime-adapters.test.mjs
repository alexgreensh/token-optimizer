// Run with Node 24's TypeScript loader. No build, network, or installed host.
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { registerHooks } from "node:module";
import { EventEmitter } from "node:events";
import { test } from "node:test";
import { audit } from "../pi/src/audit.ts";
import {
  detectBloatedResults, referenceResult, resetReferences, trackResult,
} from "../opencode/src/quality/signals.ts";
import { isReadTool, isWriteTool, isSpawnTool } from "../openclaw/src/host-tools.ts";

test("Pi applies the strict 3000-token threshold once per multipart result", () => {
  const result = (...lengths) => ({
    type: "message", message: { role: "toolResult",
      content: lengths.map(n => ({ type: "text", text: "x".repeat(n) })) },
  });
  const report = audit([result(8000, 8000), result(4000, 8000), result(16000, 16000)], { models: [] });
  assert.equal(report.largeToolResults, 2);
  assert.equal(report.toolResultTokensEstimate, 15000);
  assert.equal(report.savingsVerified, 0);
});

test("OpenCode needs matching downstream content in operations 1 through 10", () => {
  const store = {
    getRecentToolResults: () => [{ idx: 4, result_size: 12000 }],
    getRecentMessages: () => [{ idx: 5, role: "assistant", is_substantive: true, text_length: 12000 }],
  };
  const waste = () => detectBloatedResults(store, 20).estimatedWasteTokens;
  const text = "src/components/calendar.ts\n" + "x".repeat(11973);
  trackResult(store, 4, text);
  assert.equal(waste(), 3000);
  referenceResult(store, 4, text);
  referenceResult(store, 5, "inspect src/components/prices.ts");
  referenceResult(store, 15, "inspect src/components/calendar.ts");
  assert.equal(waste(), 3000);
  trackResult(store, 4, text);
  referenceResult(store, 14, "inspect src/components/calendar.ts");
  assert.equal(waste(), 0);
  resetReferences(store);
  assert.equal(waste(), 3000);
});

function fixture(t, mocks) {
  const hooks = registerHooks({
    resolve(id, context, next) {
      if (Object.hasOwn(mocks, id)) {
        return { shortCircuit: true, url: "data:text/javascript," + encodeURIComponent(mocks[id]) };
      }
      if (context.parentURL?.includes("/openclaw/src/") && id.startsWith("./") && !id.endsWith(".ts")) {
        return next(id + ".ts", context);
      }
      return next(id, context);
    },
  });
  t.after(() => hooks.deregister());
}

test("OpenClaw recognizes native names, permits retries and excludes 9033 unserved tokens", async t => {
  assert.ok(isReadTool("read") && isWriteTool("apply_patch") && isSpawnTool("sessions_spawn"));
  fixture(t, {
    "./event-pricing": "export let loadSavingsSessions, priceSavingsEvent, savingsEventClass;",
    "./v5-features": "export const isV5Enabled = () => true;",
  });
  const home = fs.mkdtempSync(path.join(process.cwd(), ".adapter-unit-"));
  const saved = { ...process.env };
  t.after(() => {
    process.env = saved;
    fs.rmSync(home, { force: true, recursive: true });
  });
  process.env.HOME = home;
  process.env.TOKEN_OPTIMIZER_READ_CACHE = "1";
  process.env.TOKEN_OPTIMIZER_READ_CACHE_MODE = "warn";
  const tel = await import("../openclaw/src/telemetry.ts");
  const cache = await import("../openclaw/src/read-cache.ts");
  const file = path.join(home, "report.txt");
  const text = "small row\n".repeat(2100);
  fs.writeFileSync(file, text);
  const event = { toolName: "read", toolInput: { path: file }, agentId: "worker", sessionId: "review" };
  for (let i = 0; i < 3; i++) {
    assert.equal(cache.handleReadBefore(event), null);
    cache.handleReadAfter({ ...event, result: text });
  }
  fs.appendFileSync(file, "new data\n");
  assert.equal(cache.handleReadBefore(event), null);
  cache.handleReadAfter({ ...event, error: "timeout" });
  process.env.TOKEN_OPTIMIZER_READ_CACHE_MODE = "block";
  assert.equal(cache.handleReadBefore(event), null);
  const slice = { ...event, toolInput: { path: file, offset: 90, limit: 1 } };
  for (let i = 0; i < 3; i++) {
    assert.equal(cache.handleReadBefore(slice), null);
    cache.handleReadAfter({ ...slice, error: "timeout" });
  }
  assert.equal(tel.getCompressionSummary().total_events, 0);
  for (const tokens of [4514, 4519]) {
    assert.ok(tel.logCompressionEvent({feature: "structure_map", originalTokens: tokens + 123,
      compressedTokens: 123, detail: "redundant_read 2", verified: false}));
  }
  assert.ok(tel.logCompressionEvent({feature: "delta_read", originalTokens: 6345,
    compressedTokens: 0, qualityPreserved: false, verified: false}));
  assert.equal(tel.getCompressionSummary().total_tokens_saved, 0);
  tel.logCompressionEvent({feature: "delta_read", originalTokens: 123, compressedTokens: 15, verified: true});
  tel.logCompressionEvent({feature: "delta_read", originalTokens: 0, compressedTokens: 123, verified: true});
  assert.equal(tel.getCompressionSummary().total_tokens_saved, -15);
  const retry = { feature: "structure_map", commandPattern: "Read:report.txt", sessionId: "review" };
  tel.logCompressionEvent({ ...retry, originalTokens: 4514, compressedTokens: 27,
    detail: "structure_map", verified: false });
  assert.equal(tel.getCompressionSummary().total_tokens_saved, -15);
  tel.logCompressionEvent({ ...retry, originalTokens: 0, compressedTokens: 4514,
    detail: "full retry", verified: true });
  assert.equal(tel.getCompressionSummary().total_tokens_saved, -42);
});

test("OpenClaw strict doctor requires a healthy report and recent delivery", async t => {
  const savedArgs = process.argv;
  const savedExit = process.exitCode;
  t.after(() => {
    process.argv = savedArgs;
    process.exitCode = savedExit;
    delete globalThis.health;
  });
  const logged = t.mock.method(console, "log", () => {});
  fixture(t, {
    "./index": "export const doctor = () => globalThis.health; export let audit, scan, generateDashboard, checkpointTelemetry;",
    "./models": "export let AgentRun, totalTokens;",
    "./session-parser": "export let findOpenClawDir;",
    "./context-audit": "export let auditContext;",
    "./quality": "export let scoreQuality;",
    "./drift": "export let captureSnapshot, detectDrift;",
    "./validate": "export let validateImpact, Strategy;",
    "./v5-features": "export let V5_FEATURES, isV5Enabled, setV5, listV5Features, hasSeenWelcome, markWelcomeSeen;",
    "./telemetry": "export let getCompressionSummary;",
  });
  for (const [ok, count, status, exit] of [[false, 1, "failed", 1], [true, 0, "incomplete", 1], [true, 1, "healthy", 0]]) {
    process.argv = ["node", "cli.ts", "doctor", "--strict", "--json"];
    process.exitCode = 0;
    globalThis.health = { ok, recentCheckpointEvents: count };
    await import("../openclaw/src/cli.ts?" + status);
    assert.equal(JSON.parse(logged.mock.calls.at(-1).arguments[0]).status, status);
    assert.equal(process.exitCode, exit);
  }
});

test("VS Code validates daemon identity after switching runtimes and keeps Copilot local", async t => {
  const commands = new Map();
  const opened = [], probes = [], notices = [];
  let identity = "token-optimizer-dashboard-v1";
  globalThis.host = {
    commands: { registerCommand: (name, handler) => commands.set(name, handler) },
    Uri: { parse: url => url, file: name => name },
    env: { openExternal: url => opened.push(url) },
    window: { showInformationMessage: text => notices.push(text) },
    get: urlHandler,
  };
  function urlHandler(url, cb) {
    probes.push(url);
    queueMicrotask(() => {
      const response = Object.assign(new EventEmitter(), {statusCode: 200, setEncoding() {}, destroy() {}});
      cb(response);
      response.emit("data", identity);
      response.emit("end");
    });
    return new EventEmitter();
  }
  t.after(() => { delete globalThis.host; });
  fixture(t, {
    vscode: "export const { commands, Uri, env, window } = globalThis.host;",
    http: "export const {get} = globalThis.host;",
  });
  const { registerCommands } = await import("../vscode-extension/src/commands.ts");
  const paths = { dashboardFile: "/missing-dashboard" };
  registerCommands({ subscriptions: [] }, { getPaths: () => paths });
  const open = commands.get("tokenOptimizer.openDashboard");
  await open();
  paths.cursorSessionsDir = "sessions";
  await open();
  assert.deepEqual(opened, ["http://127.0.0.1:24842/token-optimizer"]);
  identity = "token-optimizer-cursor-dashboard-v1";
  await open();
  assert.equal(opened.at(-1), "http://127.0.0.1:24846/token-optimizer");
  const magic = identity;
  identity = JSON.stringify({ ok: false, magic });
  await open();
  assert.equal(opened.length, 2);
  identity = JSON.stringify({ ok: true, magic });
  await open();
  assert.equal(opened[2], "http://127.0.0.1:24846/token-optimizer");
  delete paths.cursorSessionsDir;
  paths.sessionStateDir = "copilot";
  await open();
  assert.equal(opened.length, 3);
  assert.equal(probes.length, 5);
  assert.ok(probes.every(url => url.endsWith("/__to_ping")));
  assert.match(notices.at(-1), /copilot-summary/);
});
